"""SQLite connector: a local file opened read-only.

Schemas are SQLite's attached databases. ``schemas`` maps each schema name a view uses to its own
database file (``{"shop": "shop.db"}``); the main file is always attached as ``main``. Every file
is opened with ``mode=ro``, so the connection cannot write.

SQLite has no FLOOR or CEIL before 3.35 unless built with the math extension, and Python's bundled
SQLite often lacks it, so the connector registers both. Results that SQLite keeps as floating point
(sums of decimals) come back as Python floats.
"""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from typing import Any


def _ro_uri(path: str) -> str:
    if path == ":memory:":
        return "file::memory:"
    return Path(path).resolve().as_uri() + "?mode=ro"


def add_functions(con: sqlite3.Connection) -> None:
    con.create_function("floor", 1, lambda x: None if x is None else math.floor(x), deterministic=True)
    con.create_function("ceil", 1, lambda x: None if x is None else math.ceil(x), deterministic=True)
    con.create_function("ceiling", 1, lambda x: None if x is None else math.ceil(x), deterministic=True)


class SQLiteConnector:
    dialect = "sqlite"

    def __init__(self, database: str = ":memory:", schemas: dict[str, str] | None = None,
                 connection: sqlite3.Connection | None = None, timeout_s: float = 30.0):
        if connection is not None:
            self.con = connection
        else:
            self.con = sqlite3.connect(_ro_uri(database), uri=True, timeout=timeout_s, check_same_thread=False)
            for name, path in (schemas or {}).items():
                if not name.isidentifier():
                    raise ValueError(f"sqlite connector: schema name '{name}' is not a plain identifier")
                self.con.execute(f"ATTACH DATABASE ? AS {name}", (_ro_uri(path),))
            self.con.execute("PRAGMA query_only = ON")
        add_functions(self.con)

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        if max_rows is not None and max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")
        cur = self.con.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def estimate_bytes(self, sql: str) -> int | None:
        return None

    def close(self) -> None:
        self.con.close()
