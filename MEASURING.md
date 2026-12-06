# What the measurements mean

These definitions are fixed before any measuring, so the numbers can't drift to fit the results. `bench.py` and (later) `measure.py` follow them.

## Correctness, checked on every run

- **Accepted op:** a character insert or delete whose command got a success reply. By then it's on disk at the replica that accepted it.
- **Converged:** every replica has applied every op in the harness's list of accepted ops. That list is kept by the harness itself, not read from the replicas being checked. Also: nothing waiting in any buffer, nothing rejected, and every replica's full structure is identical (every character with what it was typed after, or its parent, side and right origin for FugueMax, and whether it's deleted). For a run that only replays a trace, the text must also equal the text worked out independently by applying the trace to a plain Python string.
- A run that doesn't converge counts as a failure and is reported, not dropped.

## What's measured

- **Convergence time:** from the moment the supervisor actually applies "heal" (it records the time) until converged. Writers are stopped and the list of accepted ops is frozen before healing. Progress is polled with a light status call; the full check runs after the clock stops. The polling interval is reported with the result.
- **Restart time:** from starting a killed replica until it answers, measured separately from convergence.
- **Bytes:** the JSON payload bytes of messages between replicas, per link and per message type: received by the proxy, forwarded (copies from duplication counted), and dropped. These are not bytes on the wire: WebSocket framing, TCP and the extra hop through the proxy aren't included. Messages a replica drops before they reach the proxy (a full outbox) are counted separately.
- **Memory:** each process's resident memory (current and peak) in normal runs. Separate runs use Python's `tracemalloc` for a breakdown, because tracing slows everything down. Object counts (nodes, tombstones, log entries, buffered ops) explain the growth, but they aren't bytes and aren't added up: a tombstone is a node with a flag, not extra storage.
- **Throughput:** unique character ops applied per second per replica. One command of 1,000 characters is 1,000 ops but one fsync, so commands, ops and network messages are reported separately. The same op applied on five replicas is still one edit.

## How `measure.py` does it

- One run: `run.py` with N replicas (5 by default) and a fresh temporary data folder. The trace is fed into replica A with the test-only `inject` command (ops that were already made, replayed under their own origin, `trace#1`); bot typists type into the other replicas at random places at a fixed rate. Every success reply's ops go into the harness's manifest.
- `--trace-copies N` feeds the trace N times, as N separate authors (`trace#1` ... `trace#N`), each into a different replica (never the one that gets crashed), batches taking turns. That's how the runs reach about 100,000 edits from one 26,078-edit trace: a load test of N people replaying the same real session into one document at once, not a recording of a 100,000-edit session. With more than one copy there's no known final text, so only the op check applies.
- Faults, by progress through the load: at 1/3 a partition (the first half of the replicas against the rest), at 1/2 a crash (SIGKILL) of a replica on the far side, at 2/3 its restart. The crashed replica's bot is paused before the kill, so no edit is in flight when it dies (otherwise an edit could be saved but its reply lost, and be on disk but not in the manifest).
- Then the writers stop (checked, not assumed), the manifest is frozen, and the network is healed. Convergence is polled with `get_status`: every replica's received and applied counts per origin equal the manifest's, with nothing buffered or rejected. Each poll asks every replica in turn and then sleeps 0.05 s, so convergence can be noticed up to one polling round late; the average round time is recorded with the result.
- The clock starts just before measure.py asks run.py to heal, and is read by measure.py itself. It includes the heal request's round trip (recorded, about a millisecond). Times from two processes aren't subtracted, because on some setups (macOS with Python 3.9) their clocks aren't guaranteed to match.
- The full check (`verify` in measure.py) replays every accepted op into the harness's own copy of the document, in this process, and every replica's whole structure must equal it: order, content, what each character was typed after, and deletions. Each replica's text must also be exactly its structure's visible characters. So a lost op, wrong content or a wrong delete is caught even if every replica has the same mistake. The replay uses the same CRDT code as the replicas, so it can't catch a bug in the ordering rule itself; the CRDTs' own tests (including the comparison with the old implementations) cover that. It also checks the per-origin counts, the buffer and rejections, and, for trace-only runs, the trace's own final text.
- Memory and traffic counters are read right after convergence, before the full check, whose big temporary copies would otherwise inflate them.
- If a bot's command was sent but no reply came, the harness can't know whether the replica accepted it. The run then uses a looser check (marked in the result as `strict_check: false`): every accepted op present and exactly as accepted, every accepted delete applied, all replicas identical, but extra ops allowed. A request that couldn't even be sent doesn't count.
- Recorded per run: convergence time, restart-to-ready time, proxy bytes per message type (received, forwarded, dropped; also per link), messages replicas didn't send (link down, outbox full, link failed), how late the proxy's event loop ran, each replica's current and peak memory and its node, tombstone and log counts (the crashed replica's from just before the crash too, since a crash wipes them), the trace's SHA-256, the seed and every setting. Memory is the replica processes only, not run.py or the proxy.
- A run that stops with an error is saved as a failure, and results are written after every run, so a later failure can't lose earlier ones.
- The harness is tested (`tests/test_measure.py`): a run with an op missing everywhere, a delete not applied, a damaged structure, an op left waiting, a rejected origin or the wrong final text must fail the check.
- Not done yet: `tracemalloc` breakdowns, and a separate throughput run at the highest rate the system takes (the measured runs feed edits at a fixed rate, so their op counts per second are the load offered, not a maximum).

## How runs are done

- One untimed warm-up, then 5 fresh repetitions for headline numbers (3 for stretch experiments, labelled as such), reporting the median and min to max. Failures and timeouts are kept.
- The order of algorithms is alternated between repetitions (`--text rga,fuguemax` runs them in turns, each round with one seed for both, so the bots make the same random choices; how many edits they get in before the load ends still depends on timing, so the counts can differ by a few).
- Each result records: the commit, Python and websockets versions, OS, CPU and memory, fsync on, command sizes, random seed, trace file hash, number of replicas, faults, edit rate and polling interval.
- Other apps closed, Low Power Mode off (the final runs were on battery with it off; on this Apple Silicon laptop that doesn't slow the CPU, and Low Power Mode does). measure.py records the power source and Low Power Mode with every result (macOS), because on battery macOS slows the CPU and timings stop being comparable.
- Everything runs on one laptop, in Python, through a test proxy. The numbers describe this system on this machine; they aren't comparable with the Eg-walker paper's optimized in-memory timings.
