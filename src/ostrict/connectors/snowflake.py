"""Snowflake connector: SELECT-only, a per-session statement timeout, an optional byte cap.

Experimental: tested against a simulated connection, not yet against a live account.

Credentials never live in ostrict's config. Name a connection from Snowflake's own
``connections.toml`` (``connection_name: ostrict``; ``~/.snowflake/connections.toml``,
or ``%USERPROFILE%\\.snowflake\\connections.toml`` on Windows), or give the
account/user with a non-password authenticator (``externalbrowser``, or
``SNOWFLAKE_JWT`` with ``private_key_file``). A password in the config is refused.

Snowflake has no read-only transaction, so the guard is twofold: the connector
refuses any statement that is not exactly one SELECT (the compiler only ever
emits those), and the role should still be read-only — defense in depth.

``max_bytes`` works like BigQuery's dry run: ``EXPLAIN USING JSON`` reports the
bytes the plan assigns to its scans after pruning, and a query over the cap is
refused before it runs.

Snowflake returns unquoted column names in uppercase (``revenue`` comes back as
``REVENUE``); rows are re-keyed to the names the executed SELECT wrote, so callers
see the same keys on every warehouse.
"""

from __future__ import annotations

import json
import math
from typing import Any

import sqlglot
from sqlglot import exp

from ..models.errors import ERR_COST_LIMIT, ERR_READ_ONLY, CompilerError

_SECRET_KEYS = ("password", "passcode", "token", "private_key_file_pwd", "private_key")


class SnowflakeConnector:
    dialect = "snowflake"

    def __init__(
        self,
        connect_args: dict[str, Any] | None = None,
        statement_timeout_ms: int = 30_000,
        max_bytes: int | None = None,
        connection=None,
    ):
        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        args = dict(connect_args or {})
        secrets = sorted(k for k in args if k.lower() in _SECRET_KEYS)
        if secrets:
            raise ValueError(
                f"snowflake connector: {', '.join(secrets)} must not be in the config file; keep credentials in "
                "Snowflake's connections.toml (connection_name:) or use a key pair / externalbrowser authenticator"
            )
        self.connect_args = args
        self.statement_timeout_ms = int(statement_timeout_ms)
        self.max_bytes = max_bytes
        self.con = connection or self._connect()

    def _connect(self):
        import snowflake.connector

        params = dict(self.connect_args.pop("session_parameters", None) or {})
        params.update(
            STATEMENT_TIMEOUT_IN_SECONDS=max(1, math.ceil(self.statement_timeout_ms / 1000)),
            QUERY_TAG="ostrict",
        )
        return snowflake.connector.connect(**self.connect_args, session_parameters=params, application="ostrict")

    def _conn(self):
        if self.con.is_closed():  # a long-lived MCP server outlives session expiry
            self.con = self._connect()
        return self.con

    @staticmethod
    def _select_only(sql: str) -> exp.Expression:
        try:
            trees = [t for t in sqlglot.parse(sql, read="snowflake") if t is not None]
        except sqlglot.errors.ParseError as e:
            raise CompilerError(ERR_READ_ONLY, f"refused: statement does not parse ({e})") from None
        if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.SetOperation)):
            raise CompilerError(
                ERR_READ_ONLY,
                "refused: the snowflake connector runs exactly one SELECT statement",
                hint="ostrict only reads; use a read-only role as well",
            )
        return trees[0]

    def estimate_bytes(self, sql: str) -> int | None:
        self._select_only(sql)
        with self._conn().cursor() as cur:
            cur.execute(f"EXPLAIN USING JSON {sql}")
            row = cur.fetchone()
        if not row:
            return None
        plan = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        stats = (plan or {}).get("GlobalStats") or {}
        return int(stats["bytesAssigned"]) if "bytesAssigned" in stats else None

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        tree = self._select_only(sql)
        if self.max_bytes is not None:
            est = self.estimate_bytes(sql)
            if est is not None and est > self.max_bytes:
                raise CompilerError(
                    ERR_COST_LIMIT,
                    f"query would scan {est / 1e9:,.1f} GB, over the {self.max_bytes / 1e9:,.1f} GB limit",
                    hint="narrow the date range or drop dimensions",
                )
        with self._conn().cursor() as cur:
            cur.execute(sql)
            cols = _written_names(tree, [d[0] for d in cur.description])
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def close(self) -> None:
        self.con.close()


def _written_names(tree: exp.Expression, returned: list[str]) -> list[str]:
    """Map Snowflake's returned column names back to the names the SELECT wrote.

    An unquoted ``AS revenue`` comes back as ``REVENUE``; a quoted ``"revenue"``
    comes back as written. Match position by position, case-insensitively, and
    keep Snowflake's name whenever the two disagree (``SELECT *``, expressions)."""
    first = tree
    while isinstance(first, exp.SetOperation):  # a UNION's column names are its first branch's
        first = first.this
    written = [s.alias_or_name for s in first.selects] if isinstance(first, exp.Select) else []
    if len(written) != len(returned):
        return returned
    return [w if w and w.upper() == r.upper() else r for w, r in zip(written, returned, strict=True)]
