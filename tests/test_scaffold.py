"""`ostrict scaffold` (v0.4.0 + v0.4.1 hardening): dbt directory, manifest + catalog,
meta overrides, PII flagging, selection by tag/glob, live DuckDB schema, CLI."""

import subprocess
import sys
from pathlib import Path

import yaml
from conftest import FIXTURES

from ostrict.connectors import from_config
from ostrict.linter import LintConfig, lint
from ostrict.linter.engine import DEFAULT_SECURITY_DENY
from ostrict.parsers import parse_yaml_view
from ostrict.scaffold import ColumnDraft, TableDraft, generate, scaffold_view

DBT_DIR = FIXTURES / "dbt_shop"
MANIFEST = DBT_DIR / "target" / "manifest.json"
EXAMPLES = Path(__file__).parent.parent / "examples"


def _duckdb():
    cfg = yaml.safe_load((EXAMPLES / "config.duckdb.yml").read_text(encoding="utf-8"))
    return from_config(cfg["connector"], EXAMPLES)


def test_scaffold_from_dbt_directory_is_lint_clean():
    res = scaffold_view(from_dbt=str(DBT_DIR))
    assert res.report.ok, res.report.render()
    view = parse_yaml_view(res.text)  # the emitted draft parses as a native spec...
    assert lint(view).ok  # ...and passes the gate on its own
    body = "\n".join(line for line in res.text.splitlines() if not line.startswith("#"))
    assert "user_email" not in body  # SV-R6.2: dropped from the model, mentioned only in the TODO header
    assert "internal_hash" not in body  # meta.semantic kind: skip
    dims = {d.name for d in view.dimensions}
    assert {"orders_status", "shipments_status"} <= dims and "status" not in dims  # SV-R6.4 prefixing
    assert {"phone", "priority_score"} <= dims  # PII kept-but-flagged; meta forces numeric -> dimension
    assert "TODO(PII-check)" in res.text and any("phone" in n and "PII" in n for n in res.notes)
    # the diamond edge (shipments -> customers) became a TODO comment, not a relationship
    assert [r.name for r in view.relationships] == ["orders_to_customers", "shipments_to_orders"]
    assert "SV-R3.5" in res.text and "from: shipments (customer_id)" in res.text
    orders = view.tables["orders"]
    assert orders.partition and (orders.partition.lookback_days, orders.partition.lookahead_days) == (1, 1)
    # one COUNT per keyed table; no sample SUM for sequence-like line_no (it stays a fact)
    assert {m.name for m in view.metrics} == {
        "sum_total_amount", "sum_weight_kg", "customers_count", "orders_count", "shipments_count"
    }
    assert "line_no" in {f.name for f in view.facts}
    # catalog.json supplied the types the yml left out (all of shipments, customers.phone)
    assert any("catalog.json" in n for n in res.notes)
    shipped = next(d for d in view.dimensions if d.name == "shipped_at")
    assert shipped.time_type == "timestamp" and shipped.grains == ("day", "week", "month")
    # declared enumerations keep the author's order (accepted_values test; meta.semantic values)
    assert next(d for d in view.dimensions if d.name == "orders_status").values == ("completed", "cancelled", "refunded")
    assert next(d for d in view.dimensions if d.name == "region").values == ("EU", "US", "APAC")
    # a description that already states the grain is not repeated
    comment = view.tables["shipments"].comment
    assert comment.startswith("One row per parcel") and comment.count("One row per") == 1


def test_scaffold_manifest_matches_directory():
    a = scaffold_view(from_dbt=str(DBT_DIR))
    b = scaffold_view(from_dbt=str(MANIFEST))
    assert a.text == b.text  # both readers normalize to the same draft, byte for byte


def test_scaffold_model_selection_by_tag_and_glob():
    core = scaffold_view(from_dbt=str(DBT_DIR), models="tag:core")
    assert set(core.view.tables) == {"customers", "orders"} and core.report.ok
    ship = scaffold_view(from_dbt=str(DBT_DIR), models="ship*")
    assert set(ship.view.tables) == {"shipments"} and ship.report.ok  # catalog types make it self-sufficient


def test_scaffold_honors_lint_config():
    cfg = LintConfig(security_deny=(*DEFAULT_SECURITY_DENY, "phone"), security_allowlist=("user_email",))
    res = scaffold_view(from_dbt=str(DBT_DIR), lint_config=cfg)
    assert res.report.ok, res.report.render()
    dims = {d.name for d in res.view.dimensions}
    assert "phone" not in dims  # denied by the extended list
    assert "user_email" in dims  # allow-listed through the deny-list...
    assert any("user_email" in n and "PII" in n for n in res.notes)  # ...but still flagged for review


def test_generator_candidates_inference_and_dev_warning():
    customer = TableDraft(
        name="member", source="dev_int_dw.member", primary_key=["id"],
        columns=[ColumnDraft("id", "INT64"), ColumnDraft("groupName", "STRING"), ColumnDraft("registerAt")],
    )
    funding = TableDraft(
        name="fundingTx", source="dev_int_dw.fundingTx", primary_key=["id"], partition_column="requestedAt",
        columns=[ColumnDraft("id", "INT64"), ColumnDraft("memberId", "INT64"),
                 ColumnDraft("requestedAt"), ColumnDraft("netAmount", "NUMERIC")],
    )
    res = generate([funding, customer], name="kz_unit", origin="unit", infer_types=True)
    assert not res.report.ok  # no declared joins: the orphan errors stay honest
    # camelCase foreign keys become paste-ready candidate joins, never silent auto-joins
    assert "candidate joins" in res.text
    assert "from: fundingTx (memberId)" in res.text and "to: member (id)" in res.text
    assert "dev-looking schema 'dev_int_dw'" in res.text
    req = next(d for d in res.view.dimensions if d.name == "requestedAt")
    assert req.time_type == "timestamp" and req.grains  # --infer-types: named time column
    assert any("inferred from column names" in n for n in res.notes)
    part = res.view.tables["fundingTx"].partition
    assert part and part.dimension == "requestedAt"  # inference unlocked the partition hint


def test_scaffold_from_duckdb_schema_with_sample_values():
    res = scaffold_view(
        connector=_duckdb(),
        models="shop.customers,shop.orders,shop.order_items,shop.products",
        sample_values=True,
    )
    assert res.report.ok, res.report.render()
    view = parse_yaml_view(res.text)
    assert view.name == "shop" and view.dialect == "duckdb"
    region = next(d for d in view.dimensions if d.name == "region")
    assert region.values == ("APAC", "EU", "US")  # sampled, sorted, grammar-safe (SV-R6.7)
    assert len(view.relationships) == 3  # inferred from *_id naming conventions
    assert {d.name for d in view.dimensions} >= {"orders_order_date", "order_items_order_date"}
    metric_names = {m.name for m in view.metrics}
    assert {"customers_count", "orders_count", "order_items_count", "products_count"} <= metric_names
    assert "sum_line_no" not in metric_names and "sum_quantity" in metric_names
    assert any("guessed primary key" in n for n in res.notes)  # order_items has no conventional key


def test_scaffold_cli_end_to_end(tmp_path):
    cli = [sys.executable, "-m", "ostrict.cli"]
    out = tmp_path / "shop_draft.yaml"
    run = subprocess.run(
        [*cli, "scaffold", "--from-dbt", str(DBT_DIR), "-o", str(out)], capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr
    assert "note:" in run.stderr
    run = subprocess.run([*cli, "lint", str(out)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def _app_db_tables():
    """An application database: uppercase names, surrogate IDs, business-code keys, no FKs."""
    customer = TableDraft(
        name="APP_CUSTOMER", source="APP.APP_CUSTOMER", primary_key=["ID"],
        columns=[ColumnDraft(n, t) for n, t in [
            ("ID", "INTEGER"), ("CUSTOMERNO", "VARCHAR"), ("CUSTOMERNAME", "VARCHAR"), ("PASSWORD", "VARCHAR"),
            ("SESSIONTOKEN", "VARCHAR"), ("NATIONAL_ID", "VARCHAR"), ("DATEOFBIRTH", "VARCHAR"),
            ("EMAIL_HASH", "VARCHAR"), ("LICENSEPLATE", "VARCHAR"), ("ARCHIVEDFLAG", "INTEGER"),
            ("ACCOUNTSTATUS", "INTEGER"), ("ISVERIFIED", "INTEGER"), ("PLANTYPE", "INTEGER"),
            ("CREDITBALANCE", "NUMERIC"), ("CREATEDTIME", "TIMESTAMP")]],
    )
    seller = TableDraft(
        name="APP_SELLER", source="APP.APP_SELLER", primary_key=["ID"],
        columns=[ColumnDraft("ID", "INTEGER"), ColumnDraft("SELLERCODE", "VARCHAR"), ColumnDraft("NAME", "VARCHAR")],
    )
    order = TableDraft(
        name="APP_ORDER", source="APP.APP_ORDER", primary_key=["ID"],
        columns=[ColumnDraft(n, t) for n, t in [
            ("ID", "INTEGER"), ("CUSTOMERNO", "VARCHAR"), ("SELLERCODE", "VARCHAR"), ("AMOUNT", "NUMERIC"),
            ("ISREFUNDED", "INTEGER"), ("LINE_NO", "NUMERIC"), ("CREATEDTIME", "TIMESTAMP")]],
    )
    return [customer, seller, order]


def test_scaffold_never_drafts_credentials_or_government_ids():
    # a custom deny-list replaces the defaults, but the credential floor still applies
    res = generate(_app_db_tables(), name="app", lint_config=LintConfig(security_deny=("acl_*",)))
    body = "\n".join(line for line in res.text.splitlines() if not line.startswith("#"))
    for col in ("PASSWORD", "SESSIONTOKEN", "NATIONAL_ID"):
        assert f"expr: {col}\n" not in body, col
    allowed = generate(_app_db_tables(), name="app", lint_config=LintConfig(security_allowlist=("sessiontoken",)))
    assert "expr: SESSIONTOKEN" in allowed.text


def test_scaffold_flags_personal_data_in_app_naming():
    res = generate(_app_db_tables(), name="app")
    pii = next(n for n in res.notes if n.startswith("TODO(PII-check) table APP_CUSTOMER"))
    for col in ("CUSTOMERNAME", "DATEOFBIRTH", "EMAIL_HASH", "LICENSEPLATE"):
        assert col in pii, col


def test_scaffold_drafts_no_sum_of_flags_statuses_or_types():
    res = generate(_app_db_tables(), name="app")
    sums = {m.expr for m in res.view.metrics}
    for col in ("ARCHIVEDFLAG", "ACCOUNTSTATUS", "ISVERIFIED", "PLANTYPE", "ISREFUNDED", "LINE_NO"):
        assert not any(col in s for s in sums), col
    assert any("CREDITBALANCE" in s for s in sums) and any("AMOUNT)" in s for s in sums)


def test_scaffold_suggests_joins_on_business_code_keys():
    res = generate(_app_db_tables(), name="app")
    assert "from: APP_ORDER (SELLERCODE)" in res.text and "to: APP_SELLER (SELLERCODE)" in res.text
    assert "from: APP_ORDER (CUSTOMERNO)" in res.text and "to: APP_CUSTOMER (CUSTOMERNO)" in res.text
    assert "first set APP_SELLER.primary_key: [SELLERCODE]" in res.text  # surrogate ID today


# ---- v0.8.2: the draft follows the built model, dbt doc blocks, newer test syntax ----


def _dbt_project(root: Path, *, with_staging: bool = False) -> Path:
    """A small dbt project whose yml drifted from the built model, as real ones do."""
    (root / "models").mkdir(parents=True)
    (root / "target").mkdir()
    (root / "dbt_project.yml").write_text("name: shop\nmodel-paths: [models]\n", encoding="utf-8")
    (root / "models" / "docs.md").write_text(
        "{% docs order_status %}\nAn order is in one of these states:\n\n"
        "| status | meaning |\n|---|---|\n| open | not shipped |\n| done | delivered |\n{% enddocs %}\n",
        encoding="utf-8",
    )
    models = """
models:
  - name: customers
    description: '{{ doc("missing_block") }}One row per customer.'
    columns:
      - name: customer_id
        data_tests: [unique]
      - name: lifetime_total
        description: Documented, but the model renamed it.
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique]
      - name: customer_id
        data_tests:
          - relationships:
              arguments: {to: "ref('customers')", field: customer_id}
      - name: status
        description: '{{ doc("order_status") }}'
        data_tests:
          - accepted_values:
              arguments: {values: [open, done]}
      - name: bank_transfer_amount
        description: Paid by bank transfer.
      - name: bank_account_no
        description: Where refunds go.
"""
    if with_staging:
        models += """
  - name: stg_orders
    columns:
      - name: order_id
        data_tests: [unique]
"""
    (root / "models" / "schema.yml").write_text(models, encoding="utf-8")
    for name in ("customers", "orders", "stg_orders"):
        (root / "models" / f"{name}.sql").write_text("select 1", encoding="utf-8")
    catalog = {"nodes": {
        "model.shop.customers": {"columns": {
            "customer_id": {"name": "customer_id", "type": "INTEGER"},
            "signup_date": {"name": "signup_date", "type": "DATE"},
            "customer_value": {"name": "customer_value", "type": "DECIMAL(18,2)"},
        }},
        "model.shop.orders": {"columns": {
            "order_id": {"name": "order_id", "type": "INTEGER"},
            "customer_id": {"name": "customer_id", "type": "INTEGER"},
            "ordered_at": {"name": "ordered_at", "type": "DATE"},
            "status": {"name": "status", "type": "VARCHAR"},
            "bank_transfer_amount": {"name": "bank_transfer_amount", "type": "DECIMAL(18,2)"},
            "bank_account_no": {"name": "bank_account_no", "type": "VARCHAR"},
        }},
        "model.shop.stg_orders": {"columns": {"order_id": {"name": "order_id", "type": "INTEGER"}}},
    }}
    import json
    (root / "target" / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    return root


def test_scaffold_follows_the_built_model_not_stale_docs(tmp_path):
    res = scaffold_view(from_dbt=str(_dbt_project(tmp_path)), models="customers,orders", dialect="duckdb")
    view = parse_yaml_view(res.text)
    names = {d.name for d in view.dimensions} | {f.name for f in view.facts}
    # documented but not built: left out of the draft, with a note saying so
    assert "lifetime_total" not in names
    assert any("lifetime_total" in n and "not in the built model" in n for n in res.notes)
    # built but undocumented: drafted from catalog.json, typed, with a note
    assert {"customer_value", "signup_date"} <= names | {m.name for m in view.metrics} | {
        d.name for d in view.dimensions}
    assert any("customer_value" in n and "no dbt docs" in n for n in res.notes)
    assert next(d for d in view.dimensions if d.name == "signup_date").time_type == "date"


def test_scaffold_reads_doc_blocks_and_new_test_syntax(tmp_path):
    res = scaffold_view(from_dbt=str(_dbt_project(tmp_path)), models="customers,orders", dialect="duckdb")
    view = parse_yaml_view(res.text)
    assert "{{" not in res.text and "doc(" not in res.text  # Jinja resolved or dropped, never pasted
    status = next(d for d in view.dimensions if d.name == "status")
    # the doc block's prose is kept, its markdown table is not flattened into the comment
    assert status.comment.startswith("An order is in one of these states.")
    assert "|" not in status.comment and status.values == ("open", "done")  # arguments: {values: ...}
    assert [r.name for r in view.relationships] == ["orders_to_customers"]  # arguments: {to, field}
    assert view.tables["customers"].comment.startswith("One row per customer.")


def test_scaffold_pii_flags_bank_accounts_not_bank_transfers(tmp_path):
    res = scaffold_view(from_dbt=str(_dbt_project(tmp_path)), models="customers,orders", dialect="duckdb")
    pii = " ".join(n for n in res.notes if "PII" in n)
    assert "bank_account_no" in pii and "bank_transfer_amount" not in pii


def test_scaffold_points_at_the_marts_when_staging_comes_along(tmp_path):
    root = _dbt_project(tmp_path, with_staging=True)
    res = scaffold_view(from_dbt=str(root), dialect="duckdb")
    assert res.notes[0].startswith("1 staging/intermediate model(s) were included (stg_orders)")
    assert "--models customers,orders" in res.notes[0]
    picked = scaffold_view(from_dbt=str(root), models="customers,orders", dialect="duckdb")
    assert not any("staging/intermediate" in n for n in picked.notes)


def test_generator_cuts_long_descriptions_at_a_sentence():
    from ostrict.scaffold.generator import _sentence

    text = "First sentence explains the column well enough for anyone. " + "More detail " * 30
    out = _sentence(text, "x")
    assert out == "First sentence explains the column well enough for anyone."
    assert _sentence("word " * 60, "x").endswith("word...")


def test_duckdb_file_is_read_next_to_the_config(tmp_path, monkeypatch):
    import duckdb
    import pytest

    db = tmp_path / "cfg" / "shop.duckdb"
    db.parent.mkdir()
    duckdb.connect(str(db)).execute("CREATE TABLE t AS SELECT 42 AS x").close()
    monkeypatch.chdir(tmp_path)  # the process runs somewhere else, as an MCP client starts it
    con = from_config({"type": "duckdb", "database": "shop.duckdb"}, db.parent)
    assert con.execute("SELECT x FROM t") == [{"x": 42}]
    # a missing file is an error, not a silently created empty database
    with pytest.raises(ValueError, match="duckdb database not found"):
        from_config({"type": "duckdb", "database": "nope.duckdb"}, db.parent)
    assert not (db.parent / "nope.duckdb").exists() and not (tmp_path / "nope.duckdb").exists()
    assert from_config({"type": "duckdb"}, db.parent).execute("SELECT 1 AS one") == [{"one": 1}]
