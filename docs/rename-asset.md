# Renaming tables everywhere (`python -m kumosql rename-asset`)

Renaming a warehouse table means finding every place it is named: Dataform `${ref()}`s and config names, dbt `ref()`, `source()` and schema files, hard-coded `project.dataset.table` names in SQL and scripts, YAML keys, Markdown docs, file names and the files tools generate. `rename-asset` does it in three commands, from the reference records of the [asset index](asset-index.md#the-reference-records-for-a-rename):

1. **`--plan`** lists every reference to each old table and the edit it needs, sorted by kind. It writes nothing.
2. **`--apply`** writes the edits. It first reads every file again and compares its SHA-256 with the plan's; one file that changed since the plan refuses the whole apply and nothing is written.
3. **`--check`** searches the folders again and exits 1 if any old reference is left. It runs by itself after `--apply`, and with a plan file or `--root DIR` it needs no index, so it doubles as a CI check.

Several tables are one batch: a four-table rename is one plan, one apply and one check.

## Example: four tables at once

A Dataform project, a dbt project and a docs folder, read into one index:

```
python -m kumosql assets ingest dataform ./dataform
python -m kumosql assets ingest dbt ./dbt --project shop-prod --dataset analytics
python -m kumosql assets ingest docs ./docs
python -m kumosql rename-asset --pairs renames.txt --plan -o rename.json
```

where `renames.txt` holds one `OLD NEW` per line (the same pairs can be given on the command line, `OLD NEW OLD NEW ...`):

```
acme-core.sales.orders        orders_v2
sales.customers               clients
shop-prod.analytics.payments  payments_v2
raw-proj.stripe_raw.charges   charges_v2
```

prints (shortened):

```
RENAME PLAN: 4 table(s); 22 reference(s) in 9 file(s). --apply would make 18 edit(s) in 7 file(s) and rename 2 file(s).
  acme-core.sales.orders -> acme-core.sales.orders_v2
  ...
framework references (Dataform ${ref()}, dbt ref()) (4):
  [1] definitions/order_facts.sqlx:2:40  ref("orders")  ->  ref("orders_v2")
  [1] definitions/order_facts.sqlx:2:64  ref("sales", "customers")  ->  ref("sales", "clients")
  [2] models/revenue.sql:1:37  ref('payments')  ->  ref('payments_v2')
dbt source() references (1):
  [2] models/payments.sql:1:27  source('stripe', 'charges')  ->  source('stripe', 'charges_v2')
hard-coded project.dataset.table names (3):
  [1] definitions/order_facts.sqlx:3:12  acme-core.sales.orders  ->  acme-core.sales.orders_v2
config names (SQLX name:, dbt alias=) (1):
  [1] definitions/dim_customers.sqlx:1:32  customers  ->  clients
YAML keys (1):
  [2] dbt_project.yml:5:5  payments  ->  payments_v2
Markdown links (text and target) (2):
  [3] tables.md:5:11  orders  ->  orders_v2
  [3] tables.md:5:43  orders  ->  orders_v2
      follows orders.sqlx -> orders_v2.sqlx
file names (2):
  [1] definitions/orders.sqlx  orders.sqlx  ->  orders_v2.sqlx
  [2] models/payments.sql  payments.sql  ->  payments_v2.sql
generated files (2):
  [2] target/compiled/shop/models/payments.sql  payments.sql  ->  payments_v2.sql  [regenerate]
      a generated file: regenerate it (dbt compile, dataform compile) rather than edit it, or plan with --edit-generated
READY. Nothing was written (this is a plan). Left alone by --apply: 2 to regenerate.
```

Then `python -m kumosql rename-asset --apply rename.json` edits the seven files and renames the two, and checks: here the check fails until the compiled file is regenerated (`dbt compile`), because a generated file still names `payments` and `charges`. Plan with `--edit-generated` to edit generated files too; then the apply ends with `CHECK PASSED`. Prose is never changed: "the orders in a sentence" stays as written. The end-to-end test `tests/test_rename_asset.py::test_a_four_table_rename_is_one_plan_one_apply_and_a_clean_check` runs this rename with `--edit-generated` and checks every file it writes.

NEW may give only the parts that change: `orders_v2` keeps OLD's project and dataset, `archive.orders` moves the table to another dataset. A pairs file may also separate the names with `,`, `=` or `->`, use `#` comments, or be JSON or YAML (`{old: new}` or a list of `{old, new}`).

## What the plan lists

Every reference the index recorded for each old table (and for the partial names other sources used for it), grouped in this order: framework references, dbt `source()`, hard-coded `project.dataset.table` and `dataset.table` names, config names, YAML names and keys, Markdown links (the link's text and the file it points to), headings and inline code, file names, then generated files and BI workbook data sources. Each reference has an action:

| Action | Meaning |
| --- | --- |
| `edit` | `--apply` replaces exactly the name parts that change (the character spans the index recorded), nothing around them |
| `rename_file` | `--apply` renames the file (`definitions/orders.sqlx` to `orders_v2.sqlx`); a Markdown link to it follows the new name |
| `regenerate` | the file is generated (dbt `target/`, `dbt_packages/`, `compiled/`, `manifest.json`, ...): regenerate it rather than edit it, or plan with `--edit-generated` |
| `ambiguous` | the same spelling may name another known table (a bare `ref("orders")` when two datasets have an `orders`): left as it is; `--include-ambiguous` renames it. A file name or config `name:` in the file that defines one of them names that one, and is not ambiguous |
| `keep` | needs no change: the name is a model's rather than the table's (a dbt `ref('payments_daily')` whose `alias` names the table), a bare name when only the dataset or project changes, a link to a file that keeps its name, a name inside a URL |
| `by_hand` | the file is not UTF-8 text, so its offsets cannot be trusted for an edit |
| `stale` | the file changed since the index read it: the plan is not ready (below) |
| `conflict` | a file rename would replace an existing file, or two edits would overlap: the plan is not ready |
| `workbook` | a Tableau workbook data source reads the table; the plan prints the [`workbook patch ... swap-datasource ... --table OLD=NEW --apply`](bi-workbooks.md) command that changes it, checked by parsing the workbook again. `rename-asset` never edits a workbook |

`check_by_hand` lists the files that define a table whose dataset or project changes: the dataset a Dataform or dbt model builds into comes from its config (`schema`, `database`) or the project's defaults, which a rename of references does not change. `warnings` says when the new name is already a table the index knows.

A plan is **ready** when every planned file still has the hash the index read, no file rename would replace an existing file and no two edits overlap. A plan that is not ready exits 3, and `--apply` refuses it. When files changed since the last ingest, `--rescan` searches the recorded folders again before planning (it updates the index file's references only), or run `python -m kumosql assets refresh`.

## Apply: what is written

`--apply PLAN.json` applies a saved plan; `OLD NEW ... --apply` plans and applies in one go.

- **All or nothing at the check.** Every file of the plan is read again and its SHA-256 compared with the plan's (the hash the index recorded when it searched the file) before anything is written. One changed, moved or unreadable file, or a file of a new name that appeared since, refuses the apply: exit 3, nothing written, the files named.
- **No half-written file.** Each file is written beside itself and renamed over the old one with [`resilience.replace_file`](../src/kumosql/resilience.py) (atomic, and safe on Windows while another program reads the file). A byte-order mark, CR LF line ends and every other byte outside the edited spans are kept. A file is renamed only where no file of the new name exists.
- **One pass.** Every edit is computed from the files as they were planned and applied together, from the end of each file backwards, so a batch never renames a name twice, never edits a span another edit already changed, and a file seen by two sources (a docs folder inside a project) is edited once.
- If the operating system refuses a write after the check (a permission error), the files already written are listed with the ones not attempted, and the exit code is 3.

The index is not changed by `--apply`; `python -m kumosql assets refresh` reads the renamed files again.

## Check: the post-check and CI

`--check` walks the same folders again (the plan's, the index's, or `--root DIR`), searches every text file for each old name with the same scanner the index uses, and reads every workbook it was given or finds. It fails (exit 1) when:

- a reference still needs the rename, in any file, including files added since the plan;
- a generated file still names an old table, unless `--ignore-generated`;
- a workbook data source still reads an old table, unless `--ignore-workbooks`.

References that may name another table too are listed under `ambiguous` and do not fail the check, nor do names that need no change.

| Form | Needs | Knows |
| --- | --- | --- |
| `--check PLAN.json` | the plan file | the old names, their model and dbt source names, the other tables with the same names, the folders and workbooks (`--root DIR` searches other folders, for a checkout in CI) |
| `OLD NEW ... --check` | the index | the same, from the index |
| `OLD NEW ... --check --root DIR` | nothing | only the names given: a table's model names and dbt `source()` names are not known |

## Exit codes

0: planned and ready, applied and the check passed, or the check passed. 1: old references are left. 2: a usage error, a name that is not one known table, a batch that cannot be checked (a chain or swap such as `a -> b, b -> c`, two tables renamed to one name, a change of case only), or no index. 3: refused, nothing written.

## Limits of the evidence

- The plan is as complete as the index's search: the files under the ingested folders (and `--scan` folders), up to 2 MB per file. The check searches the same folders again, so a reference added since the index read them fails the check rather than passing unseen; a file outside those folders is never seen by either.
- Names are matched as the [reference records](asset-index.md#the-reference-records-for-a-rename) describe: case-insensitively, bare names only where a tool reads them as a table name (never in prose), SQL hidden inside strings built at run time or Jinja beyond `ref()`, `source()` and `config()` is not seen.
- Generated files edited with `--edit-generated` are edited only where the scanner found a name; a manifest's node ids are not renamed. Regenerating is the reliable way.
- A heading renamed in one Markdown file does not update `#anchor` links to it from other files.
- `rename-asset` renames names in files. It does not rename the table in the warehouse, move its data, or change a scheduled query's destination setting, a BI tool other than Tableau, or code outside the ingested folders.
