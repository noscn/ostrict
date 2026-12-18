"""Which dimensions can each metric be grouped by? groupable_dimensions must agree with the
compiler on every combination, so a client can offer only valid choices up front."""

import itertools
import subprocess
import sys
from pathlib import Path

import pytest

from ostrict.compiler import CompileConfig, groupable_dimensions, sql_builder
from ostrict.compiler.sql_builder import build_query
from ostrict.models.errors import ERR_FANOUT_JOIN_FORBIDDEN, CompilerError
from ostrict.models.query import SemanticQueryRequest
from ostrict.parsers import load_view, parse_yaml_view

ROOT = Path(__file__).parent.parent
VIEWS = [
    ROOT / "tests" / "fixtures" / "ecommerce.yaml",
    ROOT / "tests" / "fixtures" / "ecommerce.sql",
    ROOT / "src" / "ostrict" / "demo" / "revenue.yaml",
]

# Always-on table filters: a filter on customers reads flags, a child of customers, so any
# request that touches customers would fan out; channel and device stay valid.
UNSAFE_TABLE_FILTER = """
name: unsafe_table_filter
dialect: duckdb
comment: Two facts sharing a dimension table whose always-on filter reads a child table.
tables:
  orders:
    source: shop.orders
    primary_key: [order_id]
    comment: 'One row per order. Source: shop.orders.'
  visits:
    source: shop.visits
    primary_key: [visit_id]
    comment: 'One row per visit. Source: shop.visits.'
  customers:
    source: shop.customers
    primary_key: [customer_id]
    comment: 'One row per customer. Source: shop.customers.'
    filter: "flags.ok = 1"
  flags:
    source: shop.flags
    primary_key: [flag_id]
    comment: 'One row per flag. Source: shop.flags.'
relationships:
  - {name: orders_customers, from: orders (customer_id), to: customers (customer_id)}
  - {name: visits_customers, from: visits (customer_id), to: customers (customer_id)}
  - {name: flags_customers, from: flags (customer_id), to: customers (customer_id)}
dimensions:
  orders.channel: {expr: channel, comment: 'Sales channel. Values: web, store.'}
  visits.device: {expr: device, comment: 'Device of the visit. Values: mobile, desktop.'}
  customers.region: {expr: region, comment: 'Home region. Values: EU, US.'}
metrics:
  orders.order_count: {expr: COUNT(order_id), comment: 'Orders. Population: all orders. Additivity: additive.'}
  visits.visit_count: {expr: COUNT(visit_id), comment: 'Visits. Population: all visits. Additivity: additive.'}
"""


def _views():
    from test_v0_5_1_audit import FILTER_CHAIN, UNREACHABLE_FILTER

    loaded = [(p.name, load_view(p)) for p in VIEWS]
    for name, text in [("filter_chain", FILTER_CHAIN), ("unreachable_filter", UNREACHABLE_FILTER),
                       ("unsafe_table_filter", UNSAFE_TABLE_FILTER)]:
        loaded.append((name, parse_yaml_view(text)))
    return loaded


ALL_VIEWS = _views()


@pytest.fixture
def reach_rules_only(monkeypatch):
    """Turn off the partition-filter and snapshot checks, which the compiler can raise before
    it reaches the join check; they are reported separately (required_filters), and here
    they would hide the answer under test."""
    monkeypatch.setattr(sql_builder, "partition_predicates", lambda *a, **k: [])
    monkeypatch.setattr(sql_builder, "snapshot_binding", lambda *a, **k: None)


def _fans_out(view, metrics, dimensions=(), filters=()) -> bool:
    """True when the compiler refuses the request for fan-out. Run with reach_rules_only,
    so no other refusal can come first; anything else would fail the test loudly."""
    request = SemanticQueryRequest(metrics=list(metrics), dimensions=list(dimensions), filters=list(filters))
    try:
        build_query(view, request, "duckdb", CompileConfig())
    except CompilerError as e:
        if e.code == ERR_FANOUT_JOIN_FORBIDDEN:
            return True
        raise
    return False


@pytest.mark.parametrize("name,view", ALL_VIEWS, ids=[n for n, _ in ALL_VIEWS])
def test_agrees_with_the_compiler_for_every_metric_and_dimension(name, view, reach_rules_only):
    valid = groupable_dimensions(view)
    assert set(valid) == {m.name for m in view.metrics}
    for m in view.metrics:
        for d in view.dimensions:
            listed = d.name in valid[m.name]
            assert listed != _fans_out(view, [m.name], [d.name]), (m.name, d.name)
            # a filter follows the same reachability rule as a group-by
            flt = {"field": d.name, "op": "is not null"}
            assert listed != _fans_out(view, [m.name], filters=[flt]), (m.name, d.name, "filter")


@pytest.mark.parametrize("name,view", ALL_VIEWS, ids=[n for n, _ in ALL_VIEWS])
def test_metric_pairs_need_a_dimension_valid_for_both(name, view, reach_rules_only):
    valid = groupable_dimensions(view)
    for a, b in itertools.combinations([m.name for m in view.metrics], 2):
        for d in view.dimensions:
            both = d.name in valid[a] and d.name in valid[b]
            assert both != _fans_out(view, [a, b], [d.name]), (a, b, d.name)


def test_known_answers_on_the_ecommerce_fixture():
    valid = groupable_dimensions(load_view(VIEWS[0]))
    assert "category" in valid["revenue"]
    assert "category" not in valid["order_count"]  # the README's refusal example
    # a derived metric is limited to what all of its base metrics allow
    assert valid["aov"] == [d for d in valid["revenue"] if d in valid["order_count"]]
    assert valid["stock_units"] == ["category", "snapshot_date"]


def test_a_dimension_table_filter_that_fans_out_invalidates_its_dimensions():
    valid = groupable_dimensions(parse_yaml_view(UNSAFE_TABLE_FILTER))
    assert valid == {"order_count": ["channel"], "visit_count": ["device"]}


def test_cli_lists_dimensions_valid_for_all_given_metrics():
    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "ostrict.cli", "dimensions", str(VIEWS[0]), *args],
            capture_output=True, text=True, cwd=ROOT,
        )

    out = run("-m", "revenue", "-m", "customer_count")
    assert out.returncode == 0 and out.stdout.split() == ["region", "segment", "signup_date"]
    out = run("-m", "stock_units", "-m", "customer_count")
    assert out.returncode == 0 and "no dimension is valid for all of" in out.stdout
    out = run()
    assert "order_count: region, segment, signup_date, order_date, channel, order_status\n" in out.stdout


def test_agent_instructions_do_not_equate_null_with_no_activity():
    pytest.importorskip("mcp")
    from ostrict.mcp_server.server import INSTRUCTIONS

    assert "valid_dimensions" in INSTRUCTIONS
    assert "can also return NULL by definition" in INSTRUCTIONS
    assert "Do not report NULL as zero" in INSTRUCTIONS
