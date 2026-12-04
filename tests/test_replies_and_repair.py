"""What a replica says back to an edit, the light status call, and asking
for the next repair batch straight away.

Uses Replica objects directly, with no network: `send` is replaced by a
list that records what would have gone out.
"""

import pytest

from causal import CausalText
from config import REPAIR_BATCH
from replica import Replica


@pytest.fixture
def a():
    r = Replica("A")
    r.sent = []
    r.send = lambda peer, msg: r.sent.append((peer, msg))
    yield r
    r.storage.close()


def ops_from(sender, envelopes):
    return {"v": 1, "type": "ops", "from": sender, "inc": 1, "text_algorithm": "rga", "ops": envelopes}


def vectors_sent(r):
    return [(peer, msg["vv"]) for peer, msg in r.sent if msg["type"] == "vv"]


# ---- replies ---------------------------------------------------------------------

def test_an_edit_replies_with_its_ops_and_the_new_length_not_the_whole_state(a):
    reply = a.on_command({"type": "insert", "index": 0, "text": "hey"})
    assert reply["type"] == "edited" and reply["id"] == "A" and reply["length"] == 3
    assert [e["op"]["char"] for e in reply["ops"]] == list("hey")
    assert "text" not in reply and "set_state" not in reply  # nothing that grows with the document
    reply = a.on_command({"type": "delete", "index": "last", "count": 2})
    assert reply["type"] == "edited" and reply["length"] == 1 and len(reply["ops"]) == 2
    assert a.text.text() == "h"


def test_end_and_last_still_mean_the_current_end(a):
    a.on_command({"type": "insert", "index": 0, "text": "ab"})
    a.on_command({"type": "insert", "index": "end", "text": "c"})
    a.on_command({"type": "delete", "index": "last", "count": 1})
    a.on_command({"type": "insert", "index": "end", "text": "d"})
    assert a.text.text() == "abd"
    assert a.on_command({"type": "insert", "index": 4, "text": "x"})["type"] == "error"
    assert a.on_command({"type": "delete", "index": 2, "count": 2})["type"] == "error"


def test_status_is_small_and_agrees_with_the_full_state(a):
    a.on_command({"type": "insert", "index": 0, "text": "hello"})
    a.on_command({"type": "delete", "index": 0})
    a.on_command({"type": "increment", "amount": 2})
    status = a.on_command({"type": "get_status"})
    state = a.on_command({"type": "get_state"})
    assert status["type"] == "status" and status["length"] == len(state["text"]["text"]) == 4
    assert status["have"] == state["text"]["have"] and status["applied"] == state["text"]["applied"]
    assert status["logged"] == state["text"]["logged"] == 6
    assert status["buffered"] == len(state["text"]["buffered"]) == 0
    assert status["counter"] == state["counter"] == 2
    assert "text" not in status


def test_status_in_last_writer_wins_mode(monkeypatch, tmp_path):
    import replica as replica_module
    monkeypatch.setattr(replica_module, "TEXT_ALGORITHM", "lww")
    r = Replica("A")
    reply = r.on_command({"type": "insert", "index": 0, "text": "hi"})
    assert reply["type"] == "edited" and reply["length"] == 2 and "stamp" in reply
    status = r.on_command({"type": "get_status"})
    assert status["length"] == 2 and status["stamp"] == reply["stamp"] and "have" not in status
    r.storage.close()


# ---- asking again after a full batch --------------------------------------------------

def made_by_b(n):
    b = CausalText("B#1")
    return [b.insert(i, "x") for i in range(n)]


def test_a_full_batch_of_new_ops_asks_its_sender_for_more_at_once(a):
    ops = made_by_b(REPAIR_BATCH + 5)
    a.on_peer_message(ops_from("B", ops[:REPAIR_BATCH]))
    assert vectors_sent(a) == [("B", {"B#1": REPAIR_BATCH})]


def test_a_part_batch_means_the_sender_had_no_more_so_nothing_is_asked(a):
    a.on_peer_message(ops_from("B", made_by_b(3)))
    assert vectors_sent(a) == []


def test_a_full_batch_of_ops_we_already_have_does_not_ask_again(a):
    # Otherwise two replicas could swap the same ops back and forth forever.
    ops = made_by_b(REPAIR_BATCH)
    a.on_peer_message(ops_from("B", ops))
    a.sent.clear()
    a.on_peer_message(ops_from("C", ops))
    assert vectors_sent(a) == []


def test_asking_again_catches_up_a_big_backlog_without_waiting_for_sync_rounds(tmp_path):
    # Two replicas wired back to back: each one's sends go straight into the
    # other. No sync round runs, so only the immediate re-ask can carry on
    # past the first batch.
    b = Replica("B")
    for start in range(0, 2000, 500):
        b.on_command({"type": "insert", "index": "end", "text": "y" * 500})
    c = Replica("C")
    queue = []
    b.send = lambda peer, msg: queue.append((c, b.envelope(msg)))
    c.send = lambda peer, msg: queue.append((b, c.envelope(msg)))
    c.send_sync_round(peers=["B"])  # C's once-a-second vector: "I have nothing"
    queue.pop(0)  # its counter/set sync isn't what's being tested
    steps = 0
    while queue and steps < 100:
        target, msg = queue.pop(0)
        target.on_peer_message(msg)
        steps += 1
    assert steps == 21  # the vector, then 10 batches each followed by "more, please"
    assert c.text.text() == "y" * 2000
    assert c.text.version_vector() == b.text.version_vector()
    b.storage.close()
    c.storage.close()


def test_one_sync_round_works_out_the_vector_once_for_every_peer(a, monkeypatch):
    a.on_command({"type": "insert", "index": 0, "text": "x"})
    a.sent.clear()
    calls = []
    real = a.text.version_vector
    monkeypatch.setattr(a.text, "version_vector", lambda: calls.append(1) or real())
    a.send_sync_round()
    assert vectors_sent(a) == [("B", {a.slot: 1}), ("C", {a.slot: 1})]
    assert len(calls) == 1


def test_status_does_not_build_the_text(a, monkeypatch):
    a.on_command({"type": "insert", "index": 0, "text": "hello"})
    visible = a.text.doc.visible

    def no(*args):
        raise AssertionError("walked the document")
    monkeypatch.setattr(a.text.doc, "text", no)
    monkeypatch.setattr(a.text.doc, "visible", no)
    assert a.on_command({"type": "get_status"})["length"] == 5
    # An insert still walks the document to find its position (the block
    # index is a later step), but its reply doesn't build the text.
    monkeypatch.setattr(a.text.doc, "visible", visible)
    assert a.on_command({"type": "insert", "index": "end", "text": "!"})["length"] == 6


# ---- inject (test-only) ---------------------------------------------------------------

def test_inject_is_refused_unless_turned_on(a):
    reply = a.on_command({"type": "inject", "ops": made_by_b(1)})
    assert reply["type"] == "error" and "CRDT_INJECT" in reply["error"]
    assert a.text.text() == ""


def test_inject_saves_applies_and_passes_on_ops_made_elsewhere(a, monkeypatch, tmp_path):
    import json
    import replica as replica_module
    monkeypatch.setattr(replica_module, "ALLOW_INJECT", True)
    ops = made_by_b(5)
    reply = a.on_command({"type": "inject", "ops": ops[:3]})
    assert reply == {"type": "injected", "id": "A", "stored": 3, "applied": 3, "refused": [], "length": 3}
    # Saved to disk like ops from a peer, and sent on to every peer.
    with open(tmp_path / "unit-data" / "A" / "ops.log") as f:
        assert [json.loads(line) for line in f] == ops[:3]
    sent = [(peer, msg["ops"]) for peer, msg in a.sent if msg["type"] == "ops"]
    assert sent == [("B", ops[:3]), ("C", ops[:3])]
    # Again, overlapping: only the new ones count, and nothing is sent twice.
    a.sent.clear()
    reply = a.on_command({"type": "inject", "ops": ops[2:]})
    assert reply["stored"] == 2 and reply["applied"] == 2
    assert [m["ops"] for _, m in a.sent if m["type"] == "ops"] == [ops[3:], ops[3:]]
    # The ops keep their own origin: our own numbering is untouched.
    assert a.text.seq == 0 and a.text.version_vector() == {"B#1": 5}


def test_inject_reports_ops_it_could_not_take(a, monkeypatch):
    import replica as replica_module
    monkeypatch.setattr(replica_module, "ALLOW_INJECT", True)
    good = made_by_b(1)[0]
    clash = {**good, "seq": 2, "op": {**good["op"], "char": "!"}}  # same id, different character
    reply = a.on_command({"type": "inject", "ops": [good, clash]})
    assert reply["stored"] == 2 and reply["applied"] == 1 and len(reply["refused"]) == 1
    assert a.on_command({"type": "inject", "ops": []})["type"] == "error"
    assert a.on_command({"type": "inject", "ops": made_by_b(REPAIR_BATCH + 1)})["type"] == "error"


def test_messages_that_could_not_be_sent_are_counted(a):
    real = Replica.send
    a.send = lambda peer, msg: real(a, peer, msg)  # the real send again
    a.send_sync_round()  # no link is up in this test: nothing can go
    assert a.on_command({"type": "get_status"})["unsent"]["link_down"] == 4


def test_inject_reports_malformed_and_conflicting_envelopes(a, monkeypatch):
    import replica as replica_module
    monkeypatch.setattr(replica_module, "ALLOW_INJECT", True)
    good = made_by_b(1)[0]
    a.on_command({"type": "inject", "ops": [good]})
    other = {**good, "op": {**good["op"], "char": "!"}}  # B#1:1 again, different content
    reply = a.on_command({"type": "inject", "ops": [other, {"origin": "B#1"}]})
    assert reply["stored"] == 0
    assert any("conflicting duplicate" in r for r in reply["refused"])
    assert any("malformed" in r for r in reply["refused"])
    # And two different ops with one number in the same batch.
    fresh = made_by_b(2)[1]
    twin = {**fresh, "op": {**fresh["op"], "char": "?"}}
    reply = a.on_command({"type": "inject", "ops": [fresh, twin]})
    assert reply["stored"] == 1 and any("conflicting duplicate" in r for r in reply["refused"])


def test_a_paste_that_wakes_a_waiting_op_is_saved_whole(a, tmp_path):
    # A (made-up) op waits for the first character we're about to type,
    # and deletes it. Pasting "xy" must still save both characters with
    # numbers 1 and 2, and a restart must bring all of it back.
    import json
    early = {"origin": "B#1", "seq": 1, "op": {"kind": "delete", "target": [1, a.slot]}}
    a.on_peer_message(ops_from("B", [early]))
    reply = a.on_command({"type": "insert", "index": 0, "text": "xy"})
    assert reply["type"] == "edited" and [e["seq"] for e in reply["ops"]] == [1, 2]
    assert a.text.text() == "y"  # the waiting delete went in after the paste
    with open(tmp_path / "unit-data" / "A" / "ops.log") as f:
        saved = [json.loads(line) for line in f]
    assert [(e["origin"], e["seq"]) for e in saved] == [("B#1", 1), (a.slot, 1), (a.slot, 2)]
    a.storage.close()
    again = Replica("A")
    assert again.text.text() == "y" and again.text.summary()["buffered"] == []
    again.storage.close()
    a.storage.lock()  # so the fixture's close() has something to close


def test_inject_refuses_ops_under_the_replicas_own_name(a, monkeypatch):
    import replica as replica_module
    monkeypatch.setattr(replica_module, "ALLOW_INJECT", True)
    mine = {"origin": a.slot, "seq": 1, "op": {"kind": "insert", "id": [1, a.slot], "after": None, "char": "?"}}
    reply = a.on_command({"type": "inject", "ops": [mine]})
    assert reply["stored"] == 0 and any("own name" in r for r in reply["refused"])
    assert a.on_command({"type": "insert", "index": 0, "text": "x"})["ops"][0]["seq"] == 1
