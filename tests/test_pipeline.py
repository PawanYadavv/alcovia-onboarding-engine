"""Needs Postgres (run inside docker: docker compose run --rm api pytest)."""
import uuid

import pytest

from app import db, pipeline
from app.quiet_hours import is_allowed


@pytest.fixture(scope="module", autouse=True)
def database():
    try:
        db.init()
    except Exception:
        pytest.skip("Postgres not available")


def student():
    u = uuid.uuid4().hex[:6]
    return {"name": f"Kid {u}", "parent_name": "Parent", "parent_phone": f"+9198{uuid.uuid4().int % 10**8:08d}",
            "parent_email": "p@example.com", "student_phone": None}


def test_duplicate_event_starts_onboarding_once():
    data, pid = student(), f"pay_{uuid.uuid4().hex}"
    with db.tx() as conn:
        first = pipeline.enter_pipeline(conn, "razorpay", pid, data)
    with db.tx() as conn:
        second = pipeline.enter_pipeline(conn, "razorpay", pid, data)          # webhook retry
        third = pipeline.enter_pipeline(conn, "admin_trial", "k1" + pid, data)  # trial for same kid
        sid = first["student_id"]
        n_msgs = conn.execute("SELECT count(*) AS n FROM notifications WHERE student_id=%s", (sid,)).fetchone()["n"]
    assert first["status"] == "started"
    assert second["status"] == "duplicate_event_ignored"
    assert third["status"] == "already_in_pipeline" and third["student_id"] == sid
    assert n_msgs == 3   # parent WhatsApp + parent email + CRO email, once only


class Crash(Exception):
    pass


@pytest.fixture
def send_any_hour():
    """Test DB only: allow sending at any hour so the test also works at night. Restored after."""
    from app import config
    with db.tx() as conn:
        config.put(conn, "send_window", {"start": "00:00", "end": "23:59:59", "timezone": "Asia/Kolkata"})
    yield
    with db.tx() as conn:
        config.put(conn, "send_window", config.DEFAULTS["send_window"])


def test_crash_after_send_does_not_send_twice(send_any_hour):
    """Worst moment to crash: provider already sent the SMS, but we did not save 'sent' yet."""
    from app import notify
    with db.tx() as conn:
        sid = pipeline.enter_pipeline(conn, "admin_trial", uuid.uuid4().hex, student())["student_id"]

    def deliver_job():
        return conn.execute("SELECT * FROM jobs WHERE student_id=%s AND type='deliver' ORDER BY id LIMIT 1 FOR UPDATE",
                            (sid,)).fetchone()

    # 1) Worker sends, then "crashes" before commit -> our DB changes roll back.
    with pytest.raises(Crash):
        with db.tx() as conn:
            job = deliver_job()
            assert notify.deliver(conn, job) == "sent"
            raise Crash()

    with db.tx() as conn:
        job = deliver_job()
        n = conn.execute("SELECT * FROM notifications WHERE id=%s", (job["payload"]["notification_id"],)).fetchone()
        assert n["status"] == "queued"                      # we lost our 'sent' mark...
        # 2) After restart the job runs again.
        assert notify.deliver(conn, job) == "sent"
        sent = conn.execute("SELECT count(*) AS c FROM outbox WHERE provider_ref=%s", (n["dedupe_key"],)).fetchone()
    assert sent["c"] == 1                                   # ...but the parent got it exactly once


def test_reminder_is_scheduled_inside_send_window():
    with db.tx() as conn:
        sid = pipeline.enter_pipeline(conn, "admin_trial", uuid.uuid4().hex, student())["student_id"]
        job = conn.execute("SELECT run_at FROM jobs WHERE student_id=%s AND type='reminder'", (sid,)).fetchone()
        window = {"start": "08:00", "end": "20:00", "timezone": "Asia/Kolkata"}
    assert is_allowed(job["run_at"], window)
