"""Unit tests for causal delivery and repair (causal.py), with no network.

A simulated network below loses, repeats and reorders messages at random.
The only thing that fills the gaps is the version-vector repair, just like
on the real network.
"""

import random

import pytest

from causal import CausalText
from test_rga import check_nothing_lost


def ops_of(envelopes):
    return [e["op"] for e in envelopes]


# ---- local edits ----------------------------------------------------------------

def test_local_edits_are_numbered_and_logged():
    a = CausalText("A#1")
    envelopes = [a.insert(0, "h"), a.insert(1, "i"), a.delete(0)]
    assert [(e["origin"], e["seq"]) for e in envelopes] == [("A#1", 1), ("A#1", 2), ("A#1", 3)]
    assert a.text() == "i"
    assert a.version_vector() == {"A#1": 3}
    assert a.summary()["buffered"] == []


# ---- ops arriving out of order -----------------------------------------------------

def test_ops_in_order_apply_at_once():
    a, b = CausalText("A#1"), CausalText("B#1")
    for e in [a.insert(0, "h"), a.insert(1, "i")]:
        assert b.receive(e) == 1
    assert b.text() == "hi"


def test_later_op_waits_for_the_earlier_one_from_the_same_origin():
    a, b = CausalText("A#1"), CausalText("B#1")
    first, second, third = a.insert(0, "a"), a.insert(1, "b"), a.insert(2, "c")

    assert b.receive(third) == 0
    assert b.receive(second) == 0
    assert b.summary()["buffered"] == ["A#1:2", "A#1:3"]
    assert b.text() == ""

    assert b.receive(first) == 3  # unblocks the two waiting ops
    assert b.text() == "abc"
    assert b.summary()["buffered"] == []
    assert b.summary()["waited"] == 2  # the two that arrived early


def test_version_vector_counts_only_ops_with_no_gap_before_them():
    a, b = CausalText("A#1"), CausalText("B#1")
    ops = [a.insert(i, ch) for i, ch in enumerate("abc")]
    b.receive(ops[0])
    b.receive(ops[2])  # op 2 is missing
    assert b.version_vector() == {"A#1": 1}  # not 3: the gap stays visible
    assert [e["seq"] for e in a.missing_for(b.version_vector(), 10)] == [2, 3]


def test_delete_waits_for_the_insert_it_deletes():
    a, b, c = CausalText("A#1"), CausalText("B#1"), CausalText("C#1")
    insert = a.insert(0, "x")
    b.receive(insert)
    delete = b.delete(0)  # B deletes A's character

    assert c.receive(delete) == 0  # C hasn't got the "x" yet
    assert c.summary()["buffered"] == ["B#1:1"]
    assert c.receive(insert) == 2
    assert c.text() == "" and c.summary()["tombstones"] == 1


def test_insert_waits_for_a_character_from_another_origin():
    a, b, c = CausalText("A#1"), CausalText("B#1"), CausalText("C#1")
    hello = a.insert(0, "h")
    b.receive(hello)
    after_it = b.insert(1, "i")  # B's op refers to A's character

    assert c.receive(after_it) == 0
    assert c.receive(hello) == 2
    assert c.text() == "hi"


def test_duplicates_change_nothing():
    a, b = CausalText("A#1"), CausalText("B#1")
    ops = [a.insert(0, "a"), a.insert(1, "b"), a.delete(0)]
    for e in ops + ops + ops:
        b.receive(e)
    assert b.doc.state() == a.doc.state()
    assert b.summary()["logged"] == 3


def test_conflicting_duplicate_is_refused():
    a, b = CausalText("A#1"), CausalText("B#1")
    real = a.insert(0, "a")
    fake = {**real, "op": {**real["op"], "char": "z"}}
    b.receive(real)
    with pytest.raises(ValueError):
        b.receive(fake)
    assert b.text() == "a"


# ---- repair ---------------------------------------------------------------------------

def test_repair_sends_exactly_what_is_missing_including_other_origins_ops():
    a, b, c = CausalText("A#1"), CausalText("B#1"), CausalText("C#1")
    for e in [a.insert(0, "a"), a.insert(1, "b")]:
        b.receive(e)
    b.insert(2, "c")
    # C has nothing. B has all of A's ops plus its own.
    missing = b.missing_for(c.version_vector(), limit=100)
    assert sorted((e["origin"], e["seq"]) for e in missing) == [("A#1", 1), ("A#1", 2), ("B#1", 1)]
    for e in missing:
        c.receive(e)
    assert c.text() == "abc"
    assert b.missing_for(c.version_vector(), limit=100) == []


def test_repair_comes_in_batches():
    a, b = CausalText("A#1"), CausalText("B#1")
    for i in range(25):
        a.insert(i, "x")
    batches = 0
    for _ in range(10):  # 3 rounds are needed; a bug that stops progress can't loop forever
        batch = a.missing_for(b.version_vector(), limit=10)
        if not batch:
            break
        batches += 1
        for e in batch:
            b.receive(e)
    assert batches == 3 and b.text() == "x" * 25


# ---- a random, unreliable network ---------------------------------------------------

def simulate(seed, causal=True, steps=150, replicas=3):
    """Replicas edit while a network loses, repeats and reorders messages.

    Each local op is broadcast once over the lossy network. Now and then a
    replica runs repair with a peer (sends what the version vector says is
    missing), also over the lossy network. At the end the network calms
    down and repair runs until nothing is missing.
    Returns (replicas, every op anyone made).
    """
    rng = random.Random(seed)
    docs = [CausalText(f"{name}#1", causal=causal) for name in "ABC"[:replicas]]
    in_flight = []  # (destination index, envelope)
    made = []

    def send(dest, envelope):
        if rng.random() < 0.3:
            return  # lost
        in_flight.append((dest, envelope))
        if rng.random() < 0.2:
            in_flight.append((dest, envelope))  # duplicated

    for _ in range(steps):
        roll = rng.random()
        i = rng.randrange(len(docs))
        doc = docs[i]
        if roll < 0.45:
            if len(doc.text()) and rng.random() < 0.3:
                e = doc.delete(rng.randrange(len(doc.text())))
            else:
                e = doc.insert(rng.randint(0, len(doc.text())), rng.choice("abcdefgh"))
            made.append(e)
            for j in range(len(docs)):
                if j != i:
                    send(j, e)
        elif roll < 0.8 and in_flight:
            # deliver a random message: arrival order is scrambled
            dest, e = in_flight.pop(rng.randrange(len(in_flight)))
            docs[dest].receive(e)
        else:
            j = rng.randrange(len(docs))
            if j != i:
                for e in doc.missing_for(docs[j].version_vector(), limit=5):
                    send(j, e)

    # The network heals: deliver what's in flight, then repair until done.
    rng.shuffle(in_flight)
    for dest, e in in_flight:
        docs[dest].receive(e)
    for _ in range(100):
        moved = False
        for i, src in enumerate(docs):
            for j, dst in enumerate(docs):
                if i != j:
                    for e in src.missing_for(dst.version_vector(), limit=20):
                        dst.receive(e)
                        moved = True
        if not moved:
            break
    return docs, made


@pytest.mark.parametrize("seed", range(200))
def test_unreliable_network_converges_and_loses_nothing(seed):
    docs, made = simulate(seed)
    states = [d.doc.state() for d in docs]
    assert states[0] == states[1] == states[2]
    check_nothing_lost(states[0], ops_of(made))
    assert all(d.summary()["buffered"] == [] for d in docs)


def test_without_the_causal_buffer_replicas_diverge():
    # The experiment from the proposal: same random histories, buffer off.
    diverged = 0
    for seed in range(50):
        docs, made = simulate(seed, causal=False)
        texts = {d.text() for d in docs}
        if len(texts) > 1:
            diverged += 1
    assert diverged > 25  # most histories end with replicas disagreeing for good


def test_without_the_buffer_a_specific_out_of_order_delivery_goes_wrong():
    a = CausalText("A#1")
    h, i = a.insert(0, "h"), a.insert(1, "i")
    good, bad = CausalText("B#1"), CausalText("C#1", causal=False)
    for doc in (good, bad):
        doc.receive(i)  # arrives before the "h" it goes after
        doc.receive(h)
    assert good.text() == "hi"
    assert bad.text() == "ih"  # guessed wrong, and never fixes itself
    bad.receive(i)  # even a repeat doesn't help: it's a duplicate now
    assert bad.text() == "ih"


# ---- validation ------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        {"seq": 1, "op": {"kind": "delete", "target": [1, "A#1"]}},
        {"origin": "", "seq": 1, "op": {"kind": "delete", "target": [1, "A#1"]}},
        {"origin": "A#1", "seq": 0, "op": {"kind": "delete", "target": [1, "A#1"]}},
        {"origin": "A#1", "seq": True, "op": {"kind": "delete", "target": [1, "A#1"]}},
        {"origin": "A#1", "seq": 1, "op": {"kind": "fly"}},
        # an insert claiming to be from A#1 but with B#1's id
        {"origin": "A#1", "seq": 1, "op": {"kind": "insert", "id": [1, "B#1"], "after": None, "char": "x"}},
    ],
)
def test_malformed_envelopes_are_rejected(bad):
    with pytest.raises(ValueError):
        CausalText("X#1").validate_envelope(bad)
    with pytest.raises(ValueError):
        CausalText("Z#1").receive(bad)


# ---- added after breaking the layer on purpose ------------------------------------------

def test_an_op_that_unblocks_another_releases_it_even_if_that_one_sorts_first():
    # The buffer is checked in (origin, seq) order. Here the waiting op is
    # from "A#1", which sorts before the "B#1" op it waits for, so one pass
    # over the buffer isn't enough: after B#1:1 is applied, it must look again.
    b, a, c = CausalText("B#1"), CausalText("A#1"), CausalText("C#1")
    h = b.insert(0, "h")
    a.receive(h)
    i = a.insert(1, "i")  # A's op goes after B's character

    c.receive(i)
    assert c.summary()["buffered"] == ["A#1:1"]
    c.receive(h)
    assert c.text() == "hi"
    assert c.summary()["buffered"] == []


def test_ops_from_one_replica_are_applied_in_the_order_it_made_them():
    # A types "x", then "y" at the very start. "y" doesn't refer to "x", so
    # RGA alone could apply it first. But a reader should never see A's later
    # edit without its earlier one, and "applied A#1: n" promises that ops
    # 1..n are all applied.
    a, b = CausalText("A#1"), CausalText("B#1")
    x = a.insert(0, "x")
    y = a.insert(0, "y")

    b.receive(y)
    assert b.text() == ""  # waits for x, although it could technically go in
    assert b.summary()["applied"] == {}
    b.receive(x)
    assert b.text() == "yx" and b.summary()["applied"] == {"A#1": 2}



# ---- fairness, lost prefixes, conflicts and size limits -----------------------------------

def test_repair_takes_turns_between_origins_so_one_cannot_starve_the_rest():
    # A survivor holds A's ops 2..201, but A's op 1 was lost when A crashed,
    # so those can never be applied anywhere. It also holds one op from B.
    a, b, survivor, newcomer = CausalText("A#1"), CausalText("B#1"), CausalText("S#1"), CausalText("N#1")
    a_ops = [a.insert(i, "x") for i in range(201)]
    b_op = b.insert(0, "y")
    for e in a_ops[1:] + [b_op]:
        survivor.receive(e)

    batch = survivor.missing_for(newcomer.version_vector(), 200)
    assert b_op in batch  # B's op isn't stuck behind A's backlog
    for e in batch:
        newcomer.receive(e)
    assert newcomer.text() == "y"


def test_ops_after_a_lost_one_wait_forever_and_say_so():
    # The limit of repair without a disk log: if nobody got A's op 1 before A
    # crashed, A's later ops can never be applied. They're kept, and they
    # show up as waiting, rather than being guessed into place.
    a, b = CausalText("A#1"), CausalText("B#1")
    first, second = a.insert(0, "h"), a.insert(1, "i")
    b.receive(second)  # op 1 never arrives
    assert b.text() == ""
    assert b.summary()["buffered"] == ["A#1:2"]
    assert b.version_vector() == {"A#1": 0}


def test_an_origin_whose_op_conflicts_is_stopped_and_shown_as_rejected():
    # Two different origins can't legitimately make the same character id.
    # (Only a clock rollback reusing an incarnation, or a bug, could do it.)
    honest = CausalText("A#1")
    real = honest.insert(0, "a")
    b = CausalText("B#1")
    b.receive(real)
    impostor = {"origin": "A#1", "seq": 2,
                "op": {"kind": "insert", "id": [1, "A#1"], "after": None, "char": "z"}}
    with pytest.raises(ValueError):
        b.receive(impostor)
    assert "A#1" in b.summary()["rejected"]
    assert b.text() == "a"


@pytest.mark.parametrize("algorithm", ["rga", "fuguemax"])
def test_a_full_batch_of_the_largest_allowed_ops_fits_in_one_message(algorithm):
    from config import MAX_MESSAGE_BYTES, REPAIR_BATCH
    from protocol import encode
    from rga import MAX_LAMPORT, MAX_NAME
    name = "N" * MAX_NAME
    if algorithm == "rga":
        op = {"kind": "insert", "id": [MAX_LAMPORT, name], "after": [MAX_LAMPORT - 1, name], "char": "\U0010ffff"}
    else:  # Fugue ops are the biggest: a parent and a right origin as well
        op = {"kind": "insert", "id": [MAX_LAMPORT, name], "parent": [MAX_LAMPORT - 1, name],
              "side": "R", "right_origin": [MAX_LAMPORT - 2, name], "char": "\U0010ffff"}
    biggest = {"origin": name, "seq": MAX_LAMPORT, "op": op}
    CausalText("X#1", algorithm=algorithm).validate_envelope(biggest)
    message = {"type": "ops", "from": "A", "inc": MAX_LAMPORT, "text_algorithm": "fuguemax",
               "ops": [biggest] * REPAIR_BATCH}
    assert len(encode(message)) < MAX_MESSAGE_BYTES


@pytest.mark.parametrize(
    "bad",
    [
        {"origin": "A#1", "seq": 1, "op": {"kind": "delete", "target": [1, "A#1"]}, "extra": "x" * 10000},
        {"origin": "A#1", "seq": 1, "op": {"kind": "delete", "target": [1, "A#1"], "extra": 1}},
        {"origin": "A" * 65, "seq": 1, "op": {"kind": "delete", "target": [1, "A#1"]}},
        {"origin": "A#1", "seq": 1, "op": {"kind": "delete", "target": [2**53, "A#1"]}},
    ],
)
def test_oversized_or_padded_envelopes_are_rejected(bad):
    with pytest.raises(ValueError):
        CausalText("X#1").validate_envelope(bad)


def test_the_no_buffer_experiment_is_rga_only():
    with pytest.raises(ValueError):
        CausalText("A#1", causal=False, algorithm="fuguemax")


@pytest.mark.parametrize("algorithm", ["fuguemax", "fugue"])
def test_fugue_through_the_causal_layer_buffers_and_converges(algorithm):
    a = CausalText("A#1", algorithm=algorithm)
    ops = [a.insert(i, ch) for i, ch in enumerate("hi")]
    b = CausalText("B#1", algorithm=algorithm)
    assert b.receive(ops[1]) == 0  # "i" waits for "h"
    assert b.summary()["buffered"] == ["A#1:2"]
    assert b.receive(ops[0]) == 2
    assert b.text() == "hi" and b.doc.structural_state() == a.doc.structural_state()


# ---- the kept-up-to-date vector and the bounded repair selection ---------------
#
# The old versions recounted the whole log every time. They're kept here as
# the reference: slow, but obviously right. The fast versions must always
# give exactly the same answers.

def recounted_vector(c):
    vector = {}
    for origin, ops in c.log.items():
        n = 0
        while n + 1 in ops:
            n += 1
        vector[origin] = n
    return vector


def missing_by_sorting_everything(c, their_vector, limit):
    queues = []
    for origin in sorted(c.log):
        have = their_vector.get(origin, 0)
        seqs = sorted(s for s in c.log[origin] if s > have)
        if seqs:
            queues.append([c.log[origin][s] for s in seqs])
    missing = []
    depth = 0
    while len(missing) < limit and any(depth < len(q) for q in queues):
        for queue in queues:
            if depth < len(queue):
                missing.append(queue[depth])
                if len(missing) >= limit:
                    break
        depth += 1
    return missing


@pytest.mark.parametrize("seed", range(40))
def test_the_vector_and_repair_agree_with_recounting_the_log(seed):
    rng = random.Random(seed)
    authors = [CausalText(f"{name}#1") for name in "ABC"]
    made = []
    for _ in range(rng.randint(1, 60)):
        a = rng.choice(authors)
        if len(a.text()) and rng.random() < 0.3:
            made.append(a.delete(rng.randrange(len(a.text()))))
        else:
            made.append(a.insert(rng.randint(0, len(a.text())), "x"))
        for other in authors:  # the authors keep up, so their ops refer to each other
            if other is not a:
                other.receive(made[-1])
    # A replica that gets a random part of it, in a random order, with
    # repeats: gaps, ops past gaps, and ops stuck in the buffer.
    d = CausalText("D#1")
    for e in rng.sample(made, rng.randint(0, len(made))) + rng.choices(made, k=rng.randint(0, 5)):
        d.receive(e)
        assert d.version_vector() == recounted_vector(d)
    # Repair asked for by peers at every stage of catching up, claiming
    # less or more than we have, and origins we've never heard of.
    for _ in range(20):
        their = {o: rng.randint(0, 25) for o in [*d.log, "Z#9"] if rng.random() < 0.7}
        limit = rng.randint(1, 30)
        assert d.missing_for(their, limit) == missing_by_sorting_everything(d, their, limit)


def test_a_gap_keeps_the_count_still_until_it_is_filled():
    a, b = CausalText("A#1"), CausalText("B#1")
    ops = [a.insert(i, "x") for i in range(5)]
    for e in (ops[0], ops[1], ops[3], ops[4]):
        b.receive(e)
    assert b.version_vector() == {"A#1": 2}
    assert b.ahead["A#1"] == {4, 5}
    b.receive(ops[2])
    assert b.version_vector() == {"A#1": 5} and b.ahead["A#1"] == set()


def test_repair_sends_the_unbroken_run_first_then_what_lies_past_a_gap():
    a, b = CausalText("A#1"), CausalText("B#1")
    ops = [a.insert(i, "x") for i in range(6)]
    for e in (ops[0], ops[1], ops[4], ops[5]):
        b.receive(e)
    # b can only offer what it has: 2, then 5 and 6 (3 and 4 aren't here).
    assert [e["seq"] for e in b.missing_for({"A#1": 1}, 10)] == [2, 5, 6]
    assert [e["seq"] for e in b.missing_for({"A#1": 5}, 10)] == [6]


def test_choosing_a_repair_batch_does_not_walk_the_whole_log():
    # A peer that's almost caught up on a long log: the batch is chosen
    # from where it is, so the batch's size, not the log's, decides the
    # work. Counted by how many log entries are looked up at all, so a
    # version that built the whole list first would fail too.
    class CountingLog(dict):
        looked_up = 0

        def __getitem__(self, seq):
            CountingLog.looked_up += 1
            return super().__getitem__(seq)

        def __iter__(self):
            raise AssertionError("walked the whole log")

    a = CausalText("A#1")
    for i in range(20000):
        a.insert(i, "x")
    a.log["A#1"] = CountingLog(a.log["A#1"])
    batch = a.missing_for({"A#1": 19990}, 200)
    assert [e["seq"] for e in batch] == list(range(19991, 20001))
    assert CountingLog.looked_up == 10


@pytest.mark.parametrize("algorithm", ["rga", "fuguemax"])
@pytest.mark.parametrize("seed", range(20))
def test_the_kept_length_always_matches_the_text(algorithm, seed):
    # The document counts its visible characters as it goes instead of
    # counting them when asked. Deleting the same character twice (two
    # replicas both deleted it, or a repeated op) must count once.
    rng = random.Random(seed)
    a, b = CausalText("A#1", algorithm=algorithm), CausalText("B#1", algorithm=algorithm)
    sent = []
    for _ in range(80):
        r = rng.choice([a, b])
        if len(r.text()) and rng.random() < 0.4:
            sent.append(r.delete(rng.randrange(len(r.text()))))
        else:
            sent.append(r.insert(rng.randint(0, len(r.text())), "x"))
        if rng.random() < 0.5:  # sometimes they're in sync, sometimes not
            for e in sent:
                (b if e["origin"] == "A#1" else a).receive(e)
        for r in (a, b):
            assert len(r.doc) == len(r.text())
    for e in sent * 2:
        (b if e["origin"] == "A#1" else a).receive(e)
    assert a.text() == b.text() and len(a.doc) == len(b.doc) == len(a.text())


def test_the_vector_handed_out_is_a_copy():
    # A "vv" message waits in an outbox before it's sent. If it held our own
    # dict, it would quietly change as ops arrived, and a caller changing it
    # would change what we think we have.
    a = CausalText("A#1")
    a.insert(0, "x")
    vector = a.version_vector()
    a.insert(1, "y")
    vector["A#1"] = 99
    assert a.version_vector() == {"A#1": 2}


# ---- the buffer: only each origin's next op is checked ---------------------------

class OldBuffer(CausalText):
    """The causal layer with the buffer as it was before Dec 2: every
    buffered op re-checked, in sorted order, until nothing more applies."""

    def _drain(self):
        count = 0
        progress = True
        while progress:
            progress = False
            for key in sorted(self.buffer):
                envelope = self.buffer[key]
                origin, seq = key
                if seq == self.applied.get(origin, 0) + 1 and self.doc.can_apply(envelope["op"]):
                    del self.buffer[key]
                    try:
                        self.doc.apply(envelope["op"])
                    except ValueError as e:
                        self.rejected[origin] = str(e)
                        raise
                    self.applied[origin] = seq
                    count += 1
                    progress = True
        return count


@pytest.mark.parametrize("algorithm", ["rga", "fuguemax"])
@pytest.mark.parametrize("seed", range(25))
def test_the_buffer_applies_exactly_what_the_old_one_did(algorithm, seed):
    rng = random.Random(seed)
    authors = [CausalText(f"{name}#1", algorithm=algorithm) for name in "ABC"]
    made = []
    for _ in range(rng.randint(5, 60)):
        a = rng.choice(authors)
        if len(a.text()) and rng.random() < 0.3:
            made.append(a.delete(rng.randrange(len(a.text()))))
        else:
            made.append(a.insert(rng.randint(0, len(a.text())), "x"))
        for other in authors:
            if other is not a and rng.random() < 0.7:  # authors partly in sync
                other.receive(made[-1])
    order = made[::-1] if seed % 3 == 0 else rng.sample(made, len(made))  # sometimes fully reversed
    new, old = CausalText("D#1", algorithm=algorithm), OldBuffer("D#1", algorithm=algorithm)
    for e in order + rng.choices(made, k=5):
        assert new.receive(e) == old.receive(e)  # same number applied each time
        assert new.applied == old.applied and set(new.buffer) == set(old.buffer)
        assert new.doc.structural_state() == old.doc.structural_state()
        assert new.waited == old.waited
    assert new.buffer == {} and sum(new.applied.values()) == len(made)  # everything went in


def test_our_own_new_character_wakes_an_op_waiting_for_it():
    # Not something honest peers do (they can't know our next character
    # before we send it), but if an op is waiting for it, typing it must
    # apply that op straight away, not leave it until something else arrives.
    a, b = CausalText("A#1"), CausalText("B#1")
    early = {"origin": "B#1", "seq": 1, "op": {"kind": "delete", "target": [1, "A#1"]}}
    a.receive(early)
    assert a.summary()["buffered"] == ["B#1:1"]
    a.insert(0, "x")
    assert a.summary()["buffered"] == ["B#1:1"]  # not mid-edit: the replica wakes it once the edit is saved
    a.wake()
    assert a.summary()["buffered"] == [] and a.text() == ""


def test_a_conflict_found_while_typing_is_recorded_and_the_typing_stands():
    a = CausalText("A#1")
    # B (misbehaving) sends two different characters with one id, both
    # waiting for our first character. Typing it wakes them: the first goes
    # in, the second conflicts and stops B, and our own edit still counts.
    a.receive({"origin": "B#1", "seq": 1, "op": {"kind": "insert", "id": [2, "B#1"], "after": [1, "A#1"], "char": "q"}})
    a.receive({"origin": "B#1", "seq": 2, "op": {"kind": "insert", "id": [2, "B#1"], "after": [1, "A#1"], "char": "z"}})
    envelope = a.insert(0, "x")
    a.wake()
    assert envelope["seq"] == 1 and a.applied["A#1"] == 1
    assert a.text() == "xq" and list(a.rejected) == ["B#1"]


def outcome(c, envelope):
    try:
        return c.receive(envelope)
    except ValueError as e:
        return f"ValueError: {e}"


@pytest.mark.parametrize("algorithm", ["rga", "fuguemax"])
@pytest.mark.parametrize("seed", range(25))
def test_the_buffer_rejects_exactly_what_the_old_one_did(algorithm, seed):
    # Valid ops plus a misbehaving origin that reuses one of its character
    # ids with different content, delivered in a scrambled order, so the
    # conflict can turn up partway through draining a long backlog.
    rng = random.Random(seed)
    a, m = CausalText("A#1", algorithm=algorithm), CausalText("M#1", algorithm=algorithm)
    made = []
    for _ in range(30):
        author = rng.choice([a, m])
        made.append(author.insert(rng.randint(0, len(author.text())), "x"))
        (m if author is a else a).receive(made[-1])
    mine = [e for e in made if e["origin"] == "M#1"]
    if not mine:
        made.append(m.insert(0, "x"))
        mine = made[-1:]
    copy = rng.choice(mine)
    # M's next op reuses that id with a different character, then two more
    # ops from M follow it. Once everything is in, the reused id must clash.
    bad = {"origin": "M#1", "seq": m.seq + 1, "op": {**copy["op"], "char": "!"}}
    later = [{"origin": "M#1", "seq": m.seq + 2 + i, "op": {"kind": "delete", "target": copy["op"]["id"]}}
             for i in range(2)]
    made += [bad, *later]
    order = rng.sample(made, len(made))
    new, old = CausalText("D#1", algorithm=algorithm), OldBuffer("D#1", algorithm=algorithm)
    for e in order:
        assert outcome(new, e) == outcome(old, e)
        assert new.applied == old.applied and set(new.buffer) == set(old.buffer)
        assert new.rejected == old.rejected
        assert new.doc.structural_state() == old.doc.structural_state()
    assert list(new.rejected) == ["M#1"]  # the clash really happened
    assert {("M#1", bad["seq"] + 1), ("M#1", bad["seq"] + 2)} <= set(new.buffer)  # and stopped M there


def test_an_op_under_our_own_name_that_we_did_not_make_is_refused():
    # Otherwise our next edit would get the same number, and the two would
    # conflict on every replica (and on our own disk).
    a = CausalText("A#1")
    fake = {"origin": "A#1", "seq": 1, "op": {"kind": "insert", "id": [1, "A#1"], "after": None, "char": "?"}}
    with pytest.raises(ValueError, match="own name"):
        a.receive(fake)
    real = a.insert(0, "x")
    assert real["seq"] == 1 and a.text() == "x"
    assert a.receive(real) == 0  # our own op coming back is just a duplicate
