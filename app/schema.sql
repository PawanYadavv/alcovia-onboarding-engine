-- The whole data model. Safety rules live HERE as constraints, not only in code.

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value JSONB NOT NULL
);

-- Every trigger (Razorpay webhook / admin trial).
-- UNIQUE(source, external_id): the same event can never start onboarding twice.
CREATE TABLE IF NOT EXISTS trigger_events (
  id          BIGSERIAL PRIMARY KEY,
  source      TEXT NOT NULL,
  external_id TEXT NOT NULL,
  student_id  BIGINT,
  received_at TIMESTAMPTZ NOT NULL,
  UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS students (
  id               BIGSERIAL PRIMARY KEY,
  name             TEXT NOT NULL,
  parent_name      TEXT NOT NULL,
  parent_phone     TEXT NOT NULL,
  parent_email     TEXT,
  student_phone    TEXT,
  cro_id           TEXT NOT NULL,
  source           TEXT NOT NULL,
  stage            TEXT NOT NULL,          -- form_pending | app_pending | in_app_onboarding | active
  stage_entered_at TIMESTAMPTZ NOT NULL,
  reminders_sent   INT NOT NULL DEFAULT 0, -- in the CURRENT stage
  escalated        BOOLEAN NOT NULL DEFAULT FALSE,
  paused           BOOLEAN NOT NULL DEFAULT FALSE,
  form_data        JSONB NOT NULL DEFAULT '{}',
  app_link_clicked_at TIMESTAMPTZ,
  first_login_at   TIMESTAMPTZ,
  answers          JSONB NOT NULL DEFAULT '{}',
  log_misses       INT NOT NULL DEFAULT 0,
  created_at       TIMESTAMPTZ NOT NULL,
  UNIQUE (parent_phone, name)              -- a payment AND a trial for same kid = still one student
);

-- Audit trail. Stage changes ONLY through pipeline.set_stage(), which writes here.
CREATE TABLE IF NOT EXISTS stage_history (
  id BIGSERIAL PRIMARY KEY, student_id BIGINT NOT NULL REFERENCES students(id),
  from_stage TEXT, to_stage TEXT NOT NULL, reason TEXT, at TIMESTAMPTZ NOT NULL
);

-- Secure links. We store only the SHA-256 HASH of the token: a DB leak doesn't leak links.
CREATE TABLE IF NOT EXISTS links (
  id BIGSERIAL PRIMARY KEY, student_id BIGINT NOT NULL REFERENCES students(id),
  purpose TEXT NOT NULL,                   -- parent_form | app
  token_hash TEXT NOT NULL UNIQUE,
  expires_at TIMESTAMPTZ NOT NULL, used_at TIMESTAMPTZ, revoked_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL
);

-- Durable job queue: a job is just a row, so a restart loses nothing.
-- UNIQUE dedupe_key: the same reminder can never be scheduled twice.
CREATE TABLE IF NOT EXISTS jobs (
  id BIGSERIAL PRIMARY KEY,
  type TEXT NOT NULL, student_id BIGINT, payload JSONB NOT NULL DEFAULT '{}',
  run_at TIMESTAMPTZ NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | done | cancelled | failed
  attempts INT NOT NULL DEFAULT 0,
  dedupe_key TEXT UNIQUE, note TEXT,
  created_at TIMESTAMPTZ NOT NULL, finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs (run_at) WHERE status = 'pending';

-- One row = one message, to one person, on one channel.
-- UNIQUE dedupe_key: the same logical message is never created twice.
CREATE TABLE IF NOT EXISTS notifications (
  id BIGSERIAL PRIMARY KEY,
  student_id BIGINT NOT NULL REFERENCES students(id),
  recipient TEXT NOT NULL,                 -- parent | student | cro
  channel TEXT NOT NULL, address TEXT NOT NULL,
  template TEXT NOT NULL, body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',   -- queued | sent | failed
  attempts INT NOT NULL DEFAULT 0, last_error TEXT, error_kind TEXT,
  route JSONB NOT NULL, route_idx INT NOT NULL, contact JSONB NOT NULL, -- for fallback
  dedupe_key TEXT NOT NULL UNIQUE,
  fallback_of BIGINT, manual BOOLEAN NOT NULL DEFAULT FALSE,
  scheduled_for TIMESTAMPTZ NOT NULL, sent_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS notif_student ON notifications (student_id);

-- The mock provider's side (what Twilio / SES would hold). provider_ref = our idempotency key.
CREATE TABLE IF NOT EXISTS outbox (
  id BIGSERIAL PRIMARY KEY, provider_ref TEXT NOT NULL UNIQUE,
  channel TEXT, address TEXT, body TEXT, at TIMESTAMPTZ
);

-- "Needs attention" list for ops.
CREATE TABLE IF NOT EXISTS attention (
  id BIGSERIAL PRIMARY KEY, student_id BIGINT, kind TEXT NOT NULL, message TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL, resolved_at TIMESTAMPTZ, dedupe_key TEXT UNIQUE
);


CREATE TABLE IF NOT EXISTS study_logs (
  id BIGSERIAL PRIMARY KEY, student_id BIGINT NOT NULL REFERENCES students(id),
  day DATE NOT NULL, at TIMESTAMPTZ NOT NULL,
  UNIQUE (student_id, day)
);

