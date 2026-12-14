"""Time grains (``dim__month``) rendered the same way on every engine.

A grain means one thing everywhere: the start of the hour, day, ISO week (Monday), month, quarter
or year that contains the value. Engines disagree on the defaults (BigQuery's WEEK starts on
Sunday, SQL Server's week depends on DATEFIRST, DATETRUNC needs SQL Server 2022, MySQL and SQLite
have no DATE_TRUNC at all), so each engine gets an explicit expression instead of a generic
DATE_TRUNC that sqlglot would translate on a best-effort basis.

The compiler marks a grain with `grain_trunc()`; `render_grains` swaps every marker for the
target engine's expression just before the SQL is printed.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

PLACEHOLDER = "__ostrict_grain_value__"


MARKER = "__OSTRICT_GRAIN__"


def grain_trunc(value: exp.Expression, unit: str, timestamp: bool = False) -> exp.Expression:
    """A marker for "start of the `unit` containing `value`", resolved by `render_grains`."""
    return exp.Anonymous(this=MARKER, expressions=[
        value, exp.Literal.string(unit.lower()), exp.Literal.number(1 if timestamp else 0)])


def _markers(tree: exp.Expression):
    return [n for n in tree.find_all(exp.Anonymous) if n.name == MARKER]


_DATE_TRUNC = {u: f"DATE_TRUNC('{u}', {{x}})" for u in ("hour", "day", "week", "month", "quarter", "year")}

# engine family -> unit -> template; {x} is the value. Templates are written in that engine's SQL.
_TEMPLATES: dict[str, dict[str, str]] = {
    "postgres": _DATE_TRUNC,  # also DuckDB, Redshift, Trino/Presto: week is ISO (Monday)
    "snowflake": {**_DATE_TRUNC, "week": "DATEADD(DAY, -(DAYOFWEEKISO({x}) - 1), DATE_TRUNC('DAY', {x}))"},
    "spark": _DATE_TRUNC,  # Databricks/Spark DATE_TRUNC: week is Monday
    "bigquery": {u: f"DATE_TRUNC({{x}}, {'ISOWEEK' if u == 'week' else u.upper()})"
                 for u in ("day", "week", "month", "quarter", "year")},
    "bigquery_ts": {u: f"TIMESTAMP_TRUNC({{x}}, {'ISOWEEK' if u == 'week' else u.upper()})"
                    for u in ("hour", "day", "week", "month", "quarter", "year")},
    "mysql": {
        "hour": "CAST(DATE_FORMAT({x}, '%Y-%m-%d %H:00:00') AS DATETIME)",
        "day": "DATE({x})",
        "week": "DATE_SUB(DATE({x}), INTERVAL WEEKDAY({x}) DAY)",
        "month": "CAST(DATE_FORMAT({x}, '%Y-%m-01') AS DATE)",
        "quarter": "DATE_ADD(MAKEDATE(YEAR({x}), 1), INTERVAL (QUARTER({x}) - 1) * 3 MONTH)",
        "year": "MAKEDATE(YEAR({x}), 1)",
    },
    "tsql": {
        "hour": "DATEADD(HOUR, DATEDIFF(HOUR, '2000-01-01', {x}), CAST('2000-01-01' AS DATETIME2))",
        "day": "CAST({x} AS DATE)",
        "week": "DATEADD(DAY, -((DATEPART(WEEKDAY, {x}) + @@DATEFIRST - 2) % 7), CAST({x} AS DATE))",
        "month": "DATEFROMPARTS(YEAR({x}), MONTH({x}), 1)",
        "quarter": "DATEFROMPARTS(YEAR({x}), (DATEPART(QUARTER, {x}) - 1) * 3 + 1, 1)",
        "year": "DATEFROMPARTS(YEAR({x}), 1, 1)",
    },
    "clickhouse": {
        "hour": "toStartOfHour({x})",
        "day": "toDate({x})",
        "week": "toMonday({x})",
        "month": "toStartOfMonth({x})",
        "quarter": "toStartOfQuarter({x})",
        "year": "toStartOfYear({x})",
    },
    "oracle": {u: f"TRUNC({{x}}, '{f}')" for u, f in
               (("hour", "HH24"), ("day", "DD"), ("week", "IW"), ("month", "MM"), ("quarter", "Q"), ("year", "YYYY"))},
    "sqlite": {
        "hour": "strftime('%Y-%m-%d %H:00:00', {x})",
        "day": "date({x})",
        "week": "date({x}, '-6 days', 'weekday 1')",
        "month": "date({x}, 'start of month')",
        "quarter": "date({x}, 'start of month', '-' || ((CAST(strftime('%m', {x}) AS INTEGER) - 1) % 3) || ' months')",
        "year": "date({x}, 'start of year')",
    },
}

_FAMILY = {
    "": "postgres", "postgres": "postgres", "duckdb": "postgres", "redshift": "postgres",
    "trino": "postgres", "presto": "postgres", "athena": "postgres", "materialize": "postgres",
    "risingwave": "postgres",
    "snowflake": "snowflake",
    "databricks": "spark", "spark": "spark", "spark2": "spark", "hive": "spark",
    "bigquery": "bigquery",
    "mysql": "mysql", "mariadb": "mysql", "singlestore": "mysql", "starrocks": "mysql", "doris": "mysql",
    "tsql": "tsql", "fabric": "tsql",
    "clickhouse": "clickhouse",
    "oracle": "oracle",
    "sqlite": "sqlite",
}


def family(dialect: str | None) -> str | None:
    return _FAMILY.get((dialect or "").lower())


def _template(dialect: str, unit: str, timestamp: bool) -> str | None:
    fam = family(dialect)
    if fam is None:
        return None
    if fam == "bigquery" and (timestamp or unit == "hour"):
        fam = "bigquery_ts"
    return _TEMPLATES[fam].get(unit)


DATE_MARKER = "__OSTRICT_DATE__"
_DATE_STR = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}(:\d{2})?)?$")
_TYPED_LITERAL_DIALECTS = {"trino", "presto", "athena", "oracle"}  # will not compare a date with a string


def time_value(value: object, timestamp: bool = False) -> exp.Expression:
    """A filter value on a time dimension. ISO date strings are marked so `render_grains` can type
    them where the engine needs it (Trino rejects DATE >= VARCHAR; Oracle would parse the string
    with the session's NLS_DATE_FORMAT). Everywhere else the plain string stays, which also keeps
    BigQuery's TIMESTAMP partition columns comparable with a date string."""
    if isinstance(value, str) and _DATE_STR.match(value):
        return exp.Anonymous(this=DATE_MARKER, expressions=[
            exp.Literal.string(value), exp.Literal.number(1 if timestamp else 0)])
    return exp.convert(value)


def _typed_literal(value: str, timestamp: bool, dialect: str) -> exp.Expression:
    lit = exp.Literal.string(value)
    if dialect == "oracle":
        if len(value) == 10:
            return exp.Anonymous(this="TO_DATE", expressions=[lit, exp.Literal.string("YYYY-MM-DD")])
        fmt = "YYYY-MM-DD HH24:MI:SS" if len(value) == 19 else "YYYY-MM-DD HH24:MI"
        return exp.Anonymous(this="TO_TIMESTAMP", expressions=[lit, exp.Literal.string(fmt)])
    if timestamp or len(value) > 10:
        return exp.cast(lit, exp.DataType.build("TIMESTAMP"))
    return exp.cast(lit, exp.DataType.build("DATE"))


def render_grains(tree: exp.Expression, dialect: str | None) -> exp.Expression:
    """Replace every grain and date-value marker in `tree` with the target engine's SQL."""
    raw = (dialect or "").lower()
    for node in [n for n in tree.find_all(exp.Anonymous) if n.name == DATE_MARKER]:
        lit, ts_lit = node.expressions
        new = (_typed_literal(lit.name, ts_lit.name == "1", raw) if raw in _TYPED_LITERAL_DIALECTS
               else exp.Literal.string(lit.name))
        if node is tree:
            return new
        node.replace(new)
    for node in _markers(tree):
        value, unit_lit, ts_lit = node.expressions
        unit, ts = unit_lit.name, ts_lit.name == "1"
        tpl = _template(dialect or "", unit, ts)
        if tpl is None:  # an engine without a template: fall back to sqlglot's own translation
            cls = exp.TimestampTrunc if ts else exp.DateTrunc
            new: exp.Expression = cls(this=value, unit=exp.var(unit.upper()))
        else:
            new = sqlglot.parse_one(tpl.format(x=PLACEHOLDER), read=dialect or None)
            for ph in list(new.find_all(exp.Column)):
                if ph.name == PLACEHOLDER:
                    ph.replace(value.copy())
        if node is tree:
            return new
        node.replace(new)
    return tree


def supported_units(dialect: str | None) -> tuple[str, ...]:
    fam = family(dialect)
    if fam is None:
        return ()
    units = set(_TEMPLATES[fam])
    if fam == "bigquery":
        units |= set(_TEMPLATES["bigquery_ts"])
    return tuple(sorted(units))
