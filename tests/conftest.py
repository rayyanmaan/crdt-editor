import pytest

from cluster import Cluster, wait_until
from config import REPLICA_IDS


def all_links_up(cluster):
    """Every replica we started is alive and has heard from every peer recently.

    Checking our own processes are alive matters: if one couldn't bind its
    port, a leftover replica from another run might be answering instead.
    """
    cluster.all_alive()
    for rid in REPLICA_IDS:
        peers = cluster.state(rid)["peers"]
        if any(p["status"] != "up" for p in peers.values()):
            return False
    return True


@pytest.fixture(autouse=True)
def replicas_save_to_a_temporary_folder(tmp_path, monkeypatch):
    """Replica objects made inside a test save under tmp_path, never in the
    real data/ folder. (Replica processes get CRDT_DATA_DIR from Cluster.)"""
    import replica
    monkeypatch.setattr(replica, "DATA_DIR", str(tmp_path / "unit-data"))


@pytest.fixture
def text_algorithm():
    """Which text CRDT the cluster runs. A test module can override this
    fixture with params=[...] to run every test for several algorithms."""
    return "rga"


@pytest.fixture
def cluster(tmp_path, text_algorithm):
    """Three running replicas, all connected. Killed after the test."""
    c = Cluster(str(tmp_path), extra_env={"CRDT_TEXT": text_algorithm})
    try:
        c.start_all()
        wait_until(lambda: all_links_up(c))
        yield c
    finally:
        c.stop_all()
