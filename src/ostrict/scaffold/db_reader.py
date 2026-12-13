"""Read a semantic-view draft straight from a warehouse schema.

``read_schema`` pulls column names and types from ``INFORMATION_SCHEMA.COLUMNS``
through a :class:`WarehouseConnector` (DuckDB or BigQuery) — one metadata query
per schema, zero data scanned. Primary keys are guessed by name convention
(``<singular>_id`` or ``id``, else the first column, with a note) and
child -> parent relationships are inferred where a ``*_id`` column matches
exactly one other selected table's confident primary key.

``sample_values`` is the only thing here that touches data, and only when the
user asks (``--sample-values``): a bounded
``SELECT DISTINCT <col> FROM <table> WHERE <col> IS NOT NULL LIMIT 21``.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import NamedTuple

import sqlglot
from sqlglot import exp

from ..connectors import WarehouseConnector
from ..models.ast import exact_names
from ..models.errors import ERR_PARSE, CompilerError
from .generator import ColumnDraft, RelDraft, TableDraft, guess_primary_key

SAMPLE_LIMIT = 21  # > the 15-value Values: cap, so "too many" is detectable


def read_schema(connector: WarehouseConnector, models: list[str]) -> list[TableDraft]:
    if not models:
        raise CompilerError(ERR_PARSE, "schema mode needs --models with (schema-qualified) table names")
    if connector.dialect == "snowflake":
        # Snowflake stores unquoted names in uppercase: shop.orders is SHOP.ORDERS in its catalog
        models = [m if '"' in m else m.upper() for m in models]
    by_schema: dict[str, list[str]] = {}
    for m in models:
        schema, _, table = m.rpartition(".")
        by_schema.setdefault(schema, []).append(table)

    # drafts are keyed by full (schema, table) identity: the same table name in two
    # schemas is two physical tables, never one draft with merged columns
    drafts: dict[tuple[str, str], TableDraft] = {}
    for schema, tabs in sorted(by_schema.items()):
        for row in _columns(connector, schema, tabs):
            tname = str(row["table_name"])
            key = (schema, tname)
            if key not in drafts:
                drafts[key] = TableDraft(name=tname, source=f"{schema}.{tname}" if schema else tname, columns=[])
            drafts[key].columns.append(ColumnDraft(name=str(row["column_name"]), data_type=str(row["data_type"])))
    missing = sorted(m for m in models if (m.rpartition(".")[0], m.rpartition(".")[2]) not in drafts)
    if missing:
        raise CompilerError(ERR_PARSE, f"not found in information_schema: {', '.join(missing)}")

    # logical names must stay unique view-wide: qualify duplicates with their schema
    counts = Counter(t for _, t in drafts)
    for (schema, tname), d in drafts.items():
        if counts[tname] > 1 and schema:
            d.name = re.sub(r"[^A-Za-z0-9_]", "_", f"{schema}_{tname}")
            d.notes.append(f"renamed from '{tname}': the same table name exists in another selected schema")

    # Postgres declares its keys: read them instead of guessing from names
    keys = _pg_keys(connector, by_schema) if connector.dialect == "postgres" else None

    confident: dict[tuple[str, str], TableDraft] = {}
    for (schema, tname), d in drafts.items():
        if keys and (schema, tname) in keys.pks:
            d.primary_key = keys.pks[(schema, tname)]
            confident[(schema, tname)] = d
            continue
        # the PK heuristic works on the PHYSICAL table name: a draft renamed to
        # 's1_orders' must still find 'order_id', not hunt for 's1_order_id'
        d.primary_key, note = guess_primary_key(tname, [c.name for c in d.columns])
        if keys is not None:
            note = f"no PRIMARY KEY constraint in the database; {note or 'guessed from the column name'}"
        if note:
            d.notes.append(note)
        else:
            confident[(schema, tname)] = d
    if keys is not None and keys.fks:  # declared foreign keys win over name matching
        _apply_declared_fks(drafts, keys)
        return list(drafts.values())
    for (schema, _), d in drafts.items():
        for c in d.columns:
            if not c.name.endswith("_id"):
                continue
            parents = [p for p in confident.values() if p is not d and p.primary_key == [c.name]]
            if len(parents) > 1:  # the parent name exists in several schemas: prefer the child's own
                parents = [
                    p for (ps, _), p in confident.items()
                    if p is not d and p.primary_key == [c.name] and ps == schema
                ]
            if len(parents) == 1:
                d.relationships.append(RelDraft(column=c.name, parent=parents[0].name, parent_column=c.name))
                d.notes.append(f"relationship to '{parents[0].name}' inferred from column name '{c.name}'")
    return list(drafts.values())


class _Keys(NamedTuple):
    pks: dict[tuple[str, str], list[str]]  # (schema, table) -> PK columns in key order
    fks: list[tuple[tuple[str, str], list[str], tuple[str, str], list[str]]]  # child, cols, parent, parent cols


def _pg_keys(connector: WarehouseConnector, by_schema: dict[str, list[str]]) -> _Keys:
    """Declared PRIMARY KEY and FOREIGN KEY constraints of the selected tables (catalog only)."""
    lit = lambda s: exp.Literal.string(s).sql(dialect="postgres")  # noqa: E731 - quoted, never concatenated raw
    selected = " OR ".join(
        f"(ns.nspname = {lit(schema or 'public')} AND src.relname IN ({', '.join(lit(t) for t in sorted(set(tabs)))}))"
        for schema, tabs in sorted(by_schema.items())
    )
    cols = (
        "ARRAY(SELECT a.attname::text FROM unnest(con.{key}) WITH ORDINALITY AS k(n, i) "
        "JOIN pg_attribute a ON a.attrelid = con.{rel} AND a.attnum = k.n ORDER BY k.i)"
    )
    rows = connector.execute(
        "SELECT con.contype::text AS kind, ns.nspname::text AS schema_name, src.relname::text AS table_name, "
        f"{cols.format(key='conkey', rel='conrelid')} AS cols, "
        "refns.nspname::text AS ref_schema, ref.relname::text AS ref_table, "
        f"{cols.format(key='confkey', rel='confrelid')} AS ref_cols "
        "FROM pg_constraint con "
        "JOIN pg_class src ON src.oid = con.conrelid "
        "JOIN pg_namespace ns ON ns.oid = src.relnamespace "
        "LEFT JOIN pg_class ref ON ref.oid = con.confrelid "
        "LEFT JOIN pg_namespace refns ON refns.oid = ref.relnamespace "
        f"WHERE con.contype IN ('p', 'f') AND ({selected}) "
        "ORDER BY schema_name, table_name, con.conname"
    )
    # map back to the caller's schema spelling ('' for unqualified models means 'public')
    spelled = {(s or "public"): s for s in by_schema}
    pks: dict[tuple[str, str], list[str]] = {}
    fks = []
    for r in rows:
        child = (spelled.get(r["schema_name"], r["schema_name"]), r["table_name"])
        if r["kind"] == "p":
            pks[child] = list(r["cols"])
        else:
            parent = (spelled.get(r["ref_schema"], r["ref_schema"]), r["ref_table"])
            fks.append((child, list(r["cols"]), parent, list(r["ref_cols"])))
    return _Keys(pks, fks)


def _apply_declared_fks(drafts: dict[tuple[str, str], TableDraft], keys: _Keys) -> None:
    for child, cols, parent, ref_cols in keys.fks:
        d, p = drafts.get(child), drafts.get(parent)
        if d is None:
            continue
        if p is None:
            d.notes.append(f"foreign key {cols} -> {parent[0]}.{parent[1]} skipped: that table is not selected")
        elif len(cols) != 1:
            d.notes.append(
                f"composite foreign key {cols} -> '{p.name}' {ref_cols} is not drafted; add it by hand"
            )
        else:
            d.relationships.append(RelDraft(column=cols[0], parent=p.name, parent_column=ref_cols[0]))
            d.notes.append(f"relationship to '{p.name}' from the declared foreign key on '{cols[0]}'")


def _columns(connector: WarehouseConnector, schema: str, tables: list[str]) -> list[dict]:
    names = [exp.Literal.string(t.replace('"', "")) for t in sorted(set(tables))]
    cond: exp.Expression = exp.column("table_name").isin(*names)
    if connector.dialect == "bigquery":
        source = sqlglot.to_table(f"{schema}.INFORMATION_SCHEMA.COLUMNS", dialect="bigquery")
    else:
        source = sqlglot.to_table("information_schema.columns")
        if schema:
            want: exp.Expression = exp.Literal.string(schema.replace('"', ""))
        elif connector.dialect == "snowflake":
            want = exp.func("CURRENT_SCHEMA")  # the connection's schema, as configured
        else:
            want = exp.Literal.string("public" if connector.dialect == "postgres" else "main")
        cond = exp.and_(cond, exp.column("table_schema").eq(want))
    q = (
        exp.select("table_name", "column_name", "data_type", "ordinal_position")
        .from_(source)
        .where(cond)
        .order_by("table_name", "ordinal_position")
    )
    return connector.execute(q.sql(dialect=connector.dialect))


def sample_values(connector: WarehouseConnector, source: str, column: str, limit: int = SAMPLE_LIMIT) -> list:
    # ``column`` is the catalog's own spelling: always quoted, so a column named like
    # a keyword (``current_time``) or in uppercase is read as that column
    col = exp.column(exp.to_identifier(column, quoted=True))
    q = (
        exp.select(col)
        .distinct()
        .from_(sqlglot.to_table(source, dialect=connector.dialect))
        .where(col.copy().is_(exp.Null()).not_())
        .limit(limit)
    )
    if connector.dialect == "postgres":
        q = exact_names(q)
    rows = connector.execute(q.sql(dialect=connector.dialect))
    return sorted((r[column] for r in rows), key=str)  # deterministic regardless of scan order
