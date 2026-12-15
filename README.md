# ostrict

[![CI](https://github.com/noscn/ostrict/actions/workflows/ci.yml/badge.svg)](https://github.com/noscn/ostrict/actions/workflows/ci.yml)

**Give AI agents your metric definitions as a tool, not as a guess.** ostrict is a
semantic layer that turns agreed business definitions into tested, deterministic SQL,
and serves them to agents over MCP.

An AI agent is good at understanding a question, choosing what to look up, and explaining
the answer. It should not decide on its own what "revenue in March" means. That is a
company decision: which date counts, which exchange rate, gross or net of refunds, which
accounts are excluded. It cannot be read from the schema, and a smarter model still has
to guess it. A guess can also differ between two runs of the same question.

The principle behind ostrict: **whatever must come out the same every time belongs in a
tool that can be reviewed, tested and replayed, and the agent calls that tool.**

- **Write each definition once**, in a semantic view (YAML, or `CREATE SEMANTIC VIEW` DDL).
- **Check it in CI** with `ostrict lint`: keys, a single join path between tables, no double
  counting, sensitive columns.
- **Compile requests, not prompts.** A request names metrics, dimensions and filters; the
  compiler turns it into one SQL statement. The same request gives the same SQL, byte for byte.
- **Let agents call it over MCP.** They pick metrics and filters and never write SQL. A request
  that would double count is refused, with a hint, instead of answered with a wrong number.

See it on made-up data in about a minute: `pip install "ostrict[duckdb]"`, then `ostrict demo`
([what the demo shows](#demo-four-revenue-reporting-traps-in-a-made-up-online-shop)).

![ostrict demo: hand-written first-draft SQL matches 0 of 36 report cells on three of four
columns; the ostrict view matches 36 of 36 on all four](https://raw.githubusercontent.com/noscn/ostrict/main/docs/demo.gif)

**What ostrict does not do:** it does not find your definitions for you. Someone still has
to agree what each number means. ostrict makes sure that, once agreed, every answer uses it.

## Why ostrict, and when you don't need it

Semantic layers are not new, and several good ones exist. Pick by where your data and your
definitions already live:

- **Your data stays in Snowflake or Databricks.** Snowflake semantic views and Databricks
  metric views keep definitions as native objects next to the data, and the platforms' own
  agents use them. Start there. Neither one reads the other platform's data.
- **Your metrics already live in dbt.** MetricFlow, the engine behind the dbt Semantic Layer,
  has been Apache 2.0 since October 2025 and compiles to many SQL dialects; the hosted
  Semantic Layer APIs need a paid dbt plan. If your definitions are in dbt, keep them there.
- **You want a full semantic-layer server**, with caching, access control and SQL, REST and
  GraphQL APIs: Cube Core (Apache 2.0) is the established open-source option, and it has an
  MCP interface.

ostrict is for the cases in between:

- **Postgres, MySQL, SQL Server and other databases, or more than one of them.** One view
  compiles unchanged for eleven engines. Nine of them run the same check in CI on a live engine,
  with the same data and the same expected numbers ([Engines](#engines)), so the definition
  does not depend on which database answers.
- **Definitions checked like code.** The linter runs in CI and blocks a view with errors,
  the same way tests block a bad commit.
- **Refusals instead of plausible wrong numbers.** Fan-out joins and denied columns are
  refused at compile time. On BigQuery and Snowflake, a query over the byte budget is
  refused before it runs; on Postgres a statement timeout stops it.
- **Nothing to deploy beyond a Python package.** The MCP server is a single process. There is
  no service to run, and no data is copied or materialized.
- **No lock-in.** Views export to and import from the OSI format (Open Semantic Interchange,
  now Apache Ossie), and `ostrict scaffold --from-dbt` drafts a view from a dbt project.

**Status:** young, with one maintainer. See [Engines](#engines) for what is tested where.

## How it works

Many warehouses still have no native, strictly enforced semantic views. When
text-to-SQL agents query them through loose YAML or flexible graph layers,
the failure modes are always the same: non-deterministic SQL, fan-out double
counting, ambiguous join paths, raw-row dumps, and runaway scan costs.

*Ostrict* = **O**SI + **strict**. The semantic model is a **blueprint, never a materialization**:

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
  One view file compiles unchanged for every [supported engine](#engines),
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

A refusal is a feature here. When an agent asks for a grouping that would
double count — a sibling branch of the join forest — the compiler answers with
the fix instead of wrong numbers:

```
$ ostrict compile tests/fixtures/ecommerce.yaml -m order_count -d category \
      -f '{"field":"order_date","op":">=","value":"2026-01-01"}' --dialect bigquery
error [ERR_FANOUT_JOIN_FORBIDDEN]: dimension 'category' lives on 'products',
  which is not an ancestor of 'orders' (base table of order_count); joining
  downward or across would duplicate rows
hint: query that dimension with metrics based on its own table, or drop it
```

## Quickstart

```bash
pip install "ostrict[mcp,duckdb]"    # zero-cloud local demo; add [bigquery], [postgres] or [snowflake] (experimental) for warehouses, [ui] for the studio
```

### Demo: four revenue-reporting traps in a made-up online shop

```bash
pip install "ostrict[duckdb]"
ostrict demo
```

The demo generates a small online shop in an in-memory DuckDB. Everything in it is made up and
built from a fixed seed: 2,000 customers, about 14,400 orders and 1,100 refunds, in three markets and
three currencies. It also generates the shop's monthly finance report in US dollars,
`finance.monthly_revenue`. Then it answers the report's four columns two ways: with a first-draft
SQL query for each column, and with the bundled semantic view (`src/ostrict/demo/revenue.yaml`)
compiled by ostrict.

```
column              report total   first-draft SQL              ostrict view
gross_revenue       2,749,876.21     2,809,706.43   0/36 ok       2,749,876.21  36/36 ok
refunds               167,153.15       166,008.01  12/36 ok         167,153.15  36/36 ok
net_revenue         2,582,723.06     2,565,473.37   0/36 ok       2,582,723.06  36/36 ok
invoiced_orders           12,605           13,380   0/36 ok             12,605  36/36 ok
```

Each first draft falls into one common revenue-reporting trap:

- **Order date vs invoice date.** Revenue is booked when the order is invoiced, and orders placed late in
  a month are often invoiced in the next one.
- **Which day's exchange rate.** Money is converted at the rate of the day it moved, not at the latest rate.
  The 12 matching refund cells are the US market, where dollars need no conversion.
- **Refund month.** A refund reduces revenue in the month it was paid, not in the month of its invoice.
- **Internal accounts.** Orders from staff and QA accounts are excluded.

**What the demo does and does not show.** The report's rules were written together with the data,
so the view matches the report by construction. The demo shows the kind of rules a semantic view
has to encode, and that ostrict compiles them into the same SQL every time. It does not show that
ostrict finds those rules for you. As with any semantic layer, someone still has to learn them from
the business. The first drafts were written for this demo to illustrate the traps; they are not
output measured from any AI model.

`ostrict demo --sql` prints every query. `ostrict demo --out DIR` writes the DuckDB file, the view
and an MCP config, so you can ask an agent the same questions.

Or from source, with the full test suite:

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

Run the MCP server against the demo warehouse (in-memory DuckDB):

```bash
OSTRICT_CONFIG=$PWD/examples/config.duckdb.yml .venv/bin/ostrict-mcp
```

or register it with Claude Code:

```bash
claude mcp add ostrict -e OSTRICT_CONFIG=$PWD/examples/config.duckdb.yml -- $PWD/.venv/bin/ostrict-mcp
```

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

## Engines

A view is written once, in one SQL dialect (`dialect:`), and compiled for whichever engine the
connector points at. The compiler builds a syntax tree and prints it for the target engine
with [sqlglot](https://github.com/tobymao/sqlglot); engine differences that sqlglot leaves to
the engine are written out explicitly. Time grains, for example, mean the same everywhere: a
week starts on Monday (ISO) on every engine, including BigQuery, SQL Server and MySQL, whose
defaults differ.

Printing SQL for an engine proves nothing about the numbers, so each engine below is checked
the same way. CI starts a real server, loads the [demo](#demo-four-revenue-reporting-traps-in-a-made-up-online-shop)
shop into it, compiles the demo view for that engine, and compares every result (144 report
cells, plus invoice counts by day, week, month, quarter and year) with a report computed
independently in Python. An engine is listed as tested only while that job passes.

| Engine | Connector `type` | Install extra | How it is tested |
|---|---|---|---|
| DuckDB | `duckdb` | `duckdb` | live, every CI run |
| SQLite | `sqlite` | (built in) | live, every CI run |
| Postgres | `postgres` | `postgres` | live server in CI (Postgres 16) |
| MySQL | `mysql` | `mysql` | live server in CI (MySQL 8.4) |
| MariaDB | `mariadb` | `mysql` | live server in CI (MariaDB 11.4) |
| SQL Server | `sqlserver` | `sqlserver` | live server in CI (SQL Server 2019) |
| ClickHouse | `clickhouse` | `clickhouse` | live server in CI (ClickHouse 24.8) |
| Trino | `trino` | `trino` | live server in CI (memory catalog) |
| Oracle | `oracle` | `oracle` | live server in CI (Oracle Database 23ai Free) |
| BigQuery | `bigquery` | `bigquery` | used on a real project; in CI, compile tests only |
| Snowflake | `snowflake` | `snowflake` | simulated connection only (experimental) |

Engines that sqlglot can print but that have no connector or test here (Redshift, Databricks
and others) are not supported: the SQL may run, but nothing checks that its numbers are right.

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
`unique` tests as primary keys, `relationships` tests as joins,
`accepted_values` tests as `Values:` enumerations, `partition_by` as a
conservative partition hint, and real column types from dbt's `catalog.json`
(auto-discovered, or `--catalog`) — never touching the warehouse. `--models`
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
per text column. Every keyed table gets a `COUNT` metric; sequence, code,
flag, status and type columns get no sample `SUM`; columns that merely look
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
aggregation, filters on metrics after. Dimension-only queries are refused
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
field-by-field mapping lives in [docs/osi-mapping.md](docs/osi-mapping.md).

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
[docs/REVISIONS.md](docs/REVISIONS.md).
`scripts/demo_gif.py` redraws `docs/demo.gif` from the output of `ostrict demo`, so the GIF
never shows numbers the demo did not print.

## Security & deployment responsibility

The server speaks **stdio** and is designed to run next to the agent, on your
machine, with your credentials. If you expose it over a network (HTTP/SSE,
a gateway, a shared host), authentication, transport security and tenant
isolation are yours to provide — nothing here does that for you.

The deny-list (`lint: security_deny`) refuses matching columns as dimensions
or facts, including when a table's SELECT `source:` renames them. Whatever
list you configure, credentials and government identifiers (`password`,
`*token`, `*_secret`, `api_key`, `ssn`, `passport`, `identity_id`,
`national_id`, …) are always denied; only `security_allowlist` lets one
through.

Expect defense in depth from the warehouse side too: run the connector with a
**least-privilege, read-only** account scoped to the datasets the views name.
The compiler never concatenates SQL strings — filter values become typed
sqlglot literals, operators come from a fixed whitelist, and every identifier
must resolve against the linted model — but the SQL that reaches your warehouse
should still be gated by the warehouse's own permissions. Per the Apache 2.0
license, the software is provided as is, without warranty; securing the
deployment is the deployer's responsibility.

Report vulnerabilities privately via GitHub Security Advisories, not public
issues.

## Contributing

Scope is deliberately strict and minimal — read
[CONTRIBUTING.md](CONTRIBUTING.md) before proposing features. Short version:
determinism is non-negotiable, escape hatches get declined, and extensions
belong in plugins.

## Renamed from strict-semantic-mcp

v0.3.0 renamed the project to **ostrict**. Old integrations keep working:
`import strict_semantic` is a deprecated alias of `ostrict` (same module
objects), the `strict-semantic` / `strict-semantic-mcp` entry points remain,
and `STRICT_SEMANTIC_CONFIG` is honored when `OSTRICT_CONFIG` is unset. The
OSI extension namespace stays `custom_extensions.strict_semantic`, so 0.2.x
documents import unchanged. On PyPI, new releases ship as `ostrict`;
`strict-semantic-mcp` stays at 0.2.0.

## License

Apache 2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)). Fixtures and examples
are a generic e-commerce schema; keep your company's semantic views in a
private repository and point the server at them via `OSTRICT_CONFIG`.
