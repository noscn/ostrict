# Coming from dbt

You already have dbt models, tests and descriptions. You don't need to write a semantic view
from scratch: `ostrict scaffold --from-dbt` drafts one from your project's metadata, without
touching the warehouse. What it can't draft is your business rules, and this guide shows where
those go.

The walkthrough uses dbt Labs' public sample project,
[jaffle_shop_duckdb](https://github.com/dbt-labs/jaffle_shop_duckdb) (Apache 2.0), because it runs
on DuckDB with nothing to set up. Every output below is what these commands printed. The same steps
work on any dbt project and warehouse.

## 1. Build the dbt project and its docs

```bash
git clone https://github.com/dbt-labs/jaffle_shop_duckdb
cd jaffle_shop_duckdb
pip install dbt-core dbt-duckdb "ostrict[duckdb,mcp]"
dbt build --profiles-dir .
dbt docs generate --profiles-dir .
```

`dbt docs generate` writes `target/catalog.json`, the list of columns your models really have, with
their types. ostrict reads it next to `target/manifest.json`. Without it, the draft only knows what
your yml files say, and yml files drift.

## 2. Draft the view from your marts

```bash
ostrict scaffold --from-dbt target/manifest.json --models customers,orders \
    --dialect duckdb -o jaffle_shop.yml
```

Pick the models people ask questions about (usually your marts), not the staging layer. If you
leave `--models` out and staging models come along, the scaffold says so and suggests the list.

What it reads from dbt:

| dbt | becomes |
|---|---|
| `unique` test | the table's primary key |
| `relationships` test | a join between the two tables |
| `accepted_values` test | the dimension's `Values:` list, so agents can filter on exact values |
| model and column descriptions, `{{ doc() }}` blocks | comments the agent reads |
| `catalog.json` | column types, and the real column list |
| `meta: {semantic: {kind: fact\|dimension\|skip}}` | your decision, kept when you scaffold again |

## 3. Read the notes

The scaffold prints everything a person should check, and repeats it at the top of the file:

```text
note: 20 column type(s) read from catalog.json (dbt docs generate)
note: table customers: column(s) total_order_amount are documented in dbt but not in the built model (catalog.json); left out — fix or remove them in the dbt yml
note: table customers: column(s) customer_lifetime_value are in the built model but have no dbt docs; drafted from catalog.json — add descriptions
note: TODO(PII-check) table customers: first_name, last_name look like personal data; confirm exposure is allowed or add them to security_deny
note: confirm each table's 'One row per ...' grain wording — it was guessed from the name
```

The second and third notes are a real drift in the sample project: its yml documents a column called
`total_order_amount`, but the model builds `customer_lifetime_value`. The draft follows the built
model, so it never offers an agent a column that doesn't exist. Fixing the yml in dbt is the right
place to do it.

## 4. Lint it

```bash
ostrict lint jaffle_shop.yml
```

```text
view 'jaffle_shop': 0 error(s), 2 warning(s)
WARN   SV-R6.7   WARN_MISSING_VALUES [dimension first_name]: ...
WARN   SV-R6.7   WARN_MISSING_VALUES [dimension last_name]: ...
```

No errors: the draft is usable as it is. The warnings ask for value lists on two free-text columns,
which you don't want for names anyway.

## 5. Write down the rules only you can decide

The draft's metrics are mechanical: `sum_amount`, `sum_coupon_amount`, `orders_count`. They're
correct, but none of them is *revenue*, because what counts as revenue is a business decision. Does
it include orders that were returned? Orders still being returned? dbt doesn't know, and neither does
ostrict.

Say your finance team decides that revenue excludes returns. Add it to `metrics:` in
`jaffle_shop.yml`:

```yaml
metrics:
  orders.revenue:
    expr: SUM(CASE WHEN status NOT IN ('returned', 'return_pending') THEN amount END)
    synonyms: [sales, net revenue]
    comment: 'Order amount in AUD, excluding orders that were returned or are being returned. Population: all orders except returns. Additivity: additive.'
```

The `comment` is what an agent reads to choose the metric, so say what's in and what's out. Lint it
again (still 0 errors), and commit the file next to your dbt project so changes are reviewed like
any other change.

If you'd rather keep the rule in dbt, build it into a model (say, an `orders` mart with a
`is_revenue` flag, or a `revenue_orders` model) and point the view at that. Either way, the rule is
written down once.

## 6. Check an answer, then connect an agent

Compile the question to see exactly what will run:

```bash
ostrict compile jaffle_shop.yml --dialect duckdb -m revenue -d order_date__month
```

Then point the MCP server at the view and the database. `ostrict.yml`:

```yaml
views: jaffle_shop.yml
connector:
  type: duckdb
  database: jaffle_shop.duckdb
```

```bash
claude mcp add jaffle -e OSTRICT_CONFIG=$PWD/ostrict.yml -- ostrict-mcp
```

Asked for revenue by month, the agent gets 424, 400, 622 and 139 for January to April 2018, the
same as `SUM(amount)` over non-returned orders written by hand. Asked for a customer-level metric
broken down by order month, which would count customers once per order, it gets a refusal and a hint
instead of a number.

For your own warehouse, swap the connector for yours (see [Engines](REFERENCE.md) in the reference)
and use a read-only account.

## Projects without relationships tests

Many dbt packages (Fivetran's, for example) test their keys but declare no `relationships`
tests. The scaffold still reads the keys, composite ones included, but it won't join tables on
its own: each table comes out alone, and lint refuses the view until they connect. The draft's
header suggests the joins it found by matching key names, for example

```yaml
#     - name: shopify__orders_to_shopify__customers
#       from: shopify__orders (source_relation, customer_id)
#       to: shopify__customers (source_relation, customer_id)
```

Check that each one is right, then paste it under `relationships:`. Pick marts that actually join:
a view whose tables don't connect refuses every metric, and lint tells you which ones to split out.
`scripts/dbt_corpus.py` runs this whole path on a few public packages.

## What the scaffold can't do for you

- **Choose the rules.** Which rows count, which date a number is booked on, which currency or rate
  it uses. Step 5 is yours.
- **Name things the way your business does.** Rename `sum_amount` to what people actually ask for,
  or add `synonyms:`.
- **Fix your dbt docs.** It tells you where they disagree with the built models; the fix belongs in
  dbt.

When you change your dbt models, run the scaffold again into a new file and compare. Decisions you
pin in dbt with `meta: {semantic: ...}` survive a regeneration; rules you wrote in the view are in
your own file and aren't touched.
