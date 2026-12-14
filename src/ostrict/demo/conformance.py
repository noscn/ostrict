"""Engine conformance: load the demo shop into an engine, compile the demo view for it, compare.

The check is the same one `ostrict demo` runs on DuckDB: all four metrics by month and market for
2026, against the finance report computed in plain Python (`data.finance_report`). An engine passes
when all 144 cells (36 per metric) match to the cent.

Used by the test suite and CI, one job per engine:

    from ostrict.demo.conformance import load, check
    load(raw_connection, "mysql")          # writes the demo tables (needs a scratch database)
    mismatches = check(connector)          # read-only: compiles and runs one query
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta

from ..compiler import compile_semantic_query
from ..parsers import load_view
from . import LINT, REQUEST, YEAR, _cells, as_cents
from .data import MARKETS, REPORT_COLUMNS, ddl, finance_report, generate, insert_statements

SCHEMAS = ("shop", "finance")


def schema_statements(engine: str) -> list[str]:
    if engine == "sqlite":  # schemas are attached databases; see SQLiteConnector
        return []
    if engine == "clickhouse":
        return [f"CREATE DATABASE IF NOT EXISTS {s}" for s in SCHEMAS]
    if engine == "tsql":  # CREATE SCHEMA must be alone in its batch and has no IF NOT EXISTS
        return [f"IF SCHEMA_ID('{s}') IS NULL EXEC('CREATE SCHEMA {s}')" for s in SCHEMAS]
    if engine == "mysql":
        return [f"CREATE DATABASE IF NOT EXISTS {s}" for s in SCHEMAS]
    if engine == "oracle":  # a schema is a user; NO AUTHENTICATION makes it a schema-only account
        return [f"CREATE USER {s} NO AUTHENTICATION QUOTA UNLIMITED ON USERS" for s in SCHEMAS]
    return [f"CREATE SCHEMA IF NOT EXISTS {s}" for s in SCHEMAS]


def load(con, engine: str, seed_data=None) -> None:
    """Create and fill the demo tables through a DB-API connection with write access."""
    ds = seed_data or generate()
    cur = con.cursor()
    for stmt in [*schema_statements(engine), *ddl(engine), *insert_statements(engine, ds)]:
        cur.execute(stmt)
    if hasattr(con, "commit"):
        con.commit()


def compiled_sql(dialect: str) -> str:
    view = load_view(_view_path())
    return compile_semantic_query(view, REQUEST, dialect=dialect, lint_config=LINT).sql


def _view_path():
    from . import view_path

    return view_path()


def check(connector, seed_data=None) -> list[str]:
    """Run the demo request through `connector`; return one line per wrong cell (empty = pass)."""
    rows = connector.execute(compiled_sql(connector.dialect))
    rows = [{k.lower(): v for k, v in r.items()} for r in rows]  # some engines upper-case names
    report = finance_report(seed_data or generate())
    out = []
    for col in REPORT_COLUMNS:
        got = _cells(rows, "day__month", col)
        for (m, mk), cell in sorted(report.items()):
            want = as_cents(cell[col])
            if got[(m, mk)] != want:
                out.append(f"{col} {m:%Y-%m} {mk}: got {got[(m, mk)]}, want {want}")
    if len(rows) != 12 * len(MARKETS):
        out.append(f"expected {12 * len(MARKETS)} rows, got {len(rows)}")
    return out


GRAINS = ("day", "week", "month", "quarter", "year")


def _grain_start(d: date, grain: str) -> date:
    if grain == "day":
        return d
    if grain == "week":  # ISO week: Monday
        return d - timedelta(days=d.weekday())
    if grain == "month":
        return d.replace(day=1)
    if grain == "quarter":
        return date(d.year, (d.month - 1) // 3 * 3 + 1, 1)
    return date(d.year, 1, 1)


def check_grains(connector, seed_data=None) -> list[str]:
    """Invoiced orders by every time grain, against the same counts computed in Python."""
    ds = seed_data or generate()
    internal = {c.customer_id for c in ds.customers if c.is_internal}
    view = load_view(_view_path())
    out = []
    for grain in GRAINS:
        want: Counter = Counter()
        for o in ds.orders:
            if o.invoiced_on and o.customer_id not in internal and o.invoiced_on.year == YEAR:
                want[_grain_start(o.invoiced_on, grain)] += 1
        req = {**REQUEST, "metrics": ["invoiced_orders"], "dimensions": [f"day__{grain}"], "limit": 1000}
        sql = compile_semantic_query(view, req, dialect=connector.dialect, lint_config=LINT).sql
        got: Counter = Counter()
        for r in connector.execute(sql):
            r = {k.lower(): v for k, v in r.items()}
            got[date.fromisoformat(str(r[f"day__{grain}"])[:10])] += int(r["invoiced_orders"])
        if got != want:
            diff = sorted(set(got) ^ set(want) | {k for k in got if got[k] != want.get(k)})[:3]
            out.append(f"day__{grain}: {len(got)} buckets vs {len(want)} expected; first differences "
                       + ", ".join(f"{k}: got {got.get(k)}, want {want.get(k)}" for k in diff))
    return out


__all__ = ["load", "check", "check_grains", "compiled_sql", "schema_statements", "GRAINS"]
