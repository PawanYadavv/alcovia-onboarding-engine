"""Postgres connection pool + schema setup."""
import os
from contextlib import contextmanager
from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb  # noqa: F401  (re-exported for other modules)
from psycopg_pool import ConnectionPool

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://alcovia:alcovia@localhost:5432/alcovia")

pool = ConnectionPool(DATABASE_URL, kwargs={"row_factory": dict_row}, min_size=1, max_size=10, open=False)


def init():
    pool.open(wait=True)
    with tx() as conn:
        # API and worker both start at once: a lock so only one creates tables at a time.
        conn.execute("SELECT pg_advisory_xact_lock(4242)")
        conn.execute(Path(__file__).with_name("schema.sql").read_text())


@contextmanager
def tx():
    """One database transaction. Everything inside commits together or not at all."""
    with pool.connection() as conn:
        with conn.transaction():
            yield conn
