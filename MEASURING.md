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

## How runs are done

- One untimed warm-up, then 5 fresh repetitions for headline numbers (3 for stretch experiments, labelled as such), reporting the median and min to max. Failures and timeouts are kept.
- The order of algorithms is alternated between repetitions.
- Each result records: the commit, Python and websockets versions, OS, CPU and memory, fsync on, command sizes, random seed, trace file hash, number of replicas, faults, edit rate and polling interval.
- Other apps closed, laptop on power.
- Everything runs on one laptop, in Python, through a test proxy. The numbers describe this system on this machine; they aren't comparable with the Eg-walker paper's optimized in-memory timings.
