# Blueprint revisions — v5.0 → v5.1 (as built)

The v5.0 blueprint was implemented in full, with the deviations below. Each was
forced by a verified fact or a contradiction inside the blueprint; everything
else (architecture, rule set, error codes, directory layout, milestones, golden
tests) is as specified.

## Corrections of fact

1. **"Apache Ossie" could not be verified to exist.** No such Apache project was
   found; the name resembles OSI (Open Semantic Interchange). Shipping a parser
   claiming compatibility with an unverifiable spec would be wrong, so the
   secondary input is this project's own documented YAML contract
   (`parsers/yaml_spec.py`). It carries exactly the DDL's information, satisfies
   the dual-input acceptance test (identical ASTs by construction — both parsers
   feed one builder), and an adapter for a real interchange format can map onto
   the same raw shape once its spec is pinned down.
2. **`FastMCP` was renamed.** In mcp 2.x the server class is
   `mcp.server.mcpserver.MCPServer`, and anticipated failures must be raised as
   `ToolError` or the agent sees only "Error executing tool …". The server wraps
   every refusal as `ToolError` carrying `[ERR_CODE] message | hint`.
   Transports: stdio today; mcp 2.x replaced SSE with streamable-http
   (`server.run("streamable-http")`) when a networked deployment is wanted.
3. **sqlglot (verified on 30.31.0) has no grammar for `CREATE SEMANTIC VIEW`.**
   The DDL parser therefore walks *sqlglot's own token stream* (never regexes
   over SQL) to split the five section lists, and hands every expression back to
   sqlglot for parsing/validation — honoring the blueprint's intent.

## Contradictions resolved (strictness wins)

4. **Multi-base-table queries were unspecified.** Metrics whose base tables
   differ are each aggregated at their own grain and combined by
   `UNION ALL + GROUP BY + MAX` (drill-across). `FULL OUTER JOIN` was rejected
   because NULL dimension values (e.g. orphan rows) never match in a join key
   but do group — the UNION form is the one that stays correct.
5. **Filters must be reachable from *every* requested metric's base table**
   (strict reading of SV-R3.4). Consequence: `customer_count` cannot share a
   request with an `order_date` filter — the compiler refuses rather than
   silently applying different filters to different metrics. Agents split such
   requests; the refusal says so.
6. **SV-R2.1's "event-only leaf" exemption** is lint configuration
   (`LintConfig.no_pk_tables`); it waives the PRIMARY KEY, never the grain comment.
7. **`ERR_EXCESSIVE_LIMIT`** now means: a default `LIMIT` (1000) is always
   injected, and a requested limit above the configured cap is *refused* —
   v5.0 described silent injection and an error code without saying when it fired.

## Hardening from production use (BigQuery)

8. **Partition pruning is first-class.** A table may declare
   `Partition: <column> BY <dimension> (lookback Nd, lookahead Nd).` — filters
   on that (view-wide unique) dimension are converted into predicates on the
   physical partition column and **pushed into the table's own subquery**, the
   only placement BigQuery honors for required partition filters on joined
   tables. The guardrail demands a *lower* bound (`=`, `>=`, `>`, `between`);
   an upper bound alone does not bound a scan. Grained equality filters widen
   the upper bound by the grain length, so pruning windows are always supersets.
9. **Snapshot semantics (SV-R5.7 / SV-R7)** are enforced as: snapshot metrics
   must declare `NON ADDITIVE BY (<primary date>)` at lint time, the snapshot
   table must expose that date as a time dimension, and every query against it
   must either pin it (`= 'YYYY-MM-DD'`) or group by it (plain or day grain).
10. **The BigQuery connector dry-runs first** and refuses anything over
    `max_bytes` (`ERR_COST_LIMIT`), then executes with `maximum_bytes_billed`
    as a hard server-side cap.

## Additions the blueprint implied but did not specify

11. Comment directives are the machine-readable form of SV-R8.1's templates:
    `One row per …`, `Primary date: col.`, `Point-in-time snapshot.`,
    `Partition: …`, `Grains: day, month.`, `Type: timestamp.`, `Values: a, b.`
    The YAML may use explicit keys instead; when both appear they must agree.
12. Kept from the field-proven predecessor: table-level always-on `filter`
    predicates (YAML), post-aggregation metric filters, `order_by`, synonyms,
    NULL-safe derived-metric division (`CAST AS DOUBLE / NULLIF(x, 0)`), and
    `__grain` suffixes on time dimensions (the replacement for the calendar-part
    dimensions SV-R6.6 warns about).
13. SV-R4.1 numeric detection is split: provably numeric expressions are an
    ERROR; suspicious *names* (static analysis cannot know column types) are a WARN.
14. Error codes added beyond v5.0's list: `ERR_PARSE`, `ERR_UNKNOWN_TABLE`,
    `ERR_UNKNOWN_FIELD` (with did-you-mean suggestions), `ERR_UNKNOWN_VIEW`,
    `ERR_INVALID_FILTER`, `ERR_INVALID_METRIC`, `ERR_COST_LIMIT`.

## Status vs. the milestone acceptance criteria

- M1 dual parsers: identical ASTs and identical compiled SQL — passing.
- M2 linter: every rule has a unit test asserting its exact code — passing.
- M3 compiler: 100× byte-identical SQL; zero fan-out proven on DuckDB against
  raw-SQL ground truth (including a 100-order randomized dataset); downward
  fan-out, missing partition filters, raw dumps and oversized limits refused —
  passing.
- M4: MCP server answers all five tools over stdio (tested end-to-end as a
  subprocess); `strict-semantic eval` passes 9/9 golden questions
  deterministically; BigQuery connector implements dry-run estimation.
- Section 9's ten golden tests exist under their exact names in
  `tests/test_golden.py` — all passing. Full suite: 63 tests, ruff clean.

# v0.2.0 — OSI interchange (docs/osi-mapping.md)

The bidirectional OSI adapter implements its blueprint as specified, with
three clarifications:

15. **The OSI field names are this project's own pinning.** The public Open
    Semantic Interchange spec still has no published schema to verify against
    (see item 1), so `interchange/osi.py` implements the contract documented in
    `docs/osi-mapping.md`. Strict-semantic guardrails travel
    in namespaced `custom_extensions.strict_semantic` blocks at the document,
    dataset and field level; `--strip-extensions` produces vanilla OSI plus a
    warning for every guardrail that drops out.
16. **Facts and dimensions regroup by dataset on round-trip.** OSI nests
    fields under datasets, so a view whose facts/dimensions interleave across
    tables comes back regrouped in table order (order within a table is
    preserved). Compilation is unaffected — resolution is by name — and the
    twin fixtures round-trip to byte-identical ASTs.
17. **`values` reconciles outside `build_view`.** The shared raw shape has no
    explicit enumeration key (the native format expresses it only as a
    `Values:` directive), so OSI `fields[].values` apply after construction
    with `_merge`'s agree-or-fail semantics, and `to_native_yaml` appends the
    directive when only the OSI field carried the enumeration.

# v0.3.0 — renamed to ostrict

The project and package were renamed from `strict-semantic-mcp` /
`strict_semantic` to **ostrict** (**O**SI + **strict**; unlike the myth,
Ostrict never buries its head in the sand when AI hallucinates SQL).
Compatibility was kept deliberately:

18. **`import strict_semantic` still works.** A shim package re-exports the
    public API, and a meta-path finder aliases every `strict_semantic.<module>`
    to the *same* `ostrict.<module>` object (one copy of every class, so
    isinstance and equality behave), raising one `DeprecationWarning`.
19. **Entry points and config.** `strict-semantic` / `strict-semantic-mcp`
    remain as aliases of `ostrict` / `ostrict-mcp`, and
    `STRICT_SEMANTIC_CONFIG` is honored when `OSTRICT_CONFIG` is unset; the
    default config file is now `./ostrict.yml`.
20. **The OSI extension namespace stays `custom_extensions.strict_semantic`**,
    so documents exported by 0.2.x import unchanged — renaming it would be a
    format break for a cosmetic win. On PyPI, new releases ship as `ostrict`;
    `strict-semantic-mcp` stays at 0.2.0.

# v0.4.0 — `ostrict scaffold`

Draft generation from dbt metadata or a live `INFORMATION_SCHEMA`, built so
the draft passes SV-R1..R10 at generation time:

21. **The join graph is forest-ified, never repaired.** Candidate
    relationships are accepted first-come while they connect new components
    (union-find); a self-reference or a second path between two tables moves
    into a `# TODO` comment with a paste-ready snippet (SV-R3.1 / SV-R3.5),
    and a relationship onto a partial parent key is skipped the same way
    (SV-R3.2).
22. **Heuristics are labeled, never hidden.** Connector mode guesses primary
    keys by name convention (`<singular>_id`, `id`, else the first column
    with a note) and infers joins only onto confidently-keyed parents; every
    guess lands in the TODO header and on stderr.
23. **`scaffold` writes drafts, `import` gates models.** A draft that still
    fails lint (say, a table with no date column) is written anyway, with the
    report on stderr and exit 1 — it is a starting point for a human — while
    `ostrict import` keeps refusing to write an invalid conversion.

# v0.4.1 — scaffold hardening (from a real 171-model dry run)

Running the scaffold against a large camelCase dbt project with no declared
column types shaped these fixes:

24. **Types come from dbt's own artifacts, not guesses.** `catalog.json`
    (`dbt docs generate`) is auto-discovered next to the manifest or under
    `target/` and fills every column type the yml leaves out — zero scanning;
    an explicit `data_type` still wins. The opt-in `--infer-types` covers
    projects without a catalog by drafting `*At`/`*_at`/`*Date`/`*_date`
    columns as time dimensions, each inference counted in the header.
25. **Declared knowledge is reused before anything is sampled.**
    `accepted_values` tests and `meta: {semantic: {values: [...]}}` become
    `Values:` directives in the author's order, and `meta.semantic.kind`
    (fact | dimension | skip) pins classification, so a regenerated scaffold
    keeps an engineer's tuning.
26. **Flag, don't silently pass.** `--config` applies the project's lint
    config at generation time (`security_deny` is now configurable alongside
    the allow-list and exemptions); PII-looking columns that survive the
    deny-list are kept but flagged `TODO(PII-check)`; camelCase/`*_id`
    foreign keys nobody declared become paste-ready candidate-join snippets
    instead of silent orphans; dev-looking schemas (`dev_*`, `sandbox_*`) are
    called out; sequence-like numerics get a FACT but no sample SUM, while
    every keyed table gets a COUNT metric.

# v0.5.0 — `ostrict ui`

27. **The studio is a viewer, never an editor.** `ostrict ui` (optional
    `[ui]` extra: FastAPI + uvicorn) serves one self-contained HTML page —
    no Node.js, no build step, pure SVG — with zero endpoints that write to
    `.yaml`/`.sql` files, no SQL runner and no data grid. Broken specs still
    render, with every lint finding attached to the node or edge it concerns
    (SV-R3.5 multi-path findings land on the child table, where the resolver
    reports them), because debugging broken models is the point. Hot reload
    reuses the MCP server's `(mtime_ns, size)` fingerprint pattern; files
    that fail to parse are listed with their `ERR_PARSE` message instead of
    taking the studio down.

# v0.5.1 — external audit hardening (F1–F8)

28. **One filter-expansion path, exact answers at the edges.** An external
    code-level audit of v0.5.0 produced eight findings; all are fixed. The
    big one (F1/F4): `get_dimension_values` expanded always-on table filters
    with a snapshot loop, so a filter chain (A's filter reads B, B's filter
    reads C) silently dropped C's restriction, and pulled-in tables skipped
    the child→parent reachability guard. Aggregate and dimension-value
    queries now share one queue-based `_expand_table_filters`, so the
    sanctioned lookup path can never drift from the main one again. Also:
    MCP results keep DECIMAL/NUMERIC values exact as digit strings instead
    of rounding through float (F2); schema-mode scaffolding keys drafts by
    `(schema, table)` and renames duplicates instead of merging two
    same-named tables into one draft (F3); `truncated` is now a fact — the
    executed statement overfetches one row past LIMIT while the reported
    SQL keeps the requested limit (F5); an `in` filter mixing
    timezone-aware and naive date/times is refused as `ERR_INVALID_FILTER`
    instead of crashing with a `TypeError` (F6); `on_model_loaded`
    memoization lives outside the plugin instance, so `__slots__` plugins
    work (F7); and `max_rows=0` now means zero rows, with negative values
    refused (F8).

# v0.5.2 — re-audit fixes (F9, F10)

29. **Fixes hold up under their own audit.** The re-audit of v0.5.1 confirmed
    all eight fixes and caught two subtleties the fixes themselves introduced.
    F9: the scaffold's PK heuristic ran on the renamed logical name, so a
    cross-schema `s1_orders` hunted for `s1_order_id` and fell back to the
    first column — it now always sees the physical table name, and when a
    foreign key matches confident parents in several schemas, the child's own
    schema wins instead of dropping the relationship as ambiguous (a lone
    cross-schema match still links). F10: the memo for plugins that cannot be
    weakly referenced was id-keyed forever — a recycled `id()` could hand a
    new plugin an old memo and silently skip its `on_model_loaded`. It is now
    a small LRU (64) that holds the instance strongly, which makes id reuse
    impossible while an entry lives and caps the cost; an evicted plugin just
    gets the callback again. Also hardened, from the re-audit's margin note:
    when an `after_compile` plugin rewrites the SQL so no LIMIT is left, the
    executed query is now capped at the connector (`max_rows`) with the
    request's own limit and `truncated` stays exact, instead of fetching
    unbounded rows and guessing.

# v0.5.3 — re-audit fix (F11)

30. **A generator of plugins hooks everything, not just the first pass.**
    `compile_semantic_query` and `compile_dimension_values` iterate `plugins`
    several times (model-loaded notification, `before_compile`,
    `after_compile`), so a one-shot iterator was consumed by the first pass:
    `on_model_loaded` fired while every later hook was silently skipped —
    dangerous when a plugin injects policy filters the caller believes are
    active. All three public entry points now materialize `plugins` once up
    front (`execute_semantic_query` already did), with generator regression
    tests for each.

# v0.5.4 — studio readability on large views

31. **A 20-table view must read as a diagram, not as spaghetti.** The studio's
    layered layout now runs barycenter ordering sweeps (each column reordered
    by the mean position of its neighbors, alternating direction), so tables
    that share parents sit together and edge crossings collapse. Edges attach
    through per-connection anchor fans and staggered horizontal cubic Beziers
    instead of one shared point, so parallel joins separate instead of
    flattening into a band; join labels moved off the canvas and into a
    hover/selection tooltip (`fk → pk` on a readable background). Hovering or
    selecting a table dims everything outside its ancestor/descendant lineage
    to 0.18 opacity. Cards gained a compact mode (header, role, finding flag,
    field counts) that turns on automatically at 8+ tables, with a header
    toggle back to the detailed field lists. The sidebar's derived-metrics and
    view-level-findings sections are collapsible accordions that auto-collapse
    past 5 items, and the sidebar itself toggles away for a full-canvas
    diagram. A sidebar search (`/`) finds any table, fact, dimension or metric
    — a derived metric resolves recursively to the home tables of the base
    metrics it references — and focuses the canvas on just that field's
    lineage subgraph, colibri-style: unrelated tables leave the layout
    entirely, the subgraph is relaid out and refitted, the focus chip shows
    the field's definition (its expression and doc comment) with the
    referenced base fields highlighted inside their table cards — kept
    visible even past the "+N more" fold — and the chip's ✕ (or Esc)
    restores the full view. Still one self-contained HTML file: no
    external libraries, same endpoints, same 1.5 s hot-reload poll.

# v0.5.5 — audit round 4: F11 proven end to end

32. **A policy filter injected by a generator-supplied plugin reaches the
    rows.** Round 4 re-raised F11 and the CI asks against an older snapshot:
    re-verification shows every public entry point has materialized
    ``plugins`` since v0.5.3 (the compiler's three entry points are the only
    plugin consumers in the package — the MCP server takes none), and the CI
    version matrix (3.10–3.13) with per-module coverage landed separately.
    The genuinely missing piece was an end-to-end regression: the v0.5.3
    generator tests assert hook order only, never that ``before_compile``'s
    rewritten request constrains execution. A plugin passed as a one-shot
    generator now proves all four lifecycle hooks fire and that its injected
    RBAC filter (``region = 'EU'``) actually gates the rows DuckDB returns —
    the exact silent-skip scenario that made F11 dangerous.

# v0.5.6 — studio snapshot export

33. **The studio exports to one standalone HTML file.** `ostrict ui …
    --export out.html` writes the exact page the server serves, with the
    resolved snapshot embedded as an inert JSON island, then exits: no
    server, no `[ui]` extras (the exporter is fastapi-free), opens from
    `file://`, attaches to a ticket or a wiki. The page boots from the
    island when present — search, focus lineage, compact cards and the
    inspector work unchanged — shows "snapshot · <UTC time>" in place of
    the live-poll note, hides the Connect-AI-Agent button, and never
    polls. Every `<` in the island escapes to `<` (in JSON, `<`
    occurs only inside strings), so no spec comment can smuggle a
    `</script>` out of the script tag; paths in the embedded data reduce
    to basenames, because absolute local paths mean nothing — and say too
    much — on another machine. `UIState` and the sidebar summaries moved
    to `ui/state.py`, so the server and the exporter share one resolution
    + fingerprint cache.

# v0.5.7 — correctness fixes from end-to-end probing

34. **A grained upper bound no longer prunes away its own last period.**
    `order_date__month <= '2026-03-01'` keeps every day of March, but the
    partition window stopped at `2026-03-01`, silently dropping the rest of the
    month. `<` and `<=` now widen by the grain length, as `=` and `between`
    already did.
35. **All file I/O is UTF-8.** Specs, configs, seeds and the studio page were
    read with the platform default, so `ostrict ui` crashed on Windows and any
    non-ASCII comment failed there. CI now runs on Windows too.
36. **One lint-config reader.** `LintConfig.from_mapping` serves the CLI, the
    studio and the MCP server, so a `lint:` block lints the same way in CI and
    at runtime (the server used to ignore `security_deny`). Unknown keys are now
    refused instead of silently ignored.
37. **`get_dimension_values` search is a literal substring match.** It used
    `LIKE` and turned `_` into a space, so `web_shop` never matched itself; it
    now uses the dialect's substring-position function, with no wildcards.
38. **`Values:` ends at a sentence-ending period**, so values may contain dots
    (`Values: v1.2, v2.0.`); `to_native_yaml` refuses only values that would not
    round-trip.

# v0.6.0 — Postgres and Snowflake connectors

39. **Postgres is a warehouse connector.** `connector: {type: postgres}` takes a
    libpq `dsn` (or `dsn_env`, the name of an environment variable holding it)
    and refuses a DSN that carries a password: libpq reads it from `PGPASSWORD`
    or the pgpass file, never from ostrict's config. Every statement runs in its
    own `READ ONLY` transaction under `statement_timeout_ms` (default 30000),
    set per transaction so both survive transaction-mode poolers (PgBouncer,
    Supabase, Neon). A dropped connection is reopened on the next call. Postgres
    reports plan costs, not bytes, so there is no `max_bytes` dry run here: the
    timeout is the cost guard. Install with `ostrict[postgres]`.
40. **Scaffolding from Postgres reads declared keys.** `PRIMARY KEY` and
    `FOREIGN KEY` constraints become the draft's keys and relationships; a
    table without a primary key falls back to the naming guess (and says so),
    and when the selected tables declare any foreign key, joins come only from
    the declared ones. Composite foreign keys, and keys to tables outside the
    selection, become notes instead of relationships.
41. **A postgres view names things exactly as the catalog spells them.**
    Postgres folds unquoted names to lowercase, so a schema like `APP` with
    tables like `APP_CUSTOMER` was unreachable: the compiled SQL looked up
    `app.app_customer`. When the view's dialect is `postgres`, every name
    with an uppercase letter is now quoted in the compiled SQL (lowercase names
    stay bare: for Postgres both forms mean the same). Views in other dialects
    are unchanged — Snowflake folds the other way.
42. **Scaffolded columns named like SQL functions stay columns.** A column
    called `current_time`, `user` or `current_date` was drafted bare, so the
    draft computed the function instead of reading the column (and the linter
    then rejected it as non-deterministic). The scaffold now quotes such names,
    and `--sample-values` quotes every column it samples.
43. **Snowflake connector (experimental).** The README promised views compile
    for Snowflake, but nothing could run them there. `connector: {type:
    snowflake}` connects through a named entry in Snowflake's own
    `connections.toml` (or a key pair / `externalbrowser`); passwords, tokens and
    key passphrases in ostrict's config are refused. Snowflake has no read-only
    transaction, so the connector refuses anything but exactly one `SELECT`
    (new code `ERR_READ_ONLY`) before it reaches the warehouse — the role
    should be read-only too. `max_bytes` refuses a query whose
    `EXPLAIN USING JSON` assigns more bytes than the cap, as BigQuery's dry run
    does; `statement_timeout_ms` becomes `STATEMENT_TIMEOUT_IN_SECONDS`. Rows
    come back under the names the query wrote (Snowflake upper-cases unquoted
    output names), so results look the same on every warehouse. Scaffolding
    reads Snowflake's uppercase catalog from lowercase model names, and
    `NUMBER` columns draft as numeric facts. Install with `ostrict[snowflake]`.
    Experimental: tested against a simulated connection only, not yet against
    a live account.

# v0.6.1 — multi-hop joins

44. **A dimension two joins away compiles without help.** Asking for a metric
    on `members` by a dimension on `regions`, reached through `stores`, failed
    with `KeyError: 'stores'` whenever nothing in the request named the table
    in the middle: partition predicates were computed only for tables the
    request referenced, not for every table the join path passes through.
    They now cover the whole path. Queries that happened to filter on a field
    of the middle table never hit it, which is why it went unseen.

# v0.6.2 — security deny-list sees through SELECT sources

45. **A denied column can no longer be renamed past SV-R6.2.** The rule checked
    a dimension's name and the columns written in its expression, so a table
    whose `source:` was a SELECT could expose `"DATEOFBIRTH" AS dob` and pass.
    The linter now traces every dimension and fact through the source SELECT —
    aliases, subqueries, `SELECT *`, CTEs, `LATERAL`, and set operations by
    position — to the base columns its values come from, and refuses any that
    match the deny-list. A denied column used only to decide (a CASE condition,
    a comparison, a CASE operand) does not count as exposed, so a band derived
    from it still lints; its value reaching the output through `CAST`, `TRIM`,
    arithmetic or a `THEN` branch does. Views that relied on the old gap now
    fail lint; allow-list the column if exposing it is intended.

# v0.6.3 — safe scaffolding for application databases

46. **Credentials and government IDs are always denied.** `security_deny`
    replaces the defaults when configured, so a custom list could forget
    `password` or a token column, and the scaffold drafted them as dimensions
    with no warning. A fixed floor (`password`, `*token`, `*_secret`,
    `api_key`, `ssn`, `passport`, `identity_id`, `national_id`, `cccd`, …) now
    applies on top of any configured list, in both the linter and the
    scaffold; only `security_allowlist` lets one through. Views exposing such
    a column now fail lint.
47. **The scaffold reads application databases better.** Run against a real
    application database (uppercase names, surrogate IDs, no declared foreign
    keys), it flagged no personal data, drafted 16 sums of flags and statuses,
    and joined nothing. Now:
    - personal-data flags cover app-style names (`CUSTOMERNAME`, `DATEOFBIRTH`,
      `*ADDRESS*`, `*_MASK`, plates, card numbers);
    - no sample `SUM` is drafted for code, flag, status, type or `is_*`
      columns;
    - joins are suggested on business-code keys named after their table
      (`SELLERCODE` → the seller table, `CUSTOMERNO` → the customer table), with
      a note to declare that code as the parent's primary key when the parent
      is keyed by a surrogate ID.
48. **The README no longer promises a lint-clean scaffold.** Tables the
    scaffold cannot join stay orphaned until the suggested joins are pasted,
    and the README now says what the scaffold cannot decide: which rows count,
    which date defines a period, what a metric must reconcile to.

# v0.6.4 — republish with neutral example names

49. **Examples and fixtures use neutral names.** The case-sensitive Postgres
    examples (README, `models/ast.py`) and the tests behind them now use
    generic schema and table names (`APP`, `APP_RUN`, `APP_PERIOD`,
    `APP_CUSTOMER`). No behaviour change; 0.6.0–0.6.3 are superseded by this
    release.

# v0.7.0 — `ostrict demo`

50. **A demo that runs with one command.** `ostrict demo` (needs the `duckdb`
    extra) generates a made-up online shop from a fixed seed, with a monthly
    finance report in US dollars, and answers the report's four columns twice:
    with first-draft SQL and with the bundled view `ostrict/demo/revenue.yaml`.
    The data carries four common revenue-reporting traps (invoice date,
    exchange-rate date, refund month, internal accounts). The report's rules
    were written with the data, so the view matches by construction; the demo
    shows the rules a view must encode, not that ostrict finds them. `--sql`
    prints every query; `--out DIR` writes the DuckDB file, the view and an
    MCP config.

# v0.8.0 — one view, many engines, each one checked

51. **New connectors: SQLite, MySQL, MariaDB, SQL Server, ClickHouse, Trino and
    Oracle.** Each reads only and has a per-statement timeout: read-only
    transactions on MySQL, MariaDB and Oracle, `readonly = 2` and
    `join_use_nulls = 1` on ClickHouse, read-only files on SQLite, and a
    single-`SELECT` check on SQL Server and Trino (shared with Snowflake).
    Passwords come from `password_env`; a password in the config is refused.
52. **Time grains mean the same thing on every engine.** A grain is now
    written out per engine instead of left to a generic `DATE_TRUNC`. Weeks
    start on Monday (ISO) everywhere. **Behaviour change on BigQuery:** the
    week grain used `DATE_TRUNC(…, WEEK)`, which starts on Sunday; it now uses
    `ISOWEEK`. SQL Server works from 2012 (no `DATETRUNC`) and does not depend
    on `DATEFIRST`; MySQL and SQLite, which have no `DATE_TRUNC`, get their own
    expressions.
53. **Date filter values are typed where the engine requires it.** Trino and
    Oracle compare dates with `CAST('…' AS DATE)` and `TO_DATE('…',
    'YYYY-MM-DD')`, so neither a type error (Trino) nor the session's
    `NLS_DATE_FORMAT` (Oracle) decides the result. Other engines keep the
    plain string, so BigQuery `TIMESTAMP` partition columns still compare.
54. **An engine is called supported only when its numbers are checked.**
    `ostrict.demo.conformance` loads the demo shop into an engine, compiles the
    demo view for it and compares all 144 report cells, and invoice counts at
    every grain, with the report computed in Python. CI runs it on live
    DuckDB, SQLite, Postgres, MySQL, MariaDB, SQL Server, ClickHouse, Trino
    and Oracle. The demo data is now portable (integer exchange rates, 0/1
    flags, a calendar table); the demo's output is unchanged.
55. **ClickHouse: columns of a SELECT source keep their plain names.** ClickHouse
    names a subquery's `o.market` column "o.market", so the outer query's
    `invoices.market` did not resolve. For ClickHouse the compiler now aliases
    qualified projections (`o.market AS market`). Found by the conformance
    check above.

# v0.8.1 — agents know which breakdowns fit a metric

56. **Each metric lists the dimensions it can be grouped by.** A client used to
    learn that a metric and a dimension do not combine only from an
    `ERR_FANOUT_JOIN_FORBIDDEN` refusal. `inspect_semantic_view` now gives every
    metric its `valid_dimensions`, and `ostrict dimensions VIEW [-m METRIC ...]`
    prints them, or the dimensions valid for all the metrics given.
    `groupable_dimensions` uses the compiler's own reachability checks,
    including always-on table filters, and a test compares it with the compiler
    on every metric, dimension, filter and metric pair of the fixtures. A
    derived metric gets the dimensions valid for all of its base metrics.
    Required date filters stay in `required_filters`.
57. **Agents no longer read NULL as "no activity".** The MCP instructions said a
    NULL metric cell means the fact had no rows for the group. A metric can also
    return NULL by its own definition, for example a count that is unknown when
    some of its data is incomplete. The instructions now say both, point to the
    metric's comment, and ask agents not to report NULL as zero unless the
    comment says so.
58. **The MCP server reports its version.** It answered `initialize` with an
    empty `version`; it now sends the package version.
59. **The demo view returns exact cents.** Its amounts were computed as
    `FLOOR(...) * 0.01`, a floating-point value, so an agent could read
    `1249033.5799999994`. They are now `DECIMAL(18, 2)`, built from the integer
    cents with decimal arithmetic, so every engine returns exact amounts. The
    demo's numbers are unchanged.
60. **README links work on PyPI.** Links to files in the repository are now
    absolute, so they resolve on the PyPI project page as well as on GitHub.

# v0.8.2 — drafting from dbt follows the built models

Found by running `ostrict scaffold --from-dbt` on dbt Labs' public
`jaffle_shop_duckdb` sample project, end to end, up to an agent query.

61. **The draft's columns are the built model's columns.** The scaffold took
    its columns from the dbt yml. The sample's yml documents a column the model
    no longer builds, so the draft offered agents a dimension that failed at
    query time (`Binder Error`), lint-clean, while the real column was missing.
    When `catalog.json` is there, a documented column absent from the built
    model is left out and a built column without docs is added, typed, each with
    a note; a relationship on a missing column is skipped with a note.
62. **dbt doc blocks and the newer test syntax are read.** In project-directory
    mode a `{{ doc("...") }}` description was pasted as literal Jinja; it is now
    resolved from the project's `{% docs %}` blocks, and other Jinja is dropped.
    The `arguments:` form of `relationships` and `accepted_values` tests (dbt
    1.10+) is read in that mode too; the manifest already carried it.
63. **Descriptions drop markdown tables and cut at a sentence.** A doc block
    holding a markdown table was flattened into one line and cut mid-row. Table
    rows and headings are now dropped, and a long description is cut at the end
    of a sentence, or at a word.
64. **Staging models come with a pointer to the marts.** Without `--models`, the
    sample's three staging models were drafted beside its two marts and the draft
    failed lint with seven errors. The scaffold still includes them, and now says
    which marts to pass to `--models`.
65. **A bank transfer amount is not personal data.** The `bank*` pattern flagged
    `bank_transfer_amount` for a PII check. The pattern now targets bank account
    numbers (`*bank_acc*`, `bank_no`, `bank_number`, ...).
66. **A DuckDB file is read next to the config.** A relative `database:` path was
    opened relative to the directory the server happened to start in, where
    DuckDB silently created an empty database, so every query failed with "table
    does not exist". It is now resolved next to `ostrict.yml`, as SQLite's
    already was, and a missing file is an error unless a `seed:` builds it.
67. **Coming from dbt.** `docs/FROM_DBT.md` walks through the sample project:
    build and document it in dbt, draft the view, read the notes, add the one
    rule only the business can decide (what counts as revenue), and query it
    through an agent.

# v0.8.3 — drafting from dbt packages

Found by running the dbt scaffold on five public dbt projects (dbt Labs' jaffle shop and
Fivetran's Stripe, Shopify, HubSpot and GitHub packages, all Apache 2.0) built on DuckDB, up to
running every drafted metric. `scripts/dbt_corpus.py` repeats the run.

68. **Composite and declared keys are read.** The Fivetran packages key their models with
    `dbt_utils.unique_combination_of_columns` (`source_relation` + `customer_id`), which the
    scaffold ignored. It now reads that test, and dbt's `primary_key` constraints, at model or
    column level, from the manifest and from the project's yml.
69. **No key is better than a wrong one.** Without key metadata the scaffold took the first column
    as the key, which on these packages meant `_fivetran_synced` or `is_deleted`, and on the
    repository's own example an order-lines table keyed by `order_id`. A wrong key passes lint
    and makes joins and counts wrong. The guess now accepts only `<entity>_id` (also after a
    package prefix: `shopify__customers` -> `customer_id`) or `id`; otherwise the table gets no
    key and a note, and lint asks for one.
70. **Joins are suggested for composite keys and package names.** When nothing is declared, the
    draft's header suggests joins on a parent's whole key, composite ones included, and matches
    `customer_id` to `shopify__customers`. A key column that doesn't hold what the parent is keyed
    by (`order_id` against a surrogate `orders_unique_key`) is no longer suggested. Pasting the one
    suggested join made each of the three multi-table selections lint-clean, and every drafted
    metric ran.
71. **A composite key keeps its dimensions.** Every key column was treated as join plumbing, so a
    daily table keyed by source, repository and day lost its date. Only the ID-shaped parts of a
    composite key are left out now.
72. **No sample SUM for identifiers, averages and ratios.** `order_number`, `issue_number`,
    `avg_order_value` or `discount_rate` got a `SUM` metric; adding them up means nothing. They
    stay facts.
73. **A bare `email` column is denied by default.** The default deny-list covered `customer_email`
    but not `email`. **Behaviour change:** a view that exposes a column named `email` (or `emails`)
    now fails lint; allow-list it if that is intended. The scaffold also drops a column whose
    prefixed view name (`contacts_email`) matches the deny-list.
74. **Too many models: the error names the marts.** A project over the ten-model cap now lists
    the models outside staging and intermediate to pass to `--models`.
