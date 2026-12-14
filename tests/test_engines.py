"""Engine conformance: the demo view must give the finance report's numbers on every engine.

SQLite always runs. The server engines run when CI (or you) points the tests at a scratch server:

    OSTRICT_TEST_ENGINE=mysql OSTRICT_TEST_HOST=127.0.0.1 OSTRICT_TEST_PORT=3306 \\
    OSTRICT_TEST_USER=root OSTRICT_TEST_PASSWORD=... pytest tests/test_engines.py

The setup writes the demo tables (schemas `shop` and `finance`), so never point it at a real
database. The checks themselves go through ostrict's read-only connectors.
"""

from __future__ import annotations

import os
import sqlite3
import time

import pytest

from ostrict.connectors import from_config
from ostrict.connectors.sqlite import SQLiteConnector, add_functions
from ostrict.demo import conformance as cf

ENGINE = os.environ.get("OSTRICT_TEST_ENGINE", "")
HOST = os.environ.get("OSTRICT_TEST_HOST", "127.0.0.1")
PORT = os.environ.get("OSTRICT_TEST_PORT")
USER = os.environ.get("OSTRICT_TEST_USER")
PASSWORD = os.environ.get("OSTRICT_TEST_PASSWORD", "")


def test_sqlite_matches_the_report():
    con = sqlite3.connect(":memory:")
    for s in cf.SCHEMAS:
        con.execute(f"ATTACH ':memory:' AS {s}")
    add_functions(con)
    cf.load(con, "sqlite")
    connector = SQLiteConnector(connection=con)
    assert cf.check(connector) == []
    assert cf.check_grains(connector) == []


def test_sqlite_connector_is_read_only(tmp_path):
    db = tmp_path / "shop.db"
    raw = sqlite3.connect(db)
    raw.execute("CREATE TABLE t (x INTEGER)")
    raw.commit()
    raw.close()
    c = from_config({"type": "sqlite", "schemas": {"shop": "shop.db"}}, tmp_path)
    assert c.execute("SELECT COUNT(*) AS n FROM shop.t") == [{"n": 0}]
    with pytest.raises(sqlite3.OperationalError):
        c.execute("INSERT INTO shop.t VALUES (1)")


def test_server_connectors_refuse_passwords_in_the_config():
    for kind in ("mysql", "sqlserver", "clickhouse", "trino", "oracle"):
        with pytest.raises(ValueError, match="password_env"):
            from_config({"type": kind, "password": "secret"})


def test_connectors_without_read_only_transactions_run_one_select_only():
    from ostrict.connectors.sqlserver import SQLServerConnector
    from ostrict.connectors.trino import TrinoConnector
    from ostrict.models.errors import CompilerError

    class Never:
        def cursor(self):
            raise AssertionError("a refused statement must not reach the database")

        def rollback(self):
            pass

    for c in (SQLServerConnector(connection=Never()), TrinoConnector(connection=Never())):
        for sql in ("DELETE FROM shop.orders", "SELECT 1; DROP TABLE shop.orders", "INSERT INTO t SELECT 1"):
            with pytest.raises(CompilerError):
                c.execute(sql)


def test_password_env_must_be_set(monkeypatch):
    monkeypatch.delenv("OSTRICT_NOT_SET", raising=False)
    with pytest.raises(ValueError, match="OSTRICT_NOT_SET"):
        from_config({"type": "mysql", "password_env": "OSTRICT_NOT_SET"})


# --- server engines: setup writes through a raw connection, checks read through ostrict --------

class _Cursor:
    """A DB-API-like cursor for clients that only offer a command method."""

    def __init__(self, run):
        self._run = run

    def execute(self, sql):
        self._run(sql)


class _Conn:
    def __init__(self, run):
        self._run = run

    def cursor(self):
        return _Cursor(self._run)


def _retry(fn, seconds=180):
    """Servers in CI (Trino, Oracle) take a while to accept connections."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return fn()
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(3)


def _setup(engine: str):
    """Load the demo data with a writing connection; return ostrict's connector config."""
    if engine == "postgres":  # the password comes from PGPASSWORD, as in production
        import psycopg

        dsn = f"host={HOST} port={PORT or 5432} user={USER} dbname=postgres"
        with psycopg.connect(dsn, autocommit=True) as raw:
            cf.load(raw, "postgres")
        return {"type": "postgres", "dsn": dsn}
    if engine in ("mysql", "mariadb"):
        import pymysql

        raw = _retry(lambda: pymysql.connect(host=HOST, port=int(PORT or 3306), user=USER, password=PASSWORD,
                                             autocommit=True))
        cf.load(raw, "mysql")
        return {"type": engine, "host": HOST, "port": int(PORT or 3306), "user": USER}
    if engine == "sqlserver":
        import pymssql

        raw = _retry(lambda: pymssql.connect(server=HOST, port=str(PORT or 1433), user=USER, password=PASSWORD,
                                             autocommit=True))
        cf.load(raw, "tsql")
        return {"type": engine, "server": HOST, "port": int(PORT or 1433), "user": USER}
    if engine == "clickhouse":
        import clickhouse_connect

        client = _retry(lambda: clickhouse_connect.get_client(host=HOST, port=int(PORT or 8123), username=USER,
                                                              password=PASSWORD))
        cf.load(_Conn(client.command), "clickhouse")
        return {"type": engine, "host": HOST, "port": int(PORT or 8123), "user": USER}
    if engine == "trino":
        import trino

        raw = trino.dbapi.connect(host=HOST, port=int(PORT or 8080), user=USER or "ostrict", catalog="memory")

        def run(sql):
            cur = raw.cursor()
            cur.execute(sql)
            cur.fetchall()  # Trino runs the statement while results are fetched

        _retry(lambda: run("SELECT 1"))
        cf.load(_Conn(run), "trino")
        return {"type": engine, "host": HOST, "port": int(PORT or 8080), "user": USER or "ostrict",
                "catalog": "memory"}
    if engine == "oracle":
        import oracledb

        dsn = f"{HOST}:{PORT or 1521}/FREEPDB1"
        raw = _retry(lambda: oracledb.connect(user=USER, password=PASSWORD, dsn=dsn), seconds=300)
        cf.load(raw, "oracle")
        return {"type": engine, "dsn": dsn, "user": USER}
    raise AssertionError(f"unknown OSTRICT_TEST_ENGINE '{engine}'")


@pytest.fixture(scope="module")
def server_connector(monkeypatch_module):
    if not ENGINE:
        pytest.skip("set OSTRICT_TEST_ENGINE and the OSTRICT_TEST_* connection variables to run")
    cfg = _setup(ENGINE)
    monkeypatch_module.setenv("OSTRICT_TEST_PASSWORD", PASSWORD)
    if PASSWORD and ENGINE != "postgres":
        cfg["password_env"] = "OSTRICT_TEST_PASSWORD"
    return from_config(cfg)


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


def test_server_engine_matches_the_report(server_connector):
    assert cf.check(server_connector) == []


def test_server_engine_time_grains(server_connector):
    assert cf.check_grains(server_connector) == []


def test_server_engine_connector_cannot_write(server_connector):
    try:
        server_connector.execute("INSERT INTO shop.markets VALUES ('XX', 'XXX', 'nowhere')")
    except Exception:
        pass  # refused: read-only transaction or readonly setting
    rows = server_connector.execute("SELECT COUNT(*) AS n FROM shop.markets")
    assert int(next(iter(rows[0].values()))) == 3


# --- compile-only checks that need no server ------------------------------------------------

def test_week_grain_is_iso_monday_everywhere():
    from sqlglot import exp

    from ostrict.compiler.grains import grain_trunc, render_grains

    def week(dialect):
        tree = exp.select(grain_trunc(exp.column("d"), "week").as_("w")).from_("t")
        return render_grains(tree, dialect).sql(dialect=dialect)

    assert "ISOWEEK" in week("bigquery")
    assert "DATETRUNC" not in week("tsql") and "@@DATEFIRST" in week("tsql")
    assert "DAYOFWEEKISO" in week("snowflake")
    assert "WEEKDAY" in week("mysql")
    assert "'IW'" in week("oracle")


def test_date_filters_are_typed_only_where_needed():
    sql = {d: cf.compiled_sql(d) for d in ("trino", "oracle", "bigquery", "postgres", "mysql")}
    assert "CAST('2026-01-01' AS DATE)" in sql["trino"]
    assert "TO_DATE('2026-01-01', 'YYYY-MM-DD')" in sql["oracle"]
    for d in ("bigquery", "postgres", "mysql"):
        assert ">= '2026-01-01'" in sql[d]


@pytest.mark.parametrize("dialect", ["duckdb", "sqlite", "postgres", "mysql", "tsql", "clickhouse", "trino",
                                     "oracle", "bigquery", "snowflake"])
def test_compiled_sql_has_no_markers_and_parses_back(dialect):
    import sqlglot

    sql = cf.compiled_sql(dialect)
    assert "__OSTRICT" not in sql
    assert sqlglot.parse_one(sql, read=dialect) is not None


def test_clickhouse_subquery_columns_keep_plain_names():
    # ClickHouse names a subquery's `o.market` column "o.market"; the outer query asks for
    # `invoices.market`, so the compiler aliases qualified projections for ClickHouse.
    sql = cf.compiled_sql("clickhouse")
    assert "o.market AS market" in sql
    assert "o.market AS market" not in cf.compiled_sql("postgres")
