"""Durable job queue on Postgres.

- A job is a row. Server restarts -> the row is still there -> it still runs.
- dedupe_key UNIQUE -> scheduling the same job twice is a no-op.
- FOR UPDATE SKIP LOCKED -> many workers can run, a job is taken by only one.
- The job's work and 'status=done' commit in ONE transaction. Crash in the middle ->
  everything rolls back and the job simply runs again.
"""
import logging
from datetime import timedelta

from . import config
from .db import Jsonb, tx

log = logging.getLogger("jobs")
MAX_JOB_ERRORS = 5


def schedule(conn, type_, student_id, payload, run_at, dedupe_key):
    conn.execute(
        "INSERT INTO jobs (type, student_id, payload, run_at, dedupe_key, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (dedupe_key) DO NOTHING",
        (type_, student_id, Jsonb(payload), run_at, dedupe_key, config.now(conn)),
    )


class RetryAt(Exception):
    """A handler raises this to say 'run me again at this time' (retry / quiet hours)."""
    def __init__(self, when, note=""):
        self.when, self.note = when, note


def run_one(handlers, until=None) -> bool:
    """Claim and run ONE due job. Returns False if nothing is due.
    `until` is used by fast-forward: run jobs due up to that time, moving the clock as we go."""
    job_id = None
    try:
        with tx() as conn:
            limit = until or config.now(conn)
            job = conn.execute(
                "SELECT * FROM jobs WHERE status = 'pending' AND run_at <= %s "
                "ORDER BY run_at, id LIMIT 1 FOR UPDATE SKIP LOCKED",
                (limit,),
            ).fetchone()
            if not job:
                return False
            job_id = job["id"]
            if until:                       # fast-forward: jump the clock to this job's time
                config.move_clock_to(conn, job["run_at"])
            try:
                note = handlers[job["type"]](conn, job)
                conn.execute(
                    "UPDATE jobs SET status = 'done', note = %s, finished_at = %s WHERE id = %s",
                    (note, config.now(conn), job_id),
                )
            except RetryAt as r:
                conn.execute(
                    "UPDATE jobs SET run_at = %s, attempts = attempts + 1, note = %s WHERE id = %s",
                    (r.when, r.note, job_id),
                )
        return True
    except Exception as e:  # a bug or DB error: never lose the job, never fail silently
        log.exception("job %s failed", job_id)
        if job_id:
            _record_crash(job_id, e)
        return True


def _record_crash(job_id, err):
    with tx() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id = %s FOR UPDATE", (job_id,)).fetchone()
        n = job["attempts"] + 1
        if n >= MAX_JOB_ERRORS:
            conn.execute("UPDATE jobs SET status = 'failed', attempts = %s, note = %s WHERE id = %s",
                         (n, str(err)[:500], job_id))
            conn.execute(
                "INSERT INTO attention (student_id, kind, message, created_at, dedupe_key) "
                "VALUES (%s, 'job_failed', %s, %s, %s) ON CONFLICT DO NOTHING",
                (job["student_id"], f"Job {job['type']} failed {n} times: {err}", config.now(conn), f"job:{job_id}"),
            )
        else:
            conn.execute("UPDATE jobs SET attempts = %s, note = %s, run_at = %s WHERE id = %s",
                         (n, str(err)[:500], config.now(conn) + timedelta(minutes=n), job_id))


def fast_forward(handlers, target) -> int:
    """Demo helper: run every job due before `target`, in time order, then set clock = target."""
    count = 0
    while run_one(handlers, until=target):
        count += 1
    with tx() as conn:
        config.move_clock_to(conn, target)
    return count
