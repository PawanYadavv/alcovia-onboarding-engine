"""The onboarding pipeline.

Stages:  form_pending -> app_pending -> in_app_onboarding -> active
Rule: the stage is changed ONLY by set_stage(), inside the same transaction as the event
that caused it. So the admin panel (which just reads students.stage) always shows reality.
"""
import hashlib
import os
import secrets
import uuid
from datetime import timedelta

from . import config, jobs, notify, questions
from .db import Jsonb
from .quiet_hours import local_date, next_allowed, next_local_time

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
REMINDER_STAGES = {"form_pending", "app_pending"}


class AppError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------- Stage 1: trigger (payment or trial, same path) ----------------

def enter_pipeline(conn, source, external_id, data):
    now = config.now(conn)
    ev = conn.execute(
        "INSERT INTO trigger_events (source, external_id, received_at) VALUES (%s,%s,%s) "
        "ON CONFLICT (source, external_id) DO NOTHING RETURNING id",
        (source, external_id, now),
    ).fetchone()
    if not ev:  # duplicate webhook / retry / double click
        old = conn.execute("SELECT student_id FROM trigger_events WHERE source=%s AND external_id=%s",
                           (source, external_id)).fetchone()
        return {"status": "duplicate_event_ignored", "student_id": old["student_id"]}

    s = conn.execute(
        "INSERT INTO students (name, parent_name, parent_phone, parent_email, student_phone, cro_id, source, "
        "stage, stage_entered_at, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'form_pending',%s,%s) "
        "ON CONFLICT (parent_phone, name) DO NOTHING RETURNING *",
        (data["name"], data["parent_name"], data["parent_phone"], data.get("parent_email"),
         data.get("student_phone"), _pick_cro(conn), source, now, now),
    ).fetchone()
    if not s:  # different event, same kid (e.g. trial then payment): don't restart onboarding
        s = conn.execute("SELECT id FROM students WHERE parent_phone=%s AND name=%s",
                         (data["parent_phone"], data["name"])).fetchone()
        conn.execute("UPDATE trigger_events SET student_id=%s WHERE id=%s", (s["id"], ev["id"]))
        return {"status": "already_in_pipeline", "student_id": s["id"]}

    conn.execute("UPDATE trigger_events SET student_id=%s WHERE id=%s", (s["id"], ev["id"]))
    conn.execute("INSERT INTO stage_history (student_id, from_stage, to_stage, reason, at) VALUES (%s,NULL,%s,%s,%s)",
                 (s["id"], "form_pending", f"{source}:{external_id}", now))
    _start_stage(conn, s)
    return {"status": "started", "student_id": s["id"]}


def _pick_cro(conn):
    """Least-loaded CRO (fewest students not yet active)."""
    cros = [c["id"] for c in config.get(conn, "cros")]
    load = {r["cro_id"]: r["n"] for r in conn.execute(
        "SELECT cro_id, count(*) AS n FROM students WHERE stage <> 'active' GROUP BY cro_id")}
    return min(cros, key=lambda c: load.get(c, 0))


# ---------------- helpers ----------------

def get_student(conn, sid, lock=False):
    s = conn.execute("SELECT * FROM students WHERE id=%s" + (" FOR UPDATE" if lock else ""), (sid,)).fetchone()
    if not s:
        raise AppError("Student not found", 404)
    return s


def contacts(conn, s):
    cro = next(c for c in config.get(conn, "cros") if c["id"] == s["cro_id"])
    return {
        "parent": {"phone": s["parent_phone"], "email": s["parent_email"]},
        "student": {"phone": s["student_phone"]},
        "cro": {"phone": cro["phone"], "email": cro["email"]},
    }


def _data(s, **extra):
    return {"student_name": s["name"], "parent_name": s["parent_name"], "parent_phone": s["parent_phone"],
            "stage": s["stage"], **extra}


def send(conn, s, recipient, template, key, manual=False, **extra):
    notify.queue(conn, s["id"], recipient, contacts(conn, s)[recipient], template, _data(s, **extra), key, manual)


def set_stage(conn, s, to_stage, reason):
    now = config.now(conn)
    # "WHERE stage = old" = compare-and-set: two racing events cannot both move the stage.
    row = conn.execute(
        "UPDATE students SET stage=%s, stage_entered_at=%s, reminders_sent=0, escalated=FALSE "
        "WHERE id=%s AND stage=%s RETURNING *", (to_stage, now, s["id"], s["stage"])).fetchone()
    if not row:
        raise AppError("Stage changed meanwhile, please retry", 409)
    conn.execute("INSERT INTO stage_history (student_id, from_stage, to_stage, reason, at) VALUES (%s,%s,%s,%s,%s)",
                 (s["id"], s["stage"], to_stage, reason, now))
    # Old stage's reminders are no longer relevant.
    conn.execute("UPDATE jobs SET status='cancelled', note='stage changed' "
                 "WHERE student_id=%s AND type='reminder' AND status='pending'", (s["id"],))
    conn.execute("UPDATE attention SET resolved_at=%s WHERE student_id=%s AND kind='escalated' AND resolved_at IS NULL",
                 (now, s["id"]))
    return row


# ---------------- Secure links ----------------

def new_link(conn, s, purpose):
    """Random 256-bit token. Only its hash is stored. Expires. Points to ONE student only."""
    token = secrets.token_urlsafe(32)
    now = config.now(conn)
    conn.execute("INSERT INTO links (student_id, purpose, token_hash, expires_at, created_at) VALUES (%s,%s,%s,%s,%s)",
                 (s["id"], purpose, _hash(token), now + timedelta(hours=config.get(conn, "link_expiry_hours")), now))
    return f"{BASE_URL}/form/{token}" if purpose == "parent_form" else f"{BASE_URL}/d/{token}"


def check_link(conn, token, purpose, allow_used=False):
    link = conn.execute("SELECT * FROM links WHERE token_hash=%s AND purpose=%s", (_hash(token), purpose)).fetchone()
    if not link or link["revoked_at"]:
        raise AppError("This link is not valid", 404)
    if link["expires_at"] < config.now(conn):
        raise AppError("This link has expired. Please contact your Alcovia CRO for a new one.", 410)
    if link["used_at"] and not allow_used:
        raise AppError("This form was already submitted", 409)
    return link


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------- Stage 2-4: messages + reminders ----------------

def _start_stage(conn, s):
    key = f"s{s['id']}:{s['stage']}:intro"
    hours = config.get(conn, "link_expiry_hours")
    if s["stage"] == "form_pending":
        send(conn, s, "parent", "parent_form_link", key, link=new_link(conn, s, "parent_form"), expiry_hours=hours)
        send(conn, s, "cro", "cro_new_student", key)
    elif s["stage"] == "app_pending":
        link = new_link(conn, s, "app")
        send(conn, s, "parent", "app_link", key, link=link)
        if s["student_phone"]:
            send(conn, s, "student", "app_link", key, link=link)
    if s["stage"] in REMINDER_STAGES:
        schedule_reminder(conn, s, 1, config.now(conn) + _interval(conn))


def _interval(conn):
    return timedelta(hours=config.get(conn, "reminder_interval_hours"))


def schedule_reminder(conn, s, n, due, suffix=""):
    run_at = next_allowed(due, config.get(conn, "send_window"))   # 10 PM -> 8 AM next day
    jobs.schedule(conn, "reminder", s["id"], {"stage": s["stage"], "n": n}, run_at,
                  f"reminder:{s['id']}:{s['stage']}:{n}{suffix}")


def handle_reminder(conn, job):
    s = get_student(conn, job["student_id"], lock=True)
    stage, n = job["payload"]["stage"], job["payload"]["n"]
    if s["stage"] != stage:
        return "skipped: student already moved on"
    if s["paused"]:
        return "skipped: automation paused"
    if n > config.get(conn, "max_reminders"):
        return escalate(conn, s, n - 1)

    key = f"s{s['id']}:{stage}:rem{n}"
    if stage == "form_pending":
        send(conn, s, "parent", "parent_form_reminder", key, n=n, link=new_link(conn, s, "parent_form"))
    else:
        link = new_link(conn, s, "app")
        send(conn, s, "parent", "app_reminder", key, n=n, link=link)
        if s["student_phone"]:
            send(conn, s, "student", "app_reminder", key, n=n, link=link)
    send(conn, s, "cro", "cro_reminder", key, n=n)
    conn.execute("UPDATE students SET reminders_sent=%s WHERE id=%s", (n, s["id"]))
    schedule_reminder(conn, s, n + 1, config.now(conn) + _interval(conn))
    return f"reminder {n} sent"


def escalate(conn, s, n):
    """Stop chasing the parent. Hand over to a human (CRO) with context."""
    conn.execute("UPDATE students SET escalated=TRUE WHERE id=%s", (s["id"],))
    send(conn, s, "cro", "cro_escalation", f"s{s['id']}:{s['stage']}:esc", n=n)
    notify.add_attention(conn, s["id"], "escalated",
                         f"No response at '{s['stage']}' after {n} reminders. CRO asked to call the parent.",
                         f"esc:{s['id']}:{s['stage']}")
    return "escalated to CRO"


# ---------------- Stage 4: form submitted (our own endpoint = instant notification) ----------------

def form_info(conn, token):
    link = check_link(conn, token, "parent_form")
    s = get_student(conn, link["student_id"])
    return {"student_name": s["name"], "parent_name": s["parent_name"]}   # nothing else exposed


def submit_form(conn, token, form):
    link = check_link(conn, token, "parent_form")
    s = get_student(conn, link["student_id"], lock=True)
    if s["stage"] != "form_pending":
        raise AppError("This form was already submitted", 409)
    now = config.now(conn)
    # One submission closes ALL form links of this student (old reminder links too).
    conn.execute("UPDATE links SET used_at=%s WHERE student_id=%s AND purpose='parent_form'", (now, s["id"]))
    conn.execute("UPDATE students SET form_data=%s, student_phone=COALESCE(%s, student_phone) WHERE id=%s",
                 (Jsonb(form), form.get("student_phone") or None, s["id"]))
    s = get_student(conn, s["id"])
    s = set_stage(conn, s, "app_pending", "parent submitted form")
    _start_stage(conn, s)
    return {"ok": True}


# ---------------- App: download click + first login ----------------

def app_download(conn, token):
    link = check_link(conn, token, "app", allow_used=True)
    conn.execute("UPDATE students SET app_link_clicked_at=COALESCE(app_link_clicked_at, %s) WHERE id=%s",
                 (config.now(conn), link["student_id"]))


def app_login(conn, token):
    """In the real app: OTP login on the student's/parent's phone. The app's first successful
    login calls our backend -> that is our 'installed + first login' signal."""
    link = check_link(conn, token, "app", allow_used=True)
    s = get_student(conn, link["student_id"], lock=True)
    if not s["first_login_at"]:
        conn.execute("UPDATE students SET first_login_at=%s WHERE id=%s", (config.now(conn), s["id"]))
    if s["stage"] == "app_pending":
        set_stage(conn, s, "in_app_onboarding", "first app login")
    return app_state(conn, token)


# ---------------- Stage 5: adaptive questions ----------------

def app_state(conn, token):
    link = check_link(conn, token, "app", allow_used=True)
    s = get_student(conn, link["student_id"])
    tree = config.get(conn, "question_tree")
    q = questions.next_question(tree, s["answers"]) if s["stage"] == "in_app_onboarding" else None
    return {
        "student_name": s["name"], "stage": s["stage"], "logged_in": bool(s["first_login_at"]),
        "question": q, "answered": len(s["answers"]),
        "content": questions.content_for(tree, s["answers"]) if s["stage"] == "active" else [],
        "logged_today": _logged_today(conn, s),
    }


def app_answer(conn, token, key, value):
    link = check_link(conn, token, "app", allow_used=True)
    s = get_student(conn, link["student_id"], lock=True)
    if s["stage"] != "in_app_onboarding":
        raise AppError("Onboarding questions are not open", 409)
    tree = config.get(conn, "question_tree")
    try:
        answers = questions.apply_answer(tree, s["answers"], key, value)
    except ValueError as e:
        raise AppError(str(e), 409)
    conn.execute("UPDATE students SET answers=%s WHERE id=%s", (Jsonb(answers), s["id"]))
    if questions.next_question(tree, answers) is None:
        s = get_student(conn, s["id"])
        set_stage(conn, s, "active", "onboarding questions completed")
        schedule_log_check(conn, s["id"], config.now(conn))
    return app_state(conn, token)


# ---------------- Stage 6 (working example): daily study log ----------------

def submit_log(conn, token):
    link = check_link(conn, token, "app", allow_used=True)
    now = config.now(conn)
    conn.execute("INSERT INTO study_logs (student_id, day, at) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                 (link["student_id"], local_date(now), now))
    return app_state(conn, token)


def _logged_today(conn, s):
    return bool(conn.execute("SELECT 1 FROM study_logs WHERE student_id=%s AND day=%s",
                             (s["id"], local_date(config.now(conn)))).fetchone())


def schedule_log_check(conn, sid, after):
    t = next_local_time(after, config.get(conn, "daily_log")["check_time"])
    jobs.schedule(conn, "log_check", sid, {}, t, f"logcheck:{sid}:{local_date(t)}")


def handle_log_check(conn, job):
    s = get_student(conn, job["student_id"], lock=True)
    schedule_log_check(conn, s["id"], job["run_at"])       # always plan tomorrow's check
    if s["stage"] != "active" or s["paused"]:
        return "skipped"
    day = local_date(job["run_at"])
    if conn.execute("SELECT 1 FROM study_logs WHERE student_id=%s AND day=%s", (s["id"], day)).fetchone():
        conn.execute("UPDATE students SET log_misses=0 WHERE id=%s", (s["id"],))
        return "log submitted"
    misses = s["log_misses"] + 1
    conn.execute("UPDATE students SET log_misses=%s WHERE id=%s", (misses, s["id"]))
    rules, key = config.get(conn, "daily_log"), f"s{s['id']}:log:{day}"
    send(conn, s, "student" if s["student_phone"] else "parent", "log_nudge_student", key)
    if misses >= rules["parent_after_misses"]:
        send(conn, s, "parent", "log_nudge_parent", key, n=misses)
    if misses >= rules["cro_after_misses"]:
        send(conn, s, "cro", "log_escalation_cro", key, n=misses)
        notify.add_attention(conn, s["id"], "inactive", f"Missed study log {misses} days in a row", f"inactive:{s['id']}:{day}")
    return f"missed log ({misses} in a row)"


# ---------------- Admin overrides ----------------

def set_paused(conn, sid, paused):
    s = get_student(conn, sid, lock=True)
    conn.execute("UPDATE students SET paused=%s WHERE id=%s", (paused, sid))
    if not paused and s["stage"] in REMINDER_STAGES and not s["escalated"]:
        pending = conn.execute("SELECT 1 FROM jobs WHERE student_id=%s AND type='reminder' AND status='pending'",
                               (sid,)).fetchone()
        if not pending:   # reminders were skipped while paused: restart the chain from now
            schedule_reminder(conn, s, s["reminders_sent"] + 1, config.now(conn) + _interval(conn),
                              suffix=f":resume:{uuid.uuid4().hex[:8]}")
    return {"ok": True}


def resend_step(conn, sid):
    """Manual override: send the current step's link again (new link, marked manual)."""
    s = get_student(conn, sid, lock=True)
    key = f"s{sid}:{s['stage']}:manual:{uuid.uuid4().hex[:8]}"
    if s["stage"] == "form_pending":
        send(conn, s, "parent", "parent_form_link", key, manual=True,
             link=new_link(conn, s, "parent_form"), expiry_hours=config.get(conn, "link_expiry_hours"))
    elif s["stage"] == "app_pending":
        link = new_link(conn, s, "app")
        send(conn, s, "parent", "app_link", key, manual=True, link=link)
        if s["student_phone"]:
            send(conn, s, "student", "app_link", key, manual=True, link=link)
    else:
        raise AppError("Nothing to resend at this stage")
    return {"ok": True}


HANDLERS = {"deliver": notify.deliver, "reminder": handle_reminder, "log_check": handle_log_check}
