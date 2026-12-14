"""Synthetic online-shop data for `ostrict demo`, plus the finance report it is checked against.

Everything here is made up and generated from a fixed seed, so every run produces the same rows.
The shop sells in three markets and three currencies. The data carries four textbook definition
traps of revenue reporting:

1. Revenue is booked on the invoice date, not the order date. Orders placed near the end of a month
   are often invoiced in the next one, and cancelled orders are never invoiced.
2. Foreign-currency amounts are converted at the rate of the day the money moved (invoice date,
   refund date), not at the latest rate.
3. A refund reduces revenue in the month it was paid, not in the month of the original invoice.
4. Orders from internal accounts (staff, QA) are excluded from revenue and order counts.

`finance_report()` applies these rules in plain Python, independently of any SQL, so the demo can
compare query results against it.

The schema is kept portable so the same data and view run on every engine ostrict supports:
exchange rates are stored as integers (US dollars per unit x 10,000), flags as 0/1 integers, and
the calendar is a real table. `TABLES` describes it once; `ddl()` and `insert_statements()` turn
that description into SQL for a given engine.
"""

from __future__ import annotations

import csv
import random
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

YEAR = 2026
SEED = 4242
CENT = Decimal("0.01")
RATE_SCALE = 10_000  # rates are stored as integers: US dollars per unit x 10,000

MARKETS = [  # market, currency, market_name
    ("US", "USD", "United States"),
    ("UK", "GBP", "United Kingdom"),
    ("EU", "EUR", "Euro area"),
]
MARKET_CURRENCY = {m[0]: m[1] for m in MARKETS}
RATE_START, RATE_END = date(YEAR - 1, 12, 1), date(YEAR + 1, 2, 28)
CALENDAR_START, CALENDAR_END = date(YEAR - 1, 1, 1), date(YEAR + 1, 12, 31)
REPORT_COLUMNS = ("gross_revenue", "refunds", "net_revenue", "invoiced_orders")


@dataclass
class Customer:
    customer_id: int
    market: str
    signed_up_on: date
    is_internal: int  # 1 for staff and QA accounts


@dataclass
class Order:
    order_id: int
    customer_id: int
    market: str
    currency: str
    amount_cents: int  # in the order's own currency
    ordered_at: datetime
    status: str  # invoiced | cancelled
    invoiced_on: date | None


@dataclass
class Refund:
    refund_id: int
    order_id: int
    amount_cents: int
    refunded_on: date


@dataclass
class Dataset:
    customers: list[Customer] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    refunds: list[Refund] = field(default_factory=list)
    rates: dict[tuple[date, str], int] = field(default_factory=dict)  # (day, currency) -> USD x 10,000


def to_usd(amount_cents: int, rate_e4: int) -> Decimal:
    """Convert one amount, rounded down to the cent (the same rule as the view's SQL)."""
    return Decimal(amount_cents * rate_e4 // RATE_SCALE) * CENT


def generate(n_customers: int = 2000, seed: int = SEED) -> Dataset:
    rng = random.Random(seed)
    ds = Dataset()

    level = {"USD": 1.0, "GBP": 1.27, "EUR": 1.08}
    day = RATE_START
    while day <= RATE_END:
        for cur in level:
            if cur != "USD":
                level[cur] *= 1 + rng.uniform(-0.004, 0.004)
            ds.rates[(day, cur)] = round(level[cur] * RATE_SCALE)
        day += timedelta(days=1)

    for cid in range(1, n_customers + 1):
        market = rng.choices([m[0] for m in MARKETS], weights=[5, 2, 3])[0]
        signed = date(YEAR - 1, 1, 1) + timedelta(days=rng.randrange(365 + 330))
        ds.customers.append(Customer(cid, market, signed, int(rng.random() < 0.03)))

    oid = rid = 0
    for c in ds.customers:
        first = max(c.signed_up_on, date(YEAR, 1, 1))
        span = (date(YEAR, 12, 31) - first).days
        if span <= 0:
            continue
        n = rng.randint(8, 30) if c.is_internal else rng.randint(0, 14)
        for _ in range(n):
            d = first + timedelta(days=rng.randrange(span))
            if rng.random() < 0.15:  # month-end rush
                nxt = date(d.year + d.month // 12, d.month % 12 + 1, 1)
                d = max(first, nxt - timedelta(days=rng.randint(1, 3)))
            at = datetime(d.year, d.month, d.day, rng.randint(0, 23), rng.randrange(60))
            oid += 1
            cancelled = rng.random() < 0.05
            invoiced = None if cancelled else d + timedelta(days=rng.choice([0, 1, 1, 2, 3, 5, 7]))
            amount = rng.randint(500, 40000)
            ds.orders.append(Order(oid, c.customer_id, c.market, MARKET_CURRENCY[c.market], amount, at,
                                   "cancelled" if cancelled else "invoiced", invoiced))
            if invoiced and rng.random() < 0.08:
                rid += 1
                part = amount if rng.random() < 0.6 else rng.randint(100, amount)
                ds.refunds.append(Refund(rid, oid, part, invoiced + timedelta(days=rng.randint(3, 45))))
    return ds


def finance_report(ds: Dataset) -> dict[tuple[date, str], dict[str, Decimal | int]]:
    """The trusted monthly report: (first day of month, market) -> column -> value."""
    rep: dict[tuple[date, str], dict] = {
        (date(YEAR, m, 1), mk[0]): {"gross_revenue": Decimal("0.00"), "refunds": Decimal("0.00"),
                                    "net_revenue": Decimal("0.00"), "invoiced_orders": 0}
        for m in range(1, 13) for mk in MARKETS
    }
    internal = {c.customer_id for c in ds.customers if c.is_internal}
    orders = {o.order_id: o for o in ds.orders}
    for o in ds.orders:
        if o.invoiced_on is None or o.customer_id in internal or o.invoiced_on.year != YEAR:
            continue
        cell = rep[(o.invoiced_on.replace(day=1), o.market)]
        cell["gross_revenue"] += to_usd(o.amount_cents, ds.rates[(o.invoiced_on, o.currency)])
        cell["invoiced_orders"] += 1
    for r in ds.refunds:
        o = orders[r.order_id]
        if o.customer_id in internal or r.refunded_on.year != YEAR:
            continue
        rep[(r.refunded_on.replace(day=1), o.market)]["refunds"] += to_usd(
            r.amount_cents, ds.rates[(r.refunded_on, o.currency)])
    for cell in rep.values():
        cell["net_revenue"] = cell["gross_revenue"] - cell["refunds"]
    return rep


# ---------------------------------------------------------------------------------------------
# Portable schema: one description, DDL and INSERTs for each engine.

# (schema, table, [(column, logical type, nullable)], primary key)
TABLES: list[tuple[str, str, list[tuple[str, str, bool]], list[str]]] = [
    ("shop", "markets", [("market", "text", False), ("currency", "text", False), ("market_name", "text", False)],
     ["market"]),
    ("shop", "customers", [("customer_id", "int", False), ("market", "text", False),
                           ("signed_up_on", "date", False), ("is_internal", "int", False)], ["customer_id"]),
    ("shop", "orders", [("order_id", "int", False), ("customer_id", "int", False), ("market", "text", False),
                        ("currency", "text", False), ("amount_cents", "bigint", False),
                        ("ordered_at", "timestamp", False), ("status", "text", False),
                        ("invoiced_on", "date", True)], ["order_id"]),
    ("shop", "refunds", [("refund_id", "int", False), ("order_id", "int", False), ("amount_cents", "bigint", False),
                         ("refunded_on", "date", False)], ["refund_id"]),
    ("shop", "fx_rates", [("rate_date", "date", False), ("currency", "text", False), ("usd_rate_e4", "bigint", False)],
     ["rate_date", "currency"]),
    ("shop", "calendar", [("day", "date", False)], ["day"]),
    ("finance", "monthly_revenue", [("month", "date", False), ("market", "text", False),
                                    ("gross_revenue", "money", False), ("refunds", "money", False),
                                    ("net_revenue", "money", False), ("invoiced_orders", "int", False)],
     ["month", "market"]),
]

_TYPES = {  # logical type -> engine type
    "duckdb": {"text": "VARCHAR", "int": "INTEGER", "bigint": "BIGINT", "date": "DATE",
               "timestamp": "TIMESTAMP", "money": "DECIMAL(18, 2)"},
    "postgres": {"text": "VARCHAR(64)", "int": "INTEGER", "bigint": "BIGINT", "date": "DATE",
                 "timestamp": "TIMESTAMP", "money": "NUMERIC(18, 2)"},
    "mysql": {"text": "VARCHAR(64)", "int": "INT", "bigint": "BIGINT", "date": "DATE",
              "timestamp": "DATETIME", "money": "DECIMAL(18, 2)"},
    "tsql": {"text": "VARCHAR(64)", "int": "INT", "bigint": "BIGINT", "date": "DATE",
             "timestamp": "DATETIME2", "money": "DECIMAL(18, 2)"},
    "sqlite": {"text": "TEXT", "int": "INTEGER", "bigint": "INTEGER", "date": "TEXT",
               "timestamp": "TEXT", "money": "NUMERIC"},
    "clickhouse": {"text": "String", "int": "Int32", "bigint": "Int64", "date": "Date",
                   "timestamp": "DateTime", "money": "Decimal(18, 2)"},
    "trino": {"text": "VARCHAR", "int": "INTEGER", "bigint": "BIGINT", "date": "DATE",
              "timestamp": "TIMESTAMP(0)", "money": "DECIMAL(18, 2)"},
    "oracle": {"text": "VARCHAR2(64)", "int": "NUMBER(10)", "bigint": "NUMBER(19)", "date": "DATE",
               "timestamp": "TIMESTAMP(0)", "money": "NUMBER(18, 2)"},
}
ENGINES = tuple(_TYPES)


def table_rows(ds: Dataset) -> dict[str, list[tuple]]:
    """Rows of every table in TABLES, keyed by schema.table."""
    rep = finance_report(ds)
    days, d = [], CALENDAR_START
    while d <= CALENDAR_END:
        days.append((d,))
        d += timedelta(days=1)
    return {
        "shop.markets": list(MARKETS),
        "shop.customers": [(c.customer_id, c.market, c.signed_up_on, c.is_internal) for c in ds.customers],
        "shop.orders": [(o.order_id, o.customer_id, o.market, o.currency, o.amount_cents, o.ordered_at,
                         o.status, o.invoiced_on) for o in ds.orders],
        "shop.refunds": [(r.refund_id, r.order_id, r.amount_cents, r.refunded_on) for r in ds.refunds],
        "shop.fx_rates": [(day, cur, rate) for (day, cur), rate in sorted(ds.rates.items())],
        "shop.calendar": days,
        "finance.monthly_revenue": [(k[0], k[1], *(v[c] for c in REPORT_COLUMNS)) for k, v in sorted(rep.items())],
    }


def ddl(engine: str) -> list[str]:
    """CREATE statements for every table (schemas excluded: creating them differs too much)."""
    types = _TYPES[engine]
    out = []
    for schema, table, cols, pk in TABLES:
        defs = []
        for name, logical, nullable in cols:
            t = types[logical]
            if engine == "clickhouse" and nullable:
                defs.append(f"{name} Nullable({t})")
            else:
                defs.append(f"{name} {t}" + ("" if nullable else " NOT NULL"))
        if engine == "clickhouse":
            out.append(f"CREATE TABLE {schema}.{table} ({', '.join(defs)}) ENGINE = MergeTree "
                       f"ORDER BY ({', '.join(pk)})")
        elif engine == "trino":  # the memory connector has no constraints
            out.append(f"CREATE TABLE {schema}.{table} ({', '.join(d.replace(' NOT NULL', '') for d in defs)})")
        else:
            out.append(f"CREATE TABLE {schema}.{table} ({', '.join(defs)}, PRIMARY KEY ({', '.join(pk)}))")
    return out


def _literal(engine: str, logical: str, v) -> str:
    if v is None:
        return "NULL"
    if logical in ("int", "bigint", "money"):
        return str(v)
    if logical == "date":
        return f"DATE '{v:%Y-%m-%d}'" if engine in ("trino", "oracle") else f"'{v:%Y-%m-%d}'"
    if logical == "timestamp":
        if engine in ("trino", "oracle"):
            return f"TIMESTAMP '{v:%Y-%m-%d %H:%M:%S}'"
        return f"'{v:%Y-%m-%d %H:%M:%S}'"
    return "'" + str(v).replace("'", "''") + "'"


def insert_statements(engine: str, ds: Dataset, batch: int = 500) -> list[str]:
    """Multi-row INSERTs for every table, at most `batch` rows each (SQL Server allows 1,000)."""
    rows = table_rows(ds)
    out = []
    for schema, table, cols, _pk in TABLES:
        data = rows[f"{schema}.{table}"]
        for i in range(0, len(data), batch):
            values = ",".join("(" + ",".join(_literal(engine, c[1], v) for c, v in zip(cols, r, strict=True)) + ")"
                              for r in data[i:i + batch])
            out.append(f"INSERT INTO {schema}.{table} VALUES {values}")
    return out


def load_duckdb(con, ds: Dataset) -> None:
    """Create the tables in a DuckDB connection; bulk-loaded through temporary CSV files."""
    con.execute("CREATE SCHEMA IF NOT EXISTS shop; CREATE SCHEMA IF NOT EXISTS finance;")
    for stmt in ddl("duckdb"):
        con.execute(stmt.replace("CREATE TABLE", "CREATE OR REPLACE TABLE", 1))
    rows = table_rows(ds)
    with tempfile.TemporaryDirectory() as tmp:
        for schema, table, _cols, _pk in TABLES:
            path = Path(tmp) / f"{schema}_{table}.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                for r in rows[f"{schema}.{table}"]:
                    w.writerow(["" if v is None else v for v in r])
            con.execute(f"COPY {schema}.{table} FROM '{path.as_posix()}' (HEADER false)")
