# Alcovia: Zero-Touch Onboarding Engine

FastAPI + PostgreSQL + a worker process + a plain HTML admin panel. Razorpay, SMS, WhatsApp and email are mocked. The **Outbox** tab shows what was "sent".

## Run
```
docker compose up --build                          # http://localhost:8080/admin  (admin / admin)
docker compose run --rm api python -m pytest -q    # uses a separate test database
docker compose down -v                             # wipe all data
```

## Demo
1. **Add student** → *Simulate Razorpay payment* (tick "send twice": the duplicate is ignored).
2. Fast-forward with the header buttons (**+4h**, **Next job**). A reminder due after 8 PM IST runs at **8:00 AM**.
3. Outbox → open the form link → submit → app link → simulated app → login → adaptive questions.
4. Failures: phone ending `111` = not on WhatsApp (falls back to SMS), `000` = invalid number, email containing `bounce` = bounced. All of these show up in **Needs attention**.

## How it stays correct
- **No duplicates:** `UNIQUE` constraints on trigger events, students and messages (`dedupe_key`). The dedupe key is also the provider's idempotency key, so a crash after sending never re-sends (tested).
- **Restart-safe:** jobs are Postgres rows. A job's work and its `done` mark commit together. `SKIP LOCKED` lets several workers run safely.
- **Quiet hours:** every send goes through `next_allowed()` in Asia/Kolkata, whatever the server's timezone.
- **Secure links:** random 256-bit tokens, stored only as a hash. They expire after 72h, close on submit, and show one student only.

## Assumptions
- **3 reminders** (about 12 waking hours) and then we stop messaging the parent and escalate to the CRO for a call: more SMS = spam. Everything is configurable in **Settings**.
- Quiet hours apply to *all* messages, even the app link after a night-time form submit.
- "Installed" = **first login**. The real app calls our API on its first OTP login (simulated here). The APK link click is tracked as an early signal.
- "Sent" = accepted by the provider. Delivery receipts (provider webhooks) are v2.
- Questions are **rule-based**: a rule may only use earlier answers, so nothing can contradict them. An LLM is only for wording nudges and summarising context for the CRO, never for deciding what is shown.
- Stage 6 slice: daily study-log check (student → parent after 2 misses → CRO after 3). Mentor or class sessions would use the same job + rule pattern (v2).
- v2: roles, real providers, per-parent quiet hours, delivery receipts.
