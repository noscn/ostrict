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
"""

from __future__ import annotations

import csv
import random
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

YEAR = 2026
SEED = 4242
CENT = Decimal("0.01")

MARKETS = [  # market, currency, market_name
    ("US", "USD", "United States"),
    ("UK", "GBP", "United Kingdom"),
    ("EU", "EUR", "Euro area"),
]
MARKET_CURRENCY = {m[0]: m[1] for m in MARKETS}
RATE_START, RATE_END = date(YEAR - 1, 12, 1), date(YEAR + 1, 2, 28)
REPORT_COLUMNS = ("gross_revenue", "refunds", "net_revenue", "invoiced_orders")


@dataclass
class Customer:
    customer_id: int
    market: str
    signed_up_on: date
    is_internal: bool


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
    rates: dict[tuple[date, str], Decimal] = field(default_factory=dict)  # (day, currency) -> USD per unit


def to_usd(amount_cents: int, rate: Decimal) -> Decimal:
    """Convert one amount, rounded down to the cent (the same rule as the view's SQL)."""
    return (Decimal(amount_cents) * rate).to_integral_value(rounding=ROUND_FLOOR) * CENT


def generate(n_customers: int = 2000, seed: int = SEED) -> Dataset:
    rng = random.Random(seed)
    ds = Dataset()

    level = {"USD": 1.0, "GBP": 1.27, "EUR": 1.08}
    day = RATE_START
    while day <= RATE_END:
        for cur in level:
            if cur != "USD":
                level[cur] *= 1 + rng.uniform(-0.004, 0.004)
            ds.rates[(day, cur)] = Decimal(f"{level[cur]:.4f}")
        day += timedelta(days=1)

    for cid in range(1, n_customers + 1):
        market = rng.choices([m[0] for m in MARKETS], weights=[5, 2, 3])[0]
        signed = date(YEAR - 1, 1, 1) + timedelta(days=rng.randrange(365 + 330))
        ds.customers.append(Customer(cid, market, signed, rng.random() < 0.03))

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


def load_duckdb(con, ds: Dataset) -> None:
    """Create the `shop` tables and the `finance.monthly_revenue` report in a DuckDB connection."""
    con.execute("CREATE SCHEMA IF NOT EXISTS shop; CREATE SCHEMA IF NOT EXISTS finance;")
    con.execute("CREATE OR REPLACE TABLE shop.markets (market VARCHAR PRIMARY KEY, currency VARCHAR, "
                "market_name VARCHAR)")
    con.execute("CREATE OR REPLACE TABLE shop.customers (customer_id INTEGER PRIMARY KEY, market VARCHAR, "
                "signed_up_on DATE, is_internal BOOLEAN)")
    con.execute("CREATE OR REPLACE TABLE shop.orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, "
                "market VARCHAR, currency VARCHAR, amount_cents BIGINT, ordered_at TIMESTAMP, status VARCHAR, "
                "invoiced_on DATE)")
    con.execute("CREATE OR REPLACE TABLE shop.refunds (refund_id INTEGER PRIMARY KEY, order_id INTEGER, "
                "amount_cents BIGINT, refunded_on DATE)")
    con.execute("CREATE OR REPLACE TABLE shop.fx_rates (rate_date DATE, currency VARCHAR, "
                "usd_rate DECIMAL(10, 4), PRIMARY KEY (rate_date, currency))")
    con.execute("CREATE OR REPLACE TABLE finance.monthly_revenue (month DATE, market VARCHAR, "
                "gross_revenue DECIMAL(18, 2), refunds DECIMAL(18, 2), net_revenue DECIMAL(18, 2), "
                "invoiced_orders INTEGER)")

    def insert(table: str, rows) -> None:
        # Bulk load through a temporary CSV: far faster than INSERT ... VALUES for tens of thousands of rows.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                for r in rows:
                    w.writerow(["" if v is None else (str(v).lower() if isinstance(v, bool) else v) for v in r])
            con.execute(f"COPY {table} FROM '{path.as_posix()}' (HEADER false)")

    insert("shop.markets", MARKETS)
    insert("shop.customers", [(c.customer_id, c.market, c.signed_up_on, c.is_internal) for c in ds.customers])
    insert("shop.orders", [(o.order_id, o.customer_id, o.market, o.currency, o.amount_cents, o.ordered_at,
                            o.status, o.invoiced_on) for o in ds.orders])
    insert("shop.refunds", [(r.refund_id, r.order_id, r.amount_cents, r.refunded_on) for r in ds.refunds])
    insert("shop.fx_rates", [(d, cur, rate) for (d, cur), rate in sorted(ds.rates.items())])
    insert("finance.monthly_revenue", [(k[0], k[1], *(v[c] for c in REPORT_COLUMNS))
                                       for k, v in sorted(finance_report(ds).items())])
