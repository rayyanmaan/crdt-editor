"""bench.py's workloads still run (at a tiny size), so the benchmark can't
quietly break as the code changes. The timings themselves aren't tested."""

import pytest

import bench


@pytest.mark.parametrize("algorithm", bench.ALGORITHMS)
@pytest.mark.parametrize("workload", bench.WORKLOADS, ids=lambda w: w.__name__)
def test_every_workload_runs(workload, algorithm):
    workload(algorithm, 120)
