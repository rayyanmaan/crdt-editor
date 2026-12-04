"""Causal delivery for the shared text: the layer between the network and RGA.

The network can lose, repeat and reorder messages. RGA needs each op to
arrive after the character it refers to. This layer sits in between:

- Every op gets an identity, (origin, seq): "the 7th op made by B#1001".
  The origin includes the incarnation, so a restarted replica starts a new
  sequence instead of reusing old numbers.
- Every op received from anyone is kept in a log, forever. That's what lets
  a replica hand a peer the ops it missed, including ops a third replica made.
- An op that can't be applied yet waits in a buffer: either an earlier op
  from the same origin is missing, or the character it refers to isn't here.
  Each time something is applied, the buffer is checked again.
- The version vector says how far we've got with each origin, counting only
  ops with no gaps before them: {"A#1": 5} means A#1's ops 1 to 5 are all
  here. If op 7 arrives before op 6, the vector stays at 5, so the gap is
  still visible and a peer will fill it in.

"Causal" here means two things: a replica's ops are applied in the order it
made them, and an op waits for the character it refers to. That's what RGA
needs. It is not full causal order across all replicas (that would need each
op to carry a summary of everything its author had seen).

Repair: replicas swap version vectors every second, and each sends back what
the other is missing, in batches, taking ops from each origin in turn
(and a replica that gets a full batch asks for the next one at once,
see replica.py). A
lost op is sent again as long as some live replica still has it *and every
earlier op from the same origin*, and the two replicas can eventually reach
each other. Without a disk, a replica that crashed before anyone got its
op 5 would leave its ops 6 and up waiting in buffers for good. Replicas now
save every op to disk before sending it (storage.py), so a restarted replica
still has its op 5 and repair sends it as usual.

An op on the wire (an "envelope"):
    {"origin": "B#1001", "seq": 7, "op": {...an RGA op...}}

`causal=False` turns the buffer off, for the experiment in the proposal:
ops are applied as they arrive. An insert whose character is missing is
guessed into the start of the document, and a delete whose character is
missing is dropped. A replica that gets ops in the wrong order can then end
up with different text from the others, and never recover. (RGA only.)

The document itself can be RGA (rga.py) or Fugue/FugueMax (fugue.py). This
layer doesn't care which: it only uses the methods both have (insert_local,
delete_local, can_apply, apply, validate, op_origin, text, tombstones).
"""

from fugue import Fugue
from rga import RGA, valid_replica_name

# The text algorithms this layer can run, by the name used in config and
# messages ("rga" unless CRDT_TEXT says otherwise).
DOCUMENTS = {
    "rga": lambda origin: RGA(origin),
    "fuguemax": lambda origin: Fugue(origin, maximal=True),
    "fugue": lambda origin: Fugue(origin, maximal=False),
}


class CausalText:
    def __init__(self, origin, causal=True, algorithm="rga"):
        if not causal and algorithm != "rga":
            raise ValueError("the no-buffer experiment only exists for RGA")
        self.origin = origin
        self.causal = causal
        self.algorithm = algorithm
        self.doc = DOCUMENTS[algorithm](origin)
        self.seq = 0  # how many ops this origin has made
        self.log = {}  # origin -> {seq: envelope}, every op we've received or made
        # The version vector, kept up to date as ops arrive instead of being
        # recounted from the log every time someone asks (see _logged()).
        self.received = {}  # origin -> n: ops 1..n are all in the log
        self.ahead = {}  # origin -> seqs in the log past a gap (> received[origin])
        self.applied = {}  # origin -> highest seq applied with no gap before it
        self.buffer = {}  # (origin, seq) -> envelope, received but not applied yet
        # Origins we've stopped applying because one of their ops conflicted
        # with what we already have. Shown on the dashboard, so it's visible.
        self.rejected = {}  # origin -> reason
        # How many ops have ever had to wait in the buffer, so you can see
        # it doing its job (e.g. on the dashboard while links reorder).
        self.waited = 0

    # ---- local edits -----------------------------------------------------------

    def insert(self, index, char):
        return self._local(self.doc.insert_local(index, char))

    def delete(self, index):
        return self._local(self.doc.delete_local(index))

    def _local(self, op):
        # Our own op is already applied by RGA, and it can't depend on anything
        # we don't have, so it never needs the buffer.
        self.seq += 1
        envelope = {"origin": self.origin, "seq": self.seq, "op": op}
        self._logged(envelope)
        self.applied[self.origin] = self.seq
        return envelope

    def wake(self):
        """Apply buffered ops our own new characters may have unblocked.

        Honest peers can't refer to a character before we've sent it, so
        this is a safety net, and it costs nothing when nothing waits. The
        replica calls it once a whole edit is saved, not after each
        character: waking in the middle of a paste could apply a delete of
        a character just typed and make the rest of the paste land in the
        wrong place (or fail half-way, with part of it unsaved).
        """
        if not self.buffer:
            return 0
        try:
            return self._drain()
        except ValueError:
            return 0  # a conflicting op: recorded in self.rejected; our edit stands

    # ---- ops from other replicas ------------------------------------------------

    def receive(self, envelope):
        """Take an op from the network. Duplicates are ignored. Returns how
        many ops got applied as a result (this one and any it unblocked)."""
        self.validate_envelope(envelope)
        origin, seq = envelope["origin"], envelope["seq"]
        known = self.log.get(origin, {}).get(seq)
        if known is not None:
            if known != envelope:
                # The same (origin, seq) with different content: a bug or a
                # misbehaving peer. Replicas would disagree about which is real.
                raise ValueError(f"conflicting duplicate of op {origin}:{seq}")
            return 0
        self._logged(envelope)

        if not self.causal:
            self._apply_without_waiting(envelope)
            return 1
        self.buffer[(origin, seq)] = envelope
        applied = self._drain()
        if (origin, seq) in self.buffer:
            self.waited += 1  # it couldn't go in straight away
        return applied

    def _drain(self):
        """Apply every buffered op that has become ready, until none is.

        Only one op per origin can ever be ready: the one right after the
        last applied from that origin (seq = applied + 1). Every later one
        waits for it. So instead of re-checking the whole buffer each time,
        this looks up just that one op per origin, and applies it if what
        it refers to is here. Applying one can make another origin's next
        op ready (it was waiting for that character), so it goes round
        again until a full round applies nothing. Each round costs one
        lookup per origin ever seen (a handful, plus one per restart) on
        top of the ops it applies, instead of a pass over the whole buffer.
        """
        count = 0
        progress = True
        while progress:
            progress = False
            for origin in sorted(self.log):
                # Apply this origin's ops for as long as they're ready.
                while True:
                    key = (origin, self.applied.get(origin, 0) + 1)
                    envelope = self.buffer.get(key)
                    if envelope is None or not self.doc.can_apply(envelope["op"]):
                        break
                    del self.buffer[key]
                    try:
                        self.doc.apply(envelope["op"])
                    except ValueError as e:
                        # The op conflicts with one we already have (same
                        # character id, different content). This origin
                        # stops here, and its later ops stay buffered: they
                        # can't be trusted either. Recorded so it's visible.
                        self.rejected[origin] = str(e)
                        raise
                    self.applied[origin] = envelope["seq"]
                    count += 1
                    progress = True
        return count

    def _apply_without_waiting(self, envelope):
        """What happens with no causal delivery: apply now, or guess."""
        origin, seq = envelope["origin"], envelope["seq"]
        self.applied[origin] = max(self.applied.get(origin, 0), seq)
        self.doc.guess(envelope["op"])

    # ---- repair -------------------------------------------------------------------

    def _logged(self, envelope):
        """Put an op in the log and move that origin's count forward.

        The count only moves past ops that are actually here, so a gap stays
        visible: with ops 1, 2 and 4, it's 2, and 4 waits in `ahead` until 3
        arrives. Each op is counted once when the count passes it, so keeping
        the vector up to date costs about one step per op, not a recount of
        the whole log every second.
        """
        origin, seq = envelope["origin"], envelope["seq"]
        ops = self.log.setdefault(origin, {})
        ops[seq] = envelope
        n = self.received.get(origin, 0)
        ahead = self.ahead.setdefault(origin, set())
        if seq > n + 1:
            ahead.add(seq)
            self.received[origin] = n
            return
        while n + 1 in ops:
            n += 1
            ahead.discard(n)
        self.received[origin] = n

    def version_vector(self):
        """For each origin, how many of its ops we have with no gaps.

        Counts ops we've *received*, applied or still buffered: a buffered op
        is safe in the log, so there's no point asking for it again. What it's
        waiting for shows up as a gap in some other origin's count, and that's
        what a peer will send. (It's a copy, so the caller can't change ours.)
        """
        return dict(self.received)

    def missing_for(self, their_vector, limit):
        """Ops we have that a peer with `their_vector` doesn't, at most `limit`.

        Includes ops from every origin, not just ours. Takes one op from each
        origin in turn (each origin's in seq order), so one origin with a big
        backlog, or a gap nobody can fill, can't starve the others.

        Stops as soon as it has `limit` ops. For each origin it walks forward
        from what the peer has: first our gap-free run (seq numbers we know
        are all here, so no searching), then the ops we hold past a gap,
        which are sorted first. Those are usually few, so the work is about
        `limit` steps plus the number of origins, however long the log is.
        (Not if we hold thousands of ops past a gap: they're all sorted.)
        """
        queues = [self._missing_from(origin, their_vector.get(origin, 0)) for origin in sorted(self.log)]
        missing = []
        while queues and len(missing) < limit:
            still_going = []
            for queue in queues:
                envelope = next(queue, None)
                if envelope is None:
                    continue  # this origin has nothing more to send
                missing.append(envelope)
                still_going.append(queue)
                if len(missing) >= limit:
                    break
            queues = still_going
        return missing

    def _missing_from(self, origin, have):
        """One origin's ops past `have`, in seq order, one at a time."""
        ops = self.log[origin]
        for seq in range(have + 1, self.received[origin] + 1):
            yield ops[seq]
        for seq in sorted(s for s in self.ahead[origin] if s > have):
            yield ops[seq]

    # ---- for the dashboard and tests ---------------------------------------------

    def text(self):
        return self.doc.text()

    def summary(self):
        return {
            "text": self.doc.text(),
            "have": self.version_vector(),  # received, applied or buffered
            "applied": dict(sorted(self.applied.items())),
            "rejected": dict(sorted(self.rejected.items())),
            "buffered": sorted(f"{o}:{s}" for o, s in self.buffer),
            "waited": self.waited,
            "logged": sum(len(ops) for ops in self.log.values()),
            "tombstones": self.doc.tombstones(),
        }

    def validate_envelope(self, envelope):
        """Exactly {origin, seq, op}, with nothing extra, and an op this
        algorithm understands. Together with the limits in the op checks,
        that bounds an envelope's size, so a batch of REPAIR_BATCH of them
        always fits in one message. Used before anything is saved, too."""
        if not isinstance(envelope, dict):
            raise ValueError("op envelope must be an object")
        if set(envelope) != {"origin", "seq", "op"}:
            raise ValueError("op envelope must have exactly origin, seq and op")
        if not valid_replica_name(envelope["origin"]):
            raise ValueError("op envelope needs an origin")
        seq = envelope.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise ValueError("op envelope needs a seq >= 1")
        self.doc.validate(envelope.get("op"))
        author = self.doc.op_origin(envelope["op"])
        if author is not None and author != envelope["origin"]:
            # An insert's id names the replica that made it; it must match.
            raise ValueError("insert id doesn't match the envelope's origin")
        if envelope["origin"] == self.origin and envelope != self.log.get(self.origin, {}).get(envelope["seq"]):
            # Only we make ops under our own name in this run. Taking one in
            # would let our next edit reuse its number. (A restarted replica
            # has a new name, so replaying an earlier run's log is fine.)
            raise ValueError("an op under this replica's own name that it didn't make")
