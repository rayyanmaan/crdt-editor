"""One replica of the shared state, running as its own process.

Usage:  python replica.py A

How replicas talk to each other
-------------------------------
Every replica runs a websocket *server* that other replicas send messages to.
For every peer, it also opens an outgoing *client* connection and uses it only
for sending. So between A and B there are two one-way links, A->B and B->A.

One-way links are on purpose: when started by run.py, every link goes
through the fault-injection proxy (proxy.py), which can break one direction
without the other (A hears B, but B can't hear A), a realistic kind of
network failure.

What they say
-------------
Every SYNC_INTERVAL, each replica sends its whole state (counter and set) to
every peer, and a peer that receives it merges it into its own. This is
anti-entropy: no message has to arrive, because a later sync carries
everything an earlier one did. The same message works as a heartbeat for the
failure detector.

The text works differently, because sending a whole document every second
would be wasteful. Each edit is sent once as an op ("ops" message). Every
second, each replica also sends its text version vector ("vv" message), and
a peer that sees we're missing ops sends them back ("ops" again, in
batches). So a lost op is sent again a second or so later, as long as a
live replica that can reach us has it (see causal.py for the exact limits).

Saving to disk
--------------
Every edit this replica accepts is written to disk (storage.py) before it is
applied for good, sent, or confirmed, and so is every text op it receives.
A restarted replica loads all of it back, then catches up on the rest from
its peers as before.

The dashboard and the tests also connect to the server, to send commands
("increment", "add", "remove", "insert", "delete", "get_state", "get_status")
and read the replies. A text edit's reply is small: the ops it made and the
new length, not the whole state, because rebuilding the text, vectors and
buffer list for every typed character made typing slow on a long document.
"get_status" is a light read for polling; "get_state" is the full picture.
"""

import asyncio
import errno
import logging
import os
import resource
import sys
import time

import websockets
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from causal import CausalText
from config import (
    ALLOW_INJECT, ALLOWED_ORIGINS, CAUSAL_BUFFER, DATA_DIR, HOST, TEXT_ALGORITHM, TEXT_ALGORITHMS, LINK_PORTS, MAX_INSERT_CHARS, MAX_MESSAGE_BYTES,
    OUTBOX_LIMIT, RECONNECT_DELAY, REPAIR_BATCH, REPLICAS, SUSPECT_AFTER, SYNC_INTERVAL, USE_PROXY,
)
from gcounter import GCounter
from lww import LWWText
from orset import ORSet
from protocol import COMMAND_TYPES, BadMessage, decode, encode
from storage import CorruptLog, InUse, Storage, WrongAlgorithm


class Replica:
    def __init__(self, replica_id):
        self.id = replica_id
        self.port = REPLICAS[replica_id]
        self.peers = [p for p in REPLICAS if p != replica_id]

        self.log = logging.getLogger(replica_id)

        # Everything this replica accepts is saved here before it counts.
        self.storage = Storage(os.path.join(DATA_DIR, replica_id))
        self.storage.lock()  # a second copy of this replica stops here
        # Saved ops only make sense to the algorithm that wrote them.
        self.storage.claim_algorithm(TEXT_ALGORITHM, TEXT_ALGORITHMS)

        # Which run of this replica this is. A restarted replica gets a new
        # incarnation, so nothing it creates can clash with what its previous
        # run created. It only has to be unique per replica: slots are named
        # "A#...", "B#...", so A and B may share a number. It's saved to disk
        # before it's used, and each run's is bigger than the last one's,
        # even if the wall clock jumps backwards (see storage.py).
        self.incarnation = self.storage.next_incarnation(time.time_ns() // 1_000_000)
        self.slot = f"{self.id}#{self.incarnation}"

        self.counter = GCounter()
        self.set = ORSet()
        # Tags for set adds are "<slot>:<n>". The slot includes the
        # incarnation, so a restarted replica counting n from 1 again still
        # makes tags nobody has used.
        self.tags_made = 0
        # The shared text. Its ops are named after this run (the slot), so a
        # restarted replica starts a fresh sequence of op numbers. In the
        # last-writer-wins baseline there are no ops: the whole text is one
        # value (self.lww) that travels in the sync with the counter and set.
        self.lww_mode = TEXT_ALGORITHM == "lww"
        self.lww = LWWText()
        self.text = None if self.lww_mode else CausalText(
            self.slot, causal=CAUSAL_BUFFER, algorithm=TEXT_ALGORITHM)
        # What an earlier run saved: counter, set and text ops.
        self.recovered_ops = self.recover()

        # Messages waiting to go out on each outgoing link. Filled in by run():
        # on Python 3.9 a Queue must be created inside the running event loop.
        self.outbox = {}

        # Peers whose outgoing link is currently open.
        self.connected = set()
        # Messages we meant to send but didn't, by reason. Nothing here is
        # lost for good (sync and repair send it again), but it's traffic
        # the proxy never sees, so measurements report it separately.
        self.unsent = {"link_down": 0, "outbox_full": 0, "link_failed": 0}

        # When we last received anything from each peer, and which run of it
        # that was. Uses time.monotonic(), which never jumps backwards the way
        # the wall clock can.
        self.last_heard = {}
        self.peer_incarnation = {}
        # Which text algorithm each peer says it runs. A peer running a
        # different one can share the counter and set, but not the text.
        self.peer_algorithm = {}

    # ---- saving to disk ----------------------------------------------------

    def recover(self):
        """Load what earlier runs saved. Returns how many text ops were loaded.

        The counter and set come back as they were last saved. The text ops
        are fed back through the causal layer, exactly as if they'd just
        arrived from the network, which rebuilds the same document.
        """
        saved = self.storage.load_state()
        if saved is not None:
            self.counter = GCounter.from_dict(saved["counter"])
            self.set = ORSet.from_dict(saved["set"])
            if self.lww_mode:
                self.lww = LWWText.from_dict(saved["lww"])
        envelopes, cut = self.storage.load_ops()
        if cut:
            self.log.warning("cut %d bytes of half-written log (a crash mid-write)", cut)
        if self.lww_mode:
            return 0  # no ops: the text came back with state.json
        for envelope in envelopes:
            try:
                self.text.receive(envelope)
            except ValueError as e:
                self.log.warning("skipping a saved op: %s", e)
        # Ops waiting while we replay the log aren't the network reordering
        # anything, so they don't count towards "have waited so far".
        self.text.waited = 0
        if saved is not None or envelopes:
            self.log.info("loaded %d text ops and the counter and set from disk", len(envelopes))
        return len(envelopes)

    def durably(self, write, *args):
        """Do a disk write, or stop this replica if the disk fails.

        Carrying on would mean accepting edits we can't keep. Stopping is
        safe: on restart we load what did get saved, and peers fill in the rest.
        """
        try:
            write(*args)
        except OSError as e:
            self.log.critical("can't write to disk (%s), stopping", e)
            os._exit(1)

    def save_snapshot(self, counter, set_, lww):
        """Save the counter, set and last-writer-wins text together, as one
        file. One writer for all three, so saving one can never overwrite
        another with an older copy."""
        self.durably(self.storage.save_state, {
            "counter": counter.to_dict(), "set": set_.to_dict(), "lww": lww.to_dict(),
        })

    # ---- failure detector ------------------------------------------------

    def peer_status(self, peer):
        """'up', 'suspected' or 'unknown'.

        'suspected' is a guess: a silent peer might have crashed, or the
        network between us might be slow or broken. From here we can't tell.
        """
        if peer not in self.last_heard:
            return "unknown"
        if time.monotonic() - self.last_heard[peer] > SUSPECT_AFTER:
            return "suspected"
        return "up"

    # ---- receiving -------------------------------------------------------

    async def handle_incoming(self, ws):
        """Runs once per incoming connection, for as long as it stays open."""
        try:
            async for raw in ws:
                try:
                    msg = decode(raw)
                except BadMessage as e:
                    self.log.warning("ignoring bad message: %s", e)
                    continue
                if msg["type"] in COMMAND_TYPES:
                    await ws.send(encode(self.on_command(msg)))
                else:
                    self.on_peer_message(msg)
        except websockets.ConnectionClosed:
            pass  # the sender went away; it will reconnect when it can

    def on_peer_message(self, msg):
        sender = msg["from"]
        if sender not in self.peers:
            self.log.warning("ignoring message from unknown replica %r", sender)
            return

        # Incarnations only go up (they're start times). A message from an
        # older one is from a process that has since died, delivered late:
        # its data is still fine to merge, but it says nothing about whether
        # the peer is alive now, so it doesn't count as hearing from them.
        current = self.peer_incarnation.get(sender)
        if current is None or msg["inc"] >= current:
            self.last_heard[sender] = time.monotonic()
            if current is not None and msg["inc"] > current:
                self.log.info("%s restarted (new incarnation %d)", sender, msg["inc"])
            self.peer_incarnation[sender] = msg["inc"]

        algorithm = msg.get("text_algorithm")
        if algorithm != self.peer_algorithm.get(sender):
            self.peer_algorithm[sender] = algorithm
            if algorithm != TEXT_ALGORITHM:
                self.log.warning("%s runs text algorithm %r, we run %r: ignoring its text",
                                 sender, algorithm, TEXT_ALGORITHM)
        if msg["type"] in ("vv", "ops", "lww") and algorithm != TEXT_ALGORITHM:
            return  # before anything is saved or any vector changes
        if (msg["type"] in ("vv", "ops") and self.lww_mode) or (msg["type"] == "lww" and not self.lww_mode):
            return  # the other kind of text message: ops for the CRDTs, lww for the baseline

        if msg["type"] == "hello":
            self.log.info("%s says hello", sender)
        elif msg["type"] == "sync":
            # Check both parts before merging either, so a half-bad message
            # changes neither the counter nor the set. (It still counts as
            # hearing from the peer.)
            try:
                their_counter = GCounter.from_dict(msg.get("counter"))
                their_set = ORSet.from_dict(msg.get("set"))
            except ValueError as e:
                self.log.warning("bad sync from %s: %s", sender, e)
                return
            counter = self.counter.merge(their_counter)
            set_ = self.set.merge(their_set)
            # Each side can be fine on its own but clash when merged (the
            # same tag under two elements). Don't merge, or save, a state
            # that we couldn't load back.
            try:
                ORSet.from_dict(set_.to_dict())
            except ValueError as e:
                self.log.warning("sync from %s clashes with our set: %s", sender, e)
                return
            # Save what we learned too, so we can pass it on even after a
            # crash. Most syncs bring nothing new, and those aren't saved.
            if counter.to_dict() != self.counter.to_dict() or set_.to_dict() != self.set.to_dict():
                self.save_snapshot(counter, set_, self.lww)
            self.counter, self.set = counter, set_
        elif msg["type"] == "lww":
            # Last-writer-wins: the peer's whole text. Keep whichever version
            # has the bigger stamp, and save it before it can be passed on.
            try:
                lww = self.lww.merge(LWWText.from_dict(msg.get("lww")))
            except ValueError as e:
                self.log.warning("bad text from %s: %s", sender, e)
                return
            if lww is not self.lww:  # merge returns self when nothing changed
                self.save_snapshot(self.counter, self.set, lww)
                self.lww = lww
        elif msg["type"] == "vv":
            # The peer's text version vector, sent separately from the
            # counter/set sync so that sync growing too big can't stop text
            # repair.
            their_vector = msg.get("vv")
            if not valid_vector(their_vector):
                self.log.warning("bad version vector from %s", sender)
                return
            # Repair: send the peer text ops it doesn't have. They go out on
            # our own link to that peer; incoming links are receive-only.
            missing = self.text.missing_for(their_vector, REPAIR_BATCH)
            if missing:
                self.send(sender, {"type": "ops", "ops": missing})
        elif msg["type"] == "ops":
            ops = msg.get("ops")
            if not isinstance(ops, list) or len(ops) > REPAIR_BATCH:
                self.log.warning("bad ops message from %s", sender)
                return
            # Saved before they count, so a peer that later asks what we have
            # is never told about ops we'd lose in a crash.
            new = self.new_envelopes(ops)
            self.durably(self.storage.append_ops, new)
            for envelope in ops:
                try:
                    self.text.receive(envelope)
                except ValueError as e:
                    self.log.warning("bad op from %s: %s", sender, e)
            # A full batch probably means the peer has more for us. Ask again
            # now, with our updated vector, instead of waiting for the next
            # sync round: otherwise a big backlog arrives at one batch a
            # second. Only if the batch taught us something, so two replicas
            # can't keep swapping ops we both already have. If this ask is
            # lost, the regular vector next second asks again anyway.
            if len(ops) == REPAIR_BATCH and new:
                self.send(sender, {"type": "vv", "vv": self.text.version_vector()})

    def new_envelopes(self, ops):
        """The valid ops in a batch that we don't have yet, each once.

        If one (origin, seq) shows up twice with different content, the first
        is kept, the same one receive() keeps (it rejects the second).
        """
        new = {}
        for envelope in ops:
            try:
                self.text.validate_envelope(envelope)
            except ValueError:
                continue  # receive() will log it
            key = (envelope["origin"], envelope["seq"])
            if key not in new and envelope["seq"] not in self.text.log.get(envelope["origin"], {}):
                new[key] = envelope
        return list(new.values())

    def on_command(self, msg):
        kind = msg["type"]
        if kind == "increment":
            counter = self.counter.merge(GCounter())  # a copy to try it on
            try:
                counter.increment(self.slot, msg.get("amount", 1))
            except ValueError as e:
                return {"type": "error", "error": str(e)}
            if self.too_big_to_sync(counter, self.set):
                return {"type": "error", "error": "state is too big to sync"}
            # On disk before it counts: only then do we say it worked.
            self.save_snapshot(counter, self.set, self.lww)
            self.counter = counter
            return self.state()

        if kind in ("add", "remove"):
            element = msg.get("element")
            if not isinstance(element, str) or not element:
                return {"type": "error", "error": "element must be a non-empty string"}
            if kind == "add":
                tag = f"{self.slot}:{self.tags_made + 1}"
                new_set = self.set.merge(ORSet())  # a copy to try it on
                new_set.add(element, tag)
                # Refuse an edit we couldn't replicate, rather than accept it
                # and have every peer reject our syncs from then on.
                if self.too_big_to_sync(self.counter, new_set):
                    return {"type": "error", "error": "state is too big to sync"}
                self.save_snapshot(self.counter, new_set, self.lww)
                self.tags_made += 1
                self.set = new_set
                return {**self.state(), "tag": tag}
            # A remove adds tombstones, so it makes the state bigger too.
            new_set = self.set.merge(ORSet())
            tombstoned = new_set.remove(element)
            if self.too_big_to_sync(self.counter, new_set):
                return {"type": "error", "error": "state is too big to sync"}
            self.save_snapshot(self.counter, new_set, self.lww)
            self.set = new_set
            return {**self.state(), "tombstoned": sorted(tombstoned)}

        if kind == "insert":
            return self.on_insert(msg)
        if kind == "delete":
            return self.on_delete(msg)
        if kind == "get_status":
            return self.status()
        if kind == "inject":
            return self.on_inject(msg)

        return self.state(full=msg.get("full") is True)

    def on_insert(self, msg):
        """Type `text` starting at position `index`, one character at a time.

        `index` may be "end", resolved here against the current text, so two
        quick "add to end" clicks from the dashboard can't use a stale length.
        """
        index, text = msg.get("index"), msg.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= MAX_INSERT_CHARS:
            return {"type": "error", "error": f"text must be 1 to {MAX_INSERT_CHARS} characters"}
        length = self.text_length()
        if index == "end":
            index = length
        if not is_index(index) or index > length:
            return {"type": "error", "error": "index out of range"}
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
            return {"type": "error", "error": "text contains a lone surrogate"}
        if self.lww_mode:
            current = self.lww.text
            return self.write_lww(current[:index] + text + current[index:])
        if not self.text.doc.room_for(len(text)):
            # Otherwise the first characters would go in and a later one
            # fail, leaving edits in memory that were never saved.
            return {"type": "error", "error": "out of character ids"}
        # Checked everything first, so the edit happens completely or not at all.
        envelopes = [self.text.insert(index + i, ch) for i, ch in enumerate(text)]
        # On disk before anyone hears about it. Nothing can send these ops
        # before this line: there's no await in between.
        self.durably(self.storage.append_ops, envelopes)
        self.text.wake()  # only now, once the whole edit is in and saved
        self.broadcast_ops(envelopes)
        return self.edited(ops=envelopes)

    def on_delete(self, msg):
        """Delete `count` characters starting at position `index`.

        `index` may be "last": delete the last `count` characters, resolved
        here against the current text (what the dashboard's backspace sends).
        """
        index, count = msg.get("index"), msg.get("count", 1)
        if not is_index(count) or not 1 <= count <= MAX_INSERT_CHARS:
            return {"type": "error", "error": f"count must be 1 to {MAX_INSERT_CHARS}"}
        length = self.text_length()
        if index == "last":
            index = length - count
        if not is_index(index):
            return {"type": "error", "error": "index must be a whole number"}
        if index + count > length:
            return {"type": "error", "error": "range out of the text"}
        if self.lww_mode:
            current = self.lww.text
            return self.write_lww(current[:index] + current[index + count:])
        envelopes = [self.text.delete(index) for _ in range(count)]
        self.durably(self.storage.append_ops, envelopes)
        self.text.wake()
        self.broadcast_ops(envelopes)
        return self.edited(ops=envelopes)

    def on_inject(self, msg):
        """Test-only: take ops someone else made (a recorded editing trace)
        as if they'd arrived from a peer, then pass them on like our own.

        Same path as an "ops" message: checked, duplicates dropped, saved to
        disk, then given to the causal layer. Never through our own typing
        (_local), so trace ops keep their own origin and numbering. Only
        with CRDT_INJECT=on (config.ALLOW_INJECT), which measure.py sets.
        """
        if not ALLOW_INJECT:
            return {"type": "error", "error": "inject is only allowed with CRDT_INJECT=on"}
        if self.lww_mode:
            return {"type": "error", "error": "last-writer-wins has no ops to inject"}
        ops = msg.get("ops")
        if not isinstance(ops, list) or not 1 <= len(ops) <= REPAIR_BATCH:
            return {"type": "error", "error": f"ops must be a list of 1 to {REPAIR_BATCH} envelopes"}
        new = self.new_envelopes(ops)
        self.durably(self.storage.append_ops, new)
        applied, refused = 0, []
        # Report what new_envelopes left out for a reason (not just "seen
        # it already"): malformed envelopes, and a known (origin, seq) with
        # different content.
        taken = {(e["origin"], e["seq"]): e for e in new}
        for envelope in ops:
            try:
                self.text.validate_envelope(envelope)
            except ValueError as e:
                refused.append(f"malformed: {e}")
                continue
            key = (envelope["origin"], envelope["seq"])
            kept = taken.get(key) or self.text.log.get(key[0], {}).get(key[1])
            if kept is not None and kept != envelope:
                refused.append(f"{key[0]}:{key[1]}: conflicting duplicate")
        for envelope in new:
            try:
                applied += self.text.receive(envelope)
            except ValueError as e:
                refused.append(f"{envelope.get('origin')}:{envelope.get('seq')}: {e}")
        self.broadcast_ops(new)
        # stored: new to us and on disk. applied: how many ops went into the
        # document as a result (these and any they unblocked).
        return {"type": "injected", "id": self.id, "stored": len(new), "applied": applied,
                "refused": refused, "length": self.text_length()}

    def current_text(self):
        return self.lww.text if self.lww_mode else self.text.text()

    def text_length(self):
        """How many visible characters, without building the text."""
        return len(self.lww.text) if self.lww_mode else len(self.text.doc)

    def edited(self, **extra):
        """The reply to a text edit that worked: what it made, and the new
        length. Anyone who wants the full state asks for it (get_state)."""
        return {"type": "edited", "id": self.id, "length": self.text_length(), **extra}

    def write_lww(self, text):
        """Last-writer-wins: one command replaces the whole text with a new
        version, stamped to beat everything this replica has seen."""
        try:
            new = self.lww.write(text, self.slot)
        except ValueError as e:
            return {"type": "error", "error": str(e)}
        if len(encode(self.envelope(self.lww_message(new)))) > MAX_MESSAGE_BYTES:
            return {"type": "error", "error": "text is too big to send"}
        self.save_snapshot(self.counter, self.set, new)  # on disk before it counts
        self.lww = new
        return self.edited(stamp=list(new.stamp))

    def broadcast_ops(self, envelopes):
        """Send new ops to every peer once. If a message is lost, the peer's
        next sync shows the gap and we send them again (repair)."""
        for start in range(0, len(envelopes), REPAIR_BATCH):
            batch = envelopes[start:start + REPAIR_BATCH]
            for peer in self.peers:
                self.send(peer, {"type": "ops", "ops": batch})

    def sync_message(self, counter, set_):
        """The exact message a sync sends, including the envelope fields."""
        return {
            "type": "sync", "from": self.id, "inc": self.incarnation, "text_algorithm": TEXT_ALGORITHM,
            "counter": counter.to_dict(), "set": set_.to_dict(),
        }

    def lww_message(self, lww):
        return {"type": "lww", "lww": lww.to_dict()}

    def too_big_to_sync(self, counter, set_):
        return len(encode(self.sync_message(counter, set_))) > MAX_MESSAGE_BYTES

    def status(self):
        """A light read for polling (e.g. "has everyone converged yet?").

        Only numbers and per-origin vectors: nothing here grows with the
        length of the document, so it can be asked for often. The full text
        and structure come from get_state.
        """
        status = {
            "type": "status",
            "id": self.id,
            "incarnation": self.incarnation,
            "text_algorithm": TEXT_ALGORITHM,
            "counter": self.counter.value(),
            "length": self.text_length(),
        }
        if self.lww_mode:
            status["stamp"] = list(self.lww.stamp)
        else:
            status.update({
                "have": self.text.version_vector(),
                "applied": dict(self.text.applied),
                "buffered": len(self.text.buffer),
                "rejected": len(self.text.rejected),
                "logged": sum(len(ops) for ops in self.text.log.values()),
                # Characters ever inserted (visible + tombstones), to explain memory.
                "nodes": len(self.text.doc.nodes) - 1,
                "tombstones": self.text.doc.tombstones(),
            })
        status["unsent"] = dict(self.unsent)
        status["max_rss_bytes"] = max_rss_bytes()
        return status

    def state(self, full=False):
        """Everything the dashboard and tests need to see about this replica.

        full=True adds the whole text document, tombstones included, which
        tests use to check nothing was lost. The dashboard doesn't need it.
        """
        state = {
            "type": "state",
            "id": self.id,
            "incarnation": self.incarnation,
            "text_algorithm": TEXT_ALGORITHM,
            "recovered_ops": self.recovered_ops,  # text ops loaded from disk at startup
            "counter": self.counter.value(),
            "slots": self.counter.to_dict(),
            "set": self.set.elements(),
            "set_state": self.set.to_dict(),
            "peers": {
                p: {
                    "status": self.peer_status(p),
                    "link_up": p in self.connected,
                    "incarnation": self.peer_incarnation.get(p),
                    "text_algorithm": self.peer_algorithm.get(p),
                    # Seconds since we last heard from them, for the dashboard.
                    "last_heard_ago": (
                        round(time.monotonic() - self.last_heard[p], 1)
                        if p in self.last_heard else None
                    ),
                }
                for p in self.peers
            },
            "text": self.text.summary() if not self.lww_mode else {
                "text": self.lww.text, "stamp": list(self.lww.stamp),
            },
        }
        if full and not self.lww_mode:
            state["text_doc"] = self.text.doc.state()
            state["text_structure"] = self.text.doc.structural_state()
        return state

    # ---- sending ---------------------------------------------------------

    def send(self, peer, msg):
        """Queue a message for a peer. Only sent if the link is up."""
        if peer not in self.connected:
            self.unsent["link_down"] += 1
            return
        try:
            self.outbox[peer].put_nowait(self.envelope(msg))
        except asyncio.QueueFull:
            # The link is backed up, so this message is dropped. That's safe
            # only because every sync carries the full state, and a lost
            # text op is sent again by repair.
            self.unsent["outbox_full"] += 1

    def envelope(self, msg):
        """Who we are, which run, and which text algorithm, on every message."""
        return {**msg, "from": self.id, "inc": self.incarnation, "text_algorithm": TEXT_ALGORITHM}

    async def keep_link_open(self, peer):
        """Keep an outgoing link to one peer alive, reconnecting forever.

        If a send fails, that message is lost. That's fine: the next sync
        carries the full counter and set again, and a lost text op shows up
        as a gap in the peer's version vector, so repair sends it again.
        """
        # Through the proxy's port for this one link, or straight to the peer.
        port = LINK_PORTS[(self.id, peer)] if USE_PROXY else REPLICAS[peer]
        url = f"ws://{HOST}:{port}"
        in_hand = None  # a message taken from the outbox but not yet sent
        while True:
            try:
                async with connect(url) as ws:
                    self.connected.add(peer)
                    self.log.info("link to %s is up", peer)
                    await ws.send(encode(self.envelope({"type": "hello"})))
                    while True:
                        in_hand = await self.outbox[peer].get()
                        await ws.send(encode(in_hand))
                        in_hand = None
            # OSError: peer not listening. TimeoutError: the connection attempt
            # stalled (on Python 3.9 asyncio's TimeoutError is not an OSError).
            # WebSocketException: the link closed, or the handshake failed.
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException):
                if peer in self.connected:
                    self.log.warning("link to %s is down, retrying", peer)
                self.connected.discard(peer)
                # Drop anything queued for the dead link.
                self.unsent["link_failed"] += self.outbox[peer].qsize() + (in_hand is not None)
                in_hand = None
                self.outbox[peer] = asyncio.Queue(OUTBOX_LIMIT)
                await asyncio.sleep(RECONNECT_DELAY)

    async def sync_loop(self):
        """Send our full state to every peer, forever.

        Regular sends are also how we notice a dead link quickly: a send on a
        closed connection fails at once. (The websockets library also pings in
        the background, but only every 20 seconds.)
        """
        while True:
            # Full state only grows (tombstones are never deleted). Edits that
            # would make it too big are refused, but merging two peers' states
            # can still push it over. A peer rejects messages over
            # MAX_MESSAGE_BYTES, so say so loudly rather than fail quietly.
            if self.too_big_to_sync(self.counter, self.set):
                self.log.error("state is too big to sync (over %d bytes)", MAX_MESSAGE_BYTES)
            self.send_sync_round()
            await asyncio.sleep(SYNC_INTERVAL)

    def send_sync_round(self, peers=None):
        """One round of sync: full counter and set, then the text version
        vector (or, for last-writer-wins, the whole text), to each peer
        (all of them by default)."""
        sync = self.sync_message(self.counter, self.set)
        # One text message for every peer: they all get the same vector.
        text = self.lww_message(self.lww) if self.lww_mode else {"type": "vv", "vv": self.text.version_vector()}
        for peer in self.peers if peers is None else peers:
            self.send(peer, sync)
            self.send(peer, text)

    # ---- main ------------------------------------------------------------

    async def run(self):
        self.outbox = {peer: asyncio.Queue(OUTBOX_LIMIT) for peer in self.peers}
        async with serve(
            self.handle_incoming, HOST, self.port,
            max_size=MAX_MESSAGE_BYTES, origins=ALLOWED_ORIGINS,
        ):
            self.log.info("listening on port %d (incarnation %d)", self.port, self.incarnation)
            await asyncio.gather(
                self.sync_loop(),
                *(self.keep_link_open(peer) for peer in self.peers),
            )


def max_rss_bytes():
    """The most memory this process has had in RAM so far (peak resident set
    size). macOS reports it in bytes, Linux in kilobytes."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def is_index(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def valid_vector(vector):
    """A version vector from a peer: {origin: count of ops with no gap}."""
    return isinstance(vector, dict) and all(
        isinstance(origin, str) and is_index(count) for origin, count in vector.items()
    )


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in REPLICAS:
        sys.exit(f"usage: python replica.py <{'|'.join(REPLICAS)}>")
    if TEXT_ALGORITHM not in TEXT_ALGORITHMS:
        sys.exit(f"CRDT_TEXT must be one of {', '.join(TEXT_ALGORITHMS)}")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s", datefmt="%H:%M:%S"
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)  # hide library chatter
    try:
        replica = Replica(sys.argv[1])
    except (InUse, WrongAlgorithm, CorruptLog) as e:
        sys.exit(f"replica {sys.argv[1]} can't start: {e}")
    try:
        asyncio.run(replica.run())
    except KeyboardInterrupt:
        pass
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        sys.exit(f"replica {sys.argv[1]} can't start: port {REPLICAS[sys.argv[1]]} is already in use "
                 f"by something else (set CRDT_BASE_PORT to use other ports)")


if __name__ == "__main__":
    main()
