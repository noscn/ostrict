"""Postgres connector: every statement runs in its own READ ONLY transaction with a timeout.

Credentials never live in ostrict's config: pass a libpq connection string
without a password (``host=... dbname=... user=...`` or ``postgresql://user@host/db``)
and keep the password where libpq already looks — the ``PGPASSWORD`` environment
variable or the pgpass file (``%APPDATA%\\postgresql\\pgpass.conf`` on Windows,
``~/.pgpass`` elsewhere).

Read-only and the timeout are set per transaction (``SET TRANSACTION READ ONLY`` /
``SET LOCAL statement_timeout``) rather than as startup options, so they hold behind
transaction-mode poolers (PgBouncer, Supabase, Neon) that reject or drop session
settings. The warehouse account should still be read-only: this is defense in depth.
"""

from __future__ import annotations

from typing import Any


class PostgresConnector:
    dialect = "postgres"

    def __init__(self, dsn: str = "", statement_timeout_ms: int = 30_000, connection=None):
        import psycopg

        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        self._psycopg = psycopg
        self.dsn = dsn
        self.statement_timeout_ms = int(statement_timeout_ms)
        self.con = connection or self._connect()

    def _connect(self):
        # autocommit: transactions are opened explicitly per statement in _run
        return self._psycopg.connect(self.dsn, autocommit=True, application_name="ostrict")

    def _conn(self):
        if self.con.closed or self.con.broken:  # a long-lived MCP server outlives idle-timeouts
            self.con = self._connect()
        return self.con

    def _run(self, sql: str, max_rows: int | None):
        con = self._conn()
        with con.transaction(), con.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {self.statement_timeout_ms}")
            cur.execute(sql)
            cols = [d.name for d in cur.description]
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        return self._run(sql, max_rows)

    def estimate_bytes(self, sql: str) -> int | None:
        return None  # Postgres plans report cost units, not bytes; statement_timeout is the guard

    def close(self) -> None:
        self.con.close()
