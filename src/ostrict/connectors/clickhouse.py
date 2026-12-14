"""ClickHouse connector (clickhouse-connect, HTTP).

Every query is sent with ``readonly = 2`` (reads and settings only), ``max_execution_time`` and
``join_use_nulls = 1``. The last one matters for correctness: by default ClickHouse fills the
unmatched side of a LEFT JOIN with default values (0, '') instead of NULL, which would turn a
missing dimension row into a real-looking value. An account that is already ``readonly = 1``
cannot change settings: pass ``readonly: null`` and ``join_use_nulls`` must then be set in its
profile. The password never lives in ostrict's config: give ``password_env``.
"""

from __future__ import annotations

from typing import Any


class ClickHouseConnector:
    dialect = "clickhouse"

    def __init__(self, host: str = "localhost", port: int = 8123, user: str = "default",
                 password: str | None = None, database: str | None = None, secure: bool = False,
                 statement_timeout_ms: int = 30_000, readonly: int | None = 2, client=None, **connect_args):
        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        self.settings: dict[str, Any] = {}
        if readonly is not None:
            self.settings = {"readonly": int(readonly), "join_use_nulls": 1,
                             "max_execution_time": max(1, -(-int(statement_timeout_ms) // 1000))}
        if client is None:
            import clickhouse_connect

            client = clickhouse_connect.get_client(host=host, port=int(port), username=user,
                                                   password=password or "", database=database or "__default__",
                                                   secure=secure, **connect_args)
        self.client = client

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        res = self.client.query(sql, settings=self.settings)
        rows = res.result_rows if max_rows is None else res.result_rows[:max_rows]
        return [dict(zip(res.column_names, r, strict=True)) for r in rows]

    def estimate_bytes(self, sql: str) -> int | None:
        return None

    def close(self) -> None:
        self.client.close()
