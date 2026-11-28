"""The comparison from scenarios.py, pinned: same scenarios, real processes,
RGA vs FugueMax vs last-writer-wins.

What's pinned is the verdict for each piece of typed text (kept, mixed up,
lost) and that every replica agrees, not the exact final text, which
depends on IDs (e.g. whose word goes first).
"""

import pytest

import scenarios


@pytest.fixture(scope="module")
def results():
    return {(title, algorithm): (agree, verdicts)
            for title, algorithm, final, agree, verdicts in scenarios.run_all()}


def test_every_algorithm_always_ends_with_every_replica_agreeing(results):
    assert all(agree for agree, _ in results.values())


def test_fuguemax_keeps_every_piece_as_typed(results):
    for (title, algorithm), (_, verdicts) in results.items():
        if algorithm == "fuguemax":
            assert set(verdicts.values()) == {"kept"}, title


def test_rga_mixes_up_backwards_typing_but_nothing_else(results):
    for (title, algorithm), (_, verdicts) in results.items():
        if algorithm == "rga":
            expected = "mixed up" if "backwards" in title else "kept"
            assert set(verdicts.values()) == {expected}, title


def test_last_writer_wins_loses_one_side_whenever_both_edit(results):
    for (title, algorithm), (_, verdicts) in results.items():
        if algorithm == "lww":
            if len(verdicts) == 2:  # two people edited concurrently
                assert sorted(verdicts.values()) == ["kept", "lost"], title
            else:
                assert set(verdicts.values()) == {"kept"}, title


def test_nothing_is_lost_in_a_crash_whichever_algorithm(results):
    for (title, algorithm), (_, verdicts) in results.items():
        if title.startswith("Crash"):
            assert verdicts == {"A typed": "kept"}, algorithm
