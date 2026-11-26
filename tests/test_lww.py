"""The last-writer-wins baseline (lww.py): converges, and loses edits.

Its job in this project is to lose edits in a way you can see, so the
tests check both halves: every replica ends up with the same text, *and*
when two sides edit while partitioned, exactly one side's version survives
and the other's accepted edit is gone. "Converges" alone would let an
implementation that always shows empty text pass.
"""

import itertools
import random

import pytest

import replica as replica_module
from cluster import wait_until
from lww import START, LWWText
from replica import Replica
from test_cluster_text import text_of
from test_network_faults import heal, net, partition  # noqa: F401 (net is a fixture)
from test_storage import restart
from test_supervisor import run_py, run_py_text  # noqa: F401 (fixtures net needs)


# ---- the register on its own --------------------------------------------------------


def random_versions(seed, n=6):
    rng = random.Random(seed)
    versions = [LWWText()]
    for _ in range(n):
        base = rng.choice(versions)
        versions.append(base.write(rng.choice(["a", "bb", "", "cat"]), rng.choice(["A#1", "B#1", "C#2"])))
    return versions


@pytest.mark.parametrize("seed", range(30))
def test_merge_is_commutative_associative_and_idempotent(seed):
    vs = random_versions(seed)
    for x, y, z in itertools.product(vs, repeat=3):
        try:
            assert x.merge(y).to_dict() == y.merge(x).to_dict()
            assert x.merge(y).merge(z).to_dict() == x.merge(y.merge(z)).to_dict()
            assert x.merge(x).to_dict() == x.to_dict()
        except ValueError:
            pass  # two writers reused one stamp: refused both ways, checked below


@pytest.mark.parametrize("seed", range(30))
def test_the_biggest_stamp_wins_with_its_own_text(seed):
    vs = [v for v in random_versions(seed)]
    winner = max(vs, key=lambda v: v.stamp)
    merged = LWWText()
    for v in random.Random(seed).sample(vs, len(vs)):
        try:
            merged = merged.merge(v)
        except ValueError:
            return
    assert merged.stamp == winner.stamp and merged.text == winner.text


def test_a_write_beats_everything_its_writer_had_seen():
    a = LWWText().write("a", "A#1").write("aa", "A#1")  # stamp 2
    b = LWWText().write("b", "B#1")  # stamp 1, concurrent with both of A's
    seen = a.merge(b)
    assert seen.text == "aa"
    c = seen.write("c", "C#1")
    assert c.stamp == (3, "C#1") and a.merge(c).text == "c" and c.merge(b).text == "c"


def test_two_writes_that_did_not_see_each_other_are_ordered_by_name():
    a = LWWText().write("from A", "A#1")
    b = LWWText().write("from B", "B#1")
    assert a.merge(b).text == b.merge(a).text == "from B"  # "B#1" > "A#1": A's write is lost


def test_an_old_version_arriving_late_does_not_win():
    old = LWWText().write("old", "A#1")
    new = old.write("new", "B#1")
    assert new.merge(old).text == "new"


def test_the_same_stamp_with_different_text_is_refused():
    with pytest.raises(ValueError):
        LWWText("x", (1, "A#1")).merge(LWWText("y", (1, "A#1")))


@pytest.mark.parametrize("bad", [
    None, [], {}, {"text": "x"}, {"text": "x", "stamp": [1, "A#1"], "extra": 1},
    {"text": 5, "stamp": [1, "A#1"]}, {"text": "\ud800", "stamp": [1, "A#1"]},
    {"text": "x", "stamp": [1]}, {"text": "x", "stamp": [True, "A#1"]}, {"text": "x", "stamp": [-1, "A#1"]},
    {"text": "x", "stamp": [2**53, "A#1"]}, {"text": "x", "stamp": [1, ""]}, {"text": "x", "stamp": [1, 5]},
    {"text": "x", "stamp": [0, ""]}, {"text": "", "stamp": [0, "A#1"]},
])
def test_malformed_versions_are_refused(bad):
    with pytest.raises(ValueError):
        LWWText.from_dict(bad)


def test_the_empty_start_is_valid():
    assert LWWText.from_dict({"text": "", "stamp": [0, ""]}).stamp == START


# ---- on a replica ------------------------------------------------------------------


@pytest.fixture
def lww(monkeypatch, tmp_path):
    monkeypatch.setattr(replica_module, "TEXT_ALGORITHM", "lww")
    return tmp_path / "unit-data"


def sync_from(r):
    return r.sync_message(r.counter, r.set)


def test_edits_change_the_whole_text_in_one_write(lww):
    r = Replica("A")
    first = r.on_command({"type": "insert", "index": 0, "text": "hello"})
    assert first["stamp"] == [1, r.slot]
    r.on_command({"type": "insert", "index": "end", "text": "!"})
    r.on_command({"type": "delete", "index": 0, "count": 1})
    assert r.lww.text == "ello!" and r.lww.stamp == (3, r.slot)
    assert r.state()["text"] == {"text": "ello!", "stamp": [3, r.slot]}


def test_the_text_survives_a_restart_from_disk_alone(lww):
    r = Replica("A")
    r.on_command({"type": "insert", "index": 0, "text": "kept"})
    again = restart(r)
    assert again.lww.text == "kept" and again.lww.stamp == r.lww.stamp
    # The next write still beats the restored one.
    again.on_command({"type": "insert", "index": "end", "text": "!"})
    assert again.lww.stamp[0] == r.lww.stamp[0] + 1


def test_saving_the_counter_or_set_never_wipes_the_text(lww):
    r = Replica("A")
    r.on_command({"type": "insert", "index": 0, "text": "text"})
    r.on_command({"type": "increment", "amount": 1})
    r.on_command({"type": "add", "element": "x"})
    b = Replica("B")
    b.on_command({"type": "increment", "amount": 2})
    r.on_peer_message(sync_from(b))  # a counter merge saves the snapshot too
    again = restart(r)
    assert again.lww.text == "text" and again.counter.value() == 3 and again.set.elements() == ["x"]


def test_a_sync_brings_the_winning_version_and_saves_it(lww):
    a, b = Replica("A"), Replica("B")
    b.on_command({"type": "insert", "index": 0, "text": "from B"})
    a.on_peer_message(sync_from(b))
    assert a.lww.text == "from B"
    assert restart(a).lww.text == "from B"


def test_a_partition_loses_one_sides_accepted_edit(lww):
    a, b = Replica("A"), Replica("B")
    a.on_command({"type": "insert", "index": 0, "text": "shared"})
    b.on_peer_message(sync_from(a))
    # Cut off from each other, both edit; both are told it worked.
    assert a.on_command({"type": "insert", "index": "end", "text": " by A"})["type"] == "state"
    assert b.on_command({"type": "insert", "index": "end", "text": " by B"})["type"] == "state"
    a.on_peer_message(sync_from(b))
    b.on_peer_message(sync_from(a))
    assert a.lww.text == b.lww.text == "shared by B"  # same stamp counter, "B#..." > "A#..."
    assert " by A" not in a.lww.text  # A's accepted edit is gone for good


def test_a_conflicting_sync_changes_nothing(lww):
    a = Replica("A")
    a.on_command({"type": "insert", "index": 0, "text": "mine"})
    bad = sync_from(a)
    bad["from"] = "B"
    bad["lww"] = {"text": "not mine", "stamp": list(a.lww.stamp)}  # same stamp, other text
    bad["counter"] = {"B#1": 9}
    a.on_peer_message(bad)
    assert a.lww.text == "mine" and a.counter.value() == 0  # the counter wasn't merged either


def test_a_text_too_big_to_sync_is_refused(lww):
    from config import MAX_INSERT_CHARS, MAX_MESSAGE_BYTES
    r = Replica("A")
    for _ in range(MAX_MESSAGE_BYTES // MAX_INSERT_CHARS + 1):
        reply = r.on_command({"type": "insert", "index": "end", "text": "x" * MAX_INSERT_CHARS})
        if reply["type"] == "error":
            break
    assert reply == {"type": "error", "error": "state is too big to sync"}
    assert len(r.sync_message(r.counter, r.set)["lww"]["text"]) < MAX_MESSAGE_BYTES


def test_no_version_vectors_or_ops_in_lww_mode(lww):
    r = Replica("A")
    sent = []
    r.send = lambda peer, msg: sent.append(msg)
    r.on_command({"type": "insert", "index": 0, "text": "x"})
    r.send_sync_round()
    assert {m["type"] for m in sent} == {"sync"}


# ---- on real processes ------------------------------------------------------------------


@pytest.mark.parametrize("run_py_text", ["lww"])
def test_a_partition_visibly_loses_an_edit_on_real_replicas(net):  # noqa: F811
    net.type("A", 0, "The cat sat.")
    wait_until(lambda: all(text_of(net, r) == "The cat sat." for r in "ABC"))

    partition("A", "BC")
    a = net.type("A", 4, "black ")  # both accepted
    b = net.type("B", 4, "fat ")
    assert a["type"] == b["type"] == "state"
    heal()
    # Everyone agrees, and only B's edit survives (same counter, "B#..." > "A#...").
    wait_until(lambda: all(text_of(net, r) == "The fat cat sat." for r in "ABC"))
    assert net.state("A")["text_algorithm"] == "lww"
