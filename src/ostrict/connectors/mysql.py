"""MySQL and MariaDB connector (PyMySQL): every statement runs in a READ ONLY transaction.

The transaction is rolled back after each statement. MySQL gets ``max_execution_time`` and
MariaDB ``max_statement_time`` as the per-statement timeout. The password never lives in ostrict's
config: give ``password_env`` (the name of an environment variable) or use an option file.
The database account should still be read-only: this is defense in depth.
"""

from __future__ import annotations

from typing import Any


class MySQLConnector:
    dialect = "mysql"

    def __init__(self, host: str = "localhost", port: int = 3306, user: str | None = None,
                 password: str | None = None, database: str | None = None,
                 statement_timeout_ms: int = 30_000, connection=None, **connect_args):
        import pymysql

        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        self.statement_timeout_ms = int(statement_timeout_ms)
        self._connect_args = dict(host=host, port=int(port), user=user, password=password or "",
                                  database=database, autocommit=True, **connect_args)
        self._pymysql = pymysql
        self.con = connection or pymysql.connect(**self._connect_args)
        self._mariadb = "mariadb" in str(self.con.get_server_info()).lower()

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        try:
            self.con.ping()
        except Exception:  # a long-lived MCP server outlives idle timeouts: open a new connection
            self.con = self._pymysql.connect(**self._connect_args)
        with self.con.cursor() as cur:
            if self._mariadb:
                cur.execute(f"SET SESSION max_statement_time = {self.statement_timeout_ms / 1000:.3f}")
            else:
                cur.execute(f"SET SESSION max_execution_time = {self.statement_timeout_ms}")
            cur.execute("START TRANSACTION READ ONLY")
            try:
                cur.execute(sql)
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
            finally:
                cur.execute("ROLLBACK")
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def estimate_bytes(self, sql: str) -> int | None:
        return None

    def close(self) -> None:
        self.con.close()
