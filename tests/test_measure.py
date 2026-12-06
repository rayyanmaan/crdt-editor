"""measure.py: the harness is tested too.

A harness that always says "OK" would make every measurement worthless. So
first, runs that are broken on purpose (an op missing everywhere, a delete
not applied, a damaged structure, an op left waiting) must fail its check.
Then a small real run on 5 replicas with a partition and a crash must pass,
and a few fault cases specific to 5 replicas.
"""

import argparse
import copy
import csv
import json
import sys

import pytest

import measure
from causal import CausalText
from cluster import wait_until


# ---- the check catches broken runs ------------------------------------------------------

def fake_run():
    """Three replicas that each got every op, as get_state(full=True) would
    report them, plus the manifest (the ops that got a success reply)."""
    a, b = CausalText("A#1"), CausalText("B#1")
    manifest = []
    for i, ch in enumerate("hello"):
        manifest.append(a.insert(i, ch))
    manifest.append(a.delete(0))
    for e in manifest:
        b.receive(e)
    manifest.append(b.insert(0, "J"))
    a.receive(manifest[-1])
    c = CausalText("C#1")
    for e in manifest:
        c.receive(e)
    states = []
    for rid, r in zip("ABC", (a, b, c)):
        state = {"id": rid, "text": r.summary(), "text_structure": r.doc.structural_state()}
        states.append(json.loads(json.dumps(state)))  # as it arrives over the wire
    return manifest, states


def test_a_correct_run_passes():
    manifest, states = fake_run()
    assert measure.verify(manifest, states, "rga") == []
    assert measure.verify(manifest, states, "rga", expected_text="Jello") == []


def test_an_op_missing_everywhere_fails():
    # Every replica agrees, but one accepted insert is gone from all of them.
    manifest, states = fake_run()
    lost = manifest[2]["op"]["id"]
    for s in states:
        s["text_structure"] = [row for row in s["text_structure"] if row[0] != lost]
    assert any("accepted inserts missing" in p for p in measure.verify(manifest, states, "rga"))


def test_an_accepted_op_the_replicas_never_counted_fails():
    manifest, states = fake_run()
    extra = {"origin": "A#1", "seq": 7, "op": {"kind": "delete", "target": manifest[1]["op"]["id"]}}
    assert any("manifest says" in p for p in measure.verify(manifest + [extra], states, "rga"))


def test_a_delete_that_was_not_applied_fails():
    manifest, states = fake_run()
    target = manifest[5]["op"]["target"]
    for s in states:
        for row in s["text_structure"]:
            if row[0] == target:
                row[-1] = False
    assert any("deletes not applied" in p for p in measure.verify(manifest, states, "rga"))


def test_a_damaged_structure_on_one_replica_fails():
    manifest, states = fake_run()
    states[2]["text_structure"][1][1] = [99, "Z#1"]  # says it was typed after something else
    assert any("structure differs" in p for p in measure.verify(manifest, states, "rga"))


def test_an_op_left_waiting_fails():
    manifest, states = fake_run()
    states[1]["text"]["buffered"] = ["A#1:9"]
    assert any("waiting in the buffer" in p for p in measure.verify(manifest, states, "rga"))


def test_wrong_final_text_fails_a_trace_run():
    manifest, states = fake_run()
    assert any("trace's final text" in p for p in measure.verify(manifest, states, "rga", expected_text="Hello"))


def test_a_rejected_origin_fails():
    manifest, states = fake_run()
    states[0]["text"]["rejected"] = {"B#1": "conflicting duplicate"}
    assert any("rejected" in p for p in measure.verify(manifest, states, "rga"))


def test_the_same_mistake_on_every_replica_still_fails():
    # Every replica agrees with every other, so comparing them finds
    # nothing. Only the harness's own replay of the accepted ops can tell.
    for damage in ("char", "after", "wrongly deleted", "extra character"):
        manifest, states = fake_run()
        for s in states:
            rows = s["text_structure"]
            if damage == "char":
                rows[2][2] = "?"
            elif damage == "after":
                rows[2][1] = rows[0][0]
            elif damage == "wrongly deleted":
                rows[3][-1] = True
            else:
                rows.append([[50, "Q#1"], None, "q", False])
        assert measure.verify(manifest, states, "rga"), damage


def test_text_that_does_not_match_the_structure_fails_even_on_every_replica():
    manifest, states = fake_run()
    for s in states:
        s["text"]["text"] = ""
    assert any("own structure" in p for p in measure.verify(manifest, states, "rga"))


def test_after_a_lost_reply_extra_ops_are_allowed_but_accepted_ones_are_still_checked():
    # A reply that never came: the replicas may hold an op the harness
    # doesn't know about. That's not a failure, but every op it does know
    # about must still be there, exactly as accepted.
    manifest, states = fake_run()
    unknown_reply = manifest.pop()  # B's "J": accepted, but its reply was lost
    assert measure.verify(manifest, states, "rga") != []  # the strict check can't explain the J
    assert measure.verify(manifest, states, "rga", strict=False) == []
    for s in states:
        s["text_structure"][2][2] = "?"
    assert measure.verify(manifest, states, "rga", strict=False) != []
    assert unknown_reply["origin"] == "B#1"


def test_a_run_that_breaks_is_saved_as_a_failure_and_the_next_one_still_runs(monkeypatch, tmp_path):
    calls = []

    def flaky(args, seed):
        calls.append(seed)
        if len(calls) == 1:
            raise RuntimeError("restart timed out")
        return {"ok": True, "problems": [], "seed": seed, "convergence_s": 1.0, "events_s": {},
                "accepted_ops": 1, "trace_ops": 0, "bot_ops": 1, "traffic": {}, "load_seconds": 1.0,
                "replicas": {"A": {"max_rss_bytes": 1}}, "proxy_lag_ms": {"max": 0}}

    monkeypatch.setattr(measure, "run_once", flaky)
    monkeypatch.setattr(measure, "ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["measure.py", "--repeat", "2", "--label", "t"])
    with pytest.raises(SystemExit) as stop:
        measure.main()
    assert stop.value.code == 1 and calls == [1, 2]
    saved = json.load(open(tmp_path / "results" / "measure-t.json"))["runs"]
    assert saved[0]["ok"] is False and "restart timed out" in saved[0]["problems"][0]
    assert saved[1]["ok"] is True


def test_algorithms_take_turns_with_the_same_seeds(tmp_path, monkeypatch):
    calls = []

    def fake(args, seed):
        calls.append((args.text, seed))
        return {"ok": True, "problems": [], "seed": seed, "convergence_s": 1.0, "events_s": {},
                "accepted_ops": 1, "trace_ops": 0, "bot_ops": 1, "traffic": {}, "load_seconds": 1.0,
                "replicas": {"A": {"max_rss_bytes": 1}}, "proxy_lag_ms": {"max": 0}}

    monkeypatch.setattr(measure, "run_once", fake)
    monkeypatch.setattr(measure, "ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["measure.py", "--text", "rga,fuguemax", "--repeat", "2",
                                      "--seed", "5", "--label", "t"])
    with pytest.raises(SystemExit) as stop:
        measure.main()
    assert stop.value.code == 0
    assert calls == [("rga", 5), ("fuguemax", 5), ("rga", 6), ("fuguemax", 6)]
    rows = list(csv.DictReader(open(tmp_path / "results" / "measure-t.csv")))
    assert [r["text"] for r in rows] == ["rga", "fuguemax", "rga", "fuguemax"]
    saved = json.load(open(tmp_path / "results" / "measure-t.json"))["runs"]
    assert [r["text"] for r in saved] == ["rga", "fuguemax", "rga", "fuguemax"]


def test_the_power_state_is_recorded_with_every_result():
    env = measure.environment()
    assert "power" in env
    if sys.platform == "darwin":
        assert env["power"]["source"] in ("battery", "mains", None)
        assert env["power"]["low_power_mode"] in (True, False, None)

def test_an_unknown_algorithm_is_refused(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["measure.py", "--text", "rga,nope"])
    with pytest.raises(SystemExit) as stop:
        measure.main()
    assert "--text" in str(stop.value.code)


def test_the_light_check_agrees_on_what_counts_as_converged():
    manifest, _ = fake_run()
    wanted = measure.counts_by_origin(manifest)
    done = {"have": dict(wanted), "applied": dict(wanted), "buffered": 0, "rejected": 0}
    assert measure.converged([done, copy.deepcopy(done)], wanted)
    more = {**done, "have": {**wanted, "Z#1": 1}, "applied": {**wanted, "Z#1": 1}}
    assert measure.converged([more, copy.deepcopy(more)], wanted, strict=False)  # extra ops, all alike
    assert not measure.converged([more, done], wanted, strict=False)  # but they must all match
    for change in ({"buffered": 1}, {"rejected": 1}, {"applied": {**wanted, "A#1": 1}},
                   {"have": {**wanted, "Z#1": 1}, "applied": {**wanted, "Z#1": 1}}):
        assert not measure.converged([done, {**done, **change}], wanted), change


# ---- real runs on 5 replicas ------------------------------------------------------------

def trace_is_here():
    import os
    import traces
    return os.path.exists(traces.path_of("friendsforever_flat"))


# The trace isn't in the repo (it's fetched with `python traces.py fetch`),
# so on a fresh clone these runs are skipped rather than failed.
needs_trace = pytest.mark.skipif(not trace_is_here(), reason="run `python traces.py fetch friendsforever_flat` first")


# Away from measure.py's own default (9501), so a test can't fault a real
# measurement running at the same time.
TEST_PORT = 9601


def small_run(**overrides):
    args = argparse.Namespace(
        text="rga", replicas=5, workload="trace+bots", trace="friendsforever_flat", txns=1500,
        trace_rate=1500, bot_rate=10, seconds=4, no_faults=False, timeout=120, base_port=TEST_PORT,
        trace_copies=1,
    )
    for k, v in overrides.items():
        setattr(args, k, v)
    return measure.run_once(args, seed=7)


@needs_trace
@pytest.mark.parametrize("text", ["rga", "fuguemax"])
def test_a_small_measured_run_with_a_partition_and_a_crash_passes(text):
    r = small_run(text=text)
    assert r["ok"], r["problems"]
    assert r["faults"] == {"partition": [["A", "B"], ["C", "D", "E"]], "crashed": "D"}
    assert r["trace_ops"] == 1500 and r["bot_ops"] > 0
    assert r["convergence_s"] is not None and r["events_s"]["restart_to_ready_s"] > 0
    assert r["strict_check"] and r["lost_replies"] == 0
    assert r["events_s"]["victim_before_crash"]["max_rss_bytes"] > 0
    # The proxy really carried (and the partition really dropped) text ops.
    assert r["traffic"]["ops"]["forwarded"][1] > 0 and r["traffic"]["ops"]["dropped"][0] > 0
    assert set(r["replicas"]) == set("ABCDE")
    assert all(x["rss_bytes"] > 0 and x["max_rss_bytes"] >= x["rss_bytes"] / 2 for x in r["replicas"].values())
    assert r["trace_sha256"].startswith("a385143a")


@needs_trace
def test_a_trace_only_run_ends_with_the_traces_own_text():
    r = small_run(workload="trace", txns=800)
    assert r["ok"], r["problems"]  # verify() compared the text with the trace's
    assert r["bot_ops"] == 0


def test_a_bots_only_run_passes():
    r = small_run(workload="bots", seconds=3)
    assert r["ok"], r["problems"]
    assert r["trace_ops"] == 0 and r["accepted_ops"] > 0


@pytest.fixture
def five():
    system = measure.System("rga", 5, TEST_PORT)
    try:
        system.ready()
        yield system
    finally:
        system.stop()


def texts(system):
    return {rid: system.conns[rid].ask({"type": "get_state"})["text"]["text"] for rid in system.ids}


def test_a_one_way_cut_is_repaired_through_the_other_replicas(five):
    # A can't send to C at all, but C still gets A's edit, via B, D or E.
    five.tell({"type": "link", "from": "A", "to": "C", "settings": {"cut": True}})
    five.conns["A"].ask({"type": "insert", "index": 0, "text": "via others"})
    wait_until(lambda: set(texts(five).values()) == {"via others"}, timeout=15)


def test_a_lost_last_edit_arrives_with_no_further_edits(five):
    # Everything A sends is lost while it types its last edit. Nothing is
    # typed after, so only the once-a-second version vectors can notice.
    for peer in "BCDE":
        five.tell({"type": "link", "from": "A", "to": peer, "settings": {"drop": 1.0}})
    five.conns["A"].ask({"type": "insert", "index": 0, "text": "last"})

    def ops_dropped_to_everyone():
        links = five.tell({"type": "status"})["links"]
        return all(links[f"A>{p}"]["traffic"].get("ops", {}).get("dropped", [0])[0] > 0 for p in "BCDE")
    # Make sure it really was lost (the proxy dropped it, nobody has it)
    # before healing, so the test shows repair at work.
    wait_until(ops_dropped_to_everyone, timeout=10)
    assert all(texts(five)[r] == "" for r in "BCDE")
    five.tell({"type": "heal"})
    wait_until(lambda: set(texts(five).values()) == {"last"}, timeout=15)


def test_a_backlog_bigger_than_one_batch_reaches_a_replica_cut_off_from_its_author(five):
    # E is cut off while A makes 1,000 ops, then A is cut off and E rejoins:
    # E can only get them from B, C or D, in several batches of 200.
    five.tell({"type": "partition", "groups": [["E"], ["A", "B", "C", "D"]]})
    five.conns["A"].ask({"type": "insert", "index": 0, "text": "x" * 1000})
    wait_until(lambda: all(texts(five)[r] == "x" * 1000 for r in "BCD"), timeout=15)
    five.tell({"type": "partition", "groups": [["A"], ["B", "C", "D", "E"]]})
    wait_until(lambda: texts(five)["E"] == "x" * 1000, timeout=15)


@needs_trace
def test_several_copies_of_the_trace_go_to_different_replicas_as_different_authors():
    r = small_run(trace_copies=3, txns=400)
    assert r["ok"], r["problems"]
    assert r["strict_check"]  # checked against the harness's own replay of all three
    origins = {o for o in r["accepted_by_origin"] if o.startswith("trace#")}
    assert origins == {"trace#1", "trace#2", "trace#3"}
    assert r["trace_ops"] == 3 * r["accepted_by_origin"]["trace#1"]
    assert r["faults"]["crashed"] == "D"  # and no copy was fed into the replica that crashed
