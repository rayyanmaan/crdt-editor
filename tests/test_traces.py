"""Reading editing traces and turning them into CRDT ops (traces.py).

A wrong conversion could still converge perfectly (every replica agreeing on
the wrong text), so the converter is checked against an independent
plain-string replay after every patch, on hand-made traces with the awkward
cases the real one doesn't have (it's pure ASCII), and on the real trace.
"""

import gzip
import json
import os
import random
import shutil

import pytest

import traces
from causal import CausalText

ALGORITHMS = ["rga", "fuguemax"]


def make(*txns):
    return {"startContent": "", "endContent": "", "txns": [{"time": "t", "patches": list(t)} for t in txns]}


AWKWARD = {
    "typing and deleting": make([[0, 0, "hello"]], [[5, 0, " world"]], [[0, 1, ""]], [[0, 0, "H"]]),
    "emoji outside the basic plane": make([[0, 0, "a😀b"]], [[2, 0, "🎉"]], [[1, 1, ""]]),
    "combining marks count separately": make([[0, 0, "éx"]], [[1, 1, ""]], [[1, 0, "̀"]]),
    "replace: delete then insert at the same place": make([[0, 0, "the cat"]], [[4, 3, "dog"]]),
    "several patches in one txn, from the back": make([[0, 0, "abcdef"]], [[4, 1, "X"], [1, 2, ""]]),
    "same position again and again": make(*[[[0, 0, ch]] for ch in "54321"]),
    "delete everything, then type again": make([[0, 0, "abc"]], [[0, 3, ""]], [[0, 0, "z"]]),
    "empty txn": make([], [[0, 0, "x"]]),
}


def test_the_string_replay_does_what_the_patches_say():
    assert traces.replay_on_string(AWKWARD["typing and deleting"]) == "Hello world"
    assert traces.replay_on_string(AWKWARD["emoji outside the basic plane"]) == "a🎉b"
    assert traces.replay_on_string(AWKWARD["replace: delete then insert at the same place"]) == "the dog"
    assert traces.replay_on_string(AWKWARD["several patches in one txn, from the back"]) == "adXf"
    assert traces.replay_on_string(AWKWARD["same position again and again"]) == "12345"


@pytest.mark.parametrize("algorithm", ALGORITHMS)
@pytest.mark.parametrize("name", list(AWKWARD))
def test_conversion_matches_the_string_replay_after_every_patch(algorithm, name):
    data = AWKWARD[name]
    envelopes, final = traces.to_envelopes(data, algorithm, check_every=1)
    assert final == traces.replay_on_string(data)
    # One op per character inserted or deleted.
    expected_ops = sum(d + len(ins) for _, _, (pos, d, ins) in traces.patches(data))
    assert len(envelopes) == expected_ops
    assert [e["seq"] for e in envelopes] == list(range(1, len(envelopes) + 1))


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_converted_ops_rebuild_the_same_document_elsewhere(algorithm):
    """The converter's own ops are all another replica needs: delivered in a
    scrambled order (the causal buffer sorts it out), they give the text the
    string replay gives."""
    rng = random.Random(1)
    data = make(*[[[rng.randint(0, i), 0, rng.choice("abc")]] for i in range(300)],
                *[[[rng.randint(0, 200), 1, ""]] for _ in range(50)])
    envelopes, final = traces.to_envelopes(data, algorithm)
    other = CausalText("other#1", algorithm=algorithm)
    for e in rng.sample(envelopes, len(envelopes)):
        other.receive(e)
    assert not other.buffer
    assert other.text() == final == traces.replay_on_string(data)
    # And the same structure as a replica that got them in order.
    in_order = CausalText("third#1", algorithm=algorithm)
    for e in envelopes:
        in_order.receive(e)
    assert other.doc.structural_state() == in_order.doc.structural_state()


@pytest.mark.parametrize("bad, message", [
    ([], "needs startContent"),
    ({"startContent": "", "endContent": ""}, "needs startContent"),
    ({"startContent": 5, "endContent": "", "txns": []}, "must be text"),
    ({"startContent": "", "endContent": "", "txns": {}}, "must be a list"),
    ({"startContent": "", "endContent": "", "txns": [{"time": "t"}]}, "txn 0 needs"),
    ({"startContent": "", "endContent": "", "txns": [{"patches": [], "agent": 1}]}, "unexpected fields"),
    ({"startContent": "", "endContent": "", "txns": [{"patches": [[0, 0]]}]}, "txn 0 patch 0"),
    ({"startContent": "", "endContent": "", "txns": [{"patches": [[-1, 0, "x"]]}]}, "txn 0 patch 0"),
    ({"startContent": "", "endContent": "", "txns": [{"patches": [[0, True, "x"]]}]}, "txn 0 patch 0"),
    ({"startContent": "", "endContent": "", "txns": [{"patches": [], "time": 1}, {"patches": [[0, 0, "\ud800"]]}]},
     "txn 1 patch 0 inserts half"),
])
def test_malformed_traces_are_refused_with_where_the_problem_is(bad, message):
    with pytest.raises(traces.BadTrace, match=message):
        traces.check_trace(bad)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_a_patch_past_the_end_is_refused_not_clamped(algorithm):
    data = make([[0, 0, "ab"]], [[1, 5, ""]])
    with pytest.raises(traces.BadTrace, match="txn 1 patch 0"):
        traces.replay_on_string(data)
    with pytest.raises(traces.BadTrace, match="txn 1 patch 0"):
        traces.to_envelopes(data, algorithm)


def test_verify_reports_a_wrong_end_text_and_check_exits_with_an_error(monkeypatch):
    data = make([[0, 0, "abc"]])
    data["endContent"] = "abd"  # the trace claims a different final text
    problems = traces.verify(data, report=lambda *_: None)
    assert any("string replay" in p for p in problems)
    assert any("rga" in p for p in problems) and any("fuguemax" in p for p in problems)
    monkeypatch.setattr(traces, "load", lambda name: data)
    monkeypatch.setattr(traces.sys, "argv", ["traces.py", "check", "friendsforever_flat"])
    with pytest.raises(SystemExit) as stopped:
        traces.main()
    assert "FAILED" in str(stopped.value.code)


def test_verify_passes_a_correct_trace():
    data = make([[0, 0, "abc"]], [[1, 1, "X"]])
    data["endContent"] = "aXc"
    assert traces.verify(data, report=lambda *_: None) == []


@pytest.mark.parametrize("content", [b"not gzip at all", gzip.compress(b"{not json"), gzip.compress(b"[1, 2]")[:-5]])
def test_damaged_files_are_refused_clearly(tmp_path, content):
    path = tmp_path / "some.json.gz"
    path.write_bytes(content)
    with pytest.raises(traces.BadTrace):
        traces.load(str(path))


def test_a_plain_json_file_loads_too(tmp_path):
    path = tmp_path / "mine.json"
    path.write_text(json.dumps(make([[0, 0, "hi"]])))
    assert traces.replay_on_string(traces.load(str(path))) == "hi"


def test_replay_and_conversion_check_the_shape_themselves():
    bad = {"startContent": "", "endContent": "", "txns": [{"patches": [[0, -1, "x"]]}]}
    with pytest.raises(traces.BadTrace):
        traces.replay_on_string(bad)
    with pytest.raises(traces.BadTrace):
        traces.to_envelopes(bad, "rga")


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def read(self):
        return self.data


def test_fetch_saves_only_the_pinned_file(tmp_path, monkeypatch):
    monkeypatch.setattr(traces, "TRACE_DIR", str(tmp_path))
    monkeypatch.setitem(traces.TRACES, "tiny", {"url": "https://example.invalid/tiny.json.gz",
                                                "sha256": __import__("hashlib").sha256(b"right").hexdigest(),
                                                "bytes": 5, "licence": "", "credit": ""})
    monkeypatch.setattr(traces.urllib.request, "urlopen", lambda url, timeout: FakeResponse(b"wrong"))
    with pytest.raises(traces.BadTrace, match="expected"):
        traces.fetch("tiny")
    assert not os.path.exists(traces.path_of("tiny"))  # nothing written
    monkeypatch.setattr(traces.urllib.request, "urlopen", lambda url, timeout: FakeResponse(b"right"))
    assert open(traces.fetch("tiny"), "rb").read() == b"right"


def test_a_changed_file_is_refused(tmp_path):
    fake = tmp_path / "friendsforever_flat.json.gz"
    fake.write_bytes(gzip.compress(json.dumps(make([[0, 0, "x"]])).encode()))
    with pytest.raises(traces.BadTrace, match="pinned version"):
        traces.load(str(fake))


def test_the_conversion_check_notices_a_wrong_document():
    """If the CRDT text ever differs from the string replay, the converter
    says so, naming the patch (here the document is sabotaged)."""
    data = make([[0, 0, "abc"]], [[1, 0, "X"]])
    original = CausalText.insert

    def wrong_place(self, index, char):
        return original(self, 0, char)  # always types at the start

    CausalText.insert = wrong_place
    try:
        with pytest.raises(traces.BadTrace, match="txn 0 patch 0"):
            traces.to_envelopes(data, "rga", check_every=1)
    finally:
        CausalText.insert = original


# ---- the real trace (skipped if it hasn't been fetched) ----------------------------------


real = pytest.mark.skipif(not os.path.exists(traces.path_of("friendsforever_flat")),
                          reason="run: python traces.py fetch friendsforever_flat")


@real
def test_the_real_trace_is_the_pinned_one_and_replays_to_its_end_text():
    data = traces.load("friendsforever_flat")
    assert len(data["txns"]) == 26078
    assert traces.replay_on_string(data) == data["endContent"]


@real
@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_the_real_trace_converts_checked_after_every_patch_for_the_first_3000(algorithm):
    data = traces.load("friendsforever_flat")
    envelopes, final = traces.to_envelopes(data, algorithm, txns=3000, check_every=1)
    assert final == traces.replay_on_string(data, txns=3000)


@real
@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_the_whole_real_trace_converts_to_its_end_text(algorithm):
    """Checked every 500 patches here to keep the test suite quick; the
    authoritative check, after every single patch, is `python traces.py
    check friendsforever_flat` (results in results/trace-check.txt)."""
    data = traces.load("friendsforever_flat")
    envelopes, final = traces.to_envelopes(data, algorithm, check_every=500)
    assert final == data["endContent"]
    assert len(envelopes) == 26078  # 23,720 inserts + 2,358 deletes, one op each
