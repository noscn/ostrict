"""`ostrict demo`: a made-up online shop, checked cell by cell against its finance report.

The demo builds synthetic data in DuckDB (see data.py), then answers the four columns of the trusted
report `finance.monthly_revenue` two ways:

* first-draft SQL: a plausible query for each column, written for this demo (FIRST_DRAFTS);
* the semantic view revenue.yaml, compiled by ostrict.

What it shows: four textbook revenue-reporting traps, and that a view which encodes the rules
reproduces the report. What it does not show: the report's rules were written alongside the data,
so the view matches by construction; ostrict does not discover those rules by itself.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from importlib import resources
from pathlib import Path

from ..linter import LintConfig
from ..parsers import load_view
from .data import MARKETS, REPORT_COLUMNS, YEAR, finance_report, generate, load_duckdb

COLUMNS = REPORT_COLUMNS
LINT = LintConfig(no_primary_date_tables=("markets",))

# Plausible first drafts, written for this demo. Each one falls into one trap.
FIRST_DRAFTS = {
    "gross_revenue": (
        "SELECT date_trunc('month', o.ordered_at) AS month, o.market,\n"
        "       SUM(FLOOR(o.amount_cents * fx.usd_rate_e4 / 10000.0) * 0.01) AS value\n"
        "FROM shop.orders o\n"
        "JOIN shop.customers c ON c.customer_id = o.customer_id\n"
        "JOIN shop.fx_rates fx ON fx.currency = o.currency AND fx.rate_date = CAST(o.ordered_at AS DATE)\n"
        "WHERE o.status = 'invoiced' AND c.is_internal = 0\nGROUP BY 1, 2",
        "books revenue on the order date; finance books it on the invoice date",
    ),
    "refunds": (
        "SELECT date_trunc('month', r.refunded_on) AS month, o.market,\n"
        "       SUM(FLOOR(r.amount_cents * fx.usd_rate_e4 / 10000.0) * 0.01) AS value\n"
        "FROM shop.refunds r\n"
        "JOIN shop.orders o ON o.order_id = r.order_id\n"
        "JOIN shop.customers c ON c.customer_id = o.customer_id\n"
        "JOIN shop.fx_rates fx ON fx.currency = o.currency\n"
        "                     AND fx.rate_date = (SELECT MAX(rate_date) FROM shop.fx_rates)\n"
        "WHERE c.is_internal = 0\nGROUP BY 1, 2",
        "converts at the latest exchange rate, not the rate on the day the refund was paid",
    ),
    "net_revenue": (
        "SELECT date_trunc('month', o.invoiced_on) AS month, o.market,\n"
        "       SUM(FLOOR(o.amount_cents * fi.usd_rate_e4 / 10000.0) * 0.01\n"
        "           - COALESCE(FLOOR(r.amount_cents * fr.usd_rate_e4 / 10000.0) * 0.01, 0)) AS value\n"
        "FROM shop.orders o\n"
        "JOIN shop.customers c ON c.customer_id = o.customer_id\n"
        "JOIN shop.fx_rates fi ON fi.currency = o.currency AND fi.rate_date = o.invoiced_on\n"
        "LEFT JOIN shop.refunds r ON r.order_id = o.order_id\n"
        "LEFT JOIN shop.fx_rates fr ON fr.currency = o.currency AND fr.rate_date = r.refunded_on\n"
        "WHERE o.invoiced_on IS NOT NULL AND c.is_internal = 0\nGROUP BY 1, 2",
        "takes each refund off the month of its invoice, not the month it was paid",
    ),
    "invoiced_orders": (
        "SELECT date_trunc('month', o.invoiced_on) AS month, o.market, COUNT(*) AS value\n"
        "FROM shop.orders o\n"
        "WHERE o.invoiced_on IS NOT NULL\nGROUP BY 1, 2",
        "counts the orders of internal staff and QA accounts",
    ),
}

REQUEST = {
    "metrics": list(COLUMNS),
    "dimensions": ["day__month", "market"],
    "filters": [
        {"field": "day", "op": ">=", "value": f"{YEAR}-01-01"},
        {"field": "day", "op": "<", "value": f"{YEAR + 1}-01-01"},
    ],
}


def view_path() -> Path:
    return Path(str(resources.files(__package__) / "revenue.yaml"))


def as_cents(v) -> Decimal:
    """A money or count value from any engine, as an exact Decimal to the cent.

    Engines without exact decimals (SQLite, ClickHouse with Float64 maths) return floats such as
    13.320000000000002; rounding to the cent is exact for the magnitudes in this data."""
    if v is None:
        return Decimal("0.00")
    if isinstance(v, float):
        return Decimal(f"{v:.2f}")
    return Decimal(v).quantize(Decimal("0.01"))


def _cells(rows, month_key: str, value_key: str) -> dict[tuple[date, str], Decimal]:
    out = {(date(YEAR, m, 1), mk[0]): Decimal("0.00") for m in range(1, 13) for mk in MARKETS}
    for row in rows:
        k = (date.fromisoformat(str(row[month_key])[:10]), row["market"])
        if k in out:
            out[k] += as_cents(row[value_key])
    return out


def _fmt(c: str, v: Decimal) -> str:
    return f"{int(v):,}" if c == "invoiced_orders" else f"{v:,.2f}"


def run(show_sql: bool = False, out_dir: str | None = None, echo=print) -> bool:
    """Run the demo; returns True when every ostrict cell matches the report."""
    import duckdb

    from ..compiler import compile_semantic_query
    from ..connectors.duckdb import DuckDBConnector

    ds = generate()
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        db_file = out / "revenue_demo.duckdb"
        if db_file.exists():
            db_file.unlink()
        con = duckdb.connect(str(db_file))
    else:
        con = duckdb.connect()
    load_duckdb(con, ds)
    connector = DuckDBConnector(connection=con)

    rep = finance_report(ds)
    report = {c: {k: as_cents(v[c]) for k, v in rep.items()} for c in COLUMNS}
    drafts = {c: _cells(connector.execute(sql), "month", "value") for c, (sql, _why) in FIRST_DRAFTS.items()}
    compiled = compile_semantic_query(load_view(view_path()), REQUEST, lint_config=LINT)
    rows = connector.execute(compiled.sql)
    ours = {c: _cells(rows, "day__month", c) for c in COLUMNS}

    n_cells = 12 * len(MARKETS)
    internal = sum(c.is_internal for c in ds.customers)
    echo(f"ostrict demo: a made-up online shop selling in {len(MARKETS)} markets and currencies, "
         f"{len(ds.customers):,} customers ({internal} internal), {len(ds.orders):,} orders, "
         f"{len(ds.refunds):,} refunds in {YEAR}")
    echo(f"Trusted report: finance.monthly_revenue, in US dollars, {n_cells} cells per column "
         f"(12 months x {len(MARKETS)} markets)")
    echo("")
    header = f"{'column':<17}{'report total':>15}   {'first-draft SQL':<29}{'ostrict view':<29}"
    echo(header)
    echo("-" * len(header))
    all_ok = True
    for c in COLUMNS:
        d_ok = sum(drafts[c][k] == report[c][k] for k in report[c])
        o_ok = sum(ours[c][k] == report[c][k] for k in report[c])
        all_ok &= o_ok == n_cells
        d = f"{_fmt(c, sum(drafts[c].values())):>14}  {d_ok:>2}/{n_cells} ok"
        o = f"{_fmt(c, sum(ours[c].values())):>14}  {o_ok:>2}/{n_cells} ok"
        echo(f"{c:<17}{_fmt(c, sum(report[c].values())):>15}   {d:<29}{o:<29}")
    echo("")
    echo("Why the first drafts miss:")
    for c, (_sql, why) in FIRST_DRAFTS.items():
        echo(f"  {c}: {why}")
    echo("")
    echo("The report's rules were written together with this data, so the view matches by construction.")
    echo("The demo shows the traps and how a view encodes the rules; it does not discover them for you.")
    if show_sql:
        echo("")
        for c, (sql, _why) in FIRST_DRAFTS.items():
            echo(f"-- first draft: {c}\n{sql};\n")
        echo(f"-- compiled by ostrict for {', '.join(COLUMNS)}\n{compiled.sql};")
    else:
        echo("Show every query: ostrict demo --sql")
    if out_dir:
        out = Path(out_dir)
        (out / "revenue.yaml").write_text(view_path().read_text(encoding="utf-8"), encoding="utf-8")
        cfg = out / "ostrict.yml"
        cfg.write_text(
            "# Written by `ostrict demo --out`. Serve it to an agent:\n"
            "#   OSTRICT_CONFIG=<this file> ostrict-mcp\n"
            "views: revenue.yaml\n"
            f"connector:\n  type: duckdb\n  database: '{(out / 'revenue_demo.duckdb').resolve().as_posix()}'\n"
            "lint:\n  no_primary_date_tables: [markets]\n"
            "limits:\n  default_limit: 1000\n  max_limit: 10000\n",
            encoding="utf-8",
        )
        con.close()
        echo("")
        echo(f"Wrote {out / 'revenue_demo.duckdb'}, revenue.yaml and ostrict.yml.")
        echo(f"Serve it to an agent: OSTRICT_CONFIG={cfg.resolve()} ostrict-mcp")
    return all_ok
