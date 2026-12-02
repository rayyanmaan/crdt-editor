"""The block list (blocks.py), and RGA/Fugue on top of it, checked against
the old one-list versions (reference_rga.py, reference_fugue.py).

The block list only changes how fast positions are found, never the order.
So the strongest check is a differential one: run the new and the old
version side by side on the same edits and the same delivery order, and
compare everything after every step: the ops they make, the text, the full
structure, clocks, lengths and errors. Tiny block sizes (1, 2, 3) make
blocks get cut all the time, at the start, middle and end.
"""

import random

import pytest

import reference_fugue
import reference_rga
from blocks import BlockList
from fugue import Fugue
from rga import RGA


# ---- the block list on its own, against a plain Python list ------------------------

class Item:
    __slots__ = ("name", "deleted", "block")

    def __init__(self, name, deleted=False):
        self.name, self.deleted, self.block = name, deleted, None


def check_against(blocks, plain):
    """Recount everything from scratch and compare with the plain list."""
    assert list(blocks) == plain
    assert len(blocks) == len(plain)
    visible = [x for x in plain if not x.deleted]
    assert blocks.visible_count() == len(visible)
    for k, x in enumerate(visible):
        assert blocks.visible_at(k) is x
    with pytest.raises(IndexError):
        blocks.visible_at(len(visible))
    for block in blocks.blocks:
        assert 1 <= len(block.items) <= 2 * blocks.size
        assert block.visible == sum(1 for x in block.items if not x.deleted)
        assert all(x.block is block for x in block.items)
    for i, x in enumerate(plain):
        assert blocks.next_after(x) is (plain[i + 1] if i + 1 < len(plain) else None)
        assert list(blocks.following(x)) == plain[i + 1:]
    places = [blocks.where(x) for x in plain]
    assert places == sorted(places)  # where() orders nodes like list positions


@pytest.mark.parametrize("size", [1, 2, 3, 256])
@pytest.mark.parametrize("seed", range(15))
def test_the_block_list_always_matches_a_plain_list(size, seed):
    rng = random.Random(seed)
    first = Item("root", deleted=True)
    blocks, plain = BlockList(first, size), [first]
    for n in range(120):
        roll = rng.random()
        if roll < 0.4:  # insert after something
            at = rng.randrange(len(plain))
            item = Item(n)
            blocks.insert_after(plain[at], item)
            plain.insert(at + 1, item)
        elif roll < 0.7 and len(plain) > 1:  # insert before something (never the root)
            at = rng.randrange(1, len(plain))
            item = Item(n)
            blocks.insert_before(plain[at], item)
            plain.insert(at, item)
        elif roll < 0.8:  # at the very start or end, where cutting is most likely to slip
            item = Item(n)
            if rng.random() < 0.5:
                blocks.insert_after(plain[0], item)
                plain.insert(1, item)
            else:
                blocks.insert_after(plain[-1], item)
                plain.append(item)
        else:  # delete something visible
            alive = [x for x in plain if not x.deleted]
            if alive:
                x = rng.choice(alive)
                x.deleted = True
                blocks.deleted(x)
        check_against(blocks, plain)


def test_a_block_size_below_one_is_refused():
    with pytest.raises(ValueError):
        BlockList(Item("root", deleted=True), 0)


# ---- RGA and Fugue: new against old, side by side -------------------------------------

ALGORITHMS = {
    "rga": (lambda name, size: RGA(name, block_size=size), lambda name: reference_rga.RGA(name)),
    "fuguemax": (lambda name, size: Fugue(name, maximal=True, block_size=size),
                 lambda name: reference_fugue.Fugue(name, maximal=True)),
    "fugue": (lambda name, size: Fugue(name, maximal=False, block_size=size),
              lambda name: reference_fugue.Fugue(name, maximal=False)),
}


class Twin:
    """One replica, twice: the new document and the old one."""

    def __init__(self, algorithm, name, size):
        make_new, make_old = ALGORITHMS[algorithm]
        self.new, self.old = make_new(name, size), make_old(name)

    def same(self):
        new, old = self.new, self.old
        assert new.text() == old.text()
        assert new.structural_state() == old.structural_state()
        assert new.state() == old.state()
        assert new.clock == old.clock
        assert len(new) == len(new.text()) == len(old.text())
        assert new.tombstones() == old.tombstones()
        assert list(new.nodes)[0].id == list(old.nodes)[0].id  # the root stays first

    def local(self, kind, index, char="x"):
        """The same command on both. Same op, or the same kind of error."""
        results = []
        for doc in (self.new, self.old):
            try:
                results.append(doc.insert_local(index, char) if kind == "insert" else doc.delete_local(index))
            except IndexError:
                results.append("IndexError")
        assert results[0] == results[1]
        return results[0]

    def can_apply(self, op):
        answer = self.new.can_apply(op)
        assert answer == self.old.can_apply(op)
        return answer

    def apply(self, op):
        self.new.apply(op)
        self.old.apply(op)


def play(algorithm, seed, size, replicas=3, steps=150, chars="abcxyz"):
    """Random typing on several replicas, ops delivered in a random order,
    sometimes twice. Compares new and old after every step."""
    rng = random.Random(seed)
    twins = [Twin(algorithm, f"{chr(65 + i)}#1", size) for i in range(replicas)]
    inbox = [[] for _ in twins]
    for _ in range(steps):
        i = rng.randrange(len(twins))
        t = twins[i]
        roll = rng.random()
        if roll < 0.55:
            # Mostly where people type: just after the last edit, or at the
            # start (backwards typing), sometimes anywhere, sometimes past the end.
            length = len(t.new)
            index = rng.choice([length, 0, rng.randint(0, length), length + 1])
            op = t.local("insert", index, rng.choice(chars))
        elif roll < 0.75:
            op = t.local("delete", rng.choice([0, len(t.new) - 1, rng.randint(0, len(t.new))]))
        else:
            # Deliver something that's ready, in a random order.
            ready = [op for op in inbox[i] if t.can_apply(op)]
            if ready:
                op = rng.choice(ready)
                inbox[i].remove(op)
                t.apply(op)
                if rng.random() < 0.2:
                    t.apply(op)  # a duplicate changes nothing
            op = "IndexError"  # nothing new to send
        if op != "IndexError":
            for j in range(len(twins)):
                if j != i:
                    inbox[j].append(op)
        t.same()
    # Then deliver everything and check every replica, new and old, agrees.
    for t, box in zip(twins, inbox):
        while box:
            ready = [op for op in box if t.can_apply(op)]
            assert ready, "an op can never be applied"
            op = rng.choice(ready)
            box.remove(op)
            t.apply(op)
            t.same()
    assert len({t.new.text() for t in twins}) == 1
    assert len({str(t.new.structural_state()) for t in twins}) == 1


@pytest.mark.parametrize("algorithm", ALGORITHMS)
@pytest.mark.parametrize("size", [1, 2, 3])
@pytest.mark.parametrize("seed", range(12))
def test_new_and_old_documents_agree_on_random_histories(algorithm, size, seed):
    play(algorithm, seed, size)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_new_and_old_agree_with_the_default_block_size_on_a_long_history(algorithm):
    play(algorithm, seed=99, size=256, replicas=2, steps=1500)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
@pytest.mark.parametrize("size", [1, 2, 3])
def test_the_awkward_shapes(algorithm, size):
    t = Twin(algorithm, "A#1", size)
    others = [Twin(algorithm, f"{name}#1", size) for name in "BCDE"]

    def everyone_gets(op):
        for o in others:
            o.apply(op)
            o.same()

    for i in range(20):  # a long chain: one deep subtree in Fugue
        everyone_gets(t.local("insert", i, "a"))
    for _ in range(20):  # backwards typing at the start
        everyone_gets(t.local("insert", 0, "b"))
    t.same()
    # Many replicas typing at the same spot at once: wide sibling sets,
    # with right origins in several places.
    concurrent = []
    for spot, o in zip([5, 5, 5, 30], others):
        concurrent += [o.local("insert", spot + k, ch) for k, ch in enumerate("xyz")]
    for op in concurrent:
        t.apply(op)
        t.same()
    # Delete everything: a document with many nodes and nothing visible.
    while len(t.new):
        t.local("delete", 0)
        t.same()
    assert t.new.text() == "" and t.new.tombstones() == len(list(t.new.nodes)) - 1
    # Typing into it again, at the start and the end: new characters whose
    # parents and right origins are all tombstones.
    t.local("insert", 0, "p")
    t.local("insert", 1, "q")
    t.local("insert", 0, "r")
    t.same()
    assert t.new.text() == "rpq"
    assert t.local("insert", 4, "z") == "IndexError"
    assert t.local("delete", 3) == "IndexError"


def error_of(doc, op):
    try:
        doc.apply(op)
    except Exception as e:  # the type's name: MissingDependency is a different class in each
        return type(e).__name__, str(e)
    return None


@pytest.mark.parametrize("algorithm", ALGORITHMS)
@pytest.mark.parametrize("size", [1, 2, 256])
def test_new_and_old_refuse_the_same_bad_ops_the_same_way(algorithm, size):
    t = Twin(algorithm, "A#1", size)
    ops = [t.local("insert", i, ch) for i, ch in enumerate("hello")]
    t.local("insert", 2, "y")
    t.local("delete", 0)
    first, last = ops[0], ops[-1]
    unknown = [99, "Z#1"]
    bad = [
        {**first, "char": "!"},                                  # one id, different content
        {"kind": "delete", "target": unknown},                   # deleting what isn't here
        {"kind": "nonsense"},
        {"kind": "insert", "id": [1, "A#1"]},                    # missing fields
    ]
    if algorithm == "rga":
        bad += [{"kind": "insert", "id": [100, "B#1"], "after": unknown, "char": "q"}]
    else:
        bad += [
            {"kind": "insert", "id": [100, "B#1"], "parent": unknown, "side": "R", "right_origin": None, "char": "q"},
            # a right child whose right origin comes before its parent: can't come from real typing
            {"kind": "insert", "id": [100, "B#1"], "parent": last["id"], "side": "R",
             "right_origin": first["id"], "char": "q"},
        ]
    for op in bad:
        found = error_of(t.new, op)
        assert found is not None and found == error_of(t.old, op), op
        t.same()  # a refused op changed nothing


@pytest.mark.parametrize("size", [1, 2, 256])
@pytest.mark.parametrize("seed", range(10))
def test_new_and_old_guess_the_same_way_with_the_buffer_off(size, seed):
    # The experiment with causal delivery turned off (RGA only): ops are
    # applied in whatever order they come, missing characters guessed.
    rng = random.Random(seed)
    a = RGA("A#1")
    ops = []
    for _ in range(40):
        if len(a) and rng.random() < 0.3:
            ops.append(a.delete_local(rng.randrange(len(a))))
        else:
            ops.append(a.insert_local(rng.randint(0, len(a)), "x"))
    t = Twin("rga", "B#1", size)
    for op in rng.sample(ops, len(ops)):
        t.new.guess(op)
        t.old.guess(op)
        t.same()
