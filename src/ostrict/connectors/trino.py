"""Trino connector (the `trino` client); also reaches Starburst and Presto-compatible endpoints.

Trino has no read-only session switch, so the connector refuses anything but a single SELECT,
and read-only access should also come from the account's access control. The connector sets
``query_max_execution_time`` on every session. Passwords never live in ostrict's config: give
``password_env`` (sent with HTTP basic auth, which Trino only accepts over HTTPS).
"""

from __future__ import annotations

from typing import Any

from .base import require_single_select


class TrinoConnector:
    dialect = "trino"

    def __init__(self, host: str = "localhost", port: int = 8080, user: str = "ostrict",
                 catalog: str | None = None, schema: str | None = None, password: str | None = None,
                 http_scheme: str | None = None, statement_timeout_ms: int = 30_000, connection=None,
                 **connect_args):
        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        if connection is None:
            import trino

            auth = trino.auth.BasicAuthentication(user, password) if password else None
            connection = trino.dbapi.connect(
                host=host, port=int(port), user=user, catalog=catalog, schema=schema, auth=auth,
                http_scheme=http_scheme or ("https" if password else "http"), source="ostrict",
                session_properties={"query_max_execution_time": f"{max(1, -(-statement_timeout_ms // 1000))}s"},
                **connect_args,
            )
        self.con = connection

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        require_single_select(sql, "trino", "trino")
        cur = self.con.cursor()
        try:
            cur.execute(sql)
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
            cols = [d[0] for d in cur.description]
        finally:
            cur.close()
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def estimate_bytes(self, sql: str) -> int | None:
        return None

    def close(self) -> None:
        self.con.close()
