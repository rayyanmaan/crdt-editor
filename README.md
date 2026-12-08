# crdt-editor

A shared text editor where 2 to 10 replicas (3 by default) can edit the same document at the same time, even while the network between them is broken, and still end up with the same text. There is no server that decides the final version. Each replica keeps its own copy, applies edits right away, and sends them to the others.

**Write-up:** https://rayyanmaan.github.io/crdt-editor/ explains the design, the failure tests and the results, with small interactive demos. Its source is in `docs/`.

I built this for IL18105 (Distributed Systems) at Minerva. The text can be stored three ways, picked when you start it: RGA (Roh et al., 2011), FugueMax (Weidner & Kleppmann, 2025), or a naive last-writer-wins version that's there to show what goes wrong without a CRDT.

## Running it

You need Python 3.9 or newer, on macOS or Linux.

```
git clone https://github.com/rayyanmaan/crdt-editor.git
cd crdt-editor
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run.py
```

Then open http://localhost:8000/ in a browser. Ctrl-C in the terminal stops everything.

Each replica saves its state in `data/`, so stopping and starting `run.py` keeps the text, counter and set. To start from nothing, run `python run.py --fresh`.

By default the text uses RGA. To use another one, start with `python run.py --fresh --text fuguemax` (or `--text lww`). The saved data remembers which one wrote it, so switching needs `--fresh`.

`run.py` starts three replicas (A, B and C), each as its own process, plus a fake network that sits between them. It uses ports 8000 to 8016 on localhost. If something else already uses one of them, `run.py` says so and stops; pick other ports with `CRDT_BASE_PORT=9001 python run.py` and open http://localhost:9000/ instead. For more replicas, set `CRDT_REPLICAS` (2 to 10): `CRDT_REPLICAS=5 python run.py --fresh` starts A to E, and the dashboard shows all five. Ten replicas use ports 8000 to 8100.

## What you can do on the dashboard

Each panel is one replica, showing its own view of things:

- **Text.** Type into any replica with "Add to end" or "Add to start", or delete the last character with ⌫. The title says which algorithm is running. The line under the text shows how many edits it has applied from each replica, how many are waiting in its buffer, and how many deleted characters (tombstones) it is keeping. In last-writer-wins mode it shows which write the current text came from.
- **Counter and set.** A shared counter (+1) and a shared set of words (Add, and × to remove). These were the first things I built, before the text.
- **Peers.** What this replica thinks of the other two: "up", or "suspected" if it hasn't heard from them for 3 seconds.
- **Kill / Restart.** Kill crashes the replica with SIGKILL. Restart brings it back with a new incarnation. It loads what it saved to disk, and catches up on anything else from the others. The panel shows how many text edits it loaded.

The network section at the top controls the links between replicas. Every message goes through it.

- **Cut off A / B / C** splits one replica away from the other two. **Heal network** puts everything back.
- Each one-way link (A → B, B → A, and so on) can also be cut on its own, or set to drop, duplicate, delay or reorder messages. The counts show what happened to the messages on that link.

## Things to try

1. Type "The cat sat" in A. It shows up in B and C. Add "apple" to the set in B. It shows up in all three.
2. Click "Cut off A". After a few seconds, A and the other two mark each other as "suspected". Nobody gets an error; the links just go quiet.
3. While A is cut off, add " on the mat" in A. In B, delete "sat" (⌫ three times) and add "slept". Then in A, remove "apple" (×) and click +1 twice. In B, add "apple" again and click +1 once.
4. Click "Heal network". All three end up with "The cat slept on the mat" and 3 deleted characters kept as tombstones (if you started with `python run.py --fresh`). The counter is 3 everywhere, since each replica only adds to its own slot. "apple" is back, because when an add and a remove happen at the same time, the add wins.
5. Kill C, type something in A, then restart C. It comes back with a new incarnation, loads its own copy from disk, and gets A's new edit from the others.
6. To see saving to disk work: click "Cut off C", type something in C, then kill C and restart it. Nobody else got that edit, but C still has it, loaded from its own disk. Heal the network and it reaches A and B.
7. To see RGA mix two people's text up: start with `python run.py --fresh`. Click "Cut off A". In A, type "b" and click "Add to start", then "a" and "Add to start", so A shows "ab" typed backwards. In B, do the same with "y" then "x", so B shows "xy". Click "Heal network": all three end up with "xayb". Now stop it, start `python run.py --fresh --text fuguemax` and do the same thing: you get "abxy" (or "xyab"), each word in one piece.
8. To see the causal buffer work: set A → C to "Delay: 5 s" and tick "Cut" on C → B. Type "h" in A's box and "i" in B's box. Click Add in A, then straight away Add in B. B's "i" goes after A's "h", but C gets the "i" first (A's "h" is delayed), so C shows "1 waiting in buffer" for a few seconds until the "h" turns up. Then both appear. Click "Heal network" after. (Cutting C → B stops B from filling C in through repair, which would otherwise get there first.)

## How it works

- **Replicas** are separate processes. Each one sends to each peer over its own one-way websocket link, so the network can break one direction without the other.
- **Counter and set** (G-Counter and OR-Set) send their whole state to every peer every second, and merging takes the max (counter) or the union (set). A lost message doesn't matter because the next one has everything.
- **Text** works with operations. Every character gets a permanent ID (a Lamport timestamp plus the replica's name), and deleted characters stay as tombstones so later edits that point at them still work.
  - **RGA** (`rga.py`): an insert says "put this right after character X". When two people insert at the same spot, the bigger ID goes first, and every replica compares IDs the same way, so they all pick the same order.
  - **FugueMax** (`fugue.py`): the text is a tree where each character is a left or right child of another, read in order. Typing makes the new character the right child of the one before it, unless that one already has right children, then the left child of the next one. Each run of typing becomes one branch, so two people typing at the same spot can't get mixed together, whichever direction they type in.
  - **Last-writer-wins** (`lww.py`): no operations at all. The whole text is one value with a stamp, sent every second, and the newest stamp replaces everything else.
- **Algorithms never mix.** Every message says which one sent it, and each data folder records which one wrote it. Text from a different algorithm is refused before anything is saved.
- **Getting edits everywhere.** Each edit is sent once. Every replica keeps a log of every edit from everyone. Each second, replicas swap version vectors (how many edits they have from each replica, counting only edits with no gaps) and send each other whatever is missing, up to 200 edits per message. A replica that gets a full message of 200 asks for more straight away, without waiting for the next second, so a big backlog doesn't arrive at 200 edits a second. An edit that arrives before something it depends on waits in a buffer.
- **Saving to disk** (`storage.py`). Every edit a replica accepts is written to disk and fsync'd before it's sent to anyone or confirmed, and so is every text op it receives. Text ops go in an append-only log, and the counter and set are saved whole. On restart the replica replays the log through the same causal layer, so a crash never loses an edit it said it accepted, even one nobody else got. If a crash cuts the last line of the log in half, that line is dropped, since that edit was never confirmed. A broken line anywhere else means the file was damaged, so the replica refuses to start, because skipping it would throw away the edits after it. A lock file stops two copies of the same replica from using one folder.
- **The fake network** (`proxy.py`) runs inside `run.py`. Each link gets whole messages and decides whether to deliver, drop, duplicate or delay them.

More detail is in the comments at the top of each file.

## Files

| File | What it is |
|---|---|
| `run.py` | Starts the replicas and the fake network, serves the dashboard, handles kill/restart and network commands |
| `replica.py` | One replica: links to peers, syncing, failure detector, commands |
| `rga.py` | The RGA text CRDT on its own |
| `fugue.py` | Fugue and FugueMax on their own |
| `blocks.py` | Keeps a document's characters in blocks so a position can be found without walking the whole text |
| `lww.py` | The last-writer-wins baseline |
| `scenarios.py` | Runs the same scenarios on all three and prints the comparison below |
| `traces.py` | Downloads real editing traces (pinned version, checked hash) and turns them into CRDT ops |
| `bench.py`, `MEASURING.md` | Times each layer; what every measurement means |
| `measure.py` | Runs the whole system under load with faults, checks it and measures it |
| `causal.py` | Edit log, version vectors, causal buffer and repair for the text |
| `gcounter.py`, `orset.py` | The counter and set CRDTs |
| `storage.py` | Saving to disk and loading it back |
| `proxy.py` | The fake network |
| `protocol.py` | Message format and validation |
| `config.py` | Ports, timings and limits |
| `dashboard.html` | The dashboard page |
| `tests/` | The tests |
| `docs/` | The write-up website, served by GitHub Pages |

## Tests

```
python -m pytest
```

There are about 2,200 tests and they take around 8 minutes on my laptop. 9 of them need the real editing trace and are skipped, saying so, until you fetch it (see Real editing traces below). Most are unit tests of the CRDTs. The rest start real replica processes (and the real network) and break things on purpose: partitions, crashes, lost, duplicated and reordered messages. Those check that every edit ends up on every replica, as well as that the texts match.

The real-process text tests and the random tests below all run twice, once with RGA and once with FugueMax.

`test_random_histories.py` uses Hypothesis to make up random histories: random edits on three replicas, messages delivered in any order, lost, or delivered twice, and replicas crashing between edits and restarting from disk. Right after each restart it checks the replica got everything back from its own disk, before any peer can help. At the end the network heals, and it checks that every replica holds identical state and that nothing anyone was told was accepted is missing. If a history fails, Hypothesis shrinks it to a simpler one that still fails. These run the real replica code but swap the sockets for a list Hypothesis controls; the real-process tests cover the sockets.

A few tests drive the dashboard in headless Chrome. They need Google Chrome and Node 22 or newer, and are skipped if either is missing.

One test turns the causal buffer off (`CRDT_CAUSAL_BUFFER=off`) to show what goes wrong without it: a replica that gets edits in the wrong order puts them in the wrong place and never recovers.

## RGA vs FugueMax vs last-writer-wins

`python scenarios.py` starts a fresh run.py for each algorithm, plays the same scenarios on real processes through the fake network, heals, and checks each piece of text someone typed: **kept** (there exactly as typed), **mixed up** (all the letters are there but not together) or **lost** (letters missing). `tests/test_scenarios.py` checks the same results.

| Scenario | RGA | FugueMax | Last-writer-wins |
|---|---|---|---|
| A and B edit "The cat sat." while partitioned | "The fat black cat sat.", both kept | "The black fat cat sat.", both kept | "The fat cat sat.", **A's edit lost** |
| Both type a word backwards at the same spot ("ab", "xy") | **"xayb", both mixed up** | "abxy", both kept | "xy", **A's lost** |
| Both type a word forwards at the same spot ("dog", "cat") | "catdog", both kept | "dogcat", both kept | "cat", **A's lost** |
| A types alone, is killed, restarts | "saved", kept | "saved", kept | "saved", kept |

In every row all three replicas end up with the same text. That's the point: they all converge, but only FugueMax keeps every edit the way it was typed. RGA keeps every character but mixes up backwards typing, and last-writer-wins throws a whole side away. (Which word goes first, like "catdog" vs "dogcat", just depends on the IDs; both are fine.)

## Real editing traces

To test with real typing from actual people, `traces.py` uses the editing traces collected by Joseph Gentle and Martin Kleppmann (https://github.com/josephg/editing-traces), licensed CC BY 4.0. They aren't stored in this repo; fetch one with:

```
python traces.py fetch friendsforever_flat
python traces.py check friendsforever_flat
```

`fetch` downloads a pinned version and refuses it if its SHA-256 doesn't match. `check` replays the trace two independent ways, on a plain Python string and by typing it into RGA and FugueMax, and checks they agree. `friendsforever_flat` is two people writing together, 26,078 edits (23,720 characters typed, 2,358 deleted); both CRDTs end with exactly its final text.

## Measuring the running system

`measure.py` runs the real thing (5 replica processes through the fake network by default), feeds the trace into one replica while bots type into the others, cuts the network in two, crashes and restarts a replica, then heals the network and times how long it takes until every replica has every accepted edit. It then checks every replica's whole document against its own list of accepted edits.

```
python traces.py fetch friendsforever_flat     (once)
python measure.py --text rga
python measure.py --text fuguemax --repeat 5 --label mine
python measure.py --trace-copies 4 --label big     (about 100,000 edits)
```

Results go to `results/measure-<label>.json` and `.csv`. `MEASURING.md` says exactly what each number means and what it doesn't include.

### Results

5 replicas, the `friendsforever_flat` trace fed into one replica at 2,000 edits a second plus a bot typing 10 edits a second into each of the others, a partition at 1/3 of the load, a crash at 1/2 and a restart at 2/3, then heal. RGA and FugueMax ran in turns with the same seeds. One warm-up run first, not counted. Median, with min to max in brackets.

| | RGA | FugueMax |
|---|---|---|
| **About 26,500 edits** (5 runs each) | | |
| Convergence after heal | 1.33 s (1.31–1.35) | 1.53 s (1.46–1.60) |
| Crashed replica: restart to ready | 0.23 s | 0.29 s |
| Peak memory per replica | 61 MiB | 75 MiB |
| Text-op bytes forwarded by the proxy | 13.9 MB | 18.9 MB |
| **About 106,000 edits** (3 runs each, 4 copies of the trace) | | |
| Convergence after heal | 2.39 s (2.32–2.57) | 2.72 s (2.58–3.26) |
| Crashed replica: restart to ready | 0.78 s | 0.99 s |
| Peak memory per replica | 173 MiB | 234 MiB |
| Text-op bytes forwarded by the proxy | 55 MB | 75 MB |

All 16 runs converged and passed the full check: every replica held exactly the accepted edits, with identical structure. Files: `results/measure-final-26k.*` and `results/measure-final-106k.*`.

What the numbers say:
- Each edit costs about 130 bytes per peer it's sent to with RGA and about 178 with FugueMax, at both sizes. FugueMax ops carry more fields (parent, side, right origin) than RGA's (the character before it).
- Memory grows with everything ever typed, deleted characters included: at 106,000 edits a replica holds about 96,600 characters, about 9,600 of them deleted, plus the whole edit log.
- The 106,000-edit runs are 4 people replaying the same real session into one document at once, so it's a load test made from one real session.

These are one laptop (Apple M-series, 16 GB, macOS, Python 3.9) running everything at once through a test proxy, on battery with Low Power Mode off. They describe this system on this machine and can't be compared with the Eg-walker paper's timings. The same runs with Low Power Mode on are kept as `results/measure-final-*-battery.*`: at 106,000 edits they took 3 to 19 s and got slower run after run.

## What it doesn't do yet

- fsync protects against a crashed process, and mostly against a crashed machine. On macOS a drive can still hold fsync'd data in its own cache, so a power cut could lose the last few edits.
- The set of replicas is fixed while it runs (2 to 10, chosen at start).
- FugueMax's guarantee is about runs of typing done while people can't see each other's edits. It doesn't promise anything about, say, editing inside someone else's word at the same time.
- Everything is kept forever (the edit log and tombstones), and a restarted replica replays its whole log.
- It only runs on macOS and Linux.

## What's next

- A memory breakdown with `tracemalloc` (how much is the document, how much the edit log, how much Python's own overhead).
- A throughput run at the highest edit rate the system takes. The measured runs feed edits at a fixed rate.
- A single real trace of 100,000+ edits, to replace the 4 copies of a smaller one.
- Snapshots, so a restarted replica doesn't replay its whole log, and a way to drop tombstones and old log entries once every replica has seen them.
