"""Run the same scenarios on RGA, FugueMax and last-writer-wins, and compare.

Usage:  python scenarios.py

For each text algorithm, this starts a fresh run.py (three replica
processes and the fake network) on spare ports with its own temporary data
folder, plays each scenario through the same commands the dashboard sends,
heals the network, waits until the replicas have settled, and records what
every replica ended up with. Then it prints one table.

For each piece of text someone typed, the table says whether it was:
- kept: it's in the final text exactly as typed,
- mixed up: all its characters are there, but not together in order,
- lost: some of its characters aren't there at all.
And whether all three replicas ended up with the same text.

The point it makes: all three always agree, but only FugueMax keeps every
piece the way it was typed. RGA mixes backwards typing together, and
last-writer-wins throws one side's edits away.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

ROOT = os.path.dirname(os.path.abspath(__file__))
BASE_PORT = 9301  # supervisor on 9300, replicas 9301-9303, links 9311-9316
REPLICAS = ["A", "B", "C"]
ALGORITHMS = ["rga", "fuguemax", "lww"]


# ---- talking to run.py and the replicas ----------------------------------------------


def command(port, msg):
    with connect(f"ws://localhost:{port}", open_timeout=1) as ws:
        ws.send(json.dumps({"v": 1, **msg}))
        return json.loads(ws.recv(timeout=2))


def supervisor(msg):
    return command(BASE_PORT - 1, msg)


def replica(rid, msg):
    return command(BASE_PORT + REPLICAS.index(rid), msg)


def type_text(rid, index, text):
    reply = replica(rid, {"type": "insert", "index": index, "text": text})
    assert reply["type"] == "edited", reply
    return reply


def wait_until(check, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, TimeoutError, WebSocketException):
            pass  # not answering yet
        time.sleep(0.1)
    raise RuntimeError("timed out waiting for the replicas")


def settled():
    """Every replica answers, all peers are up, the texts match, and nothing
    is waiting in a buffer (for the CRDTs, their logs match too)."""
    states = [replica(rid, {"type": "get_state"}) for rid in REPLICAS]
    if any(p["status"] != "up" for s in states for p in s["peers"].values()):
        return False
    texts = [s["text"] for s in states]
    if len({t["text"] for t in texts}) != 1:
        return False
    if "have" in texts[0]:
        return all(not t["buffered"] and t["have"] == texts[0]["have"] for t in texts)
    return all(t["stamp"] == texts[0]["stamp"] for t in texts)


def settle():
    """Wait until settled, twice in a row a sync apart, so a late repair
    can't change the answer after we've read it."""
    wait_until(settled)
    time.sleep(1.5)
    wait_until(settled)


class RunPy:
    """run.py with one algorithm, fresh data, on spare ports."""

    def __init__(self, algorithm):
        self.algorithm = algorithm
        self.data = tempfile.mkdtemp(prefix="crdt-scenarios-")

    def __enter__(self):
        env = {**os.environ, "CRDT_BASE_PORT": str(BASE_PORT), "CRDT_DATA_DIR": self.data, "CRDT_REPLICAS": "3"}
        self.proc = subprocess.Popen(
            [sys.executable, "run.py", "--text", self.algorithm], cwd=ROOT, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            wait_until(settled)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        # SIGTERM, so run.py stops its replicas too.
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=10)
        shutil.rmtree(self.data, ignore_errors=True)


# ---- the scenarios -----------------------------------------------------------------
# Each one starts from an empty document with all links healed, does its
# edits, heals, and returns the pieces of text that were typed, by whom.


def partition_same_sentence():
    """The Oct 29 demo: A is cut off; A and B both edit the same sentence."""
    type_text("A", 0, "The cat sat.")
    settle()
    supervisor({"type": "partition", "groups": [["A"], ["B", "C"]]})
    type_text("A", 4, "black ")
    type_text("B", 4, "fat ")
    supervisor({"type": "heal"})
    return {"A typed": "black ", "B typed": "fat "}


def backwards_at_the_same_spot():
    """Everyone cut off; A types "ab" and B types "xy", both backwards
    (each new letter in front of the last), at the same spot."""
    supervisor({"type": "partition", "groups": [["A"], ["B"], ["C"]]})
    for ch in "ba":
        type_text("A", 0, ch)
    for ch in "yx":
        type_text("B", 0, ch)
    supervisor({"type": "heal"})
    return {"A typed": "ab", "B typed": "xy"}


def forwards_at_the_same_spot():
    """Everyone cut off; A types "dog" and B types "cat", normally, at the same spot."""
    supervisor({"type": "partition", "groups": [["A"], ["B"], ["C"]]})
    type_text("A", 0, "dog")
    type_text("B", 0, "cat")
    supervisor({"type": "heal"})
    return {"A typed": "dog", "B typed": "cat"}


def crash_after_typing_alone():
    """A is cut off, types, and is killed (kill -9) before anyone got it.
    It restarts from its own disk, then the network heals."""
    supervisor({"type": "partition", "groups": [["A"], ["B", "C"]]})
    type_text("A", 0, "saved")
    supervisor({"type": "kill", "replica": "A"})
    supervisor({"type": "start", "replica": "A"})
    wait_until(lambda: replica("A", {"type": "get_state"}))
    supervisor({"type": "heal"})
    return {"A typed": "saved"}


SCENARIOS = [
    ("Both edit one sentence while partitioned", partition_same_sentence),
    ("Both type backwards at the same spot", backwards_at_the_same_spot),
    ("Both type forwards at the same spot", forwards_at_the_same_spot),
    ("Crash right after typing alone", crash_after_typing_alone),
]


# ---- judging the result ------------------------------------------------------------


def judge(piece, final):
    if piece in final:
        return "kept"
    rest = iter(final)
    if all(ch in rest for ch in piece):
        return "mixed up"
    return "lost"


def run_all():
    results = []  # (scenario, algorithm, final text, all agree, {who: verdict})
    for algorithm in ALGORITHMS:
        for title, scenario in SCENARIOS:
            with RunPy(algorithm):
                pieces = scenario()
                settle()
                texts = [replica(rid, {"type": "get_state"})["text"]["text"] for rid in REPLICAS]
                final = texts[0]
                verdicts = {who: judge(piece, final) for who, piece in pieces.items()}
                results.append((title, algorithm, final, len(set(texts)) == 1, verdicts))
    return results


def table(results):
    names = {"rga": "RGA", "fuguemax": "FugueMax", "lww": "LWW"}
    lines = []
    for title, _ in SCENARIOS:
        lines.append(title)
        for t, algorithm, final, agree, verdicts in results:
            if t != title:
                continue
            what = ", ".join(f"{who}: {v}" for who, v in verdicts.items())
            lines.append(f"  {names[algorithm]:<9} {json.dumps(final):<26} "
                         f"{'all agree' if agree else 'DISAGREE'}   {what}")
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    print(table(run_all()))
