"""Tests use their own database (<name>_test) so they never touch demo data.
This runs before any test imports app.db, so app.db picks up the test URL."""
import os

import psycopg

base = os.environ.get("DATABASE_URL", "postgresql://alcovia:alcovia@localhost:5432/alcovia")
server, _, name = base.rpartition("/")
os.environ["DATABASE_URL"] = f"{server}/{name}_test"

try:
    with psycopg.connect(base, autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (f"{name}_test",)).fetchone():
            c.execute(f'CREATE DATABASE "{name}_test"')
except psycopg.OperationalError:
    pass   # no Postgres: DB tests will skip themselves, pure tests still run
