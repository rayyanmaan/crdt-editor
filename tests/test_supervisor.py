"""run.py as a supervisor: start, crash and restart replicas on command.

These start the real run.py, which starts the real replicas.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from cluster import ROOT, TEST_BASE_PORT, send_command, wait_until
from config import HOST, REPLICA_IDS

SUPERVISOR = TEST_BASE_PORT - 1


def supervisor(msg):
    return send_command(SUPERVISOR, msg)


def replica(rid, msg):
    return send_command(TEST_BASE_PORT + REPLICA_IDS.index(rid), msg)


def pid_alive(pid):
    try:
        os.kill(pid, 0)  # signal 0 checks the process exists without touching it
        return True
    except ProcessLookupError:
        return False


def all_running(proc):
    """The supervisor's status once every replica is running, else None.

    Also checks that the run.py we started is still alive: if it couldn't get
    its port, a leftover supervisor from another run might be answering.
    """
    if proc.poll() is not None:
        raise AssertionError(f"run.py exited with code {proc.returncode}")
    status = supervisor({"type": "status"})
    if all(r["running"] for r in status["replicas"].values()):
        return status
    return None


def child_pids(proc):
    out = subprocess.run(["pgrep", "-P", str(proc.pid)], capture_output=True, text=True).stdout
    return [int(p) for p in out.split()]


@pytest.fixture
def run_py_text():
    """Which text CRDT run_py starts the replicas with. A test can change it
    with @pytest.mark.parametrize("run_py_text", [...])."""
    return "rga"


@pytest.fixture
def run_py_replicas():
    """How many replicas run_py starts. A test can change it with
    @pytest.mark.parametrize("run_py_replicas", [5])."""
    return 3


@pytest.fixture
def run_py(tmp_path, run_py_text, run_py_replicas):
    env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(tmp_path / "data"),
           "CRDT_TEXT": run_py_text, "CRDT_REPLICAS": str(run_py_replicas)}
    with open(tmp_path / "run.log", "w") as log:
        proc = subprocess.Popen(
            [sys.executable, "run.py"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT
        )
    try:
        wait_until(lambda: all_running(proc))
        yield proc
    finally:
        # Note every child now, including ones restarted during the test,
        # so they can be force-killed if run.py fails to stop them.
        children = child_pids(proc) if proc.poll() is None else []
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for pid in children:
            if pid_alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_supervisor_starts_all_replicas(run_py):
    status = supervisor({"type": "status"})
    assert set(status["replicas"]) == set(REPLICA_IDS)
    assert all(r["running"] for r in status["replicas"].values())


def test_kill_crashes_a_replica_and_start_brings_it_back(run_py):
    wait_until(lambda: replica("A", {"type": "get_state"})["peers"]["B"]["status"] == "up")
    old_pid = supervisor({"type": "status"})["replicas"]["B"]["pid"]
    old_inc = replica("B", {"type": "get_state"})["incarnation"]

    status = supervisor({"type": "kill", "replica": "B"})
    assert status["replicas"]["B"]["running"] is False
    assert not pid_alive(old_pid)
    wait_until(lambda: replica("A", {"type": "get_state"})["peers"]["B"]["status"] == "suspected", timeout=6)

    status = supervisor({"type": "start", "replica": "B"})
    assert status["replicas"]["B"]["running"] is True
    new_inc = wait_until(lambda: replica("B", {"type": "get_state"})["incarnation"])
    assert new_inc != old_inc
    wait_until(lambda: replica("A", {"type": "get_state"})["peers"]["B"]["status"] == "up")


def test_bad_supervisor_commands_get_an_error(run_py):
    assert supervisor({"type": "kill", "replica": "Z"})["type"] == "error"
    assert supervisor({"type": "increment"})["type"] == "error"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["kill", "ctrl-c"])
def test_stopping_run_py_stops_every_replica(run_py, sig):
    pids = [r["pid"] for r in supervisor({"type": "status"})["replicas"].values()]
    run_py.send_signal(sig)
    run_py.wait(timeout=10)
    wait_until(lambda: not any(pid_alive(p) for p in pids), timeout=5)


def children_running(run_py, rid):
    """PIDs of run.py's own child processes that are replica `rid`."""
    out = subprocess.run(
        ["pgrep", "-P", str(run_py.pid), "-f", f"replica.py {rid}"],
        capture_output=True, text=True,
    ).stdout
    return [int(p) for p in out.split()]


def test_simultaneous_starts_launch_only_one_replica(run_py):
    supervisor({"type": "kill", "replica": "B"})

    # Several dashboards press "start" at the same moment.
    with ThreadPoolExecutor(10) as pool:
        replies = list(pool.map(lambda _: supervisor({"type": "start", "replica": "B"}), range(10)))

    assert all(r["replicas"]["B"]["running"] for r in replies)
    wait_until(lambda: replica("B", {"type": "get_state"}))
    # Exactly one B, and it's the one the supervisor is tracking.
    tracked = supervisor({"type": "status"})["replicas"]["B"]["pid"]
    assert children_running(run_py, "B") == [tracked]


def test_bad_supervisor_input_keeps_the_connection_working(run_py):
    bad_messages = [
        {"type": "kill", "replica": []},  # not a string (and can't be a dict key)
        {"type": "kill", "replica": {"x": 1}},
        {"type": "sync", "from": "A", "inc": 1},  # a replica message, not a supervisor command
        {"type": "get_state"},  # a replica command
    ]
    with connect(f"ws://{HOST}:{SUPERVISOR}") as ws:
        for bad in bad_messages:
            ws.send(json.dumps({"v": 1, **bad}))
            assert json.loads(ws.recv(timeout=2))["type"] == "error", bad
            ws.send(json.dumps({"v": 1, "type": "status"}))
            assert json.loads(ws.recv(timeout=2))["type"] == "status", bad


def test_two_starts_at_once_inside_the_supervisor(monkeypatch):
    """The same race, made deterministic: call start() twice concurrently.

    start() checks "is it running?" and then waits for the process to launch.
    Without a lock, the second call can pass the check during that wait.
    """
    monkeypatch.setenv("CRDT_BASE_PORT", str(TEST_BASE_PORT))  # children use test ports
    from run import Supervisor

    def my_b_children():
        out = subprocess.run(
            ["pgrep", "-P", str(os.getpid()), "-f", "replica.py B"],
            capture_output=True, text=True,
        ).stdout
        return [int(p) for p in out.split()]

    async def scenario():
        sup = Supervisor()
        try:
            await asyncio.gather(sup.start("B"), sup.start("B"))
            return my_b_children(), sup.procs["B"].pid
        finally:
            await sup.kill("B")

    try:
        children, tracked = asyncio.run(scenario())
        assert children == [tracked]
    finally:
        for pid in my_b_children():  # anything the supervisor lost track of
            os.kill(pid, signal.SIGKILL)


def test_supervisor_serves_the_dashboard_page(run_py):
    with urllib.request.urlopen(f"http://{HOST}:{SUPERVISOR}/", timeout=2) as page:
        assert page.status == 200
        assert page.headers["Content-Type"].startswith("text/html")
        assert "<title>CRDT replicas</title>" in page.read().decode()

    with pytest.raises(urllib.error.HTTPError) as missing:
        urllib.request.urlopen(f"http://{HOST}:{SUPERVISOR}/nope", timeout=2)
    assert missing.value.code == 404
    missing.value.close()  # otherwise its connection stays open and slows run.py's shutdown


def test_status_tells_the_dashboard_where_each_replica_listens(run_py):
    replicas = supervisor({"type": "status"})["replicas"]
    for i, rid in enumerate(REPLICA_IDS):
        assert replicas[rid]["port"] == TEST_BASE_PORT + i


@pytest.mark.parametrize("origin", ["http://evil.example", "null"])
def test_supervisor_rejects_commands_from_other_websites(run_py, origin):
    with pytest.raises(InvalidStatus) as refused:
        with connect(f"ws://{HOST}:{SUPERVISOR}", origin=origin, open_timeout=2) as ws:
            ws.send(json.dumps({"v": 1, "type": "kill", "replica": "A"}))
            ws.recv(timeout=2)
    assert refused.value.response.status_code == 403
    assert supervisor({"type": "status"})["replicas"]["A"]["running"]


def test_supervisor_accepts_its_own_dashboard_page(run_py):
    with connect(f"ws://{HOST}:{SUPERVISOR}", origin=f"http://localhost:{SUPERVISOR}") as ws:
        ws.send(json.dumps({"v": 1, "type": "status"}))
        assert json.loads(ws.recv(timeout=2))["type"] == "status"


def test_dashboard_page_ignores_a_query_string(run_py):
    with urllib.request.urlopen(f"http://{HOST}:{SUPERVISOR}/?from=bookmark", timeout=2) as page:
        assert page.status == 200


def test_fresh_refuses_while_replicas_are_running(run_py, tmp_path):
    env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(tmp_path / "data")}
    wait_until(lambda: replica("A", {"type": "get_state"}))
    second = subprocess.Popen([sys.executable, "run.py", "--fresh"], cwd=ROOT, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        _, stderr = second.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        second.send_signal(signal.SIGTERM)
        second.communicate(timeout=10)
        raise AssertionError("run.py --fresh started instead of refusing")
    assert second.returncode != 0
    assert "still running" in stderr
    assert (tmp_path / "data" / "A" / "incarnation").exists()  # nothing deleted


def test_fresh_deletes_saved_state_when_nothing_is_running(tmp_path):
    data = tmp_path / "data"
    (data / "A").mkdir(parents=True)
    (data / "A" / "ops.log").write_text('{"x": 1}\n')
    (data / "notes").mkdir()  # not a replica's folder: left alone
    env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(data)}
    proc = subprocess.Popen([sys.executable, "run.py", "--fresh"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_until(lambda: replica("A", {"type": "get_state"}))
        assert replica("A", {"type": "get_state"})["recovered_ops"] == 0
        assert (data / "notes").exists()
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)


def test_text_option_reaches_every_replica_and_every_restart(tmp_path):
    env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(tmp_path / "data")}
    env.pop("CRDT_TEXT", None)
    proc = subprocess.Popen([sys.executable, "run.py", "--text", "fuguemax"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for rid in REPLICA_IDS:
            assert wait_until(lambda: replica(rid, {"type": "get_state"}))["text_algorithm"] == "fuguemax"
        supervisor({"type": "kill", "replica": "B"})
        supervisor({"type": "start", "replica": "B"})
        assert wait_until(lambda: replica("B", {"type": "get_state"}))["text_algorithm"] == "fuguemax"
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)


@pytest.mark.parametrize("folder, expected", [
    ({"ops.log": '{"x": 1}\n'}, "written by rga"),  # from before meta.json: RGA
    ({"meta.json": '{"format": 2, "text_algorithm": "fuguemax"}'}, "damaged or from a newer version"),
])
def test_starting_with_a_different_algorithm_than_the_saved_data_explains_itself(tmp_path, folder, expected):
    data = tmp_path / "data"
    (data / "A").mkdir(parents=True)
    for name, content in folder.items():
        (data / "A" / name).write_text(content)
    env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(data)}
    proc = subprocess.Popen([sys.executable, "run.py", "--text", "fuguemax"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        _, stderr = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        # It started instead of refusing. SIGTERM, so it stops its replicas too.
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=10)
        raise AssertionError("run.py started instead of refusing")
    assert proc.returncode != 0
    assert expected in stderr and "--fresh" in stderr


@pytest.mark.parametrize("count, ok", [("1", False), ("2", True), ("5", True), ("10", True), ("11", False)])
def test_the_replica_count_must_be_2_to_10(count, ok):
    done = subprocess.run([sys.executable, "-c", "import config; print(''.join(config.REPLICA_IDS))"],
                          cwd=ROOT, env={**os.environ, "CRDT_REPLICAS": count}, capture_output=True, text=True,
                          timeout=30)
    assert (done.returncode == 0) == ok, done.stderr
    if ok:
        assert done.stdout.strip() == "ABCDEFGHIJ"[:int(count)]


# ---- a port that's already taken ---------------------------------------------------------

def taken(port):
    """Something else listening on `port`, like another program on the professor's laptop."""
    import socket
    s = socket.socket()
    s.bind((HOST, port))
    s.listen()
    return s


def test_run_py_says_how_to_move_when_a_port_is_taken(tmp_path):
    # The fake network's ports come first, so taking one stops run.py
    # before any replica is started: nothing is left running.
    blocker = taken(TEST_BASE_PORT + 10)
    try:
        env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(tmp_path)}
        p = subprocess.run([sys.executable, "run.py"], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=30)
    finally:
        blocker.close()
    assert p.returncode == 1
    assert "already in use" in p.stderr and "CRDT_BASE_PORT=9001" in p.stderr
    assert "Traceback" not in p.stderr


def test_a_replica_says_its_port_is_taken(tmp_path):
    blocker = taken(TEST_BASE_PORT)
    try:
        env = {**os.environ, "CRDT_BASE_PORT": str(TEST_BASE_PORT), "CRDT_DATA_DIR": str(tmp_path)}
        p = subprocess.run([sys.executable, "replica.py", "A"], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=30)
    finally:
        blocker.close()
    assert p.returncode == 1
    assert f"port {TEST_BASE_PORT} is already in use" in p.stderr
    assert "Traceback" not in p.stderr
