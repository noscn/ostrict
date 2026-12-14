"""SV-R4 (facts), SV-R5 (metrics), SV-R6 (dimensions)."""

from __future__ import annotations

import fnmatch
import re
from collections import Counter

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from ..models.ast import SemanticView
from ..models.errors import (
    ERR_DUPLICATE_FIELD_NAME,
    ERR_INVALID_METRIC,
    ERR_INVALID_RATIO_METRIC,
    ERR_MISSING_NON_ADDITIVE_BY,
    ERR_NON_DETERMINISTIC_TIME,
    ERR_NUMERIC_IN_DIMENSIONS,
    ERR_SECURITY_PLUMBING_EXPOSED,
    LintFinding,
    Severity,
)

E, W = Severity.ERROR, Severity.WARN
_NUMERIC_TYPES = ("INT", "BIGINT", "SMALLINT", "TINYINT", "DECIMAL", "NUMERIC", "DOUBLE", "FLOAT", "REAL")
_NUMERIC_NAMES = {"quantity", "qty", "amount", "headcount", "units"}
_NUMERIC_SUFFIXES = ("_amount", "_qty", "_quantity", "_count", "_total", "_sum", "_units")
_TIME_FUNCS = {"NOW", "GETDATE", "SYSDATE", "CURRENT_DATE", "CURRENT_TIMESTAMP", "TODAY", "CURDATE"}
_CALENDAR_PARTS = {"day_of_month", "month_number", "quarter_number", "calendar_year"}


def _f(rule, code, severity, message, where=""):
    return LintFinding(rule=rule, code=code, severity=severity, message=message, where=where)


def _nondeterministic_time(tree: exp.Expression) -> bool:
    if tree.find(exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime):
        return True
    return any(
        isinstance(f, exp.Anonymous) and f.name.upper() in _TIME_FUNCS for f in tree.find_all(exp.Anonymous)
    )


def _is_numeric_expr(e: exp.Expression) -> bool:
    while isinstance(e, exp.Paren):
        e = e.this
    if isinstance(e, (exp.Mul, exp.Div, exp.Add, exp.Sub)):
        return True
    if isinstance(e, exp.Literal) and not e.is_string:
        return True
    if isinstance(e, exp.Cast):
        t = e.to.sql().upper()
        return any(t.startswith(x) for x in _NUMERIC_TYPES)
    return False


def r4_numeric_in_dimensions(view: SemanticView, graph, cfg):
    """SV-R4.1: numeric row values belong in FACTS, never DIMENSIONS."""
    out = []
    for d in view.dimensions:
        tree = view.parse_expr(d.expr)
        if _is_numeric_expr(tree):
            out.append(
                _f("SV-R4.1", ERR_NUMERIC_IN_DIMENSIONS, E,
                   f"'{d.expr}' is a numeric row value; move it to FACTS and aggregate it in a metric",
                   f"dimension {d.name}")
            )
        elif d.name.lower() in _NUMERIC_NAMES or d.name.lower().endswith(_NUMERIC_SUFFIXES):
            out.append(
                _f("SV-R4.1", "WARN_NUMERIC_NAME_IN_DIMENSIONS", W,
                   "the name looks like a numeric measure; if it is, move it to FACTS",
                   f"dimension {d.name}")
            )
    return out


def r4_row_level_only(view, graph, cfg):
    """SV-R4: facts and dimensions are row-level — no aggregation, no windows."""
    out = []
    for kind, items in (("fact", view.facts), ("dimension", view.dimensions)):
        for f in items:
            if view.parse_expr(f.expr).find(exp.AggFunc, exp.Window):
                out.append(
                    _f("SV-R4.1", ERR_INVALID_METRIC, E,
                       f"{kind}s are row-level; aggregation belongs in METRICS", f"{kind} {f.name}")
                )
    return out


def r4_dry_shared_expressions(view, graph, cfg):
    """SV-R4.2: the same aggregate argument in 2+ metrics should be a shared FACT."""
    args = Counter()
    for m in view.metrics:
        if m.is_derived:
            continue
        for agg in view.parse_expr(m.expr).find_all(exp.AggFunc):
            arg = agg.this
            if arg is not None and not isinstance(arg, (exp.Column, exp.Star)):
                args[arg.sql()] += 1
    return [
        _f("SV-R4.2", "WARN_REPEATED_EXPRESSION", W,
           f"expression '{sql}' is aggregated in {n} metrics; extract it into a FACT")
        for sql, n in sorted(args.items())
        if n >= 2
    ]


def r5_metric_shape(view, graph, cfg):
    """SV-R5: a base metric is one aggregation over row-level inputs; windows are forbidden."""
    out = []
    metric_names = {m.name for m in view.metrics}
    for m in view.metrics:
        tree = view.parse_expr(m.expr)
        where = f"metric {m.name}"
        if tree.find(exp.Window):
            out.append(_f("SV-R5.1", ERR_INVALID_METRIC, E, "window functions are not supported in metrics", where))
        if m.is_derived:
            continue
        if not tree.find(exp.AggFunc):
            out.append(_f("SV-R5.1", ERR_INVALID_METRIC, E, "a metric must aggregate, e.g. SUM(...) or COUNT(...)", where))
            continue
        loose = [c.sql() for c in tree.find_all(exp.Column) if not c.find_ancestor(exp.AggFunc)]
        if loose:
            out.append(
                _f("SV-R5.1", ERR_INVALID_METRIC, E,
                   f"{', '.join(loose)} sits outside any aggregate; wrap it or make a derived metric", where)
            )
        nested = [c.name for c in tree.find_all(exp.Column) if c.name in metric_names]
        if nested:
            out.append(
                _f("SV-R5.8", ERR_INVALID_RATIO_METRIC, E,
                   f"aggregating other metrics ({', '.join(sorted(set(nested)))}) is forbidden; "
                   "combine named metrics in a derived metric instead", where)
            )
        case = tree.find(exp.Case)
        if case and len(list(case.find_all(exp.If))) > cfg.max_case_conditions:
            out.append(
                _f("SV-R5.1", "WARN_COMPLEX_CASE_IN_METRIC", W,
                   "complex CASE population logic belongs upstream (e.g. a dbt boolean flag)", where)
            )
    return out


def r5_repeated_inline_filters(view, graph, cfg):
    """SV-R5.2: a literal predicate repeated across many metrics should be an upstream flag."""
    preds = Counter()
    for m in view.metrics:
        seen = set()
        for p in view.parse_expr(m.expr).find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.GT, exp.LT, exp.GTE, exp.LTE):
            seen.add(p.sql())
        preds.update(seen)
    return [
        _f("SV-R5.2", "WARN_REPEATED_FILTER", W,
           f"predicate {sql} appears in {n} metrics; materialize an upstream boolean flag")
        for sql, n in sorted(preds.items())
        if n >= cfg.max_repeated_predicates
    ]


def r5_no_current_time(view, graph, cfg):
    """SV-R5.3: CURRENT_DATE / NOW / GETDATE make results non-deterministic."""
    out = []
    for kind, items in (("fact", view.facts), ("dimension", view.dimensions), ("metric", view.metrics)):
        for f in items:
            if _nondeterministic_time(view.parse_expr(f.expr)):
                out.append(
                    _f("SV-R5.3", ERR_NON_DETERMINISTIC_TIME, E,
                       "evaluate time windows against explicit query filters or precomputed as-of columns",
                       f"{kind} {f.name}")
                )
    return out


def r5_snapshot_non_additive(view, graph, cfg):
    """SV-R5.7: metrics on snapshot tables must declare NON ADDITIVE BY (<primary date>)."""
    out = []
    for m in view.metrics:
        if m.is_derived:
            continue
        t = view.tables.get(m.table)
        if t is None or not t.snapshot:
            continue
        if m.non_additive_by != t.primary_date:
            out.append(
                _f("SV-R5.7", ERR_MISSING_NON_ADDITIVE_BY, E,
                   f"snapshot metrics must declare NON ADDITIVE BY ({t.primary_date}) so they are "
                   "never summed across snapshot dates", f"metric {m.name}")
            )
    return out


def r5_ratio_composition(view, graph, cfg):
    """SV-R5.8: derived metrics combine *named* metrics arithmetically — no aggregation inside."""
    out = []
    names = {m.name for m in view.metrics} | {s for m in view.metrics for s in m.synonyms}
    for m in view.metrics:
        if not m.is_derived:
            continue
        where = f"metric {m.name}"
        tree = view.parse_expr(m.expr)
        if tree.find(exp.AggFunc):
            out.append(
                _f("SV-R5.8", ERR_INVALID_RATIO_METRIC, E,
                   "derived metrics must combine named base metrics (metric_a / metric_b), "
                   "never aggregate again (no SUM(a / b))", where)
            )
            continue
        bad = sorted({c.name for c in tree.find_all(exp.Column) if c.name not in names})
        if bad:
            out.append(
                _f("SV-R5.8", ERR_INVALID_RATIO_METRIC, E,
                   f"derived metrics may only reference other metrics; unknown: {', '.join(bad)}", where)
            )
    return out


_SELECT_SOURCE = re.compile(r"^\s*(select|with)\b", re.I)


def _value_columns(node: exp.Expression) -> list[exp.Column]:
    """Columns whose value can reach the output of `node`. A column used only to decide
    something (a CASE condition, a comparison, a CASE operand matched against literals)
    is not emitted, so a band derived from a denied column does not expose it."""
    if isinstance(node, exp.Column):
        return [node]
    if isinstance(node, exp.Predicate):
        return []
    if isinstance(node, exp.If):
        return _value_columns(node.args["true"]) if node.args.get("true") else []
    if isinstance(node, exp.Case):
        parts = [*node.args.get("ifs", []), node.args.get("default")]
        return [c for p in parts if p is not None for c in _value_columns(p)]
    return [c for child in node.iter_expressions() for c in _value_columns(child)]


def _output_lineage(scope: Scope, name: str, seen: set) -> set[str]:
    """Base-table columns whose values flow into output column `name` of `scope`."""
    key = (id(scope), name)
    if key in seen:
        return set()
    seen.add(key)
    if isinstance(scope.expression, exp.SetOperation):
        # output names come from the leftmost branch; the other branches line up by position
        first = scope.expression
        while isinstance(first, exp.SetOperation):
            first = first.this
        names = [p.alias_or_name.lower() for p in first.selects]
        if name not in names:
            return {c for b in scope.set_operation_scopes for c in _output_lineage(b, name, seen)}
        return {c for b in scope.set_operation_scopes for c in _lineage_at(b, names.index(name), seen)}
    if not isinstance(scope.expression, exp.Select):  # e.g. LATERAL: its SELECT is a child scope
        inner = [s for s in scope.sources.values() if isinstance(s, Scope)]
        return {c for s in inner for c in _output_lineage(s, name, seen)}
    out: set[str] = set()
    star = False
    for p in scope.expression.selects:
        if isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)):
            star = True
        elif p.alias_or_name.lower() == name:
            for col in _value_columns(p.unalias()):
                out |= _column_lineage(scope, col, seen)
    if star and not out:
        out |= _column_lineage(scope, exp.column(name), seen)
    return out


def _lineage_at(scope: Scope, index: int, seen: set) -> set[str]:
    """Base columns behind the `index`-th output column of one set-operation branch."""
    if isinstance(scope.expression, exp.SetOperation):
        return {c for b in scope.set_operation_scopes for c in _lineage_at(b, index, seen)}
    selects = scope.expression.selects if isinstance(scope.expression, exp.Select) else []
    if index >= len(selects) or isinstance(selects[index], exp.Star):
        return set()
    return {c for col in _value_columns(selects[index].unalias()) for c in _column_lineage(scope, col, seen)}


def _column_lineage(scope: Scope, col: exp.Column, seen: set) -> set[str]:
    name = col.name.lower()
    if col.table and col.table in scope.sources:
        sources = [scope.sources[col.table]]
    else:
        sources = list(scope.sources.values())
    if not sources:
        return {name}
    out: set[str] = set()
    for src in sources:
        out |= _output_lineage(src, name, seen) if isinstance(src, Scope) else {name}
    return out


def _source_lineage(view, table: str) -> dict[str, set[str]] | None:
    """For a SELECT source: output column -> base columns it carries. None for a plain table."""
    src = view.tables[table].source if table in view.tables else ""
    if not _SELECT_SOURCE.match(src):
        return None
    try:
        root = build_scope(sqlglot.parse_one(src, read=view.dialect or None))
    except SqlglotError:
        return None
    if root is None:
        return None
    cache: dict[str, set[str]] = {}

    class _Lookup(dict):
        def __missing__(self, name):
            cache[name] = _output_lineage(root, name, set())
            return cache[name]

    return _Lookup()


def r6_security_plumbing(view, graph, cfg):
    """SV-R6.2: access-control plumbing never ships as a dimension, not even renamed
    inside a SELECT source: denied columns are traced through the source's aliases,
    subqueries, CTEs and LATERAL joins to the base columns they come from."""
    out = []
    allowed = {x.lower() for x in cfg.security_allowlist}
    lineages: dict[str, dict | None] = {}

    def denied(n: str) -> bool:
        return n not in allowed and any(fnmatch.fnmatch(n, pat) for pat in cfg.deny_patterns)

    for d in (*view.dimensions, *view.facts):
        tree = view.parse_expr(d.expr)
        names = {d.name.lower()} | {c.name.lower() for c in tree.find_all(exp.Column)}
        hit = next((n for n in sorted(names) if denied(n)), None)
        if hit:
            out.append(
                _f("SV-R6.2", ERR_SECURITY_PLUMBING_EXPOSED, E,
                   f"'{hit}' matches the security deny-list; enforce access in the warehouse or a "
                   "before_compile plugin, or allow-list it explicitly", f"dimension {d.name}")
            )
            continue
        if d.table not in lineages:
            lineages[d.table] = _source_lineage(view, d.table)
        lineage = lineages[d.table]
        if lineage is None:
            continue
        carried = {b for c in _value_columns(tree) for b in lineage[c.name.lower()]}
        hit = next((n for n in sorted(carried) if denied(n)), None)
        if hit:
            out.append(
                _f("SV-R6.2", ERR_SECURITY_PLUMBING_EXPOSED, E,
                   f"'{d.name}' carries source column '{hit}', which matches the security deny-list "
                   f"(through table {d.table}'s SELECT); expose a derived band instead, or allow-list it",
                   f"dimension {d.name}")
            )
    return out


def r6_unique_names(view, graph, cfg):
    """SV-R6.4: every exposed dimension, fact and metric name is unique view-wide."""
    counts = Counter(f.name for f in (*view.dimensions, *view.facts, *view.metrics))
    return [
        _f("SV-R6.4", ERR_DUPLICATE_FIELD_NAME, E,
           f"'{name}' is defined {n} times; outputs return bare names, so they must be unique view-wide")
        for name, n in sorted(counts.items())
        if n > 1
    ]


def r6_calendar_parts(view, graph, cfg):
    """SV-R6.6: don't expose calendar parts next to a real date dimension — grains cover it."""
    if not any(d.is_time for d in view.dimensions):
        return []
    return [
        _f("SV-R6.6", "WARN_REDUNDANT_CALENDAR_PART", W,
           "engines derive calendar parts from the date dimension's grains", f"dimension {d.name}")
        for d in view.dimensions
        if d.name.lower() in _CALENDAR_PARTS
    ]


def r6_values_enumerated(view, graph, cfg):
    """SV-R6.7: low-cardinality categoricals should declare 'Values: ...' for the agent."""
    return [
        _f("SV-R6.7", "WARN_MISSING_VALUES", W,
           "declare 'Values: ...' in the comment so agents can resolve exact filter values",
           f"dimension {d.name}")
        for d in view.dimensions
        if not d.is_time and not d.values
    ]


RULES = [
    r4_numeric_in_dimensions,
    r4_row_level_only,
    r4_dry_shared_expressions,
    r5_metric_shape,
    r5_repeated_inline_filters,
    r5_no_current_time,
    r5_snapshot_non_additive,
    r5_ratio_composition,
    r6_security_plumbing,
    r6_unique_names,
    r6_calendar_parts,
    r6_values_enumerated,
]
