# Asset index (`python -m kumosql assets`)

A local index of the data assets around a project: who writes and who reads each table, when it was last loaded, who owns it, which tables compute a column, and every place a table is named in code, docs, YAML and Markdown. It lives in **one SQLite file** on your machine, is built from local files only, and is refreshed when you ask. Each question is **one bounded answer** (about 2 KB) that says what it could not see.

It answers in one call questions that otherwise take a morning of grepping and asking around, for example: *who outside its project read `sales.customer_totals` in the last 90 days?* The answer names the principals and projects from job history, the models, job files and workbooks that read the table in code, and the gaps, such as "job history for project `acme-marketing`: not accessible: 403 access denied".

## Example

```
python -m kumosql assets ingest dataform ./my-dataform-project
python -m kumosql assets ingest jobs jobs-acme-core.jsonl --covers acme-core --covers acme-bi --unavailable "acme-marketing=403 access denied"
python -m kumosql assets ingest workbooks ./tableau
python -m kumosql assets readers customer_totals --since 90d --outside-project
```

prints (shortened):

```json
{
  "answer": "acme-core.sales.customer_totals: read since 2026-08-30 by 2 principal(s) in 1 project(s) outside acme-core in job history (4 jobs); 0 reader(s) in code outside acme-core",
  "readers": [
    {"principal": "ana@acme.example", "project": "acme-bi", "jobs": 3, "first": "2026-10-01T10:00:00Z", "last": "2026-11-25T10:00:00Z", "confidence": "high"},
    {"principal": "dave@acme.example", "project": "acme-bi", "jobs": 1, "first": "2026-11-26T09:00:00Z", "last": "2026-11-26T09:00:00Z", "confidence": "medium"}
  ],
  "by_project": [{"project": "acme-bi", "readers": 2, "jobs": 4}],
  "unknown": [
    {"what": "job history for project acme-marketing", "reason": "not accessible: 403 access denied"},
    {"what": "job history for project acme-analytics", "reason": "not ingested: reads run in acme-analytics are not seen"},
    {"what": "reads run in other projects", "reason": "a query is logged in the project that runs it, so a read run from a project whose job history is not in the index is not seen"}
  ],
  "next": ["writers(table='acme-core.sales.customer_totals') for what builds it; references(name=...) for where it is named in code and docs."]
}
```

`confidence` is `high` where the warehouse listed the table the job read, `medium` where the table was read from the job's query text. `acme-analytics` is named because a workbook reads tables there and no job history for it was ingested. Through the agent server the same answer shows people as pseudonyms (below).

## What it reads

| Source | Command | What becomes of it |
| --- | --- | --- |
| Dataform project (or `dataform compile --json` output, or a folder of `.sql` models) | `ingest dataform PATH [--source-schema FILE]` | Each model writes its table (declared); its `${ref()}`s and `dependencies` are declared reads; the tables its SQL reads and its scripts write are parsed reads and writes. Model output columns with their lineage (computed, renamed, passed through), declared source columns, `columns` descriptions. An owner from the config's `labels` (`owner`, `team`, `data_owner`, `maintainer`, `steward`, also under `bigquery: { labels }`) |
| dbt project | `ingest dbt PATH [--manifest FILE] [--project P --dataset D]` | `target/manifest.json` when present: models, seeds, snapshots and sources with their exact relation names, `depends_on`, columns, `meta.owner` / `config.meta.owner` / group owner, exposures as readers. Without a manifest: the `.sql` files' `ref()`, `source()` and `config(alias=, schema=, database=)` and the YAML schema files, with relation names worked out from dbt's defaults (marked `medium` confidence, and said in the gaps) |
| Folder of scheduled-job SQL | `ingest sql-jobs FOLDER [--manifest jobs.yml] [--project P] [--dataset D]` | Each `.sql` file is a job: the tables its statements create, insert into, merge into or update are parsed writes, the tables it reads are parsed reads. A manifest (`jobs.yml`, `jobs.yaml` or `jobs.json` in the folder, or `--manifest`) gives each file's `destination` (a scheduled query's destination setting lives outside its SQL: a declared write), `project`, `dataset`, `owner`, `schedule`, `name` and `disabled`. The `jobs.yaml` that `--job-sql` reads ([pipeline analysis](pipeline-analysis.md#scheduled-jobs-loaded-beside-the-project)) works as it is: `script` is the file, `job_id` the name, `defaults` gives `project` and `dataset` to every job, and its `steps` are read from the SQL. A file that writes nothing and has no destination is a gap, not a guess |
| Warehouse job history | `ingest jobs FILE... [--covers P] [--unavailable P=REASON] [--project P]` | One row per job (deduplicated by project and job id): time, project, principal, statement and job type, destination, failed or not, a hash of the query text, and the tables it read and wrote. Rows of `INFORMATION_SCHEMA.JOBS` (`JOBS_BY_PROJECT`, `JOBS_BY_ORGANIZATION`) or API job resources, as a JSON array, JSON lines or CSV, the formats [cost attribution](cost-and-change-reports.md) reads. Tables come from `referenced_tables` and `destination_table` (load, copy and extract jobs too); when a job lists none, from its query text |
| BI workbooks | `ingest workbooks PATH...` | Each data source of a Tableau workbook (`.twb`, `.twbx`, or folders of them) reads the tables [`kumosql.bi_workbook.tables_read`](bi-workbooks.md) finds: a connection's table (declared) or a table in custom SQL (parsed), run in the connection's billing project. Custom SQL that does not parse is a gap |
| Boundary file | `ingest boundary FILE` | The [producers and consumers outside the repository](mcp-server.md#producers-and-consumers-outside-the-repository---boundary) of the agent server: producers write their table (declared) and read what their SQL reads; consumers read what their SQL reads |
| Docs folder | `ingest docs FOLDER` | Nothing but text to search for references |

Every code ingest also accepts `--scan DIR` (more folders to search for references, repeatable) and `--no-git`.

`python -m kumosql assets refresh` reads every recorded source again with the options it was first read with, then searches the files again. A source that can no longer be read keeps its earlier rows, and the gap says why. Re-ingesting a job-history export that overlaps an earlier one adds only the jobs not seen before. `python -m kumosql assets sources` lists the sources, when each was read, what it held and the gaps found.

What is skipped: dry runs, script parent jobs whose child jobs are in the export (the children carry the reads, as in cost attribution), temporary and anonymous result tables (a dataset starting with `_`) and `INFORMATION_SCHEMA` views. A job that creates or alters a view moves no data: it is not a read, and it is shown as defining the view, not loading it. Date-sharded tables in job history (`events_20261101`) are folded into one `events_*`. A failed job is kept for `freshness` (the last failed attempt) and is never counted as a read or a write.

## Edges and their evidence

Every edge says who (`actor`: a model, a job file, a principal, a workbook data source, a dbt exposure, a boundary producer or consumer) reads or writes which table, the warehouse project the actor runs in, and:

| Field | Meaning |
| --- | --- |
| `origin` | `declared`: the code or a file states it (a config's target, `${ref()}`, `dependencies`, dbt `ref()`/`source()`, a manifest's destination, a workbook connection's table). `parsed`: read from SQL. `observed`: job history saw it happen |
| `first_seen`, `last_seen` | For observed edges, the times of the first and last job. For declared and parsed edges, when this index first and last read the edge from code; an edge the code still has keeps its `first_seen` across refreshes (answers show it as `seen_since`) |
| `confidence` | `high` for declared edges, and for observed ones whose tables the warehouse listed. `medium` for parsed edges, observed ones read from query text, and dbt without a manifest. `low` for parsed edges of a model or job whose SQL could not be read completely. Declared and parsed together are `high` |
| `count` | Observed: the number of distinct jobs. Code: 1 |

When each model's file last changed comes from one `git log --name-only` walk over the project folder, stopped as soon as every file is found: date, short commit and the author's **name** (never the e-mail address). Owners also come from a `CODEOWNERS` file (`CODEOWNERS`, `.github/`, `docs/` or `.gitlab/`, in the project folder or at the top of its repository; the last matching line wins, as on GitHub and GitLab).

## The questions

| Command / tool | The question | Answer |
| --- | --- | --- |
| `writers TABLE` | What writes this table? | The files that define it (kind, path, model name, when it last changed in git), the writers in code with their origins and confidence, the principals in job history with job counts and first and last times |
| `readers TABLE [--since 90d] [--outside-project] [--no-code]` | Who reads it, from where? | Principals with their project, job count, first and last read and confidence; the same by project; and the readers in code (models, job files, workbooks, exposures). `--since` takes `90d`, `12w`, `6m`, `24h`, `1y` or a date. `--outside-project` keeps only readers that run in a project other than the table's own |
| `freshness TABLE` | When was it last loaded? | The last good load, its age, the typical interval between loads (median of the last 50), a status (`on_schedule`, `late` when job history shows no load in more than twice the interval, `failing` when an attempt after the last good load failed, `unknown` when the history ends too early or has fewer than three loads), the last failed attempt, the statement types and who loads it. A view answers with the loads of the tables it reads |
| `owner TABLE` | Who answers for it? | Declared owners first (dbt `meta.owner` or group, a SQLX `labels.owner`/`team`, a job manifest's `owner`, CODEOWNERS), then weaker signals: who writes it in job history and who last changed its file in git |
| `where-defined COLUMN [--table T]` | Where is this column defined? | The tables that compute it (with the columns it is built from), declare it (schema files, `columns` configs, a dbt manifest) or pass it through unchanged. `table.column` looks in one table |
| `references NAME [--kind K] [--no-generated] [--exact]` | Where is this table named? | Every place it is named in the ingested files, with file, line, column and kind; generated files are marked. `--exact` adds character offsets, name parts and the file's hash (below). A name the index does not know is searched for in the recorded files at once and labelled `scanned now` |

Every answer is JSON with `answer` (one sentence), the main fields, `counts`, lists, `unknown` (each with `what` and `reason`) and `next`. The size bound and paging are those of the [agent server](mcp-server.md#rules-every-answer-follows): `--max-bytes N` (1,000 to 20,000, default 2,000) and `--offset N`; a cut list says how many it showed (`readers_shown: "1-8 of 31"`) and `more` names the argument that shows the rest. Exit codes: 0 answered, 1 the question named no single table (the answer lists close names), 2 a usage error or no index.

### Coverage gaps

BigQuery logs a query in the project that **runs** it, not in the project that owns the table it reads. So "who outside its project read table X" is only as complete as the job history of the other projects. Each answer about reads or loads therefore lists:

- each project whose job history was declared unavailable (`--unavailable P=REASON`): `job history for project P: not accessible: REASON`;
- each project the index knows of (tables, job projects, workbook billing projects, source defaults) whose job history was not ingested: `job history for project P: not ingested` (four by name, the rest counted);
- that reads run from any other project are not seen;
- a history that starts after `--since` (per project) or ends more than two days before now;
- jobs whose tables could not be read (no `referenced_tables` and no readable query text).

`--covers P` says an export covers project P completely (`JOBS_BY_PROJECT` of P), so P counts as covered even if it ran no job in the export.

## People in job history: shown locally, pseudonymised for agents

[`kumosql.observed_usage`](../src/kumosql/observed_usage.py) hashes reader identities away because its facts may travel into reports and an agent's context. The asset index answers "who read this?" for the person who exported the job history and keeps the index on their own machine, so it separates two decisions:

| Decision | Choices |
| --- | --- |
| **Storage**, made once when the index file is created | `raw` (default): principals as the export spells them; keep the file like the export it came from. `--hash-principals` (on any `ingest`): only a salted `sha256:` digest is stored, so the file holds no identity and can be shared. An index cannot mix the two |
| **Exposure**, per answer | `show`: as stored (the command line's default). `redact` (the agent server's default): service accounts in full, because they name jobs and pipelines, not people; a person as `user:<8 hex>@<their domain>`, stable within one index (so an agent can tell that the same person read two tables) but not reversible without the salt kept in the index. `hide`: no principal, counts by project only |

The agent server is started with `--principals show|redact|hide` (default `redact`). A tool call's `principals` argument can make one answer stricter, never looser. Git authors are names from the repository's own history, which anyone with the repository can read; they are shown by name, never with an e-mail address, in every mode. Query text is never stored, only a hash of it.

## The reference records (for a rename)

`references` is built so that a rename can act on its records without searching again; [`python -m kumosql rename-asset`](rename-asset.md) is that rename (plan, apply and check, for one table or a batch). After every ingest the index searches the text files of every code and docs source (`.sqlx`, `.sql`, `.js`, `.py`, YAML, JSON, Markdown, LookML, Malloy, notebooks, ...; skipping `.git`, `node_modules` and virtual environments; up to 2 MB per file) for every table it knows, so a table one source adds is found in the files of the others. Each record (`refs` table; `--exact` / `exact=true` shows the fields) has:

| Field | Meaning |
| --- | --- |
| `path`, `line`, `col`, `end_col` | The file, relative to its source's folder (the answer's `roots` maps the `s` number of each reference to that folder; a full path for a `--scan` folder outside it), and the 1-based line and character columns of the reference |
| `offset`, `length`, `text` | The character offset of the reference in the file's text as read (UTF-8, newlines as written, after a leading byte-order mark) and the exact text there |
| `parts` | `[[role, start, end], ...]`: the character offsets of each name part the reference spells, `role` being `project`, `dataset`, `table` or, for a dbt `source()`, `source`. A rename replaces exactly these spans |
| `kind` | `framework_ref` (Dataform `${ref()}` or `ref()`, dbt `{{ ref() }}`), `framework_source` (dbt `source()`), `qualified_name` (a hard-coded `project.dataset.table`, backticked or as `project:dataset.table`), `partial_name` (`dataset.table`), `config_name` (`name:` in a SQLX config, `alias=` in a dbt `config()`), `yaml_name` (`name:`, `identifier:`, `alias:` in YAML), `yaml_key` (the table as a YAML key), `markdown_link` (a link's text and, separately, the file it points to), `markdown_heading`, `markdown_code` (the bare name in inline code), `file_name` (a file named after the table; `offset` and `parts` then count characters of `path`, and `line` is 0), `workbook_relation` (a workbook data source reads it; change it with `workbook patch swap-datasource`) |
| `form` | Which spelling matched: `project.dataset.table`, `dataset.table` or `table` |
| `generated` | The file is produced by a tool (dbt `target/`, `dbt_packages/`, `manifest.json`, a `compiled/` folder): regenerate it rather than edit it |
| `file_sha256` | The file's hash when it was searched, to check before editing that it has not changed since |
| `ambiguity` | How many known tables the same text could name (a bare `ref("orders")` when two datasets have an `orders`); above 1 needs a person to decide |

Bare one-part names are matched only where a tool reads them as a table name (refs, configs, YAML names and keys, Markdown headings, links and inline code, file names), never in prose, so the word "orders" in a sentence is not a reference. Matching ignores case; `text` keeps the spelling found.

From Python: `kumosql.asset_index.references.scan_text(text, NameBook([Target(...)]), path=...)` scans one text, and the `refs` table of the index file holds every record.

## In the agent server

`python -m kumosql mcp [PROJECT] --asset-index FILE [--principals show|redact|hide]` adds the tools `writers`, `readers`, `freshness`, `owner`, `where_defined` and `references` with the same answers. The file is opened read-only (no call can change it) and checked at start; the tools answer even when no project is given. Without `--asset-index`, the tools read an index built in memory from the loaded project: its code only, so every answer about reads and loads says no job history was given. See [the agent server](mcp-server.md#the-asset-index).

## The file

The default file is `asset-index/assets.sqlite` in the KumoSQL data folder; `--index FILE` names another. Asking never creates a file: a question to a missing index exits 2. The tables are `meta`, `sources`, `assets`, `definitions`, `columns`, `edges`, `jobs`, `job_refs`, `files`, `refs` and `gaps`, described in [`kumosql/asset_index/store.py`](../src/kumosql/asset_index/store.py). Table names are kept as first spelled and matched in lower case; a partial name (`dataset.table`) one source used is answered together with the full name it ends.

## Limits of the evidence

- Job history shows what ran in the projects whose history you exported, over the window you exported, and nothing else. Streaming inserts, transfer services and loads or reads run in other projects do not appear. Answers name the gaps they can know of; a project the index has never heard of cannot be named.
- `referenced_tables` lists a view and the tables under it, so a reader of a view also shows as a reader of its base tables.
- Parsed edges are as good as the SQL reader: a model whose SQL could not be read completely has `low` confidence, and its missing reads are a gap. dbt without a manifest follows dbt's default naming (`generate_schema_name`, `alias`), which a project may override; Jinja beyond `ref()`, `source()` and `config()` is not run, so hard-coded tables in dbt models are found only by `references`.
- An owner from job history (who writes the table) or git (who last changed its file) is a signal, not a declaration, and is labelled `low` confidence.
- `references` searches only the files under the ingested folders (and `--scan` folders). A file over 2 MB is listed as not searched.
- Measured on the 106-model public project in the fixtures (`tests/fixtures/bq_corpora/security-analytics`, no job history), on one Windows laptop: ingesting took 1.6 to 4.8 seconds over two runs and searching its 109 files for 221 references 0.04 to 0.11 seconds; each answer then took under a millisecond. Every answer stayed within 2 KB (median `writers` 832 B, `readers` 601 B, `freshness` 620 B, `owner` 402 B, `references` 873 B, `where_defined` 980 B); 4 of the 125 `where_defined` answers (the largest is for a column 16 tables carry) were cut at 2,000 B and say how to ask for the rest. These figures are indicative; no real job history was measured.
