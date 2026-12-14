"""`ostrict demo`: synthetic online-shop data, its finance report, and the bundled view."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytest.importorskip("duckdb")

from ostrict.cli import main  # noqa: E402
from ostrict.demo import COLUMNS, FIRST_DRAFTS, LINT, run, view_path  # noqa: E402
from ostrict.demo.data import finance_report, generate  # noqa: E402
from ostrict.linter import lint  # noqa: E402
from ostrict.parsers import load_view  # noqa: E402


@pytest.fixture(scope="module")
def demo_output():
    lines: list[str] = []
    ok = run(echo=lines.append, show_sql=True)
    return ok, lines


def test_view_is_lint_clean():
    report = lint(load_view(view_path()), LINT)
    assert report.ok and not report.findings, report.render()


def test_data_is_deterministic():
    a, b = generate(), generate()
    assert a.orders == b.orders and a.refunds == b.refunds and a.rates == b.rates
    assert finance_report(a) == finance_report(b)


def test_view_matches_every_report_cell(demo_output):
    ok, lines = demo_output
    assert ok
    for c in COLUMNS:
        row = next(line for line in lines if line.startswith(c))
        assert row.rstrip().endswith("36/36 ok"), row


def test_every_first_draft_misses_the_report(demo_output):
    _ok, lines = demo_output
    for c in FIRST_DRAFTS:
        row = next(line for line in lines if line.startswith(c))
        draft_part = row.split("ok")[0]
        assert "36/36" not in draft_part, f"{c}: the first draft should fall into its trap: {row}"


def test_each_trap_is_present_in_the_data():
    ds = generate()
    orders = {o.order_id: o for o in ds.orders}
    # invoiced in a later month than ordered
    assert any(o.invoiced_on and o.invoiced_on.month != o.ordered_at.month for o in ds.orders)
    # exchange rates move between days
    assert len({r for (_d, cur), r in ds.rates.items() if cur == "EUR"}) > 30
    # refunds paid in a later month than their invoice
    assert any(r.refunded_on.month != orders[r.order_id].invoiced_on.month for r in ds.refunds)
    # internal accounts place invoiced orders
    internal = {c.customer_id for c in ds.customers if c.is_internal}
    assert any(o.customer_id in internal and o.invoiced_on for o in ds.orders)


def test_sql_flag_prints_first_drafts_and_compiled_sql(demo_output):
    _ok, lines = demo_output
    text = "\n".join(lines)
    assert "-- first draft: gross_revenue" in text
    assert "-- compiled by ostrict for gross_revenue" in text


def test_cli_out_writes_a_working_mcp_config(tmp_path: Path, capsys):
    assert main(["demo", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    cfg = yaml.safe_load((tmp_path / "ostrict.yml").read_text(encoding="utf-8"))
    assert (tmp_path / "revenue.yaml").exists()
    from ostrict.connectors import from_config

    con = from_config(cfg["connector"], tmp_path)
    assert con.execute("SELECT COUNT(*) AS n FROM finance.monthly_revenue") == [{"n": 36}]
    con.con.close()
