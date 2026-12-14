"""SQL Server connector (pymssql): every statement runs in a transaction that is rolled back.

SQL Server has no read-only transaction mode, so the connector refuses anything but a single
SELECT, and runs it inside an explicit transaction that is always rolled back, with
``SET LOCK_TIMEOUT`` and a client-side query timeout. The database account should still be
read-only (db_datareader): these are defense in depth. The password never lives in ostrict's
config: give ``password_env``.

Time grains use DATEFROMPARTS and DATEADD, so SQL Server 2012 and later work (DATETRUNC would
need 2022), and the week grain does not depend on the server's DATEFIRST setting.
"""

from __future__ import annotations

from typing import Any

from .base import require_single_select


class SQLServerConnector:
    dialect = "tsql"

    def __init__(self, server: str = "localhost", port: int = 1433, user: str | None = None,
                 password: str | None = None, database: str | None = None,
                 statement_timeout_ms: int = 30_000, connection=None, **connect_args):
        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        self.statement_timeout_ms = int(statement_timeout_ms)
        timeout_s = max(1, -(-self.statement_timeout_ms // 1000))
        if connection is None:
            import pymssql

            connection = pymssql.connect(
                server=server, port=str(port), user=user, password=password or "", database=database or "",
                timeout=timeout_s, login_timeout=min(timeout_s, 30), appname="ostrict", autocommit=False,
                **connect_args,
            )
        self.con = connection

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        require_single_select(sql, "tsql", "sqlserver")
        cur = self.con.cursor()
        try:
            cur.execute(f"SET LOCK_TIMEOUT {self.statement_timeout_ms}")
            cur.execute(sql)
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
        finally:
            self.con.rollback()
            cur.close()
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def estimate_bytes(self, sql: str) -> int | None:
        return None

    def close(self) -> None:
        self.con.close()
