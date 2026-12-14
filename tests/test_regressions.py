"""Regression tests for bugs found by end-to-end probing, named by behaviour."""

import pytest
import yaml
from conftest import FIXTURES

from ostrict.cli import _lint_config
from ostrict.compiler import compile_dimension_values, execute_semantic_query
from ostrict.compiler.guardrails import _bounds_from
from ostrict.connectors.duckdb import DuckDBConnector
from ostrict.interchange import export_osi, import_osi, to_native_yaml
from ostrict.linter import LintConfig
from ostrict.models.errors import CompilerError
from ostrict.models.query import Filter
from ostrict.parsers import load_view
from ostrict.parsers.yaml_spec import parse_yaml_view

SEED = (FIXTURES / "seed_ecommerce.sql").read_text(encoding="utf-8")
MARCH_ORDER = """
INSERT INTO shop.orders VALUES (7, 1, DATE '2026-03-20', 'web', 'completed');
INSERT INTO shop.order_items VALUES (7, 1, 1, 1, 1000.00, DATE '2026-03-20');
"""


# --------------------------------------------------------------------------- partition pruning


def _order_date(view):
    return next(d for d in view.dimensions if d.name == "order_date")


@pytest.mark.parametrize("op", ["<", "<="])
def test_grained_upper_bound_widens_pruning_window(view, op):
    f = Filter(field="order_date__month", op=op, value="2026-03-01")
    _, uppers = _bounds_from([(_order_date(view), "month", f)], "order_date")
    assert uppers == ["2026-04-01"]  # all of March stays inside the pruned scan


def test_ungrained_upper_bound_is_unchanged(view):
    f = Filter(field="order_date", op="<", value="2026-03-01")
    _, uppers = _bounds_from([(_order_date(view), None, f)], "order_date")
    assert uppers == ["2026-03-01"]


def test_grained_upper_bound_keeps_rows_of_the_last_period(view):
    con = DuckDBConnector(seed_sql=SEED + MARCH_ORDER)
    req = {
        "metrics": ["revenue"],
        "dimensions": ["order_date__month"],
        "filters": [
            {"field": "order_date", "op": ">=", "value": "2026-01-01"},
            {"field": "order_date__month", "op": "<=", "value": "2026-03-01"},
        ],
        "order_by": ["order_date__month"],
    }
    got = {str(r["order_date__month"])[:10]: float(r["revenue"]) for r in execute_semantic_query(view, req, con).rows}
    truth = con.execute(
        "SELECT CAST(date_trunc('month', o.order_date) AS DATE) AS m, SUM(i.quantity * i.unit_price) AS r "
        "FROM shop.order_items i LEFT JOIN shop.orders o USING (order_id) "
        "WHERE o.order_date >= DATE '2026-01-01' AND date_trunc('month', o.order_date) <= DATE '2026-03-01' "
        "GROUP BY 1"
    )
    assert got == {str(r["m"]): float(r["r"]) for r in truth}
    assert got["2026-03-01"] == 1000.0


# --------------------------------------------------------------------------- UTF-8 file I/O


def test_specs_with_non_ascii_text_load_on_every_platform(tmp_path):
    text = (FIXTURES / "ecommerce.yaml").read_text(encoding="utf-8").replace(
        "comment: Retail e-commerce sales", "comment: Bán lẻ — retail e-commerce sales → €"
    )
    spec = tmp_path / "ecommerce.yaml"
    spec.write_bytes(text.encode("utf-8"))
    assert "Bán lẻ — retail" in load_view(spec).comment


# --------------------------------------------------------------------------- lint config


def test_lint_config_reads_every_setting():
    cfg = LintConfig.from_mapping(
        {"security_deny": ["*_secret"], "no_pk_tables": ["events"], "max_tables": 20, "security_allowlist": []}
    )
    assert cfg.security_deny == ("*_secret",)
    assert cfg.no_pk_tables == ("events",)
    assert cfg.max_tables == 20
    assert cfg.security_allowlist == ()
    assert LintConfig.from_mapping(None) == LintConfig()
    assert LintConfig.from_mapping({"security_deny": []}).security_deny == LintConfig().security_deny


def test_lint_config_rejects_unknown_settings():
    with pytest.raises(ValueError, match="security_denny"):
        LintConfig.from_mapping({"security_denny": ["*_secret"]})


def test_mcp_server_lints_with_the_same_config_as_the_cli(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    cfg = tmp_path / "ostrict.yml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "views": str(FIXTURES / "ecommerce.yaml"),
                "connector": {"type": "duckdb"},
                "lint": {"security_deny": ["*_secret"], "no_primary_date_tables": ["products"], "max_tables": 3},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OSTRICT_CONFIG", str(cfg))
    from ostrict.mcp_server.server import _State

    assert _State().lint_config == _lint_config(str(cfg))
    assert _State().lint_config.security_deny == ("*_secret",)


# --------------------------------------------------------------------------- dimension search


def _channels(view, search):
    con = DuckDBConnector(
        seed_sql=SEED + "INSERT INTO shop.orders VALUES (8, 1, DATE '2026-01-06', 'web_shop', 'completed');"
    )
    jan = [{"field": "order_date", "op": ">=", "value": "2026-01-01"}]
    sql = compile_dimension_values(view, "channel", search=search, filters=jan, dialect="duckdb").sql
    return [r["value"] for r in con.execute(sql)]


def test_dimension_search_matches_underscores_literally(view):
    assert _channels(view, "web_shop") == ["web_shop"]
    assert _channels(view, "WEB_") == ["web_shop"]  # case-insensitive, '_' is not a wildcard


def test_dimension_search_treats_percent_as_a_character(view):
    assert _channels(view, "%") == []


# --------------------------------------------------------------------------- Values directive


def _app_version_view(comment):
    spec = yaml.safe_load((FIXTURES / "ecommerce.yaml").read_text(encoding="utf-8"))
    spec["dimensions"]["orders.channel"]["comment"] = comment
    return parse_yaml_view(yaml.safe_dump(spec))


def _channel(view):
    return next(d for d in view.dimensions if d.name == "channel")


@pytest.mark.parametrize(
    ("comment", "values"),
    [
        ("App version the order came from. Values: v1.2, v2.0.", ("v1.2", "v2.0")),
        ("Country of the storefront. Values: U.S., EU. Set at checkout.", ("U.S.", "EU")),
        ("Sales channel the order came through. Values: web, app, store.", ("web", "app", "store")),
    ],
)
def test_values_directive_allows_dots_inside_values(comment, values):
    assert _channel(_app_version_view(comment)).values == values


def test_dotted_values_round_trip_through_osi():
    view = _app_version_view("App version the order came from. Values: v1.2, v2.0.")
    back = import_osi(export_osi(view, fmt="json").text)
    assert _channel(back).values == ("v1.2", "v2.0")


def test_native_yaml_writes_dotted_values_only_osi_carried():
    # an enumeration that exists only as OSI values (no directive in the comment) is
    # appended as a directive; dotted values used to be refused there
    view = _app_version_view("App version the order came from, set by the client.")
    dims = tuple(
        d.model_copy(update={"values": ("v1.2", "v2.0")}) if d.name == "channel" else d for d in view.dimensions
    )
    rebuilt = parse_yaml_view(to_native_yaml(view.model_copy(update={"dimensions": dims})))
    assert _channel(rebuilt).values == ("v1.2", "v2.0")


@pytest.mark.parametrize("bad", ["a, b", "end.", "two. sentences", " padded"])
def test_values_that_cannot_round_trip_are_still_refused(bad):
    view = _app_version_view("App version the order came from, set by the client.")
    dims = tuple(d.model_copy(update={"values": (bad,)}) if d.name == "channel" else d for d in view.dimensions)
    with pytest.raises(CompilerError, match="Values:"):
        to_native_yaml(view.model_copy(update={"dimensions": dims}))


# A dimension two joins away must compile even when nothing in the request names the
# table in the middle of the path (it used to raise KeyError on that table).
HOP_SPEC = """
name: hops
dialect: duckdb
comment: Members and where they registered.
tables:
  members:
    source: hop.members
    primary_key: [member_id]
    comment: 'One row per member. Primary date: joined_on. Source: hop.members.'
  stores:
    source: hop.stores
    primary_key: [store_id]
    comment: 'One row per store. Source: hop.stores.'
  regions:
    source: hop.regions
    primary_key: [region_id]
    comment: 'One row per region. Source: hop.regions.'
relationships:
  - name: members_stores
    from: members (store_id)
    to: stores (store_id)
  - name: stores_regions
    from: stores (region_id)
    to: regions (region_id)
dimensions:
  members.joined_on:
    expr: joined_on
    comment: 'Date the member joined. Grains: month.'
  regions.region_name:
    expr: region_name
    comment: 'Region of the store where the member registered. Values: North, South.'
metrics:
  members.member_count:
    expr: COUNT(member_id)
    comment: 'Number of members. Additivity: additive.'
"""
HOP_SEED = """
CREATE SCHEMA hop;
CREATE TABLE hop.regions (region_id INT, region_name TEXT);
CREATE TABLE hop.stores (store_id INT, region_id INT);
CREATE TABLE hop.members (member_id INT, store_id INT, joined_on DATE);
INSERT INTO hop.regions VALUES (1, 'North'), (2, 'South');
INSERT INTO hop.stores VALUES (10, 1), (11, 1), (20, 2);
INSERT INTO hop.members VALUES (1, 10, DATE '2026-01-05'), (2, 11, DATE '2026-01-06'), (3, 20, DATE '2026-01-07');
"""


def test_dimension_two_joins_away_reaches_through_the_middle_table():
    view = parse_yaml_view(HOP_SPEC)
    cfg = LintConfig(no_primary_date_tables=["stores", "regions"])
    req = {
        "metrics": ["member_count"],
        "dimensions": ["region_name"],
        "filters": [{"field": "joined_on", "op": "between", "value": ["2026-01-01", "2026-01-31"]}],
    }
    rows = execute_semantic_query(view, req, DuckDBConnector(seed_sql=HOP_SEED), lint_config=cfg).rows
    assert sorted((r["region_name"], r["member_count"]) for r in rows) == [("North", 2), ("South", 1)]
