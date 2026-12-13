"""Snowflake connector against a fake connection that behaves like Snowflake.

No account needed: the fake upper-cases unquoted output names (as Snowflake does),
answers EXPLAIN USING JSON with a byte count, and records every statement run.
The SQL under test is what the compiler emits for the e-commerce fixture.
"""

import json

import duckdb
import pytest
from conftest import FIXTURES

from ostrict.compiler import execute_semantic_query
from ostrict.connectors import from_config
from ostrict.connectors.snowflake import SnowflakeConnector
from ostrict.models.errors import ERR_COST_LIMIT, ERR_READ_ONLY, CompilerError
from ostrict.parsers import load_view
from ostrict.scaffold.db_reader import read_schema

SEED = (FIXTURES / "seed_ecommerce.sql").read_text(encoding="utf-8")


class _Cursor:
    def __init__(self, fake):
        self.fake, self.description, self._rows = fake, None, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql):
        self.fake.statements.append(sql)
        if sql.startswith("EXPLAIN USING JSON "):
            self.description = [("content",)]
            self._rows = [(json.dumps({"GlobalStats": {"bytesAssigned": self.fake.plan_bytes}}),)]
            return
        # run the SELECT on DuckDB, then rename columns the way Snowflake would:
        # unquoted names come back upper-cased, quoted ones as written
        rel = self.fake.db.sql(sql)
        quoted = {s.split('"')[1] for s in sql.split(" AS ") if s.startswith('"')}
        self.description = [((c if c in quoted else c.upper()),) for c in rel.columns]
        self._rows = rel.fetchall()

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def fetchmany(self, n):
        return list(self._rows[:n])


class FakeSnowflake:
    def __init__(self, plan_bytes=1_000):
        self.db = duckdb.connect()
        self.db.execute(SEED)
        self.statements: list[str] = []
        self.plan_bytes = plan_bytes
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


def _connector(**kw):
    return SnowflakeConnector(connection=FakeSnowflake(kw.pop("plan_bytes", 1_000)), **kw)


def test_rows_come_back_under_the_names_the_query_wrote():
    view = load_view(FIXTURES / "ecommerce.yaml")
    req = {"metrics": ["revenue", "order_count"], "dimensions": ["region"],
           "filters": [{"field": "order_date", "op": ">=", "value": "2026-01-01"},
                       {"field": "order_date", "op": "<", "value": "2026-02-01"}]}
    got = execute_semantic_query(view, req, _connector())
    assert got.rows and set(got.rows[0]) == {"region", "revenue", "order_count"}  # not REGION, REVENUE, ...


def test_anything_but_one_select_is_refused_before_it_runs():
    con = _connector()
    for sql in ("DELETE FROM shop.orders", "SELECT 1; DROP TABLE shop.orders", "CREATE TABLE x (a int)",
                "GRANT ROLE r TO USER u"):
        with pytest.raises(CompilerError) as e:
            con.execute(sql)
        assert e.value.code == ERR_READ_ONLY, sql
    assert con.con.statements == []  # nothing reached the warehouse


def test_byte_cap_refuses_from_the_explain_plan():
    con = _connector(max_bytes=10_000, plan_bytes=50_000)
    with pytest.raises(CompilerError) as e:
        con.execute("SELECT 1 AS one")
    assert e.value.code == ERR_COST_LIMIT
    assert con.con.statements == ["EXPLAIN USING JSON SELECT 1 AS one"]  # only the plan ran


def test_byte_cap_lets_a_small_query_through_and_reports_the_estimate():
    con = _connector(max_bytes=10_000, plan_bytes=500)
    assert con.execute("SELECT 1 AS one") == [{"one": 1}]
    assert con.estimate_bytes("SELECT 1 AS one") == 500


def test_max_rows_bounds_the_fetch():
    rows = _connector().execute("SELECT * FROM (VALUES (1), (2), (3)) AS t(n)", max_rows=2)
    assert len(rows) == 2


def test_scaffold_reads_the_uppercase_catalog():
    """Snowflake's information_schema answers in uppercase; lowercase model names
    still find their tables, and NUMBER columns are numeric facts."""
    fake = FakeSnowflake()
    fake.db.execute("CREATE SCHEMA \"SALES\"; CREATE TABLE \"SALES\".\"ORDERS\" "
                    "(\"ORDER_ID\" INT, \"AMOUNT\" DECIMAL(12,2), \"ORDER_DATE\" DATE)")
    drafts = read_schema(SnowflakeConnector(connection=fake), ["sales.orders"])
    assert [d.source for d in drafts] == ["SALES.ORDERS"]
    assert [c.name for c in drafts[0].columns] == ["ORDER_ID", "AMOUNT", "ORDER_DATE"]


def test_credentials_in_the_config_file_are_refused():
    for key in ("password", "private_key_file_pwd", "token"):
        with pytest.raises(ValueError, match="connections.toml"):
            from_config({"type": "snowflake", "account": "acme", "user": "me", key: "s3cret"})


def test_statement_timeout_must_be_positive():
    with pytest.raises(ValueError, match="statement_timeout_ms"):
        SnowflakeConnector(connection=FakeSnowflake(), statement_timeout_ms=0)
