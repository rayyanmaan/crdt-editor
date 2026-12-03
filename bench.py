"""Time the slow paths, layer by layer, before (and after) optimizing them.

Usage:  python bench.py --label before          (writes results/bench-before.csv and .json)
        python bench.py --label quick --max-n 4000
        python bench.py --only doc_                (just the workloads whose names start with doc_)
        python bench.py --only doc_,causal_        (several prefixes, comma-separated)

Each workload runs at N = 1,000, 2,000, 4,000, ... (doubling up to --max-n).
Once one size takes longer than --budget seconds, bigger sizes of that
workload are skipped and marked "too slow": that's a result too.

The layers are measured separately (see MEASURING.md):
- doc_*      the text CRDT on its own (rga.py / fugue.py), no network, no disk
- causal_*   the causal layer (causal.py): buffering, version vectors, repair
- command_*  a whole replica handling edit commands, including saving to disk
             with fsync and building the reply
- recover_*  a replica starting up and replaying its saved log
- catchup_*  real processes through run.py and the fake network: a replica
             that lost its disk catching up N ops from its peers

Times are wall-clock seconds for the whole workload (one run each; this is
for finding hot spots, not the headline numbers, which measure.py repeats).
The rate is work done per second, in the unit shown: character ops for most
workloads, sync rounds for causal_sync_round_work. The budget is checked
after a size finishes, so one size can run past it.
"""

import argparse
import csv
import json
import os
import platform
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
ALGORITHMS = ["rga", "fuguemax"]


def new_doc(algorithm, name="A#1"):
    from causal import DOCUMENTS
    return DOCUMENTS[algorithm](name)


# ---- the document on its own -----------------------------------------------------------


def doc_type_at_end(algorithm, n):
    d = new_doc(algorithm)
    for i in range(n):
        d.insert_local(i, "x")


def doc_type_at_random_places(algorithm, n):
    rng = random.Random(1)
    d = new_doc(algorithm)
    for i in range(n):
        d.insert_local(rng.randint(0, i), "x")


def doc_type_backwards(algorithm, n):
    d = new_doc(algorithm)
    for _ in range(n):
        d.insert_local(0, "x")


def doc_type_among_tombstones(algorithm, n):
    """Type n, delete 90% of it at random, then type n/10 more at random:
    a document that's mostly tombstones."""
    rng = random.Random(2)
    d = new_doc(algorithm)
    for i in range(n):
        d.insert_local(i, "x")
    for _ in range(n * 9 // 10):
        d.delete_local(rng.randrange(len(d)))
    for _ in range(n // 10):
        d.insert_local(rng.randint(0, len(d)), "y")


def doc_many_inserts_at_one_spot(algorithm, n):
    """n replicas each type one character at the start at the same time:
    n siblings of the root (a very wide tree)."""
    d = new_doc(algorithm)
    for i in range(n):
        name = f"R{i}#1"
        if algorithm == "rga":
            op = {"kind": "insert", "id": [1, name], "after": None, "char": "x"}
        else:
            op = {"kind": "insert", "id": [1, name], "parent": None, "side": "R",
                  "right_origin": None, "char": "x"}
        d.apply(op)


def doc_apply_remote_ops(algorithm, n):
    """Ops typed at random places on one replica, applied in order on another."""
    rng = random.Random(3)
    a = new_doc(algorithm, "A#1")
    ops = [a.insert_local(rng.randint(0, i), "x") for i in range(n)]
    b = new_doc(algorithm, "B#1")
    start = time.perf_counter()
    for op in ops:
        b.apply(op)
    return time.perf_counter() - start  # only the applying, not the typing


# ---- the causal layer --------------------------------------------------------------------


def causal_buffer_reversed(algorithm, n):
    """n ops from one replica arriving in exactly the wrong order: everything
    waits in the buffer until the very first op turns up."""
    from causal import CausalText
    a = CausalText("A#1", algorithm=algorithm)
    envelopes = [a.insert(i, "x") for i in range(n)]
    b = CausalText("B#1", algorithm=algorithm)
    start = time.perf_counter()
    for e in reversed(envelopes):
        b.receive(e)
    assert b.text() == a.text()
    return time.perf_counter() - start


def causal_sync_round_work(algorithm, n):
    """What one sync round costs a replica holding n ops from 100 origins:
    its version vector, and what it would send a peer that has nothing,
    done 100 times (about 100 seconds of syncing with one peer)."""
    from causal import CausalText
    from config import REPAIR_BATCH
    c = CausalText("Z#1", algorithm=algorithm)
    writers = [CausalText(f"W{k}#1", algorithm=algorithm) for k in range(100)]
    for i in range(n):
        w = writers[i % 100]
        c.receive(w.insert(0, "x"))
    start = time.perf_counter()
    for _ in range(100):
        c.version_vector()
        c.missing_for({}, REPAIR_BATCH)
    return time.perf_counter() - start


# ---- a whole replica, with the disk ------------------------------------------------------


class ReplicaInTempFolder:
    def __init__(self, algorithm):
        import replica as replica_module
        self.module = replica_module
        self.folder = tempfile.mkdtemp(prefix="crdt-bench-")
        self.saved = (replica_module.DATA_DIR, replica_module.TEXT_ALGORITHM)
        replica_module.DATA_DIR = self.folder
        replica_module.TEXT_ALGORITHM = algorithm

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.module.DATA_DIR, self.module.TEXT_ALGORITHM = self.saved
        shutil.rmtree(self.folder, ignore_errors=True)


def command_type_one_char_at_a_time(algorithm, n):
    """n separate one-character commands at the end, as the dashboard sends
    them: each one is saved with fsync and gets a short reply."""
    with ReplicaInTempFolder(algorithm) as t:
        r = t.module.Replica("A")
        for _ in range(n):
            reply = r.on_command({"type": "insert", "index": "end", "text": "x"})
        assert reply["type"] == "edited", reply
        r.storage.close()


def command_paste_in_one_go(algorithm, n):
    """The same n characters in commands of 1,000 (one fsync per command)."""
    from config import MAX_INSERT_CHARS
    with ReplicaInTempFolder(algorithm) as t:
        r = t.module.Replica("A")
        for start in range(0, n, MAX_INSERT_CHARS):
            k = min(MAX_INSERT_CHARS, n - start)
            assert r.on_command({"type": "insert", "index": "end", "text": "x" * k})["type"] == "edited"
        r.storage.close()


def recover_from_disk(algorithm, n):
    """A replica with n ops saved restarts and replays its log."""
    from config import MAX_INSERT_CHARS
    rng = random.Random(4)
    with ReplicaInTempFolder(algorithm) as t:
        r = t.module.Replica("A")
        for start in range(0, n, MAX_INSERT_CHARS):
            k = min(MAX_INSERT_CHARS, n - start)
            r.on_command({"type": "insert", "index": rng.randint(0, len(r.current_text())), "text": "x" * k})
        r.storage.close()
        begin = time.perf_counter()
        again = t.module.Replica("A")
        took = time.perf_counter() - begin
        assert again.text.text() == r.text.text()
        again.storage.close()
        return took


# ---- real processes ---------------------------------------------------------------------


BENCH_BASE_PORT = 9401  # supervisor 9400, replicas 9401-9403, links 9411-9416


def catchup_after_losing_its_disk(algorithm, n):
    """run.py with three replicas; A gets n ops (commands of 1,000), everyone
    has them; C is killed, its disk wiped, and restarted. Timed: from the
    restart until C has every op."""
    from websockets.sync.client import connect

    from config import MAX_INSERT_CHARS

    def cmd(port, msg):
        with connect(f"ws://localhost:{port}", open_timeout=2) as ws:
            ws.send(json.dumps({"v": 1, **msg}))
            return json.loads(ws.recv(timeout=10))

    def wait(check, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if check():
                    return
            except Exception:
                pass
            time.sleep(0.05)
        raise RuntimeError("timed out")

    sup, a, c = BENCH_BASE_PORT - 1, BENCH_BASE_PORT, BENCH_BASE_PORT + 2
    data = tempfile.mkdtemp(prefix="crdt-bench-net-")
    env = {**os.environ, "CRDT_BASE_PORT": str(BENCH_BASE_PORT), "CRDT_DATA_DIR": data, "CRDT_REPLICAS": "3"}
    proc = subprocess.Popen([sys.executable, "run.py", "--text", algorithm], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait(lambda: all(cmd(BENCH_BASE_PORT + i, {"type": "get_state"}) for i in range(3)), 20)
        for start in range(0, n, MAX_INSERT_CHARS):
            k = min(MAX_INSERT_CHARS, n - start)
            assert cmd(a, {"type": "insert", "index": "end", "text": "x" * k})["type"] == "edited"
        # Polled with the light status call, so the polling itself doesn't
        # rebuild C's whole text 20 times a second while it catches up.
        have = cmd(a, {"type": "get_status"})["have"]
        wait(lambda: cmd(c, {"type": "get_status"})["have"] == have, 600)
        cmd(sup, {"type": "kill", "replica": "C"})
        shutil.rmtree(os.path.join(data, "C"))
        begin = time.perf_counter()
        cmd(sup, {"type": "start", "replica": "C"})
        wait(lambda: cmd(c, {"type": "get_status"})["have"] == have, 600)
        return time.perf_counter() - begin
    finally:
        proc.send_signal(signal.SIGTERM)  # run.py stops its replicas too
        proc.wait(timeout=20)
        shutil.rmtree(data, ignore_errors=True)


# How much work each workload does at size n, and in what unit, so the
# rate column means what it says. Most do n character ops.
WORK = {
    "doc_type_among_tombstones": (lambda n: n + n * 9 // 10 + n // 10, "ops"),  # type, delete 90%, type 10%
    "causal_sync_round_work": (lambda n: 100, "rounds"),  # 100 rounds over n stored ops
}

WORKLOADS = [
    doc_type_at_end, doc_type_at_random_places, doc_type_backwards, doc_type_among_tombstones,
    doc_many_inserts_at_one_spot, doc_apply_remote_ops,
    causal_buffer_reversed, causal_sync_round_work,
    command_type_one_char_at_a_time, command_paste_in_one_go, recover_from_disk,
    catchup_after_losing_its_disk,
]


# ---- running and recording -----------------------------------------------------------


def environment():
    def run(args):
        try:
            return subprocess.run(args, capture_output=True, text=True, cwd=ROOT, timeout=10).stdout.strip()
        except Exception:
            return ""
    import websockets
    return {
        "commit": run(["git", "rev-parse", "--short", "HEAD"]),
        # Untracked files count too: a new bench.py not yet committed is a change.
        "uncommitted_changes": bool(run(["git", "status", "--porcelain"])),
        "python": platform.python_version(),
        "websockets": websockets.__version__,
        "os": platform.platform(),
        "cpu": run(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor(),
        "memory_bytes": run(["sysctl", "-n", "hw.memsize"]),
        "load_average_at_start": os.getloadavg(),
        "fsync": "on",
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", default="run", help="name for the results files")
    parser.add_argument("--max-n", type=int, default=32000)
    parser.add_argument("--budget", type=float, default=20.0, help="seconds; bigger sizes skipped after this")
    parser.add_argument("--only", default="", help="only workloads whose name starts with this (or any of these, comma-separated)")
    args = parser.parse_args()

    sizes = []
    n = 1000
    while n <= args.max_n:
        sizes.append(n)
        n *= 2

    env = environment()
    print(f"# {env['when']}  commit {env['commit']}{' (+ uncommitted changes)' if env['uncommitted_changes'] else ''}"
          f"  Python {env['python']}  load {tuple(round(x, 1) for x in env['load_average_at_start'])}")
    rows = []
    for workload in WORKLOADS:
        if not workload.__name__.startswith(tuple(args.only.split(","))):
            continue
        for algorithm in ALGORITHMS:
            too_slow = False
            for n in sizes:
                if too_slow:
                    rows.append({"workload": workload.__name__, "algorithm": algorithm, "n": n,
                                 "seconds": "", "work": "", "unit": "", "per_second": "",
                                 "note": "too slow, skipped"})
                    continue
                start = time.perf_counter()
                inner = workload(algorithm, n)
                seconds = inner if inner is not None else time.perf_counter() - start
                count, unit = WORK.get(workload.__name__, (lambda n: n, "ops"))
                work = count(n)
                rows.append({"workload": workload.__name__, "algorithm": algorithm, "n": n,
                             "seconds": round(seconds, 4), "work": work, "unit": unit,
                             "per_second": round(work / seconds) if seconds else "", "note": ""})
                print(f"{workload.__name__:<34} {algorithm:<9} n={n:<6} {seconds:9.3f} s  "
                      f"{work / seconds if seconds else 0:10.0f} {unit}/s", flush=True)
                too_slow = seconds > args.budget

    os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
    base = os.path.join(ROOT, "results", f"bench-{args.label}")
    with open(base + ".csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["workload", "algorithm", "n", "seconds", "work", "unit",
                                               "per_second", "note"])
        writer.writeheader()
        writer.writerows(rows)
    with open(base + ".json", "w") as f:
        json.dump({"environment": env, "sizes": sizes, "budget_seconds": args.budget}, f, indent=2)
    print(f"# saved {base}.csv and {base}.json")


if __name__ == "__main__":
    main()
