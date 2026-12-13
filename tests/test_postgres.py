"""Postgres connector: same answers as DuckDB on the e-commerce fixture, read-only, bounded.

Needs a throwaway database: set OSTRICT_TEST_PG_DSN (CI runs a postgres service).
The fixture schema `shop` is dropped and recreated there. Config-validation tests
run everywhere.
"""

import datetime as dt
import decimal
import os

import pytest
from conftest import FIXTURES

from ostrict.compiler import compile_dimension_values, execute_semantic_query
from ostrict.connectors import from_config
from ostrict.connectors.duckdb import DuckDBConnector
from ostrict.scaffold.db_reader import read_schema

psycopg = pytest.importorskip("psycopg")
DSN = os.environ.get("OSTRICT_TEST_PG_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="set OSTRICT_TEST_PG_DSN to a throwaway Postgres database")

SEED = (FIXTURES / "seed_ecommerce.sql").read_text(encoding="utf-8")
# declared keys for the scaffold test; NOT VALID because the fixture keeps an orphan order on purpose
CONSTRAINTS = """
ALTER TABLE shop.customers ADD PRIMARY KEY (customer_id);
ALTER TABLE shop.orders ADD PRIMARY KEY (order_id);
ALTER TABLE shop.order_items ADD PRIMARY KEY (order_id, line_no);
ALTER TABLE shop.products ADD PRIMARY KEY (product_id);
ALTER TABLE shop.orders ADD CONSTRAINT orders_customer_fk
  FOREIGN KEY (customer_id) REFERENCES shop.customers (customer_id) NOT VALID;
ALTER TABLE shop.order_items ADD CONSTRAINT items_order_fk FOREIGN KEY (order_id) REFERENCES shop.orders (order_id);
ALTER TABLE shop.order_items ADD CONSTRAINT items_product_fk
  FOREIGN KEY (product_id) REFERENCES shop.products (product_id);
"""
JAN = [
    {"field": "order_date", "op": ">=", "value": "2026-01-01"},
    {"field": "order_date", "op": "<", "value": "2026-02-01"},
]
REQUESTS = [
    {"metrics": ["revenue", "order_count", "aov"], "dimensions": ["region"], "filters": JAN},
    {"metrics": ["revenue"], "dimensions": ["category", "order_date__week"], "filters": JAN},
    {"metrics": ["units_sold"], "dimensions": ["order_date__month", "segment"],
     "filters": [{"field": "order_date", "op": "between", "value": ["2026-01-01", "2026-02-28"]}]},
    {"metrics": ["buyer_count"], "dimensions": ["channel"],
     "filters": [*JAN, {"field": "order_status", "op": "=", "value": "completed"}]},
    {"metrics": ["stock_units"], "dimensions": ["snapshot_date", "category"],
     "filters": [{"field": "snapshot_date", "op": ">=", "value": "2026-01-01"}]},
    {"metrics": ["revenue", "aov"], "dimensions": ["region"],
     "filters": [*JAN, {"field": "aov", "op": ">", "value": 20}], "order_by": ["-revenue"], "limit": 2},
]


def _norm(rows):
    def v(x):
        if isinstance(x, (dt.datetime, dt.date)):
            return str(x)[:10]  # Postgres DATE_TRUNC yields timestamps, DuckDB dates
        if isinstance(x, (decimal.Decimal, float)):
            return round(float(x), 6)
        return x

    return sorted((tuple(sorted((k, v(x)) for k, x in r.items())) for r in rows), key=repr)


@pytest.fixture(scope="module")
def pg():
    if not DSN:
        pytest.skip("set OSTRICT_TEST_PG_DSN to a throwaway Postgres database")
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS shop CASCADE")
        admin.execute(SEED)
        admin.execute(CONSTRAINTS)
    os.environ["OSTRICT_TEST_PG_DSN_FOR_CONFIG"] = DSN
    con = from_config({"type": "postgres", "dsn_env": "OSTRICT_TEST_PG_DSN_FOR_CONFIG", "statement_timeout_ms": 5000})
    yield con
    con.close()


@pytest.fixture(scope="module")
def duck():
    return DuckDBConnector(seed_sql=SEED)


@needs_pg
@pytest.mark.parametrize("req", REQUESTS, ids=lambda r: "+".join(r["metrics"]) + "_by_" + "+".join(r["dimensions"]))
def test_postgres_answers_match_duckdb(view, pg, duck, req):
    got = execute_semantic_query(view, req, pg)
    want = execute_semantic_query(view, req, duck)
    assert _norm(got.rows) == _norm(want.rows)
    assert got.truncated == want.truncated


@needs_pg
def test_dimension_values_and_search_on_postgres(view, pg):
    c = compile_dimension_values(view, "channel", search="WE", filters=JAN, dialect="postgres")
    assert [r["value"] for r in pg.execute(c.sql)] == ["web"]


@needs_pg
def test_connector_refuses_writes(pg):
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        pg.execute("CREATE TABLE shop.should_not_exist (x int)")
    assert pg.execute("SELECT 1 AS ok") == [{"ok": 1}]  # the connection survives the refusal


@needs_pg
def test_statement_timeout_applies():
    con = from_config({"type": "postgres", "dsn_env": "OSTRICT_TEST_PG_DSN", "statement_timeout_ms": 100})
    with pytest.raises(psycopg.errors.QueryCanceled):
        con.execute("SELECT pg_sleep(2)")
    con.close()


@needs_pg
def test_connector_reconnects_after_the_connection_drops(pg):
    pg.con.close()
    assert pg.execute("SELECT 2 AS ok") == [{"ok": 2}]


@needs_pg
def test_scaffold_reads_declared_keys_not_guesses(pg):
    tables = ["shop.orders", "shop.order_items", "shop.customers", "shop.products", "shop.daily_inventory_snapshot"]
    drafts = {d.name: d for d in read_schema(pg, tables)}
    assert drafts["order_items"].primary_key == ["order_id", "line_no"]  # composite: a name guess can't find it
    rels = {(d, r.column, r.parent) for d, t in drafts.items() for r in t.relationships}
    assert rels == {
        ("orders", "customer_id", "customers"),
        ("order_items", "order_id", "orders"),
        ("order_items", "product_id", "products"),
    }  # daily_inventory_snapshot.product_id has no FK constraint: not guessed when the db declares FKs
    assert any("no PRIMARY KEY constraint" in n for n in drafts["daily_inventory_snapshot"].notes)


UPPER = """
DROP SCHEMA IF EXISTS "APP_T" CASCADE;
CREATE SCHEMA "APP_T";
CREATE TABLE "APP_T"."RUN" ("RUN_ID" int PRIMARY KEY, "STATUS" text, "current_time" timestamp);
CREATE TABLE "APP_T"."PERIOD" ("PERIOD" text PRIMARY KEY, "CURRENT_RUN_ID" int REFERENCES "APP_T"."RUN" ("RUN_ID"),
                               "OPENED_AT" date);
INSERT INTO "APP_T"."RUN" VALUES (1, 'PUBLISHED', '2026-01-05 10:00'), (2, 'DRAFT', '2026-01-06 10:00');
INSERT INTO "APP_T"."PERIOD" VALUES ('2026-01', 1, '2026-01-01'), ('2026-02', 1, '2026-02-01'),
                                    ('2026-03', 2, '2026-03-01');
"""


@needs_pg
def test_uppercase_catalog_names_round_trip(pg):
    """Scaffold -> view -> compile -> execute on a schema whose names are all uppercase
    (Postgres folds unquoted names to lowercase, so unquoted SQL cannot reach them),
    plus a column named like the CURRENT_TIME function."""
    from ostrict.scaffold import scaffold_view
    from ostrict.scaffold.db_reader import sample_values

    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(UPPER)
    drafts = {d.name: d for d in read_schema(pg, ["APP_T.RUN", "APP_T.PERIOD"])}
    assert drafts["PERIOD"].relationships[0].column == "CURRENT_RUN_ID"
    assert sample_values(pg, "APP_T.RUN", "STATUS") == ["DRAFT", "PUBLISHED"]
    assert len(sample_values(pg, "APP_T.RUN", "current_time")) == 2  # the column, not the clock

    res = scaffold_view(connector=pg, models=["APP_T.RUN", "APP_T.PERIOD"], name="app_t", sample_values=True)
    assert '"current_time"' in res.text
    got = execute_semantic_query(res.view, {"metrics": ["PERIOD_count"], "dimensions": ["STATUS"]}, pg)
    assert sorted((r["STATUS"], r["PERIOD_count"]) for r in got.rows) == [("DRAFT", 1), ("PUBLISHED", 2)]


# --------------------------------------------------------------------------- config (no server needed)


def test_dsn_with_a_password_in_the_config_file_is_refused():
    for dsn in ("host=db user=me password=hunter2 dbname=x", "postgresql://me:hunter2@db/x"):
        with pytest.raises(ValueError, match="pgpass"):
            from_config({"type": "postgres", "dsn": dsn})


def test_missing_dsn_env_var_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("OSTRICT_NOT_SET", raising=False)
    with pytest.raises(ValueError, match="OSTRICT_NOT_SET"):
        from_config({"type": "postgres", "dsn_env": "OSTRICT_NOT_SET"})
