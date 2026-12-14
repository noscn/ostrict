"""Oracle connector (python-oracledb, thin mode: no Oracle client install needed).

Every statement runs in its own ``SET TRANSACTION READ ONLY`` transaction, ended by a rollback,
with ``call_timeout`` as the per-statement timeout. NUMBER values come back as Decimal (not
float), so money keeps its cents. Oracle upper-cases unquoted names, so all-uppercase result
column names are returned in lower case, matching the names in the view. The password never
lives in ostrict's config: give ``password_env``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def _decimal_numbers(cursor, metadata):
    import oracledb

    if metadata.type_code is oracledb.DB_TYPE_NUMBER and metadata.scale != 0:
        return cursor.var(Decimal, arraysize=cursor.arraysize)
    return None


class OracleConnector:
    dialect = "oracle"

    def __init__(self, dsn: str = "", user: str | None = None, password: str | None = None,
                 statement_timeout_ms: int = 30_000, connection=None, **connect_args):
        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        if connection is None:
            import oracledb

            connection = oracledb.connect(user=user, password=password, dsn=dsn, **connect_args)
        connection.call_timeout = int(statement_timeout_ms)
        connection.outputtypehandler = _decimal_numbers
        self.con = connection

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        cur = self.con.cursor()
        try:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql)
            cols = [d[0].lower() if d[0].isupper() else d[0] for d in cur.description]
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
        finally:
            self.con.rollback()
            cur.close()
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def estimate_bytes(self, sql: str) -> int | None:
        return None

    def close(self) -> None:
        self.con.close()
