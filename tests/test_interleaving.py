"""RGA's interleaving anomaly, reproduced (Kleppmann, Gomes et al., 2019).

Replicas converging isn't the same as the result being what people meant.
When two people type at the same spot at the same time, each person's text
should stay in one piece. RGA keeps it together when they type forwards, but
mixes the letters together when they type backwards (each new character
inserted before the last one, like holding the cursor still at the start).

Why: in RGA every character typed at the start goes "after the root", so a
backwards-typed word is a set of siblings, not a chain. Siblings are ordered
by ID, biggest first, and the two people's IDs alternate in size (each one's
Lamport numbers go 1, 2, 3...), so their letters alternate too. Typed
forwards, each word is a chain hanging off its first letter, and a chain is
always kept in one piece.

These tests pin that behaviour, so the comparison with FugueMax later is
against something real, not a claim.
"""

import pytest

from rga import RGA

from cluster import wait_until
from test_cluster_text import Edits, everyone_has, text_of
from test_network_faults import heal, net, partition  # noqa: F401 (net is a fixture)
from test_supervisor import run_py, run_py_replicas, run_py_text  # noqa: F401 (fixtures net needs)


def type_concurrently(word_a, word_b, backwards):
    """A types word_a while B types word_b at the same spot (the start),
    neither seeing the other's typing. Returns both replicas after they
    swap everything."""
    a, b = RGA("A#1"), RGA("B#1")
    ops = []
    for doc, word in ((a, word_a), (b, word_b)):
        if backwards:  # last letter first, each new one at position 0
            ops += [doc.insert_local(0, ch) for ch in reversed(word)]
        else:
            ops += [doc.insert_local(i, ch) for i, ch in enumerate(word)]
    for op in ops:
        a.apply(op)
        b.apply(op)
    return a, b


def test_smallest_case_two_letters_each_typed_backwards():
    # A: "b" = (1, A#1), then "a" = (2, A#1) in front of it.
    # B: "y" = (1, B#1), then "x" = (2, B#1) in front of it.
    # All four go after the root, so they're ordered by ID, biggest first:
    # (2,B) x, (2,A) a, (1,B) y, (1,A) b.
    a, b = type_concurrently("ab", "xy", backwards=True)
    assert a.text() == b.text() == "xayb"  # both replicas agree, on mixed-up text


def test_words_typed_backwards_get_mixed_together():
    a, b = type_concurrently("dog", "cat", backwards=True)
    assert a.text() == b.text() == "cdaotg"


def test_words_typed_forwards_stay_in_one_piece():
    a, b = type_concurrently("dog", "cat", backwards=False)
    assert a.text() == b.text() == "catdog"


def type_backwards_while_partitioned(net):  # noqa: F811
    """A types "ab" and B types "xy", both backwards, each cut off from
    everyone; then the network heals. Returns the edits."""
    # Every replica on its own, so A and B can't hear each other even through C.
    partition("A", "B", "C")
    edits = Edits()
    # One character per command, each at position 0: typing backwards.
    # ("ba" in one command would be typed forwards.)
    for ch in "ba":
        edits.record(net.type("A", 0, ch))
    for ch in "yx":
        edits.record(net.type("B", 0, ch))
    assert text_of(net, "A") == "ab" and text_of(net, "B") == "xy"

    heal()
    wait_until(lambda: everyone_has(net, edits))
    return edits


def test_backwards_typing_interleaves_on_real_replicas_too(net):  # noqa: F811
    """The same as the smallest case, on three processes, through the proxy."""
    type_backwards_while_partitioned(net)
    assert text_of(net, "C") == "xayb"


@pytest.mark.parametrize("run_py_text", ["fuguemax"])
def test_fuguemax_keeps_backwards_typing_apart_on_real_replicas(net):  # noqa: F811
    type_backwards_while_partitioned(net)
    assert text_of(net, "C") in ("abxy", "xyab")
    assert net.state("C")["text_algorithm"] == "fuguemax"
