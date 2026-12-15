"""Admin-editable settings (stored in DB, no deploy needed) + the fake clock."""
from datetime import datetime, timedelta, timezone

from .db import Jsonb
from .questions import DEFAULT_TREE

DEFAULTS = {
    "reminder_interval_hours": 4,
    # 3 reminders = ~12 waking hours of chasing. After that a human call works better than
    # more SMS (spam -> parent mutes us). So: stop parent reminders, escalate to the CRO.
    "max_reminders": 3,
    "send_window": {"start": "08:00", "end": "20:00", "timezone": "Asia/Kolkata"},
    "link_expiry_hours": 72,
    "retry": {"max_attempts": 3, "backoff_minutes": [1, 5, 15]},
    "stuck_after_hours": 24,
    "simulate": {"transient_failure_rate": 0.0},   # demo knob: make the mock providers flaky
    "cros": [
        {"id": "cro_asha", "name": "Asha", "phone": "+919800000001", "email": "asha@alcovia.test"},
        {"id": "cro_rohan", "name": "Rohan", "phone": "+919800000002", "email": "rohan@alcovia.test"},
    ],
    # Which channels each person gets. Inner list = fallback order.
    "routes": {
        "parent": [["whatsapp", "sms"], ["email"]],
        "student": [["whatsapp", "sms"]],
        "cro": [["email", "whatsapp"]],
    },
    "daily_log": {"check_time": "19:00", "parent_after_misses": 2, "cro_after_misses": 3},
    "templates": {
        "parent_form_link": "Hi {parent_name}, welcome to Alcovia! Please complete {student_name}'s onboarding form: {link} (valid {expiry_hours}h)",
        "parent_form_reminder": "Reminder {n}: please complete {student_name}'s Alcovia onboarding form: {link}",
        "cro_new_student": "New student in onboarding: {student_name} (parent {parent_name}, {parent_phone}).",
        "cro_reminder": "FYI: reminder {n} sent to {parent_name} for {student_name} (stage {stage}).",
        "cro_escalation": "ESCALATION: {student_name} stuck at '{stage}' after {n} reminders. Please call {parent_name} on {parent_phone}.",
        "app_link": "{student_name}'s form is done! Download the Alcovia app: {link}",
        "app_reminder": "Reminder {n}: {student_name} has not logged into the Alcovia app yet. Download: {link}",
        "log_nudge_student": "Hey {student_name}, you have not submitted today's study log yet!",
        "log_nudge_parent": "{student_name} has missed the daily study log {n} day(s) in a row.",
        "log_escalation_cro": "ENGAGEMENT ALERT: {student_name} missed the study log {n} days in a row. Please check in.",
    },
    "question_tree": DEFAULT_TREE,
}


def get(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return row["value"] if row else DEFAULTS[key]


def put(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, Jsonb(value)),
    )


def validate(key, v):
    """Stop an admin from saving a value that would break the engine. Returns an error text or None."""
    from zoneinfo import ZoneInfo
    from datetime import time
    from .questions import validate as validate_tree

    def num(x, lo, hi):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and lo <= x <= hi

    try:
        if key == "reminder_interval_hours" and not num(v, 0.5, 72):
            return "Reminder interval must be between 0.5 and 72 hours"
        if key == "max_reminders" and not (isinstance(v, int) and 0 <= v <= 10):
            return "Max reminders must be a whole number from 0 to 10"
        if key == "link_expiry_hours" and not num(v, 1, 24 * 30):
            return "Link expiry must be between 1 hour and 30 days"
        if key == "stuck_after_hours" and not num(v, 1, 24 * 30):
            return "Stuck-after must be between 1 hour and 30 days"
        if key == "send_window":
            ZoneInfo(v["timezone"])
            if time.fromisoformat(v["start"]) >= time.fromisoformat(v["end"]):
                return "Send window start must be before end (e.g. 08:00 to 20:00)"
        if key == "retry":
            if not (isinstance(v["max_attempts"], int) and 1 <= v["max_attempts"] <= 10):
                return "Retry attempts must be 1 to 10"
            if not v["backoff_minutes"] or not all(num(m, 0, 24 * 60) for m in v["backoff_minutes"]):
                return "Backoff minutes must be a list of numbers"
        if key == "simulate" and not num(v["transient_failure_rate"], 0, 1):
            return "Failure rate must be between 0 and 1"
        if key == "templates":
            missing = set(DEFAULTS["templates"]) - set(v)
            if missing:
                return f"Missing templates: {', '.join(sorted(missing))}"
        if key == "daily_log":
            time.fromisoformat(v["check_time"])
        if key == "cros" and not (v and all(c.get("id") and (c.get("email") or c.get("phone")) for c in v)):
            return "Need at least one CRO, each with an id and a phone or email"
        if key == "question_tree":
            errors = validate_tree(v)
            return "; ".join(errors) if errors else None
    except Exception as e:     # wrong shape, bad time format, unknown timezone...
        return f"Invalid value: {e}"
    return None


def all_settings(conn):
    return {k: get(conn, k) for k in DEFAULTS}


# ---------- Fake clock: real time + an offset stored in the DB ----------

def now(conn) -> datetime:
    row = conn.execute("SELECT value FROM settings WHERE key = 'clock_offset_seconds'").fetchone()
    offset = float(row["value"]) if row else 0.0
    return datetime.now(timezone.utc) + timedelta(seconds=offset)


def move_clock_to(conn, t: datetime):
    """Fast-forward so now() == t. Never goes backwards."""
    if t <= now(conn):
        return
    offset = (t - datetime.now(timezone.utc)).total_seconds()
    conn.execute(
        "INSERT INTO settings(key, value) VALUES ('clock_offset_seconds', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (Jsonb(offset),),
    )
