"""Run the real system under load with faults, check it, and measure it.

Usage:
    python measure.py                                   one run, the defaults below
    python measure.py --text fuguemax --replicas 5 --label first
    python measure.py --workload bots --seconds 20      bot typists only
    python measure.py --repeat 5 --label final          the same run 5 times

One run:
1. Start run.py (every replica a separate process, every link through the
   fault-injection proxy) with a fresh, temporary data folder.
2. Load: the real editing trace is fed into replica A with "inject" (ops
   that were already made, replayed; see replica.py), while bot typists
   type into the other replicas at random places. Every edit that gets a
   success reply goes into the harness's own list of accepted ops (the
   manifest). The manifest is kept here, never read back from the replicas
   being judged.
3. Faults during the load: a partition (A and B against the rest), then a
   crash (SIGKILL) of one replica on the far side, then its restart.
4. Writers stop, the manifest is frozen, the network is healed. The time
   from the supervisor applying "heal" to every replica having every
   accepted op applied is the convergence time (MEASURING.md has the exact
   definitions). It's polled with the light get_status call.
5. After the timer stops, the full check: every replica's whole structure
   identical, every accepted insert there, every accepted delete applied,
   nothing waiting in a buffer, nothing rejected. For trace-only runs the
   text must also equal the trace's own final text.
6. Recorded: convergence time, restart-to-ready time, bytes per message
   type through the proxy, messages replicas didn't send, peak memory per
   replica, character counts. Saved to results/measure-<label>.json and a
   summary row in results/measure-<label>.csv.

The harness is a test tool and uses threads for its own bots. The system
it measures is still separate processes talking over sockets.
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
import threading
import time

from websockets.sync.client import connect

ROOT = os.path.dirname(os.path.abspath(__file__))
MEASURE_BASE_PORT = 9501  # away from the demo (8001), tests (9001) and bench (9401)
POLL_SECONDS = 0.05  # how often convergence is checked after healing
INJECT_BATCH = 200  # trace ops per inject command (the most a command takes)


# ---- talking to the system ----------------------------------------------------------

class NotSent(Exception):
    """The request never left: the replica can't have acted on it."""


class Conn:
    """One persistent websocket to a replica or the supervisor. If it breaks
    (a killed replica), the next request reconnects."""

    def __init__(self, port):
        self.url = f"ws://localhost:{port}"
        self.ws = None

    def ask(self, msg, timeout=60):
        """Send one request and return the reply. Raises NotSent if it
        couldn't be sent at all; any other error means it was sent but no
        reply came, so the replica may or may not have done it."""
        try:
            if self.ws is None:
                self.ws = connect(self.url, max_size=None, open_timeout=5)
            self.ws.send(json.dumps({"v": 1, **msg}))
        except Exception as e:
            self.close()
            raise NotSent(str(e)) from e
        try:
            return json.loads(self.ws.recv(timeout=timeout))
        except Exception:
            self.close()
            raise

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None


def wait_for(check, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except Exception:
            pass
        time.sleep(0.05)
    raise RuntimeError(f"timed out waiting for {what}")


class System:
    """run.py and its replicas, started fresh in a temporary folder."""

    def __init__(self, algorithm, replicas, base_port=MEASURE_BASE_PORT):
        self.ids = [chr(ord("A") + i) for i in range(replicas)]
        self.ports = {rid: base_port + i for i, rid in enumerate(self.ids)}
        self.data = tempfile.mkdtemp(prefix="crdt-measure-")
        env = {**os.environ, "CRDT_BASE_PORT": str(base_port), "CRDT_DATA_DIR": self.data,
               "CRDT_REPLICAS": str(replicas), "CRDT_INJECT": "on", "CRDT_TEXT": algorithm}
        self.log = open(os.path.join(self.data, "run.log"), "w")
        self.proc = subprocess.Popen([sys.executable, "run.py"], cwd=ROOT, env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        self.supervisor = Conn(base_port - 1)
        self.conns = {rid: Conn(port) for rid, port in self.ports.items()}

    def ready(self, timeout=30):
        """Every replica answers and sees every peer as up."""
        def all_up():
            if self.proc.poll() is not None:
                # Our run.py died (say, its port was taken): whatever answers
                # on these ports belongs to someone else, so stop now.
                raise SystemExit(f"run.py exited with code {self.proc.returncode}; see {self.data}/run.log")
            for rid in self.ids:
                peers = self.conns[rid].ask({"type": "get_state"})["peers"]
                if any(p["status"] != "up" for p in peers.values()):
                    return False
            return True
        wait_for(all_up, timeout, "every replica to see every peer")

    def tell(self, msg):
        reply = self.supervisor.ask(msg)
        if reply.get("type") != "status":
            raise RuntimeError(f"supervisor refused {msg}: {reply}")
        return reply

    def status(self, rid):
        return self.conns[rid].ask({"type": "get_status"})

    def stop(self):
        for c in [self.supervisor, *self.conns.values()]:
            c.close()
        self.proc.send_signal(signal.SIGTERM)  # run.py stops its replicas too
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.log.close()
        shutil.rmtree(self.data, ignore_errors=True)


# ---- load ------------------------------------------------------------------------------

class Manifest:
    """Every op that got a success reply, recorded by the harness itself."""

    def __init__(self):
        self.lock = threading.Lock()
        self.envelopes = []

    def add(self, envelopes):
        with self.lock:
            self.envelopes += envelopes

    def frozen(self):
        with self.lock:
            return list(self.envelopes)


class Bot(threading.Thread):
    """Types into one replica at `rate` edits a second: mostly one character
    at a random place, sometimes a backspace. Pausable (for a crash)."""

    def __init__(self, system, rid, rate, manifest, seed):
        super().__init__(daemon=True)
        self.conn = Conn(system.ports[rid])  # its own connection
        self.rid, self.rate, self.manifest = rid, rate, manifest
        self.rng = random.Random(seed)
        self.length = 0  # the last length its replica reported
        self.stopping = threading.Event()
        self.running = threading.Event()
        self.running.set()
        self.idle = threading.Event()  # set while paused and not mid-command
        self.refused = 0  # commands answered with an error (e.g. a position gone stale)
        # Commands sent with no reply (the connection broke or timed out).
        # The replica may or may not have accepted them, so the harness
        # can't know every op it holds: the strict check is then off.
        self.lost_replies = 0

    def run(self):
        while not self.stopping.is_set():
            if not self.running.is_set():
                self.idle.set()
                self.running.wait(0.1)
                continue
            self.idle.clear()
            if self.length and self.rng.random() < 0.1:
                msg = {"type": "delete", "index": self.rng.randrange(self.length), "count": 1}
            else:
                msg = {"type": "insert", "index": self.rng.randint(0, self.length),
                       "text": self.rng.choice("abcdefghijklmnopqrstuvwxyz ")}
            try:
                reply = self.conn.ask(msg, timeout=10)
            except NotSent:
                self.stopping.wait(0.2)  # its replica is down: try again a moment later
                continue
            except Exception:
                self.lost_replies += 1  # sent, but no reply: maybe done, maybe not
                self.stopping.wait(0.2)
                continue
            if reply.get("type") == "edited":
                self.manifest.add(reply["ops"])
                self.length = reply["length"]
            else:
                self.refused += 1
                try:
                    self.length = self.conn.ask({"type": "get_status"}, timeout=10)["length"]
                except Exception:
                    pass
            self.stopping.wait(1 / self.rate)  # wakes at once when told to stop
        self.conn.close()

    def pause(self):
        """Stop typing and wait until no command is in flight, so a crash
        can't land between a replica accepting an edit and us hearing so."""
        self.running.clear()
        if not self.idle.wait(15):
            raise RuntimeError(f"bot on {self.rid} didn't go idle")

    def resume(self):
        """Carry on, on a fresh connection (its replica was restarted, so the
        old one is dead). Safe: the bot is idle while paused."""
        self.conn.close()
        self.running.set()

    def finish(self):
        """Stop, and make sure it really has: the manifest is frozen next."""
        self.stopping.set()
        self.running.set()
        self.join(30)
        if self.is_alive():
            raise RuntimeError(f"bot on {self.rid} didn't stop")


# ---- checking --------------------------------------------------------------------------

def counts_by_origin(envelopes):
    vector = {}
    for e in envelopes:
        vector[e["origin"]] = max(vector.get(e["origin"], 0), e["seq"])
    return vector


def converged(statuses, wanted, strict=True):
    """The light check, cheap enough to poll: nothing waiting or rejected,
    everything received is applied, and every replica has exactly the
    manifest's ops (per origin counts). Not strict (a reply was lost, so
    the replicas may hold ops the manifest doesn't know about): every
    replica has at least the manifest's ops, and they all have the same."""
    for s in statuses:
        if s["buffered"] or s["rejected"] or s["have"] != s["applied"]:
            return False
        if strict and s["have"] != wanted:
            return False
        if not strict and any(s["have"].get(o, 0) < n for o, n in wanted.items()):
            return False
    return all(s["have"] == statuses[0]["have"] for s in statuses)


def expected_structure(manifest, algorithm):
    """The harness's own copy of the document: every accepted op applied to
    a fresh document here, in this process, with nothing to do with the
    replicas. CRDT ops give the same result in any order, so every replica
    must end up with exactly this structure."""
    from causal import CausalText

    doc = CausalText("harness#0", algorithm=algorithm)
    for e in sorted(manifest, key=lambda e: (e["origin"], e["seq"])):
        doc.receive(e)
    if doc.buffer or doc.rejected:
        raise ValueError("the manifest can't be applied in full")
    return json.loads(json.dumps(doc.doc.structural_state()))


def verify(manifest, states, algorithm, expected_text=None, strict=True):
    """The full check, after the timer: returns a list of problems (empty
    means the run is correct). `states` are get_state(full=True) replies.

    Strict (the normal case): every replica's whole structure must equal
    the harness's own replay of the manifest. That checks order, content,
    references and deletions without trusting anything the replicas say
    about themselves, so the same mistake on every replica (a lost op,
    wrong content, a wrongly deleted character, text that doesn't match
    the structure) is caught. The replay uses the same CRDT code as the
    replicas, so a bug in the CRDT's ordering rule itself would be made
    here too: that is what the CRDT's own tests (test_rga, test_fugue,
    test_blocks against the old versions) are for.

    Not strict (a reply was lost, so the replicas may legitimately hold an
    edit the harness never heard about): every accepted insert must be
    there with the right content, every accepted delete applied, and all
    replicas identical.
    """
    problems = []
    if not states:
        return ["no replica answered"]
    wanted = counts_by_origin(manifest)
    seqs = {}
    for e in manifest:
        seqs.setdefault(e["origin"], set()).add(e["seq"])
    for origin, top in wanted.items():
        if strict and seqs[origin] != set(range(1, top + 1)):
            problems.append(f"the manifest itself has gaps for {origin}")
    expected = None
    if strict and not problems:
        try:
            expected = expected_structure(manifest, algorithm)
        except ValueError as e:
            problems.append(str(e))
    # What each accepted insert must look like: its id first, deleted last,
    # and in between the fields its op names (after/char for RGA;
    # parent/side/right_origin/char for Fugue).
    inserted = {tuple(e["op"]["id"]): e["op"] for e in manifest if e["op"]["kind"] == "insert"}
    deleted = {tuple(e["op"]["target"]) for e in manifest if e["op"]["kind"] == "delete"}
    first = states[0]
    for s in states:
        rid = s["id"]
        text = s["text"]
        if text["buffered"]:
            problems.append(f"{rid}: {len(text['buffered'])} ops still waiting in the buffer")
        if text["rejected"]:
            problems.append(f"{rid}: rejected origins {sorted(text['rejected'])}")
        if strict and text["have"] != wanted:
            problems.append(f"{rid}: has {text['have']}, the manifest says {wanted}")
        if not strict and any(text["have"].get(o, 0) < n for o, n in wanted.items()):
            problems.append(f"{rid}: has fewer ops than the manifest")
        if text["applied"] != text["have"]:
            problems.append(f"{rid}: applied {text['applied']} but has {text['have']}")
        rows = {tuple(row[0]): row for row in s["text_structure"]}
        missing = set(inserted) - set(rows)
        if missing:
            problems.append(f"{rid}: {len(missing)} accepted inserts missing, e.g. {sorted(missing)[:3]}")
        wrong = [i for i, op in inserted.items() if i in rows and rows[i][1:-1] != insert_fields(op)]
        if wrong:
            problems.append(f"{rid}: {len(wrong)} accepted inserts have the wrong content or place")
        undeleted = [i for i in deleted if i in rows and not rows[i][-1]]
        if undeleted:
            problems.append(f"{rid}: {len(undeleted)} accepted deletes not applied")
        if expected is not None and s["text_structure"] != expected:
            problems.append(f"{rid}: structure differs from the harness's own replay of the accepted ops")
        if s["text_structure"] != first["text_structure"]:
            problems.append(f"{rid}: structure differs from {first['id']}'s")
        # The text it shows must be its structure's visible characters in
        # order (every row ends char, deleted), not just the same as others'.
        if text["text"] != "".join(row[-2] for row in s["text_structure"] if not row[-1]):
            problems.append(f"{rid}: its text doesn't match its own structure")
        if text["text"] != first["text"]["text"]:
            problems.append(f"{rid}: text differs from {first['id']}'s")
        if expected_text is not None and text["text"] != expected_text:
            problems.append(f"{rid}: text isn't the trace's final text")
    return problems


def insert_fields(op):
    """The fields of a structure row between the id and `deleted`, as an
    insert op says they should be (the same order structural_state uses)."""
    if "after" in op:  # RGA: (id, after, char, deleted)
        return [op["after"], op["char"]]
    return [op["parent"], op["side"], op["right_origin"], op["char"]]  # Fugue


# ---- one run ---------------------------------------------------------------------------

def run_once(args, seed):
    import traces

    rng = random.Random(seed)
    # The trace, once or several times. Each copy is its own author
    # ("trace#1", "trace#2", ...) typing the same session into the shared
    # document at the same time: a way to get more load from one real
    # trace. Only a single copy has a known final text to compare with.
    copies = []
    expected = None
    if args.workload in ("trace", "trace+bots"):
        data = traces.load(args.trace)
        for k in range(args.trace_copies):
            ops, expected = traces.to_envelopes(data, args.text, origin=f"trace#{k + 1}",
                                                txns=args.txns, check_every=0)
            copies.append(ops)
        if args.trace_copies > 1:
            expected = None
    trace_ops = [e for ops in copies for e in ops]
    system = System(args.text, args.replicas, args.base_port)
    manifest = Manifest()
    bots = []
    events = {}
    try:
        system.ready()
        started = time.monotonic()
        ids = system.ids
        bot_ids = ids[1:] if args.workload != "bots" else ids
        if args.workload != "trace":
            bots = [Bot(system, rid, args.bot_rate, manifest, seed * 100 + i) for i, rid in enumerate(bot_ids)]
            for b in bots:
                b.start()

        # The fault schedule, by progress through the load (0.0 to 1.0).
        near = ids[:len(ids) // 2] or ids[:1]  # A's side, e.g. A, B of 5
        far = [r for r in ids if r not in near]
        victim = far[len(far) // 2] if far else None  # crashed, on the far side

        # Which replica each copy of the trace is fed into: spread over the
        # replicas (so with several copies both sides of the partition get
        # some), never the one that will be crashed. Batches from the copies
        # take turns.
        targets = [r for r in ids if r != victim or args.no_faults]
        jobs = []
        for start in range(0, max((len(ops) for ops in copies), default=0), INJECT_BATCH):
            for k, ops in enumerate(copies):
                if start < len(ops):
                    jobs.append((targets[(k * len(targets)) // len(copies)], ops[start:start + INJECT_BATCH]))
        schedule = [] if args.no_faults else [
            (1 / 3, "partition"), (1 / 2, "kill"), (2 / 3, "restart"),
        ]

        def fault(what):
            if what == "partition":
                system.tell({"type": "partition", "groups": [near, far]})
            elif what == "kill":
                for b in bots:
                    if b.rid == victim:
                        b.pause()
                # Its counters and peak memory die with it, so keep them.
                before = system.status(victim)
                events["victim_before_crash"] = {k: before[k] for k in ("max_rss_bytes", "unsent", "logged")}
                system.tell({"type": "kill", "replica": victim})
            elif what == "restart":
                t0 = time.monotonic()
                system.tell({"type": "start", "replica": victim})
                wait_for(lambda: system.status(victim), 60, f"{victim} to answer after restart")
                events["restart_to_ready_s"] = round(time.monotonic() - t0, 3)
                for b in bots:
                    if b.rid == victim:
                        b.resume()
            events[what] = round(time.monotonic() - started, 3)

        # Drive the load and fire each fault when its moment comes.
        if trace_ops:
            interval = INJECT_BATCH / args.trace_rate
            next_at = time.monotonic()
            for done, (target, batch) in enumerate(jobs):
                while schedule and done / len(jobs) >= schedule[0][0]:
                    fault(schedule.pop(0)[1])
                reply = system.conns[target].ask({"type": "inject", "ops": batch})
                if reply.get("type") != "injected" or reply["refused"] or reply["stored"] != len(batch):
                    raise RuntimeError(f"inject failed: {reply}")
                manifest.add(batch)
                next_at += interval
                time.sleep(max(0.0, next_at - time.monotonic()))
        else:
            end = started + args.seconds
            while time.monotonic() < end:
                while schedule and (time.monotonic() - started) / args.seconds >= schedule[0][0]:
                    fault(schedule.pop(0)[1])
                time.sleep(0.05)
        while schedule:  # a very short load: fire whatever's left
            fault(schedule.pop(0)[1])
        for b in bots:
            b.finish()
        load_seconds = time.monotonic() - started

        # Writers stopped and the manifest frozen, then heal and time it.
        frozen = manifest.frozen()
        wanted = counts_by_origin(frozen)
        lost = sum(b.lost_replies for b in bots)
        strict = lost == 0
        # Timed by this process's own clock, from just before asking for
        # the heal: comparing clocks across processes isn't safe on every
        # platform (macOS with Python 3.9). This adds the heal request's
        # round trip (recorded below), about a millisecond.
        heal_sent = time.monotonic()
        system.tell({"type": "heal"})
        heal_request_s = time.monotonic() - heal_sent
        polls, converged_at = 0, None
        deadline = heal_sent + args.timeout
        while time.monotonic() < deadline:
            polls += 1
            try:
                statuses = [system.conns[rid].ask({"type": "get_status"}, timeout=5) for rid in ids]
                if converged(statuses, wanted, strict):
                    converged_at = time.monotonic()
                    break
            except Exception:
                pass
            time.sleep(POLL_SECONDS)
        poll_round_s = (time.monotonic() - heal_sent) / polls if polls else None

        # Counters and memory first: fetching and checking the full state
        # builds big temporary copies and keeps sync traffic flowing, which
        # would otherwise end up in the numbers.
        final_status = [system.status(rid) for rid in ids]
        sup = system.tell({"type": "status"})
        rss_now = {rid: current_rss_bytes(info["pid"]) for rid, info in sup["replicas"].items()}

        # The full check, after the timer.
        states = [system.conns[rid].ask({"type": "get_state", "full": True}, timeout=120) for rid in ids]
        problems = verify(frozen, states, args.text, expected if args.workload == "trace" else None, strict)
        if converged_at is None:
            problems.insert(0, f"didn't converge within {args.timeout} s of healing")
        return {
            "ok": not problems,
            "problems": problems,
            "seed": seed,
            "load_seconds": round(load_seconds, 3),
            "convergence_s": None if converged_at is None else round(converged_at - heal_sent, 3),
            "heal_request_s": round(heal_request_s, 4),
            # Each poll asks every replica in turn, then sleeps POLL_SECONDS,
            # so convergence is noticed up to one round late.
            "poll_sleep_s": POLL_SECONDS,
            "poll_round_s": None if poll_round_s is None else round(poll_round_s, 4),
            "polls": polls,
            "strict_check": strict,
            "lost_replies": lost,
            "events_s": events,
            "accepted_ops": len(frozen),
            "accepted_by_origin": wanted,
            "trace_ops": len(trace_ops),
            "bot_ops": len(frozen) - len(trace_ops),
            "bots_refused": sum(b.refused for b in bots),
            "faults": {"partition": [near, far], "crashed": victim} if not args.no_faults else None,
            "text_length": len(states[0]["text"]["text"]),
            "traffic": traffic_totals(sup["links"]),
            "traffic_per_link": {name: link["traffic"] for name, link in sup["links"].items()},
            "proxy_lag_ms": sup["proxy_lag_ms"],
            "trace_sha256": traces.TRACES[args.trace]["sha256"] if trace_ops else None,
            "replicas": {s["id"]: {**{k: s[k] for k in ("max_rss_bytes", "nodes", "tombstones", "logged", "unsent")},
                                   "rss_bytes": rss_now.get(s["id"])}
                         for s in final_status},
        }
    finally:
        for b in bots:
            b.stopping.set()
            b.running.set()
        system.stop()


def current_rss_bytes(pid):
    """How much memory a process has in RAM right now, from `ps` (in KB)."""
    if pid is None:
        return None
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        return int(out.stdout.strip()) * 1024
    except (ValueError, subprocess.SubprocessError):
        return None


def traffic_totals(links):
    """Bytes and messages per message type, all links together."""
    totals = {}
    for link in links.values():
        for kind, entry in link["traffic"].items():
            t = totals.setdefault(kind, {k: [0, 0] for k in entry})
            for what, (messages, size) in entry.items():
                t[what][0] += messages
                t[what][1] += size
    return totals


# ---- recording -------------------------------------------------------------------------

def environment():
    def git(*a):
        try:
            return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            return None
    import websockets
    return {
        "commit": git("rev-parse", "--short", "HEAD"),
        # Result files written by earlier runs don't count as changes to the code.
        "uncommitted_changes": bool(git("status", "--porcelain", "--", ".", ":!results")),
        "python": platform.python_version(), "websockets": websockets.__version__,
        "os": platform.platform(), "cpu": platform.processor() or platform.machine(),
        "memory_bytes": machine_memory(),
        "load_average_at_start": list(os.getloadavg()),
        "power": power(),
        "fsync": "on",
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def power():
    """On battery, and especially in Low Power Mode, macOS slows the CPU down,
    so timings aren't comparable with runs on mains power. Recorded so a
    result says which it was. (macOS only; None elsewhere.)"""
    if sys.platform != "darwin":
        return None
    try:
        batt = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=10).stdout
        settings = subprocess.run(["pmset", "-g"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    low = [line.split()[-1] for line in settings.splitlines() if line.split()[:1] == ["lowpowermode"]]
    return {"source": "battery" if "Battery Power" in batt else "mains" if "AC Power" in batt else None,
            "low_power_mode": low[0] == "1" if low else None}


def machine_memory():
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=10)
            return int(out.stdout.strip())
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


CSV_FIELDS = ["label", "run", "text", "replicas", "workload", "seed", "ok", "convergence_s",
              "restart_to_ready_s", "accepted_ops", "trace_ops", "bot_ops", "ops_bytes_forwarded",
              "vv_bytes_forwarded", "sync_bytes_forwarded", "all_bytes_forwarded", "max_rss_mb",
              "proxy_lag_max_ms", "load_seconds"]


def summary_row(args, i, r):
    t = r["traffic"]
    forwarded = {kind: entry["forwarded"][1] for kind, entry in t.items()}
    return {
        "label": args.label, "run": i + 1, "text": r["text"], "replicas": args.replicas,
        "workload": args.workload, "seed": r["seed"], "ok": r["ok"], "convergence_s": r["convergence_s"],
        "restart_to_ready_s": r["events_s"].get("restart_to_ready_s"),
        "accepted_ops": r["accepted_ops"], "trace_ops": r["trace_ops"], "bot_ops": r["bot_ops"],
        "ops_bytes_forwarded": forwarded.get("ops", 0), "vv_bytes_forwarded": forwarded.get("vv", 0),
        "sync_bytes_forwarded": forwarded.get("sync", 0), "all_bytes_forwarded": sum(forwarded.values()),
        "max_rss_mb": round(max(x["max_rss_bytes"] for x in r["replicas"].values()) / 2**20, 1),
        "proxy_lag_max_ms": r["proxy_lag_ms"]["max"], "load_seconds": r["load_seconds"],
    }


def main():
    parser = argparse.ArgumentParser(description="Measure the real system under load with faults.")
    parser.add_argument("--text", default="rga",
                        help="rga, fuguemax or fugue; several, comma-separated (rga,fuguemax), "
                             "take turns run by run, with the same seeds")
    parser.add_argument("--replicas", type=int, default=5)
    parser.add_argument("--workload", default="trace+bots", choices=["trace", "bots", "trace+bots"])
    parser.add_argument("--trace", default="friendsforever_flat")
    parser.add_argument("--txns", type=int, help="only the first N transactions of the trace (pilot runs)")
    parser.add_argument("--trace-copies", type=int, default=1,
                        help="feed the trace this many times, as separate authors, into different replicas")
    parser.add_argument("--trace-rate", type=float, default=2000, help="trace ops injected per second")
    parser.add_argument("--bot-rate", type=float, default=10, help="edits per second per bot")
    parser.add_argument("--seconds", type=float, default=20, help="load time for bots-only runs")
    parser.add_argument("--no-faults", action="store_true", help="no partition or crash")
    parser.add_argument("--timeout", type=float, default=300, help="give up on convergence after this")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--label", default="run")
    parser.add_argument("--base-port", type=int, default=MEASURE_BASE_PORT,
                        help="replica A's port (the run uses this minus 1 to this plus 99)")
    args = parser.parse_args()
    if not 2 <= args.replicas <= 10:
        sys.exit("--replicas must be between 2 and 10")
    texts = args.text.split(",")
    if not all(t in ("rga", "fuguemax", "fugue") for t in texts):
        sys.exit("--text must be rga, fuguemax or fugue, or several of them separated by commas")

    env = environment()
    results = []
    os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
    base = os.path.join(ROOT, "results", f"measure-{args.label}")
    total = args.repeat * len(texts)
    for i in range(total):
        # Algorithms take turns (rga, fuguemax, rga, ...), so a slow patch on
        # the laptop doesn't land on one algorithm's runs only. Each round
        # uses one seed for all of them, so the bots make the same random choices.
        text, seed = texts[i % len(texts)], args.seed + i // len(texts)
        try:
            r = run_once(argparse.Namespace(**{**vars(args), "text": text}), seed)
        except Exception as e:
            # A run that breaks is a result too (a failure), not something
            # to drop: it's recorded, and the next run still happens.
            r = {"ok": False, "problems": [f"the run stopped with an error: {e!r}"], "seed": seed}
        r["text"] = text
        results.append(r)
        if "convergence_s" in r:
            print(f"run {i + 1}/{total} ({text}): {'OK' if r['ok'] else 'FAILED'}  "
                  f"converged in {r['convergence_s']} s after heal, {r['accepted_ops']} accepted ops "
                  f"({r['trace_ops']} trace, {r['bot_ops']} bots), restart to ready "
                  f"{r['events_s'].get('restart_to_ready_s')} s", flush=True)
        else:
            print(f"run {i + 1}/{total} ({text}): FAILED", flush=True)
        for p in r["problems"][:10]:
            print("   ", p)
        save(base, env, args, results)  # after every run, so nothing done is lost
    print(f"# saved {base}.json and .csv")
    sys.exit(0 if all(r["ok"] for r in results) else 1)


def save(base, env, args, results):
    with open(base + ".json", "w") as f:
        json.dump({"environment": env, "settings": {**vars(args), "inject_batch": INJECT_BATCH},
                   "runs": results}, f, indent=2)
        f.write("\n")
    with open(base + ".csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        for i, r in enumerate(results):
            w.writerow(summary_row(args, i, r) if "convergence_s" in r else
                       {"label": args.label, "run": i + 1, "text": r["text"], "replicas": args.replicas,
                        "workload": args.workload, "seed": r["seed"], "ok": False})


if __name__ == "__main__":
    main()
