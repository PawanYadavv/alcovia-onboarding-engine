"""HTTP API: Razorpay webhook, parent form, student app, admin panel."""
import hashlib
import hmac
import json
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from . import config, db, jobs, pipeline
from .pipeline import AppError

RAZORPAY_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "dev_webhook_secret")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")
STATIC = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def lifespan(app):
    db.init()
    yield


app = FastAPI(title="Alcovia onboarding engine", lifespan=lifespan)


@app.exception_handler(AppError)
async def app_error(_, e: AppError):
    return JSONResponse({"error": str(e)}, status_code=e.status)


security = HTTPBasic()


def admin(creds: HTTPBasicCredentials = Depends(security)):
    ok = secrets.compare_digest(creds.username, ADMIN_USER) and secrets.compare_digest(creds.password, ADMIN_PASSWORD)
    if not ok:
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})


class StudentIn(BaseModel):
    name: str = Field(min_length=1)
    parent_name: str = Field(min_length=1)
    parent_phone: str = Field(pattern=r"^\+?\d{10,15}$")
    parent_email: str | None = None
    student_phone: str | None = Field(default=None, pattern=r"^\+?\d{10,15}$")


# ---------------- Stage 1: Razorpay webhook ----------------

def process_razorpay(raw: bytes, signature: str):
    expected = hmac.new(RAZORPAY_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature or ""):
        raise AppError("Bad signature", 401)
    event = json.loads(raw)
    if event.get("event") != "payment.captured":
        return {"status": "ignored"}
    payment = event["payload"]["payment"]["entity"]
    student = StudentIn(**payment["notes"])          # we put student details in payment notes
    with db.tx() as conn:
        return pipeline.enter_pipeline(conn, "razorpay", payment["id"], student.model_dump())


@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request):
    # Duplicates return 200 too, so Razorpay stops retrying.
    return process_razorpay(await request.body(), request.headers.get("X-Razorpay-Signature"))


# ---------------- Parent form ----------------

class FormIn(BaseModel):
    student_phone: str | None = Field(default=None, pattern=r"^(\+?\d{10,15})?$")
    school: str = ""
    city: str = ""
    consent: bool


@app.get("/form/{token}")
def form_page(token: str):
    return FileResponse(STATIC / "form.html")


@app.get("/api/form/{token}")
def form_get(token: str):
    with db.tx() as conn:
        return pipeline.form_info(conn, token)


@app.post("/api/form/{token}")
def form_submit(token: str, body: FormIn):
    if not body.consent:
        raise AppError("Consent is required")
    with db.tx() as conn:
        return pipeline.submit_form(conn, token, body.model_dump())


# ---------------- Student app (simulated) ----------------

class TokenIn(BaseModel):
    token: str


class AnswerIn(TokenIn):
    key: str
    value: str


@app.get("/d/{token}")
def download(token: str):
    with db.tx() as conn:
        pipeline.app_download(conn, token)        # we know they clicked the APK link
    return RedirectResponse(f"/app#{token}")


@app.get("/app")
def app_page():
    return FileResponse(STATIC / "app.html")


@app.post("/api/app/state")
def app_state(b: TokenIn):
    with db.tx() as conn:
        return pipeline.app_state(conn, b.token)


@app.post("/api/app/login")
def app_login(b: TokenIn):
    with db.tx() as conn:
        return pipeline.app_login(conn, b.token)


@app.post("/api/app/answer")
def app_answer(b: AnswerIn):
    with db.tx() as conn:
        return pipeline.app_answer(conn, b.token, b.key, b.value)


@app.post("/api/app/log")
def app_log(b: TokenIn):
    with db.tx() as conn:
        return pipeline.submit_log(conn, b.token)


# ---------------- Admin ----------------

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/admin")


@app.get("/admin", dependencies=[Depends(admin)])
def admin_page():
    return FileResponse(STATIC / "admin.html")


A = "/api/admin"


@app.get(A + "/students", dependencies=[Depends(admin)])
def students():
    with db.tx() as conn:
        rows = conn.execute("""
            SELECT s.id, s.name, s.parent_name, s.parent_phone, s.cro_id, s.stage, s.stage_entered_at,
                   s.reminders_sent, s.escalated, s.paused, s.source, s.app_link_clicked_at, s.first_login_at,
                   (SELECT min(run_at) FROM jobs j WHERE j.student_id = s.id AND j.status = 'pending'
                      AND j.type = 'reminder') AS next_reminder_at,
                   (SELECT count(*) FROM notifications n WHERE n.student_id = s.id AND n.status = 'failed') AS failed_msgs
            FROM students s ORDER BY s.id DESC""").fetchall()
        return {"now": config.now(conn), "students": rows}


@app.get(A + "/students/{sid}", dependencies=[Depends(admin)])
def student_detail(sid: int):
    with db.tx() as conn:
        return {
            "student": pipeline.get_student(conn, sid),
            "history": conn.execute("SELECT * FROM stage_history WHERE student_id=%s ORDER BY id", (sid,)).fetchall(),
            "notifications": conn.execute(
                "SELECT id, recipient, channel, address, template, body, status, attempts, last_error, manual, "
                "fallback_of, scheduled_for, sent_at, created_at FROM notifications WHERE student_id=%s ORDER BY id",
                (sid,)).fetchall(),
            "jobs": conn.execute("SELECT id, type, payload, run_at, status, note FROM jobs WHERE student_id=%s "
                                 "ORDER BY run_at DESC LIMIT 50", (sid,)).fetchall(),
        }


@app.post(A + "/trial", dependencies=[Depends(admin)])
def grant_trial(body: StudentIn, idempotency_key: str):
    # The admin page makes one key per form. Double click = same key = ignored.
    with db.tx() as conn:
        return pipeline.enter_pipeline(conn, "admin_trial", idempotency_key, body.model_dump())


class SimPayment(StudentIn):
    payment_id: str | None = None
    send_twice: bool = False


@app.post(A + "/simulate-payment", dependencies=[Depends(admin)])
def simulate_payment(body: SimPayment):
    """Builds a real-looking, correctly signed Razorpay webhook and runs it through the real handler."""
    pid = body.payment_id or f"pay_{uuid.uuid4().hex[:14]}"
    notes = body.model_dump(exclude={"payment_id", "send_twice"})
    raw = json.dumps({"event": "payment.captured",
                      "payload": {"payment": {"entity": {"id": pid, "amount": 499900, "notes": notes}}}}).encode()
    sig = hmac.new(RAZORPAY_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    results = [process_razorpay(raw, sig) for _ in range(2 if body.send_twice else 1)]
    return {"payment_id": pid, "results": results}


@app.post(A + "/students/{sid}/pause", dependencies=[Depends(admin)])
def pause(sid: int):
    with db.tx() as conn:
        return pipeline.set_paused(conn, sid, True)


@app.post(A + "/students/{sid}/resume", dependencies=[Depends(admin)])
def resume(sid: int):
    with db.tx() as conn:
        return pipeline.set_paused(conn, sid, False)


@app.post(A + "/students/{sid}/resend", dependencies=[Depends(admin)])
def resend(sid: int):
    with db.tx() as conn:
        return pipeline.resend_step(conn, sid)


@app.get(A + "/attention", dependencies=[Depends(admin)])
def attention():
    with db.tx() as conn:
        now = config.now(conn)
        items = conn.execute("""SELECT a.*, s.name FROM attention a LEFT JOIN students s ON s.id = a.student_id
                                WHERE a.resolved_at IS NULL ORDER BY a.id DESC""").fetchall()
        stuck = conn.execute("""SELECT id AS student_id, name, stage, stage_entered_at FROM students
                                WHERE stage <> 'active' AND stage_entered_at < %s ORDER BY stage_entered_at""",
                             (now - timedelta(hours=config.get(conn, "stuck_after_hours")),)).fetchall()
        # Watchdog: jobs that should have run 5+ minutes ago = the worker is down or stuck.
        overdue = conn.execute("SELECT count(*) AS n, min(run_at) AS oldest FROM jobs "
                               "WHERE status = 'pending' AND run_at < %s", (now - timedelta(minutes=5),)).fetchone()
        return {"items": items, "stuck": stuck, "overdue_jobs": overdue}


@app.get(A + "/metrics", dependencies=[Depends(admin)])
def metrics():
    """The numbers that tell us the engine works: funnel, speed, delivery health."""
    with db.tx() as conn:
        funnel = conn.execute("""
            SELECT count(*) AS started,
                   count(*) FILTER (WHERE stage <> 'form_pending') AS form_done,
                   count(first_login_at) AS logged_in,
                   count(*) FILTER (WHERE stage = 'active') AS onboarded,
                   count(*) FILTER (WHERE escalated) AS escalated_now
            FROM students""").fetchone()
        speed = conn.execute("""
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM h.at - s.created_at) / 3600)
                     FILTER (WHERE h.to_stage = 'app_pending') AS median_hours_to_form,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM h.at - s.created_at) / 3600)
                     FILTER (WHERE h.to_stage = 'active') AS median_hours_to_onboarded
            FROM stage_history h JOIN students s ON s.id = h.student_id""").fetchone()
        msgs = conn.execute("""
            SELECT count(*) FILTER (WHERE status = 'sent') AS sent,
                   count(*) FILTER (WHERE status = 'failed') AS failed,
                   count(*) FILTER (WHERE status = 'queued') AS queued,
                   count(*) FILTER (WHERE fallback_of IS NOT NULL AND status = 'sent') AS saved_by_fallback
            FROM notifications""").fetchone()
        return {**funnel, **speed, **msgs}


@app.post(A + "/attention/{aid}/resolve", dependencies=[Depends(admin)])
def resolve(aid: int):
    with db.tx() as conn:
        conn.execute("UPDATE attention SET resolved_at=%s WHERE id=%s", (config.now(conn), aid))
        return {"ok": True}


@app.get(A + "/outbox", dependencies=[Depends(admin)])
def outbox():
    with db.tx() as conn:
        return conn.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT 200").fetchall()


@app.get(A + "/settings", dependencies=[Depends(admin)])
def get_settings():
    with db.tx() as conn:
        return config.all_settings(conn)


@app.put(A + "/settings/{key}", dependencies=[Depends(admin)])
async def put_setting(key: str, request: Request):
    if key not in config.DEFAULTS:
        raise AppError("Unknown setting", 404)
    value = await request.json()
    error = config.validate(key, value)
    if error:
        raise AppError(error)
    with db.tx() as conn:
        config.put(conn, key, value)
    return {"ok": True}


@app.get(A + "/clock", dependencies=[Depends(admin)])
def clock():
    with db.tx() as conn:
        nxt = conn.execute("SELECT min(run_at) AS t FROM jobs WHERE status='pending'").fetchone()
        return {"now": config.now(conn), "next_job_at": nxt["t"]}


class Advance(BaseModel):
    minutes: int = Field(gt=0, le=60 * 24 * 14)


@app.post(A + "/clock/advance", dependencies=[Depends(admin)])
def advance(b: Advance):
    with db.tx() as conn:
        target = config.now(conn) + timedelta(minutes=b.minutes)
    ran = jobs.fast_forward(pipeline.HANDLERS, target)
    return {"jobs_run": ran, "now": target}





