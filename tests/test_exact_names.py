"""Postgres views name tables and columns exactly as the catalog spells them.

Postgres folds unquoted names to lowercase, so a schema created as "LDS" with
tables like "LDS_SETTLEMENT_RUN" is unreachable from unquoted SQL. A view in the
postgres dialect must reach it as written; other dialects keep their own rules.
No database needed: these assert on the compiled SQL. The live round trip is in
test_postgres.py.
"""

import sqlglot
from sqlglot import exp

from ostrict.compiler import compile_dimension_values, compile_semantic_query
from ostrict.models.ast import exact_names
from ostrict.parsers.yaml_spec import parse_yaml_view
from ostrict.scaffold.generator import ColumnDraft, RelDraft, TableDraft, _col_sql, generate

SPEC = """
name: settlement
dialect: {dialect}
comment: Settlement runs and periods.
tables:
  runs:
    source: LDS.LDS_SETTLEMENT_RUN
    primary_key: [RUN_ID]
    comment: 'One row per settlement run. Primary date: STARTED_AT. Source: LDS.LDS_SETTLEMENT_RUN.'
  periods:
    source: LDS.LDS_SETTLEMENT_PERIOD
    primary_key: [PERIOD]
    comment: 'One row per period. Primary date: OPENED_AT. Source: LDS.LDS_SETTLEMENT_PERIOD.'
relationships:
  - name: periods_runs
    from: periods (CURRENT_RUN_ID)
    to: runs (RUN_ID)
dimensions:
  runs.STATUS:
    expr: STATUS
    comment: Run status.
  runs.started_at:
    expr: STARTED_AT
    comment: 'When the run started. Grains: day, month.'
  periods.opened_at:
    expr: OPENED_AT
    comment: 'When the period opened. Grains: day, month.'
metrics:
  periods.period_count:
    expr: COUNT(PERIOD)
    comment: 'Number of periods. Additivity: additive.'
"""
REQ = {"metrics": ["period_count"], "dimensions": ["STATUS"]}


def _view(dialect):
    return parse_yaml_view(SPEC.format(dialect=dialect))


def test_postgres_view_quotes_every_uppercase_name():
    sql = compile_semantic_query(_view("postgres"), REQ, dialect="postgres").sql
    for name in ('"LDS"."LDS_SETTLEMENT_PERIOD"', '"LDS"."LDS_SETTLEMENT_RUN"', '"STATUS"',
                 '"CURRENT_RUN_ID"', '"RUN_ID"', '"PERIOD"'):
        assert name in sql, name
    # nothing uppercase is left bare for Postgres to fold
    tree = sqlglot.parse_one(sql, read="postgres")
    bare = {i.name for i in tree.find_all(exp.Identifier) if not i.quoted and i.name != i.name.lower()}
    assert bare == set()
    assert "q.period_count" in sql  # lowercase names stay readable, unquoted


def test_postgres_quoting_holds_for_other_target_dialects():
    sql = compile_semantic_query(_view("postgres"), REQ, dialect="duckdb").sql
    assert '"LDS"."LDS_SETTLEMENT_RUN"' in sql


def test_dimension_values_query_quotes_too():
    sql = compile_dimension_values(_view("postgres"), "STATUS", dialect="postgres").sql
    assert '"STATUS"' in sql and '"LDS"."LDS_SETTLEMENT_RUN"' in sql


def test_other_view_dialects_are_unchanged():
    # Snowflake folds unquoted names to UPPERCASE: quoting there would change meaning
    sql = compile_semantic_query(_view("snowflake"), REQ, dialect="snowflake").sql
    assert '"' not in sql and "LDS.LDS_SETTLEMENT_RUN" in sql


def test_exact_names_leaves_the_input_tree_alone():
    tree = sqlglot.parse_one("SELECT A.B FROM S.T AS A", read="postgres")
    out = exact_names(tree)
    assert out.sql(dialect="postgres") == 'SELECT "A"."B" FROM "S"."T" AS "A"'
    assert tree.sql(dialect="postgres") == "SELECT A.B FROM S.T AS A"


def test_scaffold_quotes_columns_that_would_read_as_functions():
    assert _col_sql("amount", "postgres") == "amount"
    assert _col_sql("STATUS", "postgres") == "STATUS"  # the compiler quotes it at render time
    for name in ("current_time", "user", "CURRENT_DATE", "order date"):
        assert _col_sql(name, "postgres") == f'"{name}"', name


def test_scaffold_draft_reads_a_current_time_column_as_a_column():
    """A real table (tierra) has a timestamp column named current_time: bare, the draft
    computed CURRENT_TIME instead and the linter rejected it as non-deterministic."""
    t = TableDraft(
        name="orders", source="ops.orders", primary_key=["id"],
        columns=[ColumnDraft("id", "integer"), ColumnDraft("current_time", "timestamp"),
                 ColumnDraft("amount", "bigint")],
    )
    res = generate([t], name="ops", dialect="postgres")
    assert '"current_time"' in res.text
    assert not [f for f in res.report.findings if f.rule == "SV-R5.3"]


def test_scaffold_keeps_uppercase_catalog_names_and_compiles_them_quoted():
    run = TableDraft(
        name="LDS_SETTLEMENT_RUN", source="LDS.LDS_SETTLEMENT_RUN", primary_key=["RUN_ID"],
        columns=[ColumnDraft("RUN_ID", "bigint"), ColumnDraft("STATUS", "text"),
                 ColumnDraft("STARTED_AT", "timestamp")],
    )
    period = TableDraft(
        name="LDS_SETTLEMENT_PERIOD", source="LDS.LDS_SETTLEMENT_PERIOD", primary_key=["PERIOD"],
        columns=[ColumnDraft("PERIOD", "text"), ColumnDraft("CURRENT_RUN_ID", "bigint"),
                 ColumnDraft("OPENED_AT", "timestamp")],
        relationships=[RelDraft(column="CURRENT_RUN_ID", parent="LDS_SETTLEMENT_RUN", parent_column="RUN_ID")],
    )
    res = generate([run, period], name="lds", dialect="postgres")
    sql = compile_semantic_query(res.view, {"metrics": ["LDS_SETTLEMENT_PERIOD_count"], "dimensions": ["STATUS"]},
                                 dialect="postgres").sql
    assert '"LDS"."LDS_SETTLEMENT_PERIOD"' in sql and '"CURRENT_RUN_ID"' in sql
