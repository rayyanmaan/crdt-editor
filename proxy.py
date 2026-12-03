"""The fault-injection proxy: a fake network between the replicas.

Every one-way link (A->B, B->A, A->C, ...) goes through its own little
server here. Replica A sends to B by connecting to the A->B link's port; the
link connects on to B and passes each message along, unless it has been told
to misbehave:

    cut          nothing gets through, including messages already in flight
                 (the connection stays open, like a real network failure:
                 the sender isn't told)
    drop         this fraction of messages silently vanish (0.0 to 1.0)
    duplicate    this fraction of messages arrive twice
    delay_ms     every message arrives this much later
    reorder_ms   each message gets an extra random delay of up to this much,
                 so messages overtake each other

Faults apply to whole messages. TCP, underneath, never loses or reorders
bytes on its own, so "a lost message" has to be something a proxy like this
does on purpose.

Each link also counts what it carries, per message type ("sync", "vv",
"ops", ...): how many messages and bytes it received from the sender,
forwarded to the receiver (a duplicate counts twice) and dropped. Bytes are
the JSON text of each message as UTF-8, not what TCP sends: websocket
framing and TCP/IP headers aren't included.

The links run inside run.py (the supervisor), which controls them on request
from the dashboard and tests. Without run.py, replicas connect directly.
"""

import asyncio
import logging
import random
import re
import time

import websockets
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from config import ALLOWED_ORIGINS, HOST, LINK_PORTS, MAX_MESSAGE_BYTES, REPLICAS

log = logging.getLogger("proxy")

CLEAN = {"cut": False, "drop": 0.0, "duplicate": 0.0, "delay_ms": 0, "reorder_ms": 0}
MAX_DELAY_MS = 10_000  # for delay and reorder together

# Most messages one link holds back at once (waiting out a delay, or for a
# slow receiver). Beyond this, new messages are dropped rather than held.
MAX_IN_FLIGHT = 1000

# Every message starts {"v": 1, "type": "...", (protocol.encode puts them
# first), so the type can be read from the first few characters without
# parsing what may be a whole megabyte of JSON.
TYPE_AT_START = re.compile(r'"type": "([a-z_]{1,20})"')


def message_type(message):
    found = TYPE_AT_START.search(message[:60]) if isinstance(message, str) else None
    return found.group(1) if found else "other"


def message_bytes(message):
    return len(message.encode("utf-8")) if isinstance(message, str) else len(message)


def validate_settings(changes):
    """Check a partial update to a link's settings. Returns it cleaned up."""
    if not isinstance(changes, dict) or not set(changes) <= set(CLEAN):
        raise ValueError(f"link settings may only contain {sorted(CLEAN)}")
    for key, value in changes.items():
        if key == "cut":
            if not isinstance(value, bool):
                raise ValueError("cut must be true or false")
        elif key in ("drop", "duplicate"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise ValueError(f"{key} must be between 0 and 1")
        else:
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_DELAY_MS:
                raise ValueError(f"{key} must be a whole number of ms from 0 to {MAX_DELAY_MS}")
    return {k: float(v) if k in ("drop", "duplicate") else v for k, v in changes.items()}


def plan_delivery(settings, rng):
    """Decide what happens to one message: a list of delays in seconds, one
    per copy to deliver. [] means it's dropped."""
    if settings["cut"] or rng.random() < settings["drop"]:
        return []
    copies = 2 if rng.random() < settings["duplicate"] else 1
    return [
        (settings["delay_ms"] + rng.uniform(0, settings["reorder_ms"])) / 1000
        for _ in range(copies)
    ]


class Link:
    """One direction of one connection, e.g. A->B."""

    def __init__(self, src, dst, rng):
        self.src, self.dst = src, dst
        self.port = LINK_PORTS[(src, dst)]
        self.settings = dict(CLEAN)
        self.rng = rng
        # Bumped every time the link is cut. A message stamped with an older
        # number was in flight across a cut, and is lost even if the link
        # has been healed by the time its delay is up.
        self.cut_number = 0
        self.counts = {"passed": 0, "dropped": 0, "duplicated": 0, "reordered": 0}
        # Per message type: {"received": [messages, bytes], "forwarded": [...], "dropped": [...]}
        self.traffic = {}

    @property
    def name(self):
        return f"{self.src}>{self.dst}"

    def update(self, changes):
        changes = validate_settings(changes)
        merged = {**self.settings, **changes}
        if merged["delay_ms"] + merged["reorder_ms"] > MAX_DELAY_MS:
            raise ValueError(f"delay plus reorder can be at most {MAX_DELAY_MS} ms")
        if changes.get("cut") and not self.settings["cut"]:
            self.cut_number += 1
        if merged != self.settings:
            changed = {k: v for k, v in merged.items() if v != self.settings[k]}
            log.info("link %s: %s", self.name, changed)  # every fault, in run.py's output
        self.settings = merged

    def count(self, what, kind, size):
        """Add one message of `kind` and `size` bytes to received/forwarded/dropped."""
        entry = self.traffic.setdefault(kind, {k: [0, 0] for k in ("received", "forwarded", "dropped")})
        entry[what][0] += 1
        entry[what][1] += size

    def status(self):
        return {"from": self.src, "to": self.dst, **self.settings, **self.counts,
                "traffic": {kind: {k: list(v) for k, v in entry.items()} for kind, entry in self.traffic.items()}}

    async def handle(self, incoming):
        """The sender connected to us. Connect on to the receiver and pass
        messages along until either side goes away."""
        try:
            async with connect(f"ws://{HOST}:{REPLICAS[self.dst]}", max_size=MAX_MESSAGE_BYTES) as outgoing:
                await self.pump(incoming, outgoing)
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException):
            pass  # the receiver is down, or went away: drop the sender too
        finally:
            await incoming.close()  # so the sender notices and reconnects

    async def pump(self, incoming, outgoing):
        """Pass messages from `incoming` to `outgoing`, applying the faults.

        Three things run at once, and the first to stop ends all of them:
        reading from the sender, writing to the receiver, and watching the
        receiver's connection (so a receiver that dies is noticed at once,
        even if the sender has nothing to send).
        """
        # Copies whose delay is up wait here for the one writer, so sends
        # never overlap. Each entry: (send number, cut number, message).
        ready = asyncio.Queue()
        timers = {}  # copies still waiting out their delay: timer -> entry
        sent = 0
        highest_delivered = 0

        def in_flight():
            return ready.qsize() + len(timers)

        def lost_to_a_cut(cut_number):
            return self.settings["cut"] or cut_number != self.cut_number

        async def wait_then_queue(entry, delay):
            await asyncio.sleep(delay)
            await ready.put(entry)

        async def read():
            nonlocal sent
            async for message in incoming:
                sent += 1
                kind, size = message_type(message), message_bytes(message)
                self.count("received", kind, size)
                delays = plan_delivery(self.settings, self.rng)
                if not delays or in_flight() >= MAX_IN_FLIGHT:
                    # Dropped by the settings, or too much is already held
                    # back (a slow receiver, or long delays): drop rather
                    # than hold an unbounded amount in memory.
                    self.counts["dropped"] += 1
                    self.count("dropped", kind, size)
                    continue
                if len(delays) > 1:
                    self.counts["duplicated"] += 1
                for delay in delays:
                    entry = (sent, self.cut_number, message, kind, size)
                    if delay == 0:
                        await ready.put(entry)
                    else:
                        timer = asyncio.ensure_future(wait_then_queue(entry, delay))
                        timers[timer] = entry
                        timer.add_done_callback(lambda t: timers.pop(t, None))

        async def write():
            nonlocal highest_delivered
            while True:
                number, cut_number, message, kind, size = await ready.get()
                if lost_to_a_cut(cut_number):
                    # Cut while it was in flight (or queued): lost, even if
                    # the link has since been healed.
                    self.counts["dropped"] += 1
                    self.count("dropped", kind, size)
                    continue
                try:
                    await outgoing.send(message)
                except BaseException:
                    # The receiver went away mid-send: this one is lost too.
                    self.counts["dropped"] += 1
                    self.count("dropped", kind, size)
                    raise
                self.counts["passed"] += 1
                self.count("forwarded", kind, size)
                # "Reordered" = delivered after a message that was sent later.
                if number < highest_delivered:
                    self.counts["reordered"] += 1
                highest_delivered = max(highest_delivered, number)

        tasks = [
            asyncio.ensure_future(read()),
            asyncio.ensure_future(write()),
            asyncio.ensure_future(outgoing.wait_closed()),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Messages still held back when the connection ends (waiting out
            # a delay, or queued for the writer) are lost: count them.
            held = list(timers.values())
            while not ready.empty():
                held.append(ready.get_nowait())
            for _, _, _, kind, size in held:
                self.counts["dropped"] += 1
                self.count("dropped", kind, size)
            # Whatever stopped first, stop the rest and wait for them, so no
            # task outlives the connection and no error goes unreported.
            pending = list(timers)
            for task in tasks + pending:
                task.cancel()
            results = await asyncio.gather(*tasks, *pending, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception) and not isinstance(
                    result, (asyncio.CancelledError, websockets.WebSocketException, OSError)
                ):
                    log.error("link %s failed: %r", self.name, result)


class Network:
    """Every one-way link (6 with 3 replicas, 20 with 5), plus partitions."""

    def __init__(self, seed=None):
        rng = random.Random(seed)
        self.links = {
            (src, dst): Link(src, dst, random.Random(rng.random()))
            for (src, dst) in LINK_PORTS
        }
        # How late the proxy's event loop runs, in ms (see watch_lag). All
        # links share one loop, so if it falls behind, every message is
        # held up, and measured times would include the proxy's own delay.
        self.lag_ms = {"last": 0.0, "max": 0.0}
        self.healed_at = None  # time.monotonic() of the last heal

    async def watch_lag(self, every=0.1):
        """Sleep a fixed time over and over and record how much later than
        asked we wake up: that's how busy the loop is."""
        while True:
            start = time.monotonic()
            await asyncio.sleep(every)
            late = (time.monotonic() - start - every) * 1000
            self.lag_ms["last"] = round(late, 1)
            self.lag_ms["max"] = round(max(self.lag_ms["max"], late), 1)

    def link(self, src, dst):
        if (src, dst) not in self.links:
            raise ValueError(f"no link {src!r} -> {dst!r}")
        return self.links[(src, dst)]

    def partition(self, groups):
        """Cut every link between different groups, in both directions, and
        reconnect every link within a group. Replaces any earlier partition
        ("cut off A" then "cut off B" leaves B alone, not everyone), but
        keeps drop, duplicate, delay and reorder settings."""
        if (not isinstance(groups, list) or not all(isinstance(g, list) for g in groups)
                or sorted(r for g in groups for r in g) != sorted(REPLICAS)):
            raise ValueError("groups must split every replica into lists, each exactly once")
        side = {r: i for i, group in enumerate(groups) for r in group}
        for (src, dst), link in self.links.items():
            link.update({"cut": side[src] != side[dst]})

    def heal(self):
        """Every link's settings back to normal. (Message counts are kept,
        and anything that was in flight across a cut stays lost.)"""
        for link in self.links.values():
            link.update(dict(CLEAN))
        # When the network was actually healed, for measuring convergence
        # time. time.monotonic() is one clock for the whole machine, so
        # measure.py, another process, can compare its own times with it.
        self.healed_at = time.monotonic()

    def status(self):
        return {link.name: link.status() for link in self.links.values()}

    async def serve_all(self, stack):
        """Start a server for every link. `stack` is an AsyncExitStack that
        keeps them running."""
        for link in self.links.values():
            await stack.enter_async_context(
                serve(link.handle, HOST, link.port, max_size=MAX_MESSAGE_BYTES, origins=ALLOWED_ORIGINS)
            )
