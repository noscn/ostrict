# ostrict reference

The [README](../README.md) explains what ostrict is for. This page holds the details: how to
configure each engine, how to write and draft a view, and what every command does. For people
who ask questions through an agent rather than write views, see the [user guide](USER_GUIDE.md).

- [Design](#design)
- [Installing and running](#installing-and-running)
- [Connectors](#connectors)
- [Writing a semantic view](#writing-a-semantic-view)
- [Scaffolding a view](#scaffolding-a-view)
- [Visual studio](#visual-studio)
- [Querying](#querying)
- [OSI interchange](#osi-interchange)
- [Layout](#layout)
- [Renamed from strict-semantic-mcp](#renamed-from-strict-semantic-mcp)

## Design

The semantic model is a **blueprint, never a materialization**:

```
.sql DDL / .yaml spec ──parse──▶ canonical AST (Pydantic v2)
        ──lint (SV-R1..R10)──▶ valid blueprint
        ──compile(request)──▶ one deterministic SQL statement ──connector──▶ rows
```

- **Contract & CI linter (SV-R1..R10).** One canonical AST from either input —
  `CREATE SEMANTIC VIEW` DDL or native YAML (`.yaml`/`.yml`) — checked for
  primary keys and grains, a many-to-one join forest (exactly one path between
  any two tables), no numeric dimensions, no `CURRENT_DATE`, a security
  deny-list and globally unique names. `ostrict lint` blocks CI on ERRORs.
- **Deterministic, FinOps-safe compilation.** Same request, same SQL, byte for
  byte — built from sqlglot ASTs, never string concatenation. Joins only walk
  child→parent (zero fan-out), different grains drill across via `UNION ALL`,
  a metric is always required, partition filters are pushed into each table's
  own subquery (the only placement BigQuery honors on joined tables), `LIMIT`
  is injected and capped, and on BigQuery and Snowflake a dry-run byte ceiling
  refuses runaway scans (Postgres gets a statement timeout instead).
  One view file compiles unchanged for every [supported engine](../README.md#engines),
  and exchanges via OSI — no lock-in to outgrow.
- **Scaffolding & studio.** `ostrict scaffold` drafts a view from dbt
  metadata or a live schema, with a TODO list of what it could not decide; `ostrict ui` is a local, strictly read-only
  join-DAG with every finding pinned to the node or edge it concerns;
  `ostrict export|import` speak OSI losslessly.
- **MCP server & deterministic eval.** Five tools (`list_semantic_views`,
  `inspect_semantic_view`, `get_dimension_values`, `compile_semantic_query`,
  `execute_semantic_query`) for AI agents that never write SQL, open-core
  plugin hooks (RBAC filter injection, audit), and a Golden Questions eval
  (`ostrict eval`) graded deterministically — no LLM judge.

## Installing and running

### From source, with the full test suite

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev,mcp]'
.venv/bin/python -m pytest
.venv/bin/ostrict lint tests/fixtures/ecommerce.sql
.venv/bin/ostrict eval tests/fixtures/golden_questions.yaml
.venv/bin/ostrict compile tests/fixtures/ecommerce.yaml \
    -m revenue -m aov -d region \
    -f '{"field":"order_date","op":">=","value":"2026-01-01"}' \
    -f '{"field":"order_date","op":"<","value":"2026-02-01"}' \
    --dialect bigquery    # same request compiles for snowflake | postgres | duckdb too
```

### Running the MCP server

Against the demo warehouse (in-memory DuckDB):

```bash
OSTRICT_CONFIG=$PWD/examples/config.duckdb.yml .venv/bin/ostrict-mcp
```

or register it with Claude Code:

```bash
claude mcp add ostrict -e OSTRICT_CONFIG=$PWD/examples/config.duckdb.yml -- $PWD/.venv/bin/ostrict-mcp
```

### Warehouse configs

For BigQuery, copy `examples/config.bigquery.example.yml`, point `views:` at
your private spec folder, and set `max_bytes`.

For Postgres, copy `examples/config.postgres.example.yml` and give it a
libpq `dsn` **without a password** (a password in the config file is refused):
libpq reads it from `PGPASSWORD` or your pgpass file. Alternatively, set
`dsn_env` to the name of an environment variable that holds the whole DSN.
Every statement runs in its own `READ ONLY` transaction under
`statement_timeout_ms` (default 30000). Both are set per transaction, so they
still hold behind transaction-mode poolers such as PgBouncer, Supabase and Neon.
Postgres has no byte estimate, so the timeout is the cost guard there.
In a view whose `dialect:` is `postgres`, write table and column names exactly
as the database spells them: names with uppercase letters (`APP.APP_CUSTOMER`)
are quoted in the compiled SQL, so Postgres does not fold them to lowercase.

For Snowflake (**experimental**: tested against a simulated connection, not yet
on a live account), copy `examples/config.snowflake.example.yml`. Credentials stay in
Snowflake's own `connections.toml` (`connection_name:`), or use a key pair or
`externalbrowser`; a password in the config file is refused. Snowflake has no
read-only transaction, so the connector refuses anything but a single `SELECT`
(and you should still give it a read-only role). `max_bytes` is checked against
`EXPLAIN USING JSON` before the query runs, and `statement_timeout_ms` becomes
the session's `STATEMENT_TIMEOUT_IN_SECONDS`.

## Connectors

Engine support and how each engine is tested are in the README's
[Engines](../README.md#engines) section.

Every connector reads only, with a per-statement timeout, and refuses a password in the config
file. Where the engine has a read-only transaction (Postgres, MySQL, MariaDB, Oracle) each
statement runs in one; ClickHouse queries run with `readonly = 2`; SQL Server, Trino and
Snowflake have no such switch, so their connectors refuse anything but a single `SELECT`. Give
the database account read-only rights as well. Passwords come from an environment variable
named in the config:

```yaml
connector:
  type: mysql            # or mariadb, sqlserver, clickhouse, trino, oracle
  host: db.internal      # sqlserver: server; oracle: dsn: host:1521/service
  port: 3306
  user: ostrict_reader
  database: shop
  password_env: OSTRICT_DB_PASSWORD
  statement_timeout_ms: 30000
```

SQLite opens files read-only: `{type: sqlite, database: app.db, schemas: {shop: shop.db}}`
attaches each schema a view names as its own file.

## Writing a semantic view

The `CREATE SEMANTIC VIEW` DDL (`.sql`) and the native YAML (`.yaml` / `.yml`)
are equivalent; metadata the DDL has no slot for travels in structured comment
directives (enforced by the linter as SV-R8.1 templates):

```sql
CREATE SEMANTIC VIEW ecommerce
  TABLES (
    orders AS shop.orders PRIMARY KEY (order_id)
      COMMENT = 'One row per order. Primary date: order_date. Partition: order_date BY order_date. Source: shop.orders.',
    customers AS shop.customers PRIMARY KEY (customer_id)
      COMMENT = 'One row per customer. Primary date: signup_date. Source: shop.customers.'
  )
  RELATIONSHIPS ( orders_customers AS orders (customer_id) REFERENCES customers (customer_id) )
  DIMENSIONS (
    customers.region AS region WITH SYNONYMS ('market') COMMENT = 'Customer home region. Values: EU, US, APAC.',
    orders.order_date AS order_date COMMENT = 'Date the order was placed. Grains: day, week, month.'
  )
  METRICS (
    orders.order_count AS COUNT(order_id) COMMENT = 'Number of orders placed. Population: all orders. Additivity: additive.'
  )
  COMMENT = 'Retail sales.'
```

Directives: `One row per …` (grain), `Primary date: col.`,
`Point-in-time snapshot.`, `Partition: col BY dimension (lookback Nd, lookahead Nd).`,
`Grains: day, month.`, `Type: timestamp.`, `Values: a, b, c.`
See `tests/fixtures/ecommerce.{sql,yaml}` for the full twin fixtures.

## Scaffolding a view

Don't start from a blank file — draft one from what you already have:

```bash
ostrict scaffold --from-dbt path/to/dbt_project --models orders,customers -o views/draft.yml
ostrict scaffold --connector config.duckdb.yml --models shop.orders,shop.customers --sample-values
```

dbt mode reads `manifest.json` or the project directory — descriptions,
primary keys from a declared `primary_key` constraint, a `unique` test or a
`dbt_utils.unique_combination_of_columns` test (a composite key such as
`source_relation` + `customer_id`), `relationships` tests as joins,
`accepted_values` tests as `Values:` enumerations, `partition_by` as a
conservative partition hint, and real column types from dbt's `catalog.json`
(auto-discovered, or `--catalog`) — never touching the warehouse. The catalog
is also the list of columns each model really has: a column documented in the
yml but missing from the built model is left out, and a built column nobody
documented is added, each with a note. `{{ doc("...") }}` descriptions are
resolved from the project's docs blocks, and the `arguments:` form of
`relationships` and `accepted_values` tests (dbt 1.10+) is read too. Without
`--models`, a project whose staging or intermediate models (`stg_*`, `int_*`,
`base_*`) came along gets a note naming the marts to pick. A model with no key
metadata and no `<entity>_id` or `id` column gets no primary key and a note,
rather than a guess: lint then asks for one. When the project declares no
`relationships` tests (common in packages), joins are suggested from matching
key names in the draft's header, never added on their own. A walkthrough on a
public sample project is in [Coming from dbt](FROM_DBT.md). `--models`
takes names, globs (`int_dw_*`) and dbt tags (`tag:core`); `--config` applies
your lint config (deny-list, allow-list, exemptions) at generation time; the
opt-in `--infer-types` drafts untyped `*At`/`*_at`/`*Date` columns as time
dimensions, labeled as inferences. Engineers can pin decisions in dbt with
`meta: {semantic: {kind: fact|dimension|skip, values: [...]}}`, so a
regenerated scaffold keeps their tuning. Connector mode reads
`INFORMATION_SCHEMA` instead and guesses keys and joins from `*_id` naming
and from business-code keys named after their table (`SELLERCODE`,
`CUSTOMERNO`)
(on Postgres it reads the declared constraints instead: a table without a
`PRIMARY KEY` falls back to the naming guess, and joins come from the declared
`FOREIGN KEY`s whenever the selected tables have any);
`--sample-values` additionally runs a bounded `SELECT DISTINCT … LIMIT 21`
per text column. Every keyed table gets a `COUNT` metric; sequence, number,
code, flag, status and type columns, averages and ratios get no sample `SUM`; columns that merely look
like personal data (names, addresses, birth dates, masked contacts, plates)
are kept but flagged `TODO(PII-check)`; credentials and government IDs are
never drafted. The draft is linted at generation time and its header says how
many errors remain: a second join path or a deny-listed column becomes a
`# TODO` comment, and joins nobody declared become paste-ready candidate
snippets — sometimes with a note to declare the business key as the parent's
primary key first. Until you paste them, tables the scaffold could not join
stay orphaned and `ostrict lint` reports them as errors.

**What the scaffold cannot decide for you** is what the numbers mean: whether
cancelled or soft-deleted rows count, which of several dates defines a
period, what a metric must reconcile to. Expect to spend most of the modelling
time there — and to check the view against a report the business already
trusts.

## Visual studio

See the model instead of scrolling it:

```bash
pip install "ostrict[ui]"
ostrict ui semantic/                      # a view file, a folder of views, or your ostrict.yml
ostrict ui semantic/ --export studio.html # one standalone HTML snapshot — no server needed
```

`ostrict ui` serves a local read-only studio (default `http://127.0.0.1:8501`;
pass `--port` if something like Streamlit already owns 8501): an auto-laid-out
join DAG with role-colored tables (fact / dimension / snapshot / role-playing),
every SV-R1..R10 finding attached to the node or edge it concerns, an inspector
with grains, partitions, fields and values, hot reload on file save, and a
"Connect AI Agent" panel with copy-paste MCP configs for Claude Desktop,
Claude Code and Cursor. Strictly read-only — the YAML in Git stays the source
of truth — and broken specs still render, because debugging them is the point.

`--export` writes that same studio as one standalone HTML file with the
snapshot embedded: it opens from disk, attaches to a ticket or a wiki, needs
no Python (not even the `[ui]` extras to produce it), and is stamped with its
export time instead of hot-reloading.

## Querying

```json
{"metrics": ["revenue", "aov"], "dimensions": ["region", "order_date__month"],
 "filters": [{"field": "order_date", "op": "between", "value": ["2026-01-01", "2026-03-31"]},
             {"field": "aov", "op": ">", "value": 50}],
 "order_by": ["-revenue"], "limit": 100}
```

Time dimensions take a `__grain` suffix. Filters on dimensions apply before
aggregation, filters on metrics after.

Not every dimension fits every metric: grouping a metric by a dimension that
does not sit on its table's child-to-parent path would double count, and is
refused (`ERR_FANOUT_JOIN_FORBIDDEN`). To know before asking,
`inspect_semantic_view` lists each metric's `valid_dimensions`, and the CLI
prints them:

```bash
ostrict dimensions views/ecommerce.yaml                         # every metric
ostrict dimensions views/ecommerce.yaml -m revenue -m order_count  # valid for both
``` Dimension-only queries are refused
(`ERR_METRIC_REQUIRED`) — value discovery goes through `get_dimension_values`,
a bounded `SELECT DISTINCT … LIMIT ≤ 50`.

## OSI interchange

Exchange views with other semantic-layer tools as OSI (Open Semantic
Interchange) documents:

```bash
ostrict export tests/fixtures/ecommerce.sql -o ecommerce.osi.yaml
ostrict export tests/fixtures/ecommerce.yaml --format json --strip-extensions
ostrict import ecommerce.osi.yaml -o views/imported.yaml
```

Exports are lossless: strict-semantic guardrails (dialect, partition pruning
bounds, snapshot flags, time types) ride in `custom_extensions.strict_semantic`
blocks, and an export → import round-trip rebuilds an equal AST.
`--strip-extensions` emits vanilla OSI instead and warns on stderr for every
guardrail that drops out. Imports are gated: the document is linted
(SV-R1..R10) before it is written as a native spec, so external models cannot
bypass the ground rules (`--no-lint` converts anyway, for inspection). The
field-by-field mapping lives in [docs/osi-mapping.md](osi-mapping.md).

## Layout

```
src/ostrict/
├── models/        # canonical AST, error codes, request/response contracts
├── parsers/       # CREATE SEMANTIC VIEW DDL (token-stream) + native YAML -> one builder
├── interchange/   # OSI (Open Semantic Interchange) export/import adapter
├── scaffold/      # draft views from dbt metadata or INFORMATION_SCHEMA
├── ui/            # local read-only visual studio (join DAG + linter overlay)
├── linter/        # SV-R1..R10 engine: structure / logic / governance rules
├── compiler/      # join-graph resolver, FinOps guardrails, sqlglot SQL builder
├── connectors/    # one read-only connector per engine (see Engines), plus the protocol
├── plugins/       # open-core lifecycle hooks
├── eval/          # Golden Questions runner (deterministic, no LLM)
└── mcp_server/    # the five MCP tools over stdio
```

Design departures from the original blueprint, with reasons, are in
[docs/REVISIONS.md](REVISIONS.md).

`scripts/demo_gif.py` redraws `docs/demo.gif` from the output of `ostrict demo`, so the GIF
never shows numbers the demo did not print.

`scripts/dbt_corpus.py` runs `ostrict scaffold --from-dbt` over pinned public dbt projects
(built on DuckDB with dbt-duckdb), then lints each draft, checks every drafted column exists,
and runs every metric. It needs the network and dbt, so it is not part of the test suite.

## Renamed from strict-semantic-mcp

v0.3.0 renamed the project to **ostrict**. Old integrations keep working:
`import strict_semantic` is a deprecated alias of `ostrict` (same module
objects), the `strict-semantic` / `strict-semantic-mcp` entry points remain,
and `STRICT_SEMANTIC_CONFIG` is honored when `OSTRICT_CONFIG` is unset. The
OSI extension namespace stays `custom_extensions.strict_semantic`, so 0.2.x
documents import unchanged. On PyPI, new releases ship as `ostrict`;
`strict-semantic-mcp` stays at 0.2.0.
