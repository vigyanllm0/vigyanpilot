#!/usr/bin/env python3
"""
VigyanLLM CRISPR — job engine (Waves 3 + 4.5).

Content-addressed, idempotent jobs whose state lives in a SQLite store
(primerforge/crispr/job_store.py), so every worker process of a
multi-worker deployment sees the same jobs and events.

  * job id = sha256 of the canonical task+spec JSON (+ cache version).
  * worker pool = ThreadPoolExecutor (CRISPR_JOB_WORKERS), one retry by
    default; failures are recorded with their traceback tail.
  * events carry a per-job monotonic seq (SSE clients resume with ?after=).
  * the per-IP rate limiter is also SQLite-backed (atomic across workers).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

from . import job_store

# Bump whenever job behaviour changes so content-addressed results from
# older code are never served as if they were current.
CACHE_VERSION = os.environ.get("CRISPR_CACHE_VERSION", "2")
WORKERS = int(os.environ.get("CRISPR_JOB_WORKERS", "2"))
MAX_RETRIES = int(os.environ.get("CRISPR_JOB_RETRIES", "1"))

_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    if _EXECUTOR is None:
        _EXECUTOR = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="crispr-job")
    return _EXECUTOR


def canonical_spec(task: str, spec: dict) -> str:
    return json.dumps({"task": task, "spec": spec, "cache_version": CACHE_VERSION},
                      sort_keys=True, separators=(",", ":"))


def job_id_for(task: str, spec: dict) -> str:
    return hashlib.sha256(canonical_spec(task, spec).encode()).hexdigest()[:16]


def rate_limit(scope: str, key: str, limit: int = 10, window_s: int = 60) -> tuple[bool, int]:
    """SQLite-backed fixed window shared by every worker process."""
    return job_store.rate_limit(scope, key, limit, window_s)


def submit(task: str, spec: dict, run: Callable[[dict], dict]) -> dict:
    """Submit (or return the cached result of) a content-addressed job."""
    job_id = job_id_for(task, spec)
    prior = job_store.get_job(job_id)
    # "cached" requires BOTH a succeeded row and its result payload: an orphan
    # result file from an older store must never masquerade as a finished job.
    if (prior and prior.get("status") == "succeeded"
            and job_store.read_result(job_id) is not None):
        return {"job_id": job_id, "status": "cached", "task": task}
    created = job_store.create_job(job_id, task, spec, MAX_RETRIES)
    if not created:
        job = job_store.get_job(job_id) or {}
        if job.get("status") in ("queued", "running"):
            return {"job_id": job_id, "status": job["status"], "task": task}
    else:
        job_store.append_event(job_id, "queued", task=task, spec_hash=job_id)
    with _LOCK:
        _executor().submit(_execute, job_id, run, spec)
    return {"job_id": job_id, "status": "queued", "task": task}


def _execute(job_id: str, run: Callable[[dict], dict], spec: dict) -> None:
    job = job_store.get_job(job_id) or {}
    attempt = int(job.get("attempts") or 0)
    max_retries = int(job.get("max_retries") or MAX_RETRIES)
    job_store.update_job(job_id, status="running", started_at=job_store._now(),
                         attempts=attempt + 1)
    job_store.append_event(job_id, "running", attempt=attempt + 1)
    while attempt <= max_retries:
        attempt += 1
        try:
            t0 = time.time()
            result = run(spec)
            elapsed = round(time.time() - t0, 3)
            path = job_store.write_result(job_id, result)
            # Persist the terminal event BEFORE flipping the job status: pollers
            # and SSE readers treat status="succeeded" as final, so the event log
            # must already contain the terminal event when they observe it.
            job_store.append_event(job_id, "succeeded", elapsed_s=elapsed, attempt=attempt)
            job_store.update_job(job_id, status="succeeded", finished_at=job_store._now(),
                                 elapsed_s=elapsed, attempts=attempt, result_path=path)
            return
        except Exception as exc:  # job failures are recorded, never silently dropped
            last_err = f"{type(exc).__name__}: {exc}"
            job_store.append_event(job_id, "attempt_failed", attempt=attempt,
                                   error=last_err,
                                   traceback=traceback.format_exc()[-2000:])
            if attempt <= max_retries:
                job_store.update_job(job_id, attempts=attempt + 1)
            time.sleep(0.1 * attempt)
    job_store.append_event(job_id, "failed", error=last_err, attempts=attempt)
    job_store.update_job(job_id, status="failed", finished_at=job_store._now(),
                         error=last_err, attempts=attempt)


def get(job_id: str) -> dict:
    job = job_store.get_job(job_id)
    if job is None:
        return {"status": "not_found", "job_id": job_id}
    result = job_store.read_result(job_id)
    if result is not None:
        job["result"] = result
    return job


def events(job_id: str, after: int = 0) -> list[dict]:
    return job_store.get_events(job_id, after=after)


def sse_stream(job_id: str, timeout_s: float = 30.0, after: int = 0) -> Iterator[str]:
    """Yield SSE frames for a job until it finishes or times out.

    `after` = last seq the client already saw, so reconnects never miss a
    terminal event (events are persisted in SQLite).
    """
    seen = after
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        for ev in events(job_id, after=seen):
            seen = ev["seq"]
            payload = {k: v for k, v in ev.items()
                       if k not in ("seq", "event", "traceback")}
            yield f"id: {ev['seq']}\nevent: {ev['event']}\ndata: {json.dumps(payload)}\n\n"
        job = get(job_id)
        if job.get("status") in ("succeeded", "failed", "not_found"):
            yield f"event: end\ndata: {json.dumps({'status': job.get('status')})}\n\n"
            return
        time.sleep(0.5)
    yield "event: timeout\ndata: {}\n\n"
