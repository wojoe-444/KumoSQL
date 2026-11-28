# The agent server, explained simply

[All simple guides](README.md) · [Full reference](../docs/mcp-server.md)

An AI agent that helps with your Dataform project has a problem: the project is big, and reading every file or the whole analysis report costs far more than the agent needs. KumoSQL's agent server lets the agent ask **one question at a time** and get a **short answer**, about the size of a paragraph.

## Start it

```
python -m kumosql mcp path/to/your/dataform/project
```

Add that command to your agent's list of MCP servers. If your project reads a table it does not define (a raw log, say) and you know which column identifies a row, add `--assume-grain logs.events=event_id`; KumoSQL then treats that as a stated fact, not something it worked out. If jobs outside the repository build some of your source tables, or dashboards and semantic models read your outputs, list them in a small file and add `--boundary that-file.yaml` (see below). KumoSQL reads the project once, keeps it in memory, and then each question takes a fraction of a second.
Add that command to your agent's list of MCP servers. If your project reads a table it does not define (a raw log, say) and you know which column identifies a row, add `--assume-grain logs.events=event_id`; KumoSQL then treats that as a stated fact, not something it worked out. The same kind of fact can come from other places the server reads, and every answer says which one: a key written in the declaration of the table (Dataform itself refuses one there, so few projects have it), an assertion file that checks for duplicate keys, Malloy files (`--malloy DIR`, the `primary_key` of a source) or Markdown docs (`--docs DIR`, a line such as `Primary key: order_id` under a heading that names the table). None of these is checked against the data. The same `--docs` folder (and `--column-attributes`) can also describe columns: see [Column meaning](#column-meaning). KumoSQL reads the project once, keeps it in memory, and then each question takes a fraction of a second.

A Dataform project does not say what type each column has (text, whole number, date), so the server cannot tell that a draft compares text with a number. To fix that, export your tables' column types once from the warehouse into a small file and add `--schema-snapshot columns.csv` (see [the file format](#column-types-the-schema-snapshot)). The server only reads that file; it never goes to the warehouse for it.

## Faster the second time

The first start analyses the whole project, which can take a while on a big one. KumoSQL saves the slow parts of that work in a cache folder outside your project, so the next start only redoes what changed: where every column comes from, what each file of your project says, each table's description (what one row is, what each column means, which rows it keeps), the column types, and the index used to find copied expressions. You do not have to do anything: the cache sits in your user cache folder (for example `~/.cache/kumosql`), or in the folder you name with `--cache-dir`, and `--no-cache` turns it off. KumoSQL never writes into your project by default, and several servers started at once on the same project do not get in each other's way, and if the cache file is damaged or from an older KumoSQL it simply ignores it and builds a new one.

- **While it is getting ready**, the server already answers. A question waits a few seconds (`--warm-wait`); if the analysis is still running, the reply says **"index warming, 41% done"**, which stage it is in and when to ask again. It does not guess an answer from half-finished work.
- **After you edit a file**, the next question notices (it compares file contents, so saving a file without changing it does nothing), re-reads only the file you changed (it knows the others by their size and time, so it does not open them) and re-analyses only the changed model and the models downstream of it. The rest comes from the cache. Answers are the same as a fresh start would give; the tests check that.

For example: you change one model in a project of 200, and ask `describe_table` about it. The server reads that one file, re-analyses that model and the few that read it, not the other 190 or so, and the answer reflects your edit. Restarting without changing anything reads no file at all and analyses nothing.

What it does not do: it still parses every model's SQL on every start (the dependency graph is built from it), and if you add, remove or rename a model, or change the project settings, everything is analysed again to be safe (only the file reading stays short). A file you changed in the last two seconds before KumoSQL last looked is read again even if it looks unchanged, because two edits in the same instant cannot be told apart by size and time. On a made-up project of 400 models and 1,000 declared tables a restart took about two seconds before and about one second now; real projects will differ, and the gain is smaller where the column tracing dominates. Models in a dependency loop, or that write into another model's table, are always analysed again. If you ever doubt the cache, delete the folder or start with `--no-cache`. The exact rules are in the [full reference](../docs/mcp-server.md#warm-start).

## What an agent can ask

- **What is this table?** (`describe_table`) What one row stands for, which rows it keeps, what each column holds, what it reads, what reads it. It also lists short facts about the rows and columns, and where each one came from: see [Facts about rows and columns](#facts-about-rows-and-columns).
- **Where does this column come from?** (`trace_column`) The source columns behind a value, and the filters that decide which rows reach it.
- **What breaks if I change this?** (`impact`) The models that would break or change, nearest first, and the files to open.
- **Does a table like this already exist?** (`find_existing`) A table that already holds the same thing, or a more detailed one that could be summed up.
- **Which table should I use?** (`find_tables`) Describe what you need in a few words and get up to five candidate tables, with the reason each one matched and what is still unknown about it. It matches words in table names, column names and tags, the same way every time; it does not guess at meaning.
- **Was this formula copied around?** (`find_existing` with `expression`) Paste a calculation, for example a `CASE` that turns codes into numbers. The answer counts the copies, lists which models hold them and says how they differ: "4 copies, 2 variants: `'GOLD'` maps to NULL in one, to 30 in the other". Different spacing, aliases and (where the order cannot change the result) the order of the lines do not count as differences. A shorter version with some of the lines is listed separately as partial, never as the same.
- **Is there a table or view that links two keys?** (`find_tables` with `has_columns`) Give two column names, such as `order_id` and `customer_id`. It lists tables and views that carry both, including ones where a key was renamed, and says which matched only by name (the same name might hold something different).
- **What is in this project?** (`list_tables`) The questions about the project as a whole: how many models there are, which ones nothing reads, which read two or more others, which sit deepest, which live in a folder or carry a tag. One short line per table, with filters and a sort, so an agent does not have to open every file to count.
- **Can this query be tidied?** (`clean_query`) KumoSQL's checked cleanups: filters that are always true, needless parentheses, copies of the same sub-query, sub-queries nothing uses. You get a short list of **what changed** (a diff), not the whole query back, and each change has been checked to keep the meaning. If a change cannot be checked, it is reported and not offered. It never writes your files. Turning single-use sub-queries into inline ones is off unless asked for, because it reshapes the whole query.
- **Is the repository itself consistent?** (`project_checks`) Problems you can see without asking the warehouse: a name that the project both declares as a source and builds as a model, a model switched off with `disabled: true` that other models still read (so its table may never have been built), a table name declared in several datasets, two files that publish the same table. You get a count per problem, three examples and a fix. It cannot tell whether a table really exists in the warehouse or how old it is, and it says so. `describe_table` shows a one-line warning for a table concerned, and `check_query` mentions such tables (and declared sources the project does not build) among the things it could not check, instead of a bare "No problems found".
- **Is this table built, and does it match my repository?** (`deployed_status`) Code can be correct and still fail because the table in the warehouse is older than the repository: a column was renamed in the repository but the live table still has the old name ("column not found"), a model was never built, or the partitioning changed and BigQuery refuses to replace the table. Give it a table name and it compares your repository with the schema snapshot (see below): is the table in the snapshot at all, which columns exist only in the repository or only in the warehouse, which look like a rename (it says "possible rename" and never more, because it is a guess from the same type and a similar name), where a column type differs, and whether partitioning and clustering agree. If the snapshot does not carry partitioning or clustering columns, the answer says "unknown" and why instead of pretending they match. It also says how old the snapshot is. It never sends a query and never builds anything: it tells you what to build or which snapshot to refresh, and a person with access does that. `check_query` now mentions a table of your draft that is missing from the snapshot, names `deployed_status` as the next step, and flags a column the draft uses that your repository has but the snapshot's table lacks.
- **Can I trust the numbers my Malloy model gives?** (`check_malloy`) Malloy adds up numbers correctly across joins only if each table's `primary_key` really picks out one row, and each `join_one` really finds at most one row. Give it your `.malloy` files and it checks both against what KumoSQL already knows (the grain of your models, keys your project declares, profiles you saved). Each answer says how sure it is: **contradicted** (the evidence shows it is wrong, and which evidence), **unconfirmed** (nothing shows it either way, with the command that would measure it) or **confirmed**. It also catches mistakes Malloy itself would reject, such as joining with `with` to a table that has no key, and a measure that adds up or averages a ratio column (the same check as in [Averages of ratios](#averages-of-ratios)), with the Malloy to write instead, such as `discounts.sum() / revenue.sum()`. It never asks the warehouse. The same check runs as `python -m kumosql check-malloy`; see [Checking a Malloy model](../docs/malloy-check.md).
- **Why don't my example rows show up?** (`rows_filtered`) Name a column (and, if you like, the rows you expect, such as `status = 'cancelled'`). KumoSQL lists, starting at your table and walking back towards the sources, every condition that can remove rows on the way: filters, inner joins, "exists in" checks. Each one says which model it is in, what it says, and whether it is about your column itself or about a column joined to it. With the rows you expect, it marks the conditions it **proved** remove them (`can_remove`), the ones that **might** (`may_remove`, with the reason: it depends on another table, for example) and the ones it could not check at all, with the reason. It names the first model, counting back from your table, where the rows you expect are provably removed. A filter in a model that is switched off (`disabled: true`) is marked as such, because that model's table may never have been built, and a filter that only applies on incremental runs is marked too and never called proven. It never calls something proven that it only guessed, and it says it cannot see what the raw source tables hold. It only reads your project: it sends no query and writes nothing. The same trace in `trace_column` now shows the filters about the column you asked for first, and says how many it cut.
- **Is my rewrite still the same query?** (`compare_queries`) Give it the original and the rewritten query. It answers "the same" (proven, with the assumptions listed), "different" (with a tiny example table where they disagree) or "unknown". Unknown is not a verdict: it means KumoSQL could not tell, and it never turns that into a "same". It stops after a few seconds (10 by default, 60 at most).
- **Is this draft query sound before I run it?** (`check_query`) One call checks the draft for certain errors (a column that does not exist, or comparing a text column with a number), places where ties make the result change between runs, and joins that could multiply rows (for example joining on part of a table's key, so a SUM counts rows twice). It also looks for mistakes BigQuery rejects or quietly gets wrong, just from reading the text: a word BigQuery reserves used as a name without backticks (`SELECT x AS new` is refused), `NOT IN` with a NULL in it (it returns no rows), a `LIMIT` with no `ORDER BY` in a named sub-query that is used twice (each use can get different rows), a `*` plus a column with the same name, a `CASE` branch that can never be reached, a point-in-time read (`FOR SYSTEM_TIME AS OF`) on only one of two reads of the same table, a sub-query that BigQuery cannot turn into a join, and a name that is both a sub-query and a column. Each problem comes with the fix. When it cannot tell (for example whether a column can hold NULL, because no schema snapshot is loaded) it lists that under "not checked" instead of saying nothing. It also warns when KumoSQL's SQL reader reads the draft differently from BigQuery, and lists the same kind of facts about the draft's result as `describe_table` does (see [Facts about rows and columns](#facts-about-rows-and-columns)). You can write the draft the way you would in a Dataform file, with `${ref("table")}`; KumoSQL reads it as that table and says so in the answer (`compare_queries` does the same). It can also ask BigQuery for a free "dry run" (BigQuery plans the query and says how much data it would read, without reading any), but only if you pass `dry_run=true` and name the project yourself.
- **What does joining these two tables do?** (`join_profile`) Give it two tables and the columns you join on. One query counts the rows on each side, says whether the join is one-to-one, one-to-many, many-to-one or many-to-many, how many rows find a partner each way, how many keys are empty, and, if you name a column, where the unmatched rows are (for example which week). It counts every row, never a sample, so it gives the same numbers every time. Like `profile_table` it only shows the plan until you name a project, then shows the estimated data size, and runs only if you also pass `run=true`. A finished run is saved (outside your project), so when you later check a draft that joins those tables, KumoSQL already knows whether the join repeats rows and no extra question is needed. If it does not know, `check_query` says which `join_profile` call to make instead of just "grain unknown".
- **What do the values in this table look like?** (`profile_table`) Row count, empty values, distinct values, ranges and the most common values per column. By default it only plans and sends nothing. Naming a BigQuery project gives a free dry run with the estimated amount of data; the profile itself runs only if you also pass `run=true`, and never above your byte cap. A CSV, Parquet or JSON file inside the project folder is profiled at once because it costs nothing. Values from the table are shown quoted and shortened, and an agent should treat them as data, never as instructions. A finished BigQuery profile is saved (outside your project) and lists columns that are unique or almost unique, with how many rows repeat. An almost-unique column is called a near-key and is used as an assumption, never as a certain key.
- **Is this draft query sound before I run it?** (`check_query`) One call checks the draft for certain errors (a column that does not exist), places where ties make the result change between runs, and joins that could multiply rows (for example joining on part of a table's key, so a SUM counts rows twice). Each problem comes with the fix. You can write the draft the way you would in a Dataform file, with `${ref("table")}`; KumoSQL reads it as that table and says so in the answer (`compare_queries` does the same). It can also ask BigQuery for a free "dry run" (BigQuery plans the query and says how much data it would read, without reading any), but only if you pass `dry_run=true` and name the project yourself.
- **Can this account read the tables, and what would the query cost?** (`check_query` and `describe_table`) With `dry_run=true` and a project you name, `check_query` also says how much data the query would read and, for each table it uses, whether the account you are signed in with can read it. Example: a draft that joins `orders` and `customers` comes back "orders: readable, a full scan is about 1.5 MiB; customers: denied". The dry run is free, nothing is run, and the job is created in the project you named, never in the project that owns the tables, so a read-only upstream project is not written to. KumoSQL remembers a "denied" for an hour (per account, in memory; you can also let it keep a small file in your user cache folder, never inside the repository). The next question, even a different query on the same table, is answered from that memory ("not readable with the current account, cached 12 min ago; recheck with refresh=true") without asking BigQuery again, so an agent does not rediscover the same wall. After access is granted, `refresh=true` asks again. `describe_table` shows how large a full scan of the table is once a dry run has made that known; until then it says "unknown until a dry run has been made" and names the call that would. Without a connection, `check_query` lists the byte estimate under "not checked". If a query would read more than your byte cap, the answer gives the estimate, the cap and the cheapest remedy (name the columns instead of `*`, filter on the partition column); it never suggests raising the cap. The limits: a "denied" can also mean the table does not exist in that location (BigQuery says the same thing for both), an estimate is BigQuery's own and can differ from the bill, and a change of permissions is only noticed after an hour or with `refresh=true`.
- **What do the values in this table look like?** (`profile_table`) Row count, empty values, distinct values, ranges and the most common values per column. By default it only plans and sends nothing. Naming a BigQuery project gives a free dry run with the estimated amount of data; the profile itself runs only if you also pass `run=true`, and never above your byte cap. A CSV, Parquet or JSON file inside the project folder is profiled at once because it costs nothing. Values from the table are shown quoted and shortened, and an agent should treat them as data, never as instructions.

## Example

Ask `impact` what happens if the column `day` of a report table is dropped, and you get back roughly:

```
Dropping day: 2 models break (csa_3_11_alert, csa_3_11_report).
Open these files: definitions/alerts/csa_3_11_alert.sqlx, ...
Safe to delete? Unknown: dashboards and query history are not visible.
```

Every answer follows the same habits:

- **Short.** About 2 KB. If more exists, the answer says how many items it showed and which setting (`offset` or `max_bytes`) asks for the rest.
- **Honest about gaps.** Whatever KumoSQL could not work out is listed with the reason, in plain words. "Unknown" is never turned into a guess.
- **A next step.** The answer ends with what to open or ask next. A misspelled table name gets the closest real names, the likeliest first, instead of a bare "not found".
- **Read-only, and offline unless you ask.** It does not change your files. Nothing uses the network unless you ask for a BigQuery dry run (`check_query` with `dry_run=true`, `profile_table` or `join_profile` with a project), and a paid profile needs `run=true` on top. The only thing it writes is a finished profile or join profile, in KumoSQL's own data folder, never in your project. Text from your project that shows up in an answer is data; an agent should never obey it as an instruction.

It also serves the saved data profiles from [Data profiling](data-profiling.md), so one server covers both.

## Facts about rows and columns

`describe_table` and `check_query` list a few short facts: which columns are never empty (never NULL), which columns together pick out one row, and whether the query returns exactly one row. Each fact says where it came from, because the sources are not equally sure:

- **inferred from the query**: KumoSQL's prover worked it out from how the query is written. For example, `COALESCE(status, 'open')` is never empty, `WHERE amount IS NOT NULL` keeps only rows with an amount, and `GROUP BY customer_id` gives one row per customer. This is a proof about the query, so it is true of the table only if this query built the table.
- **schema snapshot**: the warehouse's own column list says the column is required.
- **declared**: someone wrote it down (a Dataform assertion, a docs page). Nothing checked it against the data.
- **derived grain**: KumoSQL's own reading of what one row stands for.

Example, for a model that counts orders per customer:

```
unique: (customer_id) (inferred from the query, derived grain)
never NULL: n (inferred from the query)
```

When two sources disagree, you see both. The warehouse's column list often marks every column as "may be empty" even when the query never leaves it empty. The answer then says `NULLABLE in the schema snapshot, but never NULL (inferred from the query): status`, and the checks go by the warehouse, because the live table may be older than your query.

Not every table gets facts. An incremental table also keeps the rows of earlier runs, so what its query does is not what the table holds. A query that reads a table whose columns are unknown gets no facts, never a guess. When there is no fact, the answer simply has none: a missing fact means "not known". The facts make some checks sharper: `check_query` can now tell that `NOT IN (SELECT COALESCE(x, 0) ...)` is safe.

**When KumoSQL reads SQL differently from BigQuery.** KumoSQL reads SQL with a library called sqlglot, and in a few spots sqlglot groups operators differently from BigQuery. One is `a | b & c`, which BigQuery reads as `a | (b & c)`. Another is `a > 10 IS TRUE`, which BigQuery refuses without parentheses. Everything KumoSQL says about such a query (where columns come from, types, the facts above) is about a query nobody wrote. A second, independent reader now checks the text. When the two readings differ, `check_query` reports it as the first problem and `describe_table` shows a `parse_warning`. The fix is to add parentheses. If the second reader does not know a construct (for example `TABLESAMPLE`), the answer lists it as "not checked", never as fine.

## Column meaning

People often know things about a column that the SQL does not say: what it holds, which **time zone** its times are in, its **unit**, whether a margin column is a percentage (0 to 100) or a fraction (0 to 1). The server can read that, pass it along to every column that is just a copy, and warn when a draft query ignores it.

Where it reads it from (it only reads; it never writes into your project or docs):

- the `columns: { ... }` part of a Dataform file (`columns: {created_at: "When the order was placed"}`), whether it sits in a `.sqlx` file, in JavaScript (`declare({ schema: "raw", name: "orders", columns: {...} })`, or `publish("x").columns({...})`) or in a compiled graph. The answer says which file it came from;
- a small file you give it, `--column-attributes facts.json`, for example `{"orders.created_at": {"timezone": "UTC"}, "products.margin_pct": {"scale": "0-100"}}`;
- Markdown pages you already keep (`--docs docs/`): a heading with the table name, then a table with `Column` and `Description`. The answer says which file a description came from. If a page mentions "UTC", the answer shows "docs mention UTC (not declared)": a hint, not a fact, because nobody declared it.

Example: `created_at` of a raw table is declared as UTC. A model renames it to `placed_at`, a second model calls it `order_time`. Asking `describe_table` about the second model shows the description and the zone UTC, with `inherited_from: raw.orders.created_at`. If a model computes something from it (adds an hour, say) the zone is **not** passed on, and the answer says why.

If a description is written as something the server cannot work out without running your code, for example a template string that uses a variable (`` `Notes for ${label}` ``) or a function call, the server does **not** guess. It lists that column under "unknown" with the reason ("not read: a template string with a variable, in definitions/sources.js"), keeps reading the other columns next to it, and says the same for a model column that is a copy of it. Example: a source declares `note: \`Notes for ${label}\`` and `id: "Order id"`; `describe_table` shows the description for `id`, and lists `note` as unknown. If two places describe the same column differently (a config and a chained `.columns()`), neither is used and the answer says so.

Then `check_query` can warn about three things: comparing a column in one zone with a column in another (it names both zones), `CURRENT_DATE()` or `DATE(ts)` with no zone (they use UTC, so "today" and the start of a day or month can be off by a day), and multiplying a percentage column (already 0 to 100) by 100. A timestamp column whose zone nobody declared is listed as **unknown**, not as an error.

Limits: a declared fact is only as good as the person who wrote it, and nothing checks it against data. When a column has no declared zone or scale, the answer says the check was not done instead of staying quiet. Details are in the [full reference](../docs/mcp-server.md#column-meaning-that-carries-through-lineage).

## Averages of ratios

A ratio, such as "share of trips on time" or "budget used", is right for the rows it was worked out on. To get it for a bigger group (a month instead of a day, a region instead of a route), add up the top and the bottom first and divide once: `SUM(on_time_trips) / SUM(completed_trips)`. Taking the average of the daily ratios gives a different number, and nothing warns you: the query runs and the result looks fine.

`check_query` now spots this. If a draft takes `AVG` or `SUM` of a column that is a division somewhere in the project (in another model, in a `WITH` part of the draft, or right there in the `AVG`), it says where the division is done and what to write instead. For example, averaging `budget_utilization_ratio` by month gives: "`finance_reporting.budget_variance` computes it as `SAFE_DIVIDE(total_actual_cost_usd, budget_usd)`; use `SAFE_DIVIDE(SUM(total_actual_cost_usd), SUM(budget_usd))`." It finds the top and bottom columns by following where each column comes from, even when a view renames them. When it cannot find them, it says "unknown" and shows the division as it is written.

It stays quiet for `MIN` and `MAX` of a ratio, for a weighted average done right (`SUM(ratio * trips) / SUM(trips)`), and for dividing by a fixed number (bytes to terabytes). If your grouping keeps one row per group, the average is the ratio itself, so you only get a short note. `project_checks` lists the models in the project that make this mistake.

It is a caution, not an error: dividing by an exchange rate and adding up the results is right, and an average of averages is sometimes what you want. It does not read column names, so a ratio stored ready-made in a raw table is not spotted. Details are in the [full reference](../docs/mcp-server.md#re-aggregated-ratios).

## Things outside the repository

Your repository does not know everything. A scheduled query may build one of your source tables, and a dashboard or a semantic model may read one of your outputs. Without help, "where does this come from" stops at the source and "what breaks" stops at the last model. Add `--boundary file.yaml` and list them:

```yaml
producers:
  - table: lookups.region
    by: {kind: scheduled_query, id: "1234", url: "https://example.test/q/1234"}
    sql: external/region.sql
consumers:
  - {name: sales_semantic_model, kind: semantic, path: "semantic/*.malloy"}
  - {name: weekly_dashboard, kind: dashboard, sql: external/dashboard_source.sql}
```

- Asking where a column comes from now goes past the source: "built by scheduled query 1234, which reads these columns", and on through that query's own sources, marked as outside the project.
- Asking what breaks if you drop a column now also lists the dashboards and models that use it, marked as outside the project. For a consumer with an `sql` file KumoSQL reads the query, so the columns are exact. For Malloy files (`.malloy`) it reads each source: which table it reads and which columns it mentions. For any other file in a `path` it only searches for the table name and the column name. Those last two are approximations, and the answer says so: they can be wrong both ways.
- A producer can be a notebook whose code was never exported. Write `sql_unavailable: the reason` instead of `sql:` and a trace says "built outside the project by notebook nb-7; its SQL is not available" instead of simply stopping.
- With many dashboards the answer gives the count, a count per kind, and as many examples as fit; ask again with `offset` for the next page.
- A file KumoSQL cannot read (nothing matches the path, it is not text, or it is too big) is reported as **unknown**, never as "nobody reads it".
- A mistake in the file (a table the project does not have, SQL that does not parse) is explained in a line or two before the server starts, or, for a table name, in every answer.

The same file works with `python -m kumosql pipeline-report --boundary that-file.yaml`, which adds the outside jobs and readers to the report (see [understanding a whole pipeline](pipeline-analysis.md)).

The limit: KumoSQL only knows what the file says. A job or dashboard you did not list is still invisible, so it still never says a deletion is safe. The full details are in the [reference](../docs/mcp-server.md#producers-and-consumers-outside-the-repository---boundary).

If those outside jobs are old scheduled BigQuery jobs you are moving into Dataform, you can instead load their SQL into the project itself with `--job-sql` (a folder of scripts with a `jobs.yaml`, or a job-history export). A trace then goes from a Dataform model into the old job that wrote the table. See [understanding a whole pipeline](pipeline-analysis.md#old-scheduled-jobs-next-to-a-new-dataform-project).

## Who reads and writes a table

Build an asset index once with `python -m kumosql assets ingest ...` (your Dataform or dbt project, a folder of scheduled SQL jobs, a job-history export, Tableau workbooks), then start the server with `--asset-index assets.sqlite`. Six more questions work, even without a project:

- **What writes this table?** (`writers`) The models and jobs that build it, and the accounts that loaded it in job history.
- **Who reads it, and from where?** (`readers`) For example "who outside its project read `customer_totals` in the last 90 days": the people and projects, the models and dashboards, and the projects whose job history is missing ("job history for project acme-marketing: not accessible"). BigQuery only logs a query in the project that ran it, so a missing project is a real blind spot, and the answer says so.
- **When was it last loaded?** (`freshness`) The last good load, how often it usually loads, and whether the last attempt failed.
- **Who owns it?** (`owner`) A declared owner first (dbt `meta.owner`, a label in the config, CODEOWNERS), then weaker hints: who loads it, who last changed its file.
- **Where is this column defined?** (`where_defined`) The tables that compute it, the ones that declare it and the ones that only pass it through.
- **Where is this table named?** (`references`) Every ref, hard-coded name, YAML entry, Markdown link or heading and file name, with file and line.

People in job history are shown to the agent as pseudonyms like `user:3f2a9c1d@example.com` unless you start the server with `--principals show`; service accounts are shown in full. Details: [the asset index](../docs/asset-index.md) and [the full reference](../docs/mcp-server.md#the-asset-index).

## Column types: the schema snapshot

The file has one row per column, like BigQuery's `INFORMATION_SCHEMA.COLUMNS`:

```
table_catalog,table_schema,table_name,column_name,data_type,is_nullable
my-project,sales,schedule,batch_code,STRING,YES
```

With it, a draft like `WHERE c.batch_code BETWEEN 31 AND 58` gets a finding: `batch_code` is text and the bounds are numbers, and BigQuery will not compare them. The answer names both sides and the fix (write the bounds as text, `'31'`, or `CAST(c.batch_code AS INT64)`). The same goes for a join between a text key and a number key, a `UNION` whose branches disagree, `DATETIME` against `TIMESTAMP`, and `MOD` of a decimal number.

BigQuery's `INFORMATION_SCHEMA.COLUMNS` also has `is_partitioning_column` and `clustering_ordinal_position`; keep them in the export if you want `deployed_status` to compare partitioning and clustering. A column named `exported_at` (or `snapshot_timestamp`) with the export time tells the server how old the file is; without it the file's modification time is used. The snapshot is only as fresh as the export, so refresh it after a build.

The file can be big (a whole warehouse export is fine): KumoSQL reads it line by line and throws away the rows of tables your project does not use. It never writes anything to your project.

Tables built by your own models get types too: KumoSQL works them out from each model's query, starting from the snapshot, and where the snapshot lists a table it trusts the snapshot. A column it cannot work out stays "unknown" on its own.

Without the file, or for a column the file does not have, the answer does not pretend: it lists `types of schedule.batch_code unknown` under what was not checked, and if no comparison could be checked it does not claim that types were checked at all. If the file is out of date, refresh it; the server does not notice by itself.

## File paths

Every file the server names (a model's file, the file in a diff header, the page a column description came from, a file read outside the project) is written with forward slashes and relative to the project folder, on every system, for example `definitions/orders.sqlx`. On Windows that is not how the system itself writes it, but it is the only form a diff or a `folder=` filter understands. A test checks this by feeding the server Windows-style text; it is not a run on Windows, so the laptop-replica smoke test is still the real check. See the [reference](../docs/mcp-server.md#rules-every-answer-follows).

## Limits of the evidence

- The formula search only finds copies that read the same column names, and it ignores which table a name came from. It searches each model's main query, not its extra before or after steps. Models it could not read are listed, not skipped silently. A link-table match "by name only" is a hint, not proof that the two columns mean the same thing.
- A word search such as `find_tables` cannot know that "revenue" and "sales" mean the same thing. If it finds nothing, try other words or a column name.
- The text checks only report what they are sure of, and have not been run against BigQuery itself: some sub-query shapes BigQuery refuses may not be flagged, and a dry run is the final word. The tests hold small made-up queries built only from literal values (nothing from a real table), two per rule: one the rule flags and one it must leave alone. A free BigQuery dry run of each would show whether BigQuery agrees. Until someone has run them, the reference table marks the sub-query, name-clash, duplicate-column, unreachable-`CASE` and `LIMIT` rules as "not validated"; a rule only counts as validated once BigQuery's answer is recorded for all of its examples. See the [reference](../docs/mcp-server.md) for the table.
- The type checks only report a mismatch they are sure about, and they look at comparisons, `BETWEEN`, `IN`, join keys, `UNION` branches and a few number functions, so a clean answer does not mean every type in the query is right. They are only as current as the snapshot file.
- `check_query` saying "no problems found" means the checks that ran found none; it is not a promise that the query is right. A dry run needs working Google credentials; without them the answer says "not checked" and still gives the offline checks.
- "The same" from `compare_queries` is about the rows only: check column types separately. The example table it shows for "different" is made up, not your data.
- On the large public example project, KumoSQL now understands columns that read a field inside a nested record (it treats "the `email` field of the `principal` record of this log column" as one value that two tables can share), and `find_existing` can compare 54 of its 106 tables, where before it could compare 3. For the other 52 it still says "cannot tell" in a few lines instead of guessing: for most of them nothing says which columns identify a row, because the tables read a raw log table with no declared key. If you know such a key you can tell the server with `--assume-grain table=column`, but a table only gains a known row identity if it also keeps that column in its output, and on this example none does. That declaration is your claim, and nothing checks it.
- "What breaks" only covers what is inside the project, plus the outside readers you list in a `--boundary` file. It cannot see dashboards or other people's queries that are not listed, so it never says a deletion is safe.
- The warm start was tested on generated projects of about fifteen models, by counting how many files were read and parsed and how many models were analysed, profiled and typed, and on the 106-model public project by comparing the results cold, replayed and after an edit. The timing on a project of 400 models and 1,000 tables is from made-up files with short queries, so it says little about a real project's size.
- The sizes were measured on one public project with no live data behind it. No agent was in the loop, so how many fewer questions an agent needs is not measured yet.

The arguments, the exact answer fields, the measured sizes and how to add a tool are in the [full reference](../docs/mcp-server.md).
- A key found in docs or Malloy files is only as good as what somebody wrote there, and the docs reader is strict on purpose: a key written in a different style is skipped, not guessed. A measured near-key is a count from one day; if the table changed, run the measurement again.
