from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

SCHEMA = Path(__file__).with_name("schema.sql")


def dsn() -> str:
    return os.environ.get(
        "ANALYTICS_DATABASE_URL",
        "postgresql://localhost/aavishkar_analytics",
    )


@contextmanager
def connect():
    with psycopg.connect(dsn(), row_factory=dict_row) as conn:
        yield conn


def init_db() -> None:
    with connect() as conn:
        conn.execute("SELECT pg_advisory_lock(87231402)")
        try:
            conn.execute(SCHEMA.read_text())
            conn.commit()
        finally:
            conn.execute("SELECT pg_advisory_unlock(87231402)")
            conn.commit()
