"""`ostrict scaffold` (v0.4.0 + v0.4.1 hardening): dbt directory, manifest + catalog,
meta overrides, PII flagging, selection by tag/glob, live DuckDB schema, CLI."""

import json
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
    # order_items has several rows per order and no key of its own: the draft asks for one
    # instead of guessing order_id (a wrong key would pass lint and break joins and counts)
    assert [(f.code, f.where) for f in res.report.errors] == [("ERR_MISSING_GRAIN_OR_PK", "table order_items")]
    assert any(n.startswith("table order_items: no primary key found") for n in res.notes)
    view = parse_yaml_view(res.text)
    assert view.tables["order_items"].primary_key == ()
    assert view.name == "shop" and view.dialect == "duckdb"
    region = next(d for d in view.dimensions if d.name == "region")
    assert region.values == ("APAC", "EU", "US")  # sampled, sorted, grammar-safe (SV-R6.7)
    assert len(view.relationships) == 3  # inferred from *_id naming conventions
    assert {d.name for d in view.dimensions} >= {"orders_order_date", "order_items_order_date"}
    metric_names = {m.name for m in view.metrics}
    assert {"customers_count", "orders_count", "products_count"} <= metric_names
    assert "order_items_count" not in metric_names  # no key to count by
    assert "sum_line_no" not in metric_names and "sum_quantity" in metric_names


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


def _fivetran_manifest(root: Path) -> Path:
    """Package-style models keyed by source_relation + id, declared with dbt_utils tests."""

    def model(name, cols, constraints=None):
        node = {"resource_type": "model", "name": name, "schema": "pkg", "description": f"{name} model.",
                "columns": {c: {"name": c, "data_type": t, "description": f"{c}."} for c, t in cols}}
        if constraints:
            node["constraints"] = constraints
        return f"model.pkg.{name}", node

    def combo(model_name, cols):
        return f"test.pkg.combo_{model_name}", {
            "resource_type": "test", "attached_node": f"model.pkg.{model_name}",
            "test_metadata": {"namespace": "dbt_utils", "name": "unique_combination_of_columns",
                              "kwargs": {"combination_of_columns": cols,
                                         "model": "{{ get_where_subquery(ref('" + model_name + "')) }}"}},
        }

    nodes = dict([
        model("pkg__customers", [("_fivetran_synced", "timestamp"), ("is_deleted", "boolean"),
                                 ("source_relation", "varchar"), ("customer_id", "integer"),
                                 ("signup_date", "date"), ("lifetime_spend", "double")]),
        model("pkg__orders", [("source_relation", "varchar"), ("order_id", "integer"), ("customer_id", "integer"),
                              ("order_date", "date"), ("amount", "double")]),
        model("pkg__refunds", [("refund_id", "integer"), ("order_id", "integer"), ("refund_date", "date"),
                               ("refunded", "double")],
              constraints=[{"type": "primary_key", "columns": ["refund_id"]}]),
        model("pkg__notes", [("_fivetran_synced", "timestamp"), ("body", "varchar")]),
        combo("pkg__customers", ["source_relation", "customer_id"]),
        combo("pkg__orders", ["source_relation", "order_id"]),
    ])
    path = root / "manifest.json"
    path.write_text(json.dumps({"metadata": {"project_name": "pkg"}, "nodes": nodes}), encoding="utf-8")
    return path


def test_scaffold_reads_composite_keys_and_never_takes_the_first_column(tmp_path):
    res = scaffold_view(from_dbt=str(_fivetran_manifest(tmp_path)), dialect="duckdb")
    view = parse_yaml_view(res.text)
    keys = {name: t.primary_key for name, t in view.tables.items()}
    assert keys["pkg__customers"] == ("source_relation", "customer_id")  # dbt_utils combination test
    assert keys["pkg__orders"] == ("source_relation", "order_id")
    assert keys["pkg__refunds"] == ("refund_id",)  # declared constraint
    # no key metadata and no <entity>_id: no key, rather than '_fivetran_synced'
    assert keys["pkg__notes"] == ()
    assert any(n.startswith("table pkg__notes: no primary key found") for n in res.notes)
    assert not any("guessed primary key" in n for n in res.notes)
    # nobody declared relationships: the whole composite key is suggested, never auto-joined
    assert view.relationships == ()
    snippet = (
        "- name: pkg__orders_to_pkg__customers\n#       from: pkg__orders (source_relation, customer_id)\n"
        "#       to: pkg__customers (source_relation, customer_id)"
    )
    assert snippet in res.text
    assert "to: pkg__orders (source_relation, order_id)" not in res.text  # refunds lack source_relation
    # pasted as suggested, the join is accepted and orders reach the customers' dimensions
    raw = yaml.safe_load(res.text)
    raw["relationships"] = [{"name": "pkg__orders_to_pkg__customers",
                             "from": "pkg__orders (source_relation, customer_id)",
                             "to": "pkg__customers (source_relation, customer_id)"}]
    joined = parse_yaml_view(yaml.safe_dump(raw, sort_keys=False))
    assert [r.child_columns for r in joined.relationships] == [("source_relation", "customer_id")]
    assert not [f for f in lint(joined).errors if "pkg__orders" in f.where or "pkg__customers" in f.where]


def test_scaffold_reads_model_level_tests_and_constraints_from_yml(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "dbt_project.yml").write_text("name: pkg\nmodel-paths: [models]\n", encoding="utf-8")
    (tmp_path / "models" / "schema.yml").write_text(yaml.safe_dump({"version": 2, "models": [
        {"name": "pkg__customers",
         "data_tests": [{"dbt_utils.unique_combination_of_columns": {
             "arguments": {"combination_of_columns": ["source_relation", "customer_id"]}}}],
         "columns": [{"name": "source_relation"}, {"name": "customer_id"}, {"name": "signup_date"}]},
        {"name": "pkg__refunds", "constraints": [{"type": "primary_key", "columns": ["refund_id"]}],
         "columns": [{"name": "refund_id"}, {"name": "refunded"}]},
        {"name": "pkg__events",
         "columns": [{"name": "event_id", "constraints": [{"type": "primary_key"}]}, {"name": "event_date"}]},
    ]}), encoding="utf-8")
    view = parse_yaml_view(scaffold_view(from_dbt=str(tmp_path), dialect="duckdb").text)
    assert view.tables["pkg__customers"].primary_key == ("source_relation", "customer_id")
    assert view.tables["pkg__refunds"].primary_key == ("refund_id",)
    assert view.tables["pkg__events"].primary_key == ("event_id",)


def test_guess_primary_key_reads_package_entity_names():
    from ostrict.scaffold.generator import guess_primary_key

    assert guess_primary_key("shopify__customers", ["is_deleted", "customer_id"]) == (["customer_id"], None)
    assert guess_primary_key("deals", ["deal_id"]) == (["deal_id"], None)
    pk, note = guess_primary_key("order_items", ["order_id", "line_no"])
    assert pk == [] and note.startswith("no primary key found")


def test_bare_email_is_denied_and_prefixed_names_are_checked():
    assert "email" in DEFAULT_SECURITY_DENY
    a = TableDraft(name="contacts", source="s.contacts", primary_key=["contact_id"],
                   columns=[ColumnDraft("contact_id", "INT64"), ColumnDraft("email", "STRING"),
                            ColumnDraft("region", "STRING")])
    b = TableDraft(name="leads", source="s.leads", primary_key=["lead_id"],
                   columns=[ColumnDraft("lead_id", "INT64"), ColumnDraft("region", "STRING"),
                            ColumnDraft("contact_id", "INT64")])
    res = generate([a, b], name="crm", origin="unit")
    body = "\n".join(ln for ln in res.text.splitlines() if not ln.startswith("#"))
    assert "email" not in body
    # a custom pattern that only the prefixed name matches still drops the column
    res = generate([a, b], name="crm", origin="unit", lint_config=LintConfig(security_deny=("*s_region",)))
    names = {d.name for d in parse_yaml_view(res.text).dimensions}
    assert "contacts_region" not in names and "leads_region" not in names
    assert any("its view name 'contacts_region' matches the security deny-list" in n for n in res.notes)


def test_too_many_models_names_the_marts(tmp_path):
    import pytest

    from ostrict.models.errors import CompilerError

    nodes = {f"model.p.{n}": {"resource_type": "model", "name": n, "schema": "s", "columns": {}}
             for n in [f"stg_t{i}" for i in range(9)] + ["orders", "customers"]}
    (tmp_path / "manifest.json").write_text(json.dumps({"metadata": {}, "nodes": nodes}), encoding="utf-8")
    with pytest.raises(CompilerError, match="models outside staging/intermediate: customers, orders"):
        scaffold_view(from_dbt=str(tmp_path / "manifest.json"))


def test_composite_key_keeps_its_dimensions_and_surrogate_keys_get_no_join():
    daily = TableDraft(name="pkg__daily", source="s.daily", primary_key=["source_relation", "repository", "day"],
                       columns=[ColumnDraft("source_relation", "STRING"), ColumnDraft("repository", "STRING"),
                                ColumnDraft("day", "DATE"), ColumnDraft("issues_opened", "INT64")])
    orders = TableDraft(name="pkg__orders", source="s.orders", primary_key=["orders_unique_key"],
                        columns=[ColumnDraft("orders_unique_key", "STRING"), ColumnDraft("order_id", "INT64"),
                                 ColumnDraft("order_date", "DATE")])
    lines = TableDraft(name="pkg__order_lines", source="s.lines", primary_key=["line_key"],
                       columns=[ColumnDraft("line_key", "STRING"), ColumnDraft("order_id", "INT64"),
                                ColumnDraft("quantity", "INT64")])
    res = generate([daily, orders, lines], name="pkg", origin="unit")
    dims = {d.name for d in parse_yaml_view(res.text).dimensions}
    assert {"day", "repository"} <= dims  # non-ID parts of a composite key stay queryable
    # order_id holds the order number, not the surrogate hash that keys pkg__orders
    assert "to: pkg__orders (orders_unique_key)" not in res.text


def test_no_sample_sum_for_identifiers_averages_and_ratios():
    from ostrict.scaffold.generator import _skip_sum

    for name in ("issue_number", "order_number", "number", "avg_order_value", "discount_rate", "margin_pct"):
        assert _skip_sum(name), name
    for name in ("number_of_comments", "count_orders", "total_price", "amount"):
        assert not _skip_sum(name), name
