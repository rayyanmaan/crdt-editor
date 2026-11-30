"""Real editing traces: download them, read them strictly, and turn them into CRDT ops.

Usage:  python traces.py fetch friendsforever_flat     (downloads into traces/, checks the hash)
        python traces.py check friendsforever_flat     (converts it and checks it, patch by patch)

The traces are from Gentle & Kleppmann's editing-traces dataset
(github.com/josephg/editing-traces), recordings of real people typing. The
ones listed in TRACES are CC BY 4.0: free to use, with credit. They're kept
out of the repo (traces/ is ignored by git); `fetch` downloads exactly the
version pinned below and refuses it if the SHA-256 hash doesn't match.

A sequential trace is one JSON object:
    {"startContent": "", "endContent": "...final text...",
     "txns": [{"time": "...", "patches": [[position, deleteCount, insertedText], ...]}, ...]}
Positions and counts are in Unicode code points, which is exactly how Python
indexes a str. A patch deletes deleteCount characters at position, then
inserts insertedText there. (The dataset's README calls the time field
"timestamp"; the real file says "time", so either is accepted.)

Two independent ways of replaying a trace, so each can check the other:
- `replay_on_string`: just Python string slicing, nothing to do with CRDTs.
- `to_envelopes`: types the same patches into one replica's CRDT document
  (RGA or FugueMax) through the causal layer, giving the ops the replicas
  will exchange, and checks the CRDT's text against the string replay.
"""

import gzip
import hashlib
import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
TRACE_DIR = os.path.join(ROOT, "traces")

# name -> where it comes from (pinned to a commit, so it can't change under
# us), its SHA-256, size, and licence.
TRACES = {
    "friendsforever_flat": {
        "url": "https://raw.githubusercontent.com/josephg/editing-traces/"
               "91dd5efa54472a4f7c6ccb8a89e4378156076640/sequential_traces/friendsforever_flat.json.gz",
        "sha256": "a385143a43b59eb9a0fcc9f5a0807f39c070db8cde8f2885a43d0225b3732f46",
        "bytes": 107513,
        "licence": "CC BY 4.0",
        "credit": "Joseph Gentle and Martin Kleppmann, editing-traces (friendsforever_flat)",
    },
}


class BadTrace(ValueError):
    pass


# ---- getting a trace ---------------------------------------------------------------


def path_of(name):
    return os.path.join(TRACE_DIR, f"{name}.json.gz")


def fetch(name):
    """Download a listed trace into traces/ and check its hash."""
    info = TRACES[name]
    os.makedirs(TRACE_DIR, exist_ok=True)
    with urllib.request.urlopen(info["url"], timeout=60) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != info["sha256"] or len(data) != info["bytes"]:
        # Nothing is written: a wrong file never lands in traces/.
        raise BadTrace(f"{name}: downloaded file has hash {digest} and {len(data)} bytes, "
                       f"expected {info['sha256']} and {info['bytes']}")
    with open(path_of(name), "wb") as f:
        f.write(data)
    return path_of(name)


def load(name_or_path):
    """Read a trace, from traces/<name>.json.gz or any path, checking its
    hash if it's a listed one, and checking its shape (see check_trace)."""
    path = path_of(name_or_path) if name_or_path in TRACES else name_or_path
    with open(path, "rb") as f:
        raw = f.read()
    name = os.path.basename(path).split(".")[0]
    if name in TRACES and hashlib.sha256(raw).hexdigest() != TRACES[name]["sha256"]:
        raise BadTrace(f"{path} isn't the pinned version of {name}")
    try:
        data = json.loads(gzip.decompress(raw) if path.endswith(".gz") else raw)
    except (OSError, EOFError, ValueError) as e:  # not gzip, cut short, or not JSON
        raise BadTrace(f"{path} can't be read: {e}") from None
    check_trace(data)
    return data


def check_trace(data):
    """The shape a sequential trace must have. Anything else is refused with
    the transaction and patch number, rather than guessed at."""
    if not isinstance(data, dict) or not {"startContent", "endContent", "txns"} <= set(data):
        raise BadTrace("a trace needs startContent, endContent and txns")
    for key in ("startContent", "endContent"):
        if not isinstance(data[key], str) or has_lone_surrogate(data[key]):
            raise BadTrace(f"{key} must be text")
    if not isinstance(data["txns"], list):
        raise BadTrace("txns must be a list")
    for t, txn in enumerate(data["txns"]):
        if not isinstance(txn, dict) or not isinstance(txn.get("patches"), list):
            raise BadTrace(f"txn {t} needs a list of patches")
        if not set(txn) <= {"patches", "time", "timestamp"}:
            raise BadTrace(f"txn {t} has unexpected fields {sorted(set(txn) - {'patches', 'time', 'timestamp'})}")
        for p, patch in enumerate(txn["patches"]):
            if not (isinstance(patch, list) and len(patch) == 3
                    and is_count(patch[0]) and is_count(patch[1]) and isinstance(patch[2], str)):
                raise BadTrace(f"txn {t} patch {p} must be [position, deleteCount, text]")
            if has_lone_surrogate(patch[2]):
                raise BadTrace(f"txn {t} patch {p} inserts half a character")


def is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def has_lone_surrogate(text):
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def patches(data, txns=None):
    """Every patch in order, with where it came from, for the first `txns`
    transactions (all of them by default)."""
    for t, txn in enumerate(data["txns"][:txns]):
        for p, patch in enumerate(txn["patches"]):
            yield t, p, patch


# ---- replaying it two ways ---------------------------------------------------------------


def replay_on_string(data, txns=None):
    """The trace applied to a plain Python string. Out-of-range patches are
    refused, not clamped."""
    check_trace(data)
    text = data["startContent"]
    for t, p, (pos, delete, insert) in patches(data, txns):
        if pos + delete > len(text):
            raise BadTrace(f"txn {t} patch {p}: deletes past the end ({pos}+{delete} > {len(text)})")
        text = text[:pos] + insert + text[pos + delete:]
    return text


def to_envelopes(data, algorithm, origin="trace#1", txns=None, check_every=1):
    """Type the trace into a CRDT document as one author, returning the ops
    (as envelopes, the way replicas send them) and the final text.

    Every `check_every` patches (and at the end), the CRDT's text is compared
    with the plain-string replay; a difference raises BadTrace naming the
    patch. check_every=1 checks after every single patch (slow on big traces:
    building the whole text each time).
    """
    from causal import CausalText

    check_trace(data)
    if data["startContent"]:
        raise BadTrace("only traces that start empty are supported")
    doc = CausalText(origin, algorithm=algorithm)
    expected = ""
    envelopes = []
    count = 0
    for t, p, (pos, delete, insert) in patches(data, txns):
        if pos + delete > len(expected):
            raise BadTrace(f"txn {t} patch {p}: deletes past the end ({pos}+{delete} > {len(expected)})")
        expected = expected[:pos] + insert + expected[pos + delete:]
        envelopes += [doc.delete(pos) for _ in range(delete)]
        envelopes += [doc.insert(pos + i, ch) for i, ch in enumerate(insert)]
        count += 1
        if check_every and count % check_every == 0 and doc.text() != expected:
            raise BadTrace(f"after txn {t} patch {p} the CRDT text differs from the string replay")
    if doc.text() != expected:
        raise BadTrace("at the end the CRDT text differs from the string replay")
    return envelopes, expected


def verify(data, algorithms=("rga", "fuguemax"), check_every=1, report=print):
    """Everything `python traces.py check` checks. Returns the problems found
    (an empty list means all good): the string replay must give endContent,
    and each CRDT must match the string replay after every patch and end with
    endContent."""
    problems = []
    if replay_on_string(data) != data["endContent"]:
        problems.append("the string replay doesn't end with endContent")
    report(f"{len(data['txns'])} txns; string replay ends with endContent: {not problems}")
    for algorithm in algorithms:
        try:
            envelopes, final = to_envelopes(data, algorithm, check_every=check_every)
        except BadTrace as e:
            problems.append(f"{algorithm}: {e}")
            continue
        if final != data["endContent"]:
            problems.append(f"{algorithm}: final text isn't endContent")
        inserts = sum(e["op"]["kind"] == "insert" for e in envelopes)
        report(f"  {algorithm}: {len(envelopes)} ops ({inserts} inserts, {len(envelopes) - inserts} deletes), "
               f"matched the string replay after every {'patch' if check_every == 1 else f'{check_every} patches'}")
    return problems


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("fetch", "check") or sys.argv[2] not in TRACES:
        sys.exit(f"usage: python traces.py fetch|check <{'|'.join(TRACES)}>")
    name = sys.argv[2]
    if sys.argv[1] == "fetch":
        print("saved", fetch(name))
        return
    problems = verify(load(name))
    if problems:
        sys.exit("FAILED: " + "; ".join(problems))
    print("OK")


if __name__ == "__main__":
    main()
