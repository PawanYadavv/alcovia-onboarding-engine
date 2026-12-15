"""Sending messages: quiet hours, retry, fallback, and never a duplicate.

Flow for one message to one person:
  queue()   -> one notification row per route (e.g. parent: WhatsApp route + email route)
  deliver() -> job runs inside the send window, calls the provider
     ok                 -> sent
     temporary error    -> retry later with backoff (1m, 5m, 15m)
     permanent / gave up-> failed + 'needs attention' + try NEXT channel (WhatsApp -> SMS)
"""
import random
from datetime import timedelta

from . import config, jobs
from .db import Jsonb, pool
from .quiet_hours import is_allowed, next_allowed


class _Keep(dict):
    def __missing__(self, k):          # unknown {placeholder} in an admin template -> left as is
        return "{" + k + "}"


def render(template: str, data: dict) -> str:
    return template.format_map(_Keep(data))


def address_for(channel, contact):
    return contact.get("email") if channel == "email" else contact.get("phone")


def queue(conn, student_id, recipient, contact, template, data, key, manual=False):
    """key = logical message id, e.g. 's12:form_pending:rem2'. Same key twice -> no new message."""
    body = render(config.get(conn, "templates")[template], data)
    routes = config.get(conn, "routes")[recipient]
    for i, route in enumerate(routes):
        _create(conn, student_id, recipient, contact, template, body, route, 0, f"{key}:{recipient}:r{i}", None, manual)


def _create(conn, student_id, recipient, contact, template, body, route, idx, base_key, fallback_of, manual):
    while idx < len(route) and not address_for(route[idx], contact):
        idx += 1                                  # e.g. no email given -> skip that channel
    if idx >= len(route):
        return None
    channel = route[idx]
    now = config.now(conn)
    send_at = next_allowed(now, config.get(conn, "send_window"))   # quiet hours
    row = conn.execute(
        "INSERT INTO notifications (student_id, recipient, channel, address, template, body, route, route_idx, "
        "contact, dedupe_key, fallback_of, manual, scheduled_for, created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (dedupe_key) DO NOTHING RETURNING id, channel",
        (student_id, recipient, channel, address_for(channel, contact), template, body, Jsonb(route), idx,
         Jsonb(contact), f"{base_key}:{channel}", fallback_of, manual, send_at, now),
    ).fetchone()
    if row:
        jobs.schedule(conn, "deliver", student_id, {"notification_id": row["id"]}, send_at, f"deliver:{row['id']}")
    return row


def deliver(conn, job):
    n = conn.execute("SELECT * FROM notifications WHERE id = %s FOR UPDATE",
                     (job["payload"]["notification_id"],)).fetchone()
    if n["status"] != "queued":
        return f"already {n['status']}"
    now, window = config.now(conn), config.get(conn, "send_window")
    if not is_allowed(now, window):              # window changed / clock moved: wait, don't skip
        raise jobs.RetryAt(next_allowed(now, window), "quiet hours")

    attempts = n["attempts"] + 1
    ok, kind, error = provider_send(n, now, config.get(conn, "simulate")["transient_failure_rate"])
    if ok:
        conn.execute("UPDATE notifications SET status='sent', attempts=%s, sent_at=%s WHERE id=%s",
                     (attempts, now, n["id"]))
        return "sent"

    retry = config.get(conn, "retry")
    if kind == "transient" and attempts < retry["max_attempts"]:
        conn.execute("UPDATE notifications SET attempts=%s, last_error=%s, error_kind=%s WHERE id=%s",
                     (attempts, error, kind, n["id"]))
        backoff = retry["backoff_minutes"][min(attempts - 1, len(retry["backoff_minutes"]) - 1)]
        raise jobs.RetryAt(next_allowed(now + timedelta(minutes=backoff), window), f"retry: {error}")

    # Permanent failure (or retries used up): mark failed, tell ops, try the next channel.
    conn.execute("UPDATE notifications SET status='failed', attempts=%s, last_error=%s, error_kind=%s WHERE id=%s",
                 (attempts, error, kind, n["id"]))
    fb = _create(conn, n["student_id"], n["recipient"], n["contact"], n["template"], n["body"], n["route"],
                 n["route_idx"] + 1, n["dedupe_key"].rsplit(":", 1)[0], n["id"], n["manual"])
    msg = f"{n['channel']} to {n['recipient']} ({n['address']}) failed: {error}."
    msg += f" Falling back to {fb['channel']}." if fb else " No channel left on this route."
    add_attention(conn, n["student_id"], _attention_kind(n["channel"], error), msg, f"notif:{n['id']}")
    return f"failed: {error}"


def _attention_kind(channel, error):
    if "bounced" in error:
        return "email_bounced"
    if "invalid number" in error:
        return "invalid_number"
    return "send_failed"


def add_attention(conn, student_id, kind, message, dedupe_key):
    conn.execute(
        "INSERT INTO attention (student_id, kind, message, created_at, dedupe_key) VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (dedupe_key) DO NOTHING",
        (student_id, kind, message, config.now(conn), dedupe_key),
    )


# ---------------- Mock provider (stands in for Twilio / MSG91 / SES) ----------------
# Demo rules:  phone ending 000 -> invalid number | phone ending 111 -> not on WhatsApp
#              email containing 'bounce' -> bounced | random temporary errors via settings.

def provider_send(n, now, transient_rate):
    addr, ch = n["address"], n["channel"]
    if ch in ("whatsapp", "sms") and addr.endswith("000"):
        return False, "permanent", "invalid number"
    if ch == "whatsapp" and addr.endswith("111"):
        return False, "permanent", "number not on WhatsApp"
    if ch == "email" and "bounce" in addr:
        return False, "permanent", "email bounced"
    if random.random() < transient_rate:
        return False, "transient", "provider timeout (simulated)"
    # The provider is OUTSIDE our transaction (separate connection), like a real API call.
    # provider_ref = our dedupe key = idempotency key: if our job crashes after this line and
    # re-runs, the provider sees the same ref and does not send again.
    with pool.connection() as c:
        c.execute("INSERT INTO outbox (provider_ref, channel, address, body, at) VALUES (%s,%s,%s,%s,%s) "
                  "ON CONFLICT (provider_ref) DO NOTHING", (n["dedupe_key"], ch, addr, n["body"], now))
    return True, None, None
