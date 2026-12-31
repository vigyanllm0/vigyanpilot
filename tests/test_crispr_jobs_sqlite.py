"""CRISPR Wave 4.5: SQLite job store shared by multiple workers."""
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest


@pytest.fixture
def shared_jobs(tmp_path, monkeypatch):
    from primerforge.crispr import job_store, jobs
    monkeypatch.setattr(job_store, "JOBS_ROOT", tmp_path / "jobs")
    monkeypatch.setattr(job_store, "DB_PATH", tmp_path / "jobs" / "jobs.sqlite")
    # fresh thread-local connections
    job_store._local.__dict__.clear()
    monkeypatch.setattr(jobs, "_EXECUTOR", None, raising=False)
    yield job_store, jobs
    job_store._local.__dict__.clear()


def _wait_terminal(jobs, job_ids, timeout_s=60):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        states = [jobs.get(j).get("status") for j in job_ids]
        if all(s in ("succeeded", "failed", "cached") for s in states):
            return states
        time.sleep(0.1)
    return [jobs.get(j).get("status") for j in job_ids]


def test_four_workers_twenty_jobs_and_restart(shared_jobs):
    job_store, jobs = shared_jobs
    submitted: list[str] = []
    errors: list[str] = []

    def worker(wid: int):
        try:
            for i in range(5):
                spec = {"worker": wid, "n": i, "payload": "A" * ((wid + 1) * 10 + i)}
                sub = jobs.submit("worker_task", spec, lambda sp: {"value": sp["payload"] * 2})
                submitted.append(sub["job_id"])
        except Exception as exc:  # collect, assert outside the thread
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert len(submitted) == 20
    assert len(set(submitted)) == 20  # distinct specs -> distinct ids

    states = _wait_terminal(jobs, submitted)
    assert all(s in ("succeeded", "cached") for s in states), states
    for jid in submitted:
        job = jobs.get(jid)
        assert job["result"]["value"]
        evs = jobs.events(jid)
        assert evs[0]["event"] == "queued" and evs[-1]["event"] in ("succeeded",)

    # Simulated worker restart: drop every cached connection and re-read.
    job_store._local.__dict__.clear()
    for jid in submitted:
        job = jobs.get(jid)
        assert job["status"] in ("succeeded", "cached")
        assert job["result"]["value"]

    # Terminal events survive a reconnect (SSE resume contract).
    jid = submitted[0]
    last_seq = max(e["seq"] for e in jobs.events(jid))
    frames = list(jobs.sse_stream(jid, timeout_s=2, after=last_seq))
    assert any('"status": "succeeded"' in f for f in frames), frames


def test_rate_limit_shared_across_threads(shared_jobs):
    job_store, jobs = shared_jobs
    results: list[bool] = []

    def hit():
        ok, _retry = jobs.rate_limit("probe", "1.2.3.4", limit=3, window_s=60)
        results.append(ok)

    threads = [threading.Thread(target=hit) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 3 and results.count(False) == 3, results
    ok, retry = jobs.rate_limit("probe", "5.6.7.8", limit=3, window_s=60)
    assert ok and 0 < retry <= 60


def test_cached_result_is_not_rerun(shared_jobs):
    job_store, jobs = shared_jobs
    calls = []

    def runner(spec):
        calls.append(spec)
        return {"ok": spec["x"]}

    first = jobs.submit("cache_task", {"x": 1}, runner)
    _wait_terminal(jobs, [first["job_id"]])
    second = jobs.submit("cache_task", {"x": 1}, runner)
    assert second["status"] == "cached"
    assert len(calls) == 1
