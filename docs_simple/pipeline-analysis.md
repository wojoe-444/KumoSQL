# Understanding a whole pipeline

[All simple guides](README.md) · [Full reference](../docs/pipeline-analysis.md)

A pipeline is a set of queries connected by the tables they read. For example, `orders` feeds `daily_sales`, which feeds `monthly_sales`. Changing `orders` can affect both summaries.

KumoSQL reads a Dataform project or a folder of SQL files and builds this dependency graph.

```sh
python -m kumosql pipeline-report path/to/project -o report.json
python -m kumosql ui --project path/to/project
```

Replace the path with your project folder. The first command writes a JSON report; the second shows the project in the app. When available, a compiled Dataform graph provides exact compiled SQL and is preferable to unresolved templates.

## Follow a change

To ask about removing a column:

```sh
python -m kumosql pipeline-report path/to/project --assess drop_column --target demo.analytics.daily_sales.total
```

Replace the target with your table and column. A direct reader can be marked `breaks`, a reader further along the chain `indirect`, and a model the analyzer cannot understand `unknown`.

**Lineage** follows where data came from. Table lineage says that `monthly_sales` reads `daily_sales`; column lineage says which input columns contribute to `monthly_sales.total`. A column used only in a filter or join has no value descendants but still changes which rows come out, so use the change assessment for the blast radius. If models depend on each other in a loop, no order exists: the report marks the order as incomplete and lists those models.

**Filters on a column.** Lineage also says which conditions limit the rows that reach a column. Say `table_a.product` is `COALESCE(x, y)` built in a CTE, the CTE is joined to the main query, and the main query has `WHERE week = EXTRACT(WEEK FROM CURRENT_DATE())`. The lineage entry for `product` lists that `WHERE` (written in `main`, reading `weeks.week`), the join condition, and any filter inside the CTE, each with the query it was written in. Each filter also says what it does to the rows: `limits_rows` removes rows, while a condition on the optional side of a `LEFT JOIN` (`matches_only`) only decides which rows pair up. The Explain lineage tab on the Query graph page shows them under each step. Filters are not columns, so they do not appear as sources, and a query with no conditions shows none. If the conditions of a model cannot be worked out, the entry says unknown instead of showing an empty list. See [Pipeline analysis](../docs/pipeline-analysis.md) for every field and for what is not listed.

**How a column is computed, and at what grain.** Each lineage entry also gives the formula and the grouping. Say `has_x` is `MAX(CASE WHEN UPPER(text) LIKE '%X%' THEN 1 END)` with `GROUP BY order_id`. Its entry shows that expression and the keys `order_id`, so you can see it is one value per order. You do not have to read the SQL. If the formula sits in a CTE, the entry shows the CTE's formula. A single aggregate over all rows shows empty keys, and a plain column shows none. When one aggregate is computed from another, or a grouped value is mixed with a row value, the inner value is listed separately with its own keys, so nothing hides that the grouping changed. Tracing a column from Python (`trace_column`) gives one step per model on the way. Each step has its formula, its keys and the `WHERE`, `JOIN ON`, `HAVING` and `QUALIFY` conditions of that model. The agent server's `trace_column` tool does not show these steps yet. The evidence is the hand-made cases in `tests/test_trace_column_logic.py`, not a benchmark. See the [full reference](../docs/pipeline-analysis.md) for every field and the limits.

**Fields inside a STRUCT.** A nested column such as `widget` can hold fields (`widget.asset.id`). When a query reads a field by name, lineage now says which field, not only the whole `widget` column. For example, `SELECT widget.asset.id AS id FROM events` traces `id` to `events.widget.asset.id`, and a change to `widget.metric.a` reaches the readers of that field, of anything inside it and of the whole `widget`, but not a reader of `widget.asset.id`. When the query reads the struct in a way that cannot be followed by name (an array subscript such as `items[OFFSET(0)].price`, a function call, or the whole struct), lineage keeps the whole column instead of guessing a field. The rows a model keeps are still tracked per whole column, so a filter on any field counts as a filter on the struct: this can over-report a change, never miss one. The evidence is the hand-made cases in `tests/test_nested_lineage.py` and the DataHub goldens in [the lineage goldens page](evals/lineage-goldens-bench.md), not a benchmark of real nested warehouses. See the [full reference](../docs/pipeline-analysis.md) for the API.

Statements that change tables also retain their inputs and outputs. A script that inserts into `first` and then `second`
lists both written tables, and a rename connects the old name to the new one. These table connections do not guarantee
that every assigned column can be traced. Nested fields of a stored STRUCT still trace to the containing column.
A partition name such as `events$__UNPARTITIONED__` uses the schema of `events` when it is available.

## Jobs and dashboards outside the project

Your repository does not hold everything. A scheduled query may build one of your source tables, and a dashboard may read one of your outputs. List them in a small file (the format is in the [agent server guide](mcp-server.md#things-outside-the-repository)) and pass it to the report:

```sh
python -m kumosql pipeline-report path/to/project --boundary boundary.yaml -o report.json
python -m kumosql pipeline-report path/to/project --boundary boundary.yaml --assess drop_column --target demo.analytics.daily_sales.total
```

The report then has an extra `boundary` section: the SQL of each outside job, read as a model that sits outside the project (what it reads, and which columns it builds from what), and, for each table, the dashboards or semantic models outside the project that read it. For example, if `daily_sales` is read by a dashboard whose SQL you listed, `daily_sales` shows that dashboard as an outside reader, and dropping `total` says whether the dashboard reads `total`. Without `--boundary` the report is exactly as before. A file with a mistake stops the command with the same message the agent server gives.

The limit: KumoSQL only knows what the file says. A dashboard you did not list is invisible, so it still never says a deletion is safe. Matches found in plain text files are guesses and are labelled that way, and files it could not read are reported as unknown, not as "no reader". Details are in the [reference](../docs/pipeline-analysis.md).

## Old scheduled jobs next to a new Dataform project

When you move old scheduled BigQuery jobs into Dataform, the new models often read the old tables through declarations. Lineage used to stop at those declarations. Now you can load the old jobs too, and lineage carries on into the job that wrote the table.

Put one SQL script per job in a folder, with a small `jobs.yaml` that names each job and its script:

```yaml
defaults:
  project: shop-legacy   # what an unqualified table name in the scripts means
  dataset: sandbox
jobs:
  - job_id: daily_orders
    script: daily_orders.sql
```

```sh
python -m kumosql pipeline-report path/to/dataform --job-sql path/to/old_jobs -o report.json
```

Each statement that writes a table becomes a step. You can also list the steps yourself, with the table each one writes. Instead of a folder you can give a job-history export (rows of query text and destination table). Many runs of the same scheduled query then count as one job.

For example, `daily_revenue` in Dataform reads the declared table `sandbox.orders_daily`. Tracing `daily_revenue` now goes into job `daily_orders` step 2, where `orders_daily.revenue` is `SUM(amount)` per day, then into step 1, and ends at the raw `orders` table. Each step of the trace names the job and the step.

KumoSQL does not guess when it is unsure. If two loaded jobs write the same table, the report lists both as a gap and lineage stops at the table. If a declared table in the shared sandbox dataset is written by no loaded job, that is a gap too. The [full reference](../docs/pipeline-analysis.md) has the manifest format and every limit.

## A query's own WITH table is not the model

A `WITH` table only exists inside the query that defines it. If model `read_secret` reads the model `t`, and a subquery further along declares its own `WITH t AS (SELECT 1 AS id) ...`, that inner `t` is a different, private table. Reading `t` outside it, or inside a `WITH t AS (SELECT * FROM t)` body, still reads the real model. KumoSQL follows this rule, so the dependency on `t` is kept and `t.secret` is not called unused just because a nested `WITH` reused the name. This tracks name scope only; it does not check that the data matches. The exact rule is in the [full reference](../docs/pipeline-analysis.md).

## Find work already done elsewhere

A table profile describes its sources, attributes, and grain. Grain means what one row represents: one sale, one customer, or one customer per day.

- An **overlap** is a table already providing the same attribute at the same grain.
- A **rollup** is a finer summary that may supply a coarser one. Daily sales might supply monthly sales by summing days.
- Two queries that read `Orders` and `orders` are not duplicates: BigQuery table names are case-sensitive. Column names and aliases are not.
- A **near-duplicate** is similar SQL worth investigating. Similar text alone does not prove interchangeable results.

A column that reads a field inside a nested record (`payload.user.id`) is described by the column and the path together. Two tables count as holding the same thing only when both read the same path of the same source column: `payload.user.id` and `payload.user.name` differ, and so do `payload.user.id` and `meta.user.id`. If a field belongs to a computed value, or to an item of an array the query unnests, the meaning stays unknown with the reason.

Where the grain is not visible in a query, KumoSQL uses a key the project declares for the model (`assertions: { uniqueKey: [...] }`) and says it was declared. You do not pass anything extra. This also works when the model selects `*` from a table whose columns are unknown, as long as the key column is not removed with `EXCEPT`. A key that a declaration states for a table the project does not build is used the same way, and is passed on only to models that keep those columns in their output. Dataform itself refuses such a key on a declaration, so KumoSQL also reports the file as invalid config. A grain worked out from the query always takes precedence over a declared one. A key built from a variable is not read, and neither is an incremental table's merge key (`uniqueKey` outside `assertions`), because nothing checks it.

Profiles and match reports include reasons and unknowns. Check whether the match supports a real replacement before changing consumers.

## One name, several meanings

People assume that a column called `revenue` means the same number in every table. Often it does not: one model sums only paid orders, another sums every order, a third sums a different column. This command lists the names that are computed differently:

```sh
python -m kumosql definition-conflicts --project path/to/project
```

For each name you get the different definitions, the tables that use each one, and what differs between them, in words such as "differ only in WHERE status = 'paid'", "differ only in a constant: 1.1 vs 1.2" or "different source columns". A column that is simply passed from one table to the next is not reported, and neither is a total of a column at a coarser level (summing `amount` per customer is still `amount`). Keys and bookkeeping columns such as `order_id` or `created_at` are skipped unless you add `--include-keys`. Add `--malloy folder` to compare the measures and dimensions of your Malloy files too, and `--json` for the full list.

The limit: it compares how the SQL is written, not the data. Two filters written differently might still keep the same rows, and a column whose meaning KumoSQL cannot follow is counted as "not compared" rather than guessed. Details are in the [reference](../docs/pipeline-analysis.md#one-name-several-definitions).

## Why missing schemas matter

`SELECT *` over an external table needs that table's column list. Without it, KumoSQL cannot reliably trace the columns. Saved catalog data can fill the gap. A live lookup in BigQuery can too, but it is off by default so that nothing reaches the network unless you ask: tick the checkbox in Settings, pass `--fetch-schema` to the pipeline report command, or set `KUMOSQL_SCHEMA_FETCH=1`. Without it, those columns simply stay unknown. The lookup covers tables the project reads but does not define, and also sources the project declares without listing their columns. When you pass `--fetch-schema`, the command prints one line saying how many tables it fetched, how many failed and why (no credentials, no access, not found, no project in the name), so a lookup that did nothing is never silent.

A `SELECT *` over such a table inside a `UNION` no longer turns the whole model unknown. Each output column is matched by position, so only the columns the starred branch may fill are marked unknown (with the sources the other branches give), and columns the star cannot reach keep their lineage. For example, in `SELECT a, b + c AS x FROM t UNION ALL SELECT * FROM mystery`, both `a` and `x` can really come from `mystery`, so both are unknown but still list `t`'s columns; in `SELECT a, b + c AS x, d FROM t UNION ALL SELECT 1, 2, * FROM mystery`, only `d` is unknown. When every branch has a star, or the star union sits in a CTE, the model's columns all stay unknown. The evidence is a handful of constructed cases in `tests/test_star_branch_lineage.py`, not a benchmark score. The log says only that a lookup ran and how many tables it answered, never their names. See the [full reference](../docs/pipeline-analysis.md) for the details.

**Views you do not define.** Your project may read a BigQuery view that lives outside it. Its columns come from tables KumoSQL cannot see. When KumoSQL knows the table is a view (from the saved BigQuery catalog, or from the lookup below) and has no definition for it, lineage stops there and says why: `opaque_view`, with the view's name. When it does not know whether the table is a view, nothing changes. With the lookup turned on (the same `--fetch-schema` switch), KumoSQL also reads each view's definition from BigQuery's free table metadata, and lineage carries on into the tables the view reads. A view you are not allowed to read is listed as a gap, for example `view p.rep.v_seg: definition not readable (permission)`. The billed `INFORMATION_SCHEMA.VIEWS` query is used only if you also pass `--fetch-views-billed`, and stays under your byte cap. See the [full reference](../docs/pipeline-analysis.md) for the details.

An unresolved Dataform template can also hide a dependency. The report marks analysis gaps; it does not silently treat them as no dependency.

For a refactor already built into two datasets, output-comparison plans progress from row counts to fingerprints to exact row comparisons. When you give the comparison a key column, each key is checked as a set of whole rows, so two rows that share a key and swap values (`(1, 10, 100), (1, 20, 200)` becoming `(1, 10, 200), (1, 20, 100)`) are reported as changed even though every column still holds the same values. Those comparisons describe the data in those builds, while static proofs reason under their stated assumptions. A load-time column that every build rewrites (such as `_loaded_at`) differs in every comparison; the summary suggests skipping it with `--ignore-column` but never skips it for you, and a second run (`--previous`) raises the suggestion from low to high confidence. See [cost and change reports](cost-and-change-reports.md) and [whole-pipeline equivalence](evals/pipeline-equivalence.md).
