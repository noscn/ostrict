# ostrict

[![CI](https://github.com/noscn/ostrict/actions/workflows/ci.yml/badge.svg)](https://github.com/noscn/ostrict/actions/workflows/ci.yml)

**One definition per metric, so your reports and your AI assistants give the same number.**

Ask the finance spreadsheet, the sales dashboard and an AI assistant what revenue was in March,
and you often get three answers. Each one was calculated a little differently, and nobody wrote
the differences down. ostrict writes each definition down once, checks it automatically, and gives
AI agents the approved calculation as a tool instead of letting them guess.

*Not technical? [ostrict for business teams](https://noscn.github.io/ostrict/) explains what it's
for and how a team uses it, without code.*

For data teams: ostrict is a semantic layer that turns agreed business definitions into tested,
deterministic SQL, and serves them to agents over MCP.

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
  now Apache Ossie), and `ostrict scaffold --from-dbt` drafts a view from a dbt project
  ([Coming from dbt](https://github.com/noscn/ostrict/blob/main/docs/FROM_DBT.md)).

**Status:** actively maintained, Apache 2.0. Issues get an answer within two working days.

## How it works

![A semantic view in Git is checked by ostrict lint in CI. An AI agent sends an MCP request
naming metrics, dimensions and filters; the compiler turns it into one SQL statement, runs it
read-only on your database, and returns rows or a refusal with a hint.](https://raw.githubusercontent.com/noscn/ostrict/main/docs/how-it-works.svg)

*Ostrict* = **O**SI + **strict**. The view is a blueprint, never a materialization: no data is
copied, and every answer is one SQL statement compiled from the view.

- **Lint (SV-R1..R10).** Primary keys and grains, exactly one join path between any two tables,
  no `CURRENT_DATE`, a security deny-list. `ostrict lint` fails CI on errors.
- **Compile.** Built from [sqlglot](https://github.com/tobymao/sqlglot) syntax trees, never by
  joining strings. Joins only walk from child to parent, so rows are never duplicated; metrics
  from tables of different grain are combined with `UNION ALL`; `LIMIT` is always applied.
- **Serve over MCP.** Five tools: `list_semantic_views`, `inspect_semantic_view`,
  `get_dimension_values`, `compile_semantic_query`, `execute_semantic_query`.
- **Evaluate without an LLM.** `ostrict eval` checks golden questions against expected answers.

A refusal is a feature here. When an agent asks for a grouping that would double count, the
compiler answers with the fix instead of a wrong number:

```
$ ostrict compile tests/fixtures/ecommerce.yaml -m order_count -d category \
      -f '{"field":"order_date","op":">=","value":"2026-01-01"}' --dialect bigquery
error [ERR_FANOUT_JOIN_FORBIDDEN]: dimension 'category' lives on 'products',
  which is not an ancestor of 'orders' (base table of order_count); joining
  downward or across would duplicate rows
hint: query that dimension with metrics based on its own table, or drop it
```

## Quickstart

### Demo: four revenue-reporting traps in a made-up online shop

```bash
pip install "ostrict[duckdb]"
ostrict demo
```

The demo builds a made-up online shop in an in-memory DuckDB from a fixed seed: 2,000 customers,
about 14,400 orders and 1,100 refunds, in three markets and three currencies, plus the shop's
monthly finance report in US dollars. It answers the report's four columns twice: with a
first-draft SQL query per column, and with the bundled semantic view
(`src/ostrict/demo/revenue.yaml`) compiled by ostrict. Each first draft falls into one trap:

- **Order date vs invoice date.** Revenue is booked when the order is invoiced.
- **Which day's exchange rate.** Money is converted at the rate of the day it moved. The 12
  matching refund cells are the US market, where dollars need no conversion.
- **Refund month.** A refund reduces revenue in the month it was paid.
- **Internal accounts.** Orders from staff and QA accounts are excluded.

**What the demo does and does not show.** The report's rules were written together with the data,
so the view matches the report by construction. The demo shows the kind of rules a semantic view
has to encode, and that ostrict compiles them into the same SQL every time. It does not show that
ostrict finds those rules for you. The first drafts were written for this demo to illustrate the
traps; they are not output measured from any AI model.

`ostrict demo --sql` prints every query. `ostrict demo --out DIR` writes the DuckDB file, the view
and an MCP config, so you can ask an agent the same questions.

### Connect an agent

```bash
pip install "ostrict[mcp,duckdb]"     # add the extra for your engine, see Engines
ostrict demo --out demo
claude mcp add ostrict -e OSTRICT_CONFIG=$PWD/demo/ostrict.yml -- ostrict-mcp
```

Any MCP client works the same way: run `ostrict-mcp` with `OSTRICT_CONFIG` pointing at an
`ostrict.yml` that names your views and your connector. Configs for each engine, running from
source and every command are in the [reference](https://github.com/noscn/ostrict/blob/main/docs/REFERENCE.md).

## Engines

A view is written once, in one SQL dialect, and compiled for whichever engine the connector
points at. Engine differences are written out explicitly: a week starts on Monday (ISO) on every
engine, including BigQuery, SQL Server and MySQL, whose defaults differ.

Printing SQL for an engine proves nothing about the numbers, so CI starts a real server for each
engine below, loads the [demo](#demo-four-revenue-reporting-traps-in-a-made-up-online-shop)
shop into it, and compares every result (144 report cells, plus invoice counts at five time
grains) with a report computed independently in Python. An engine is listed as tested only while
that job passes.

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

Every connector reads only, runs each statement under a timeout, and refuses a password written
in the config file. Connector settings are in the [reference](https://github.com/noscn/ostrict/blob/main/docs/REFERENCE.md#connectors).

## Visual studio

![ostrict studio showing the demo view: two fact tables, invoices and refund_payments, joined to
two dimension tables, calendar and markets, with 0 errors and 0 warnings](https://raw.githubusercontent.com/noscn/ostrict/main/docs/studio.png)

`ostrict ui` (install the `ui` extra) draws a view's join graph with every lint finding pinned to
the table or join it concerns, and reloads when you save. `--export` writes the same studio as a
single HTML file. It is read-only; the YAML in Git stays the source of truth.

## Documentation

- [Reference](https://github.com/noscn/ostrict/blob/main/docs/REFERENCE.md): connectors, writing and drafting views, querying, OSI, layout.
- [Coming from dbt](https://github.com/noscn/ostrict/blob/main/docs/FROM_DBT.md): draft a view from your dbt project, add the rules only you can decide, connect an agent.
- [User guide](https://github.com/noscn/ostrict/blob/main/docs/USER_GUIDE.md): asking questions through an agent, without writing SQL.
- [OSI mapping](https://github.com/noscn/ostrict/blob/main/docs/osi-mapping.md): how a view maps to the Open Semantic Interchange format.
- [Revisions](https://github.com/noscn/ostrict/blob/main/docs/REVISIONS.md): design decisions and changes, with reasons.

## Security & deployment responsibility

The server speaks **stdio** and is designed to run next to the agent, on your
machine, with your credentials. If you expose it over a network (HTTP/SSE,
a gateway, a shared host), authentication, transport security and tenant
isolation are yours to provide — nothing here does that for you.

The deny-list (`lint: security_deny`) refuses matching columns as dimensions
or facts, including when a table's SELECT `source:` renames them. By default
it covers email columns (`email`, `*_email`) and a few access-control names. Credentials
and government identifiers (`password`, `*token`, `api_key`, `ssn`, `passport`,
…) are always denied; only `security_allowlist` lets one through.

Run the connector with a **least-privilege, read-only** account scoped to the
datasets the views name. Filter values become typed literals and every
identifier must resolve against the linted model, but the warehouse's own
permissions should still gate what reaches it. Per the Apache 2.0 license, the
software is provided as is, without warranty; securing the deployment is the
deployer's responsibility.

Report vulnerabilities privately via GitHub Security Advisories, not public
issues.

## Contributing

Scope is deliberately strict and minimal — read
[CONTRIBUTING.md](https://github.com/noscn/ostrict/blob/main/CONTRIBUTING.md) before proposing features. Short version:
determinism is non-negotiable, escape hatches get declined, and extensions
belong in plugins.

## License

Apache 2.0 (see [LICENSE](https://github.com/noscn/ostrict/blob/main/LICENSE) and [NOTICE](https://github.com/noscn/ostrict/blob/main/NOTICE)). Fixtures and examples
are a generic e-commerce schema; keep your company's semantic views in a
private repository and point the server at them via `OSTRICT_CONFIG`.
