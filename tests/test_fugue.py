"""Fugue and FugueMax as plain data structures (fugue.py), no network.

Besides the usual checks (typing works, every replica converges in any
delivery order, nothing is lost), these check the two things that make
Fugue different from RGA:
- concurrent runs of typing stay in one block each, forwards *and*
  backwards (scoped to what the paper proves: writers fully cut off from
  each other, each extending only their own run in the same gap), and
- FugueMax's right-sibling rule, with a case where plain Fugue and
  FugueMax give different text, so a FugueMax that quietly behaved like
  Fugue would fail.
"""

import itertools
import random

import pytest

from fugue import Fugue, validate_op
from rga import MissingDependency
from test_rga import check_nothing_lost

BOTH = pytest.mark.parametrize("maximal", [True, False], ids=["fuguemax", "fugue"])


def type_text(doc, text, at=0):
    return [doc.insert_local(at + i, ch) for i, ch in enumerate(text)]


def apply_all(doc, ops):
    for op in ops:
        doc.apply(op)


def is_subsequence(short, long):
    it = iter(long)
    return all(x in it for x in short)


# ---- typing on one replica ---------------------------------------------------------


@BOTH
def test_typing_and_deleting(maximal):
    d = Fugue("A#1", maximal)
    type_text(d, "hello")
    d.insert_local(2, "X")
    assert d.text() == "heXllo"
    d.delete_local(0)
    d.insert_local(0, "S")
    assert d.text() == "SeXllo"
    d.delete_local(5)
    assert d.text() == "SeXll"


@BOTH
def test_every_local_edit_lands_exactly_where_it_was_typed(maximal):
    rng = random.Random(1)
    d = Fugue("A#1", maximal)
    expected = ""
    for _ in range(400):
        if expected and rng.random() < 0.3:
            i = rng.randrange(len(expected))
            d.delete_local(i)
            expected = expected[:i] + expected[i + 1:]
        else:
            i = rng.randint(0, len(expected))
            ch = rng.choice("abcdef")
            d.insert_local(i, ch)
            expected = expected[:i] + ch + expected[i:]
        assert d.text() == expected


@BOTH
def test_typing_next_to_tombstones(maximal):
    d = Fugue("A#1", maximal)
    type_text(d, "abc")
    for _ in range(3):
        d.delete_local(0)
    assert d.text() == "" and len(d.nodes) == 4  # empty, but three tombstones
    d.insert_local(0, "x")  # into a document that's only tombstones
    d.insert_local(1, "y")  # at the visible end, with tombstones after "x"? no: before
    assert d.text() == "xy"
    type_text(d, "zz", at=2)
    d.delete_local(3)
    d.delete_local(2)
    d.insert_local(2, "!")  # visible end, with trailing tombstones
    assert d.text() == "xy!"


def test_positions_out_of_range_are_rejected():
    d = Fugue("A#1")
    with pytest.raises(IndexError):
        d.insert_local(1, "x")
    with pytest.raises(IndexError):
        d.delete_local(0)


# ---- the rules from the paper --------------------------------------------------------


def test_a_character_with_no_right_children_takes_the_new_one_as_right_child():
    d = Fugue("A#1")
    h, i = type_text(d, "hi")
    assert (i["parent"], i["side"], i["right_origin"]) == (h["id"], "R", None)


def test_otherwise_the_new_one_is_a_left_child_of_the_next_node():
    d = Fugue("A#1")
    h, i = type_text(d, "hi")
    x = d.insert_local(1, "x")  # between h (which has a right child, i) and i
    assert (x["parent"], x["side"], x["right_origin"]) == (i["id"], "L", i["id"])
    assert d.text() == "hxi"


def test_the_next_node_counts_tombstones():
    d = Fugue("A#1")
    h, i = type_text(d, "hi")
    d.delete_local(1)  # "i" is a tombstone after "h"
    x = d.insert_local(1, "x")  # after h; h has a right child (the tombstone)
    assert (x["parent"], x["side"], x["right_origin"]) == (i["id"], "L", i["id"])


@BOTH
def test_concurrent_left_children_go_in_id_order_smallest_first(maximal):
    # Both type in front of "q" at once, so both become left children of q.
    # IDs compare by Lamport number, then by name as a string: "A#2" < "B#1".
    base = Fugue("S#1", maximal)
    q = base.insert_local(0, "q")
    a, b = Fugue("A#2", maximal), Fugue("B#1", maximal)
    apply_all(a, [q])
    apply_all(b, [q])
    x = a.insert_local(0, "x")
    y = b.insert_local(0, "y")
    assert x["side"] == y["side"] == "L" and x["id"] < y["id"]
    for order in ([q, x, y], [q, y, x]):
        d = Fugue("Z#1", maximal)
        apply_all(d, order)
        assert d.text() == "xyq"


@BOTH
@pytest.mark.parametrize("side", ["L", "R"])
def test_ids_compare_by_lamport_number_before_name(maximal, side):
    # (2, "Z#1") < (3, "A#1"): the Lamport number decides first, even though
    # "A" < "Z". Both children of "p", same side, same right origin.
    d = Fugue("S#1", maximal)
    p = d.insert_local(0, "p")
    if side == "L":
        make = lambda n, name, ch: {"kind": "insert", "id": [n, name], "parent": p["id"],
                                    "side": "L", "right_origin": p["id"], "char": ch}
        expected = "xyp"
    else:
        make = lambda n, name, ch: {"kind": "insert", "id": [n, name], "parent": p["id"],
                                    "side": "R", "right_origin": None, "char": ch}
        expected = "pxy"
    x, y = make(2, "Z#1", "x"), make(3, "A#1", "y")
    for order in ([x, y], [y, x]):
        doc = Fugue("M#1", maximal)
        apply_all(doc, [p] + order)
        assert doc.text() == expected


def right_siblings_with_crossed_origins(maximal):
    """Two right children of the same node whose right origins are in the
    opposite order to their IDs: where plain Fugue and FugueMax differ.

    q is typed. Then, concurrently, "p" and "r" are both typed in front of
    it (both become left children of q; p's ID is smaller, so "prq").
    Replica U has only seen p, so after p it sees q; replica V has seen
    both, so after p it sees r. Both type right after p:
        U types "1": right child of p, right origin q.
        V types "2": right child of p, right origin r.
    Fugue sorts them by ID; FugueMax by right origin, latest first (q is
    after r, so "1" first), which puts "2" right before r, where V typed it.
    """
    base = Fugue("S#1", maximal)
    q = base.insert_local(0, "q")
    p_doc, r_doc = Fugue("P#1", maximal), Fugue("R#1", maximal)
    apply_all(p_doc, [q])
    apply_all(r_doc, [q])
    p = p_doc.insert_local(0, "p")
    r = r_doc.insert_local(0, "r")
    assert p["id"] < r["id"]

    u, v = Fugue("V#1", maximal), Fugue("U#1", maximal)  # names chosen so "2" < "1" by ID
    apply_all(u, [q, p])
    apply_all(v, [q, p, r])
    one = u.insert_local(1, "1")
    two = v.insert_local(1, "2")
    assert one["right_origin"] == q["id"] and two["right_origin"] == r["id"]
    assert two["id"] < one["id"]  # so ID order favours the wrong answer for FugueMax

    results = set()
    for order in itertools.permutations([q, p, r, one, two]):
        d = Fugue("Z#1", maximal)
        pending = list(order)
        while pending:
            op = next(op for op in pending if d.can_apply(op))
            d.apply(op)
            pending.remove(op)
        results.add(d.text())
    return results


def test_fuguemax_orders_right_siblings_by_their_right_origins():
    assert right_siblings_with_crossed_origins(maximal=True) == {"p12rq"}


def test_plain_fugue_orders_them_by_id_instead():
    assert right_siblings_with_crossed_origins(maximal=False) == {"p21rq"}


# ---- concurrent runs stay apart ------------------------------------------------------


def isolated_runs(maximal, words, directions, base_text="", gap=0, seed=0):
    """Replicas start identical, then each one, cut off from the others,
    types its own word in the same gap, forwards or backwards. Returns the
    merged text from every delivery order tried, and each word."""
    rng = random.Random(seed)
    base = Fugue("S#1", maximal)
    base_ops = type_text(base, base_text)
    # Some tombstones in the base text too, around the gap.
    if len(base_text) > 2:
        base_ops.append(base.delete_local(0))
        gap = min(gap, len(base.text()))
    writers = []
    run_ops = []
    for i, (word, direction) in enumerate(zip(words, directions)):
        d = Fugue(f"{'WXYZ'[i]}#1", maximal)
        apply_all(d, base_ops)
        if direction == "forwards":
            ops = [d.insert_local(gap + k, ch) for k, ch in enumerate(word)]
        else:
            ops = [d.insert_local(gap, ch) for ch in reversed(word)]
        writers.append(d)
        run_ops.append(ops)
    texts = set()
    for _ in range(20):
        d = Fugue("M#1", maximal)
        apply_all(d, base_ops)
        pending = [op for ops in run_ops for op in ops]
        rng.shuffle(pending)
        while pending:
            op = next(op for op in pending if d.can_apply(op))
            d.apply(op)
            pending.remove(op)
        texts.add(d.text())
    return texts, base.text()


@BOTH
@pytest.mark.parametrize("directions", list(itertools.product(["forwards", "backwards"], repeat=2)))
def test_two_isolated_runs_in_the_same_gap_stay_in_one_piece(maximal, directions):
    texts, base = isolated_runs(maximal, ["dog", "cat"], directions)
    assert len(texts) == 1  # every delivery order agrees
    (text,) = texts
    assert text in ("dogcat", "catdog")


@BOTH
@pytest.mark.parametrize("seed", range(40))
def test_isolated_runs_stay_in_one_piece_in_any_gap(maximal, seed):
    rng = random.Random(seed)
    k = rng.choice([2, 3])
    words = ["".join(rng.choice("abcdefgh") for _ in range(rng.randint(1, 5))) for _ in range(k)]
    directions = [rng.choice(["forwards", "backwards"]) for _ in range(k)]
    base_text = "".join(rng.choice("XYZ") for _ in range(rng.randint(0, 6)))
    gap = rng.randint(0, len(base_text))
    texts, base = isolated_runs(maximal, words, directions, base_text, gap, seed)
    assert len(texts) == 1
    (text,) = texts
    # The base text is still there in order, and each word is one block in
    # the gap: the result is base[:gap] + some order of the words + base[gap:].
    effective_gap = min(gap, len(base))
    middle = text[effective_gap:len(text) - (len(base) - effective_gap)]
    assert text[:effective_gap] == base[:effective_gap]
    assert text[len(text) - (len(base) - effective_gap):] == base[effective_gap:]
    assert middle in {"".join(p) for p in itertools.permutations(words)}


def test_the_backwards_case_that_rga_mixes_up():
    # RGA gives "xayb" for this (tests/test_interleaving.py).
    texts, _ = isolated_runs(True, ["ab", "xy"], ["backwards", "backwards"])
    assert texts <= {"abxy", "xyab"} and len(texts) == 1


# ---- convergence in any delivery order -------------------------------------------------


def random_history(seed, maximal, replicas=3, steps=60):
    """Replicas type, delete and pass ops to each other at random.

    Passing ops here is *partial*: a replica gets a random handful of the
    ops another has, whichever of them it can apply, not everything in
    order. That's weaker than the causal delivery the paper assumes, and
    closer to what causal.py guarantees (what an op refers to is here).
    """
    rng = random.Random(seed)
    docs = [Fugue(f"{name}#1", maximal) for name in "ABC"[:replicas]]
    logs = [[] for _ in docs]
    all_ops = []
    for _ in range(steps):
        i = rng.randrange(len(docs))
        doc = docs[i]
        roll = rng.random()
        if roll < 0.5 or len(doc) == 0:
            index = rng.randint(0, len(doc))
            before = doc.text()
            ch = rng.choice("abcdefgh")
            op = doc.insert_local(index, ch)
            assert doc.text() == before[:index] + ch + before[index:]
        elif roll < 0.7:
            op = doc.delete_local(rng.randrange(len(doc)))
        else:
            j = rng.randrange(len(docs))
            offered = [op for op in logs[j] if op not in logs[i]]
            for op in rng.sample(offered, k=min(len(offered), rng.randint(1, 4))):
                if docs[i].can_apply(op):
                    before = [n.id for n in docs[i].nodes]
                    docs[i].apply(op)
                    logs[i].append(op)
                    # Nothing that was there before moved relative to anything else.
                    assert is_subsequence(before, [n.id for n in docs[i].nodes])
            continue
        logs[i].append(op)
        all_ops.append(op)
    return docs, logs, all_ops


@BOTH
@pytest.mark.parametrize("seed", range(150))
def test_random_histories_converge_and_lose_nothing(maximal, seed):
    docs, logs, all_ops = random_history(seed, maximal)
    rng = random.Random(seed)
    for doc, log in zip(docs, logs):
        pending = [op for op in all_ops if op not in log]
        while pending:
            ready = [op for op in pending if doc.can_apply(op)]
            assert ready, "delivery is stuck"
            op = rng.choice(ready)
            before = [n.id for n in doc.nodes]
            doc.apply(op)
            assert is_subsequence(before, [n.id for n in doc.nodes])
            pending.remove(op)
    states = [doc.structural_state() for doc in docs]
    assert states[0] == states[1] == states[2]
    check_nothing_lost(docs[0].state(), all_ops)

    fresh = Fugue("Z#1", maximal)
    pending = list(all_ops)
    rng.shuffle(pending)
    while pending:
        op = next(op for op in pending if fresh.can_apply(op))
        fresh.apply(op)
        pending.remove(op)
    assert fresh.structural_state() == states[0]


# ---- waiting for what an op refers to -----------------------------------------------


def test_an_insert_waits_for_its_right_origin_even_with_its_parent_here():
    # From the crossed-origins history: V's "2" is a right child of p with
    # right origin r. With p here but not r, it has to wait.
    base = Fugue("S#1")
    q = base.insert_local(0, "q")
    p_doc, r_doc = Fugue("P#1"), Fugue("R#1")
    apply_all(p_doc, [q])
    apply_all(r_doc, [q])
    p = p_doc.insert_local(0, "p")
    r = r_doc.insert_local(0, "r")
    v = Fugue("V#1")
    apply_all(v, [q, p, r])
    two = v.insert_local(1, "2")
    assert (two["parent"], two["right_origin"]) == (p["id"], r["id"])

    d = Fugue("D#1")
    apply_all(d, [q, p])
    assert not d.can_apply(two)
    with pytest.raises(MissingDependency):
        d.apply(two)
    apply_all(d, [r])
    assert d.can_apply(two)


def test_an_insert_waits_for_everything_it_refers_to():
    base = Fugue("S#1")
    q = base.insert_local(0, "q")
    a, b = Fugue("A#1"), Fugue("B#1")
    apply_all(a, [q])
    apply_all(b, [q])
    p = a.insert_local(0, "p")  # left child of q
    apply_all(b, [p])
    r = b.insert_local(0, "r")  # after start, before p: left child of p
    # Insert right after the start on a third replica that has q and p:
    c = Fugue("C#1")
    apply_all(c, [q, p, r])
    assert c.text() == "rpq"
    x = c.insert_local(1, "x")  # after r: r has no right children, so right child of r, right origin p
    assert (x["parent"], x["right_origin"]) == (r["id"], p["id"])
    d = Fugue("D#1")
    apply_all(d, [q])
    assert not d.can_apply(x)  # neither r nor p
    apply_all(d, [p])
    assert not d.can_apply(x)  # p is here, but not r
    apply_all(d, [r])
    assert d.can_apply(x)
    with pytest.raises(MissingDependency):
        Fugue("E#1").apply(x)


def test_applying_the_same_op_twice_changes_nothing():
    d = Fugue("A#1")
    ops = type_text(d, "ab")
    before = d.structural_state()
    apply_all(d, ops)
    assert d.structural_state() == before


@pytest.mark.parametrize("field, value", [
    ("char", "w"), ("side", "L"), ("right_origin", None), ("parent", None),
])
def test_a_conflicting_duplicate_is_refused_and_changes_nothing(field, value):
    d = Fugue("A#1")
    d.insert_local(0, "z")
    d.insert_local(0, "x")  # left child of z
    y = d.insert_local(1, "y")  # right child of x, right origin z
    assert d.text() == "xyz" and y["side"] == "R" and y["right_origin"] is not None
    before = d.structural_state()
    fake = {**y, field: value}
    if field == "side":
        fake["right_origin"] = fake["parent"]  # a valid left child, just a different one
    validate_op(fake)  # well-formed: only the duplicate check can catch it
    assert fake != y
    with pytest.raises(ValueError):
        d.apply(fake)
    assert d.structural_state() == before


@pytest.mark.parametrize("bad", [
    None, {}, {"kind": "move"},
    {"kind": "insert", "id": [1, "A#1"], "parent": None, "side": "R", "char": "x"},  # no right_origin
    {"kind": "insert", "id": [1, "A#1"], "parent": None, "side": "L", "right_origin": None, "char": "x"},
    {"kind": "insert", "id": [2, "A#1"], "parent": [1, "A#1"], "side": "L", "right_origin": None, "char": "x"},
    {"kind": "insert", "id": [2, "A#1"], "parent": [2, "B#1"], "side": "R", "right_origin": None, "char": "x"},
    {"kind": "insert", "id": [2, "A#1"], "parent": None, "side": "R", "right_origin": [5, "B#1"], "char": "x"},
    {"kind": "insert", "id": [1, "A#1"], "parent": None, "side": "up", "right_origin": None, "char": "x"},
    {"kind": "insert", "id": [1, "A#1"], "parent": None, "side": "R", "right_origin": None, "char": "xy"},
    {"kind": "insert", "id": [1, "A#1"], "parent": None, "side": "R", "right_origin": None, "char": "\ud800"},
    {"kind": "insert", "id": [1, "A#1"], "parent": None, "side": "R", "right_origin": None, "char": "x", "extra": 1},
    {"kind": "delete"},
    {"kind": "delete", "target": None},
    {"kind": []},
    {"kind": {}},
    # a right child whose right origin is its own parent
    {"kind": "insert", "id": [3, "A#1"], "parent": [2, "A#1"], "side": "R", "right_origin": [2, "A#1"], "char": "x"},
])
def test_malformed_ops_are_rejected(bad):
    with pytest.raises(ValueError):
        validate_op(bad)


def test_a_right_child_whose_right_origin_is_before_its_parent_is_refused():
    # a then b typed; nobody typing after b could see a as "what comes next".
    d = Fugue("A#1")
    a, b = type_text(d, "ab")
    before = d.structural_state()
    bad = {"kind": "insert", "id": [3, "X#1"], "parent": b["id"], "side": "R",
           "right_origin": a["id"], "char": "x"}
    validate_op(bad)  # well-formed on its own; only the document shows it's impossible
    with pytest.raises(ValueError):
        d.apply(bad)
    assert d.structural_state() == before


def test_rga_ops_are_not_fugue_ops():
    from rga import RGA
    op = RGA("A#1").insert_local(0, "x")
    with pytest.raises(ValueError):
        validate_op(op)
