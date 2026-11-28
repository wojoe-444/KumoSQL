# Agent-facing server: analyst questions

[Plain-language version](../../docs_simple/evals/agent-floor.md)

The product's own floor, next to the correctness tests ([roadmap](../roadmap.md) step 5). It scores how much an agent has to read, how many calls it makes and how long each takes when it asks the [agent-facing server](../mcp-server.md) the questions an analyst asks. It is the measure for analyst-facing work: a change that makes an answer bigger than its bound fails here even when every correctness test passes.

## What is asked

About twenty questions on the largest public Dataform project in the fixtures, `tests/fixtures/bq_corpora/security-analytics` (106 models, 626 output columns). Each is one task: the calls an agent makes to answer it.

| Group | Questions |
| --- | --- |
| What is this table? | the most-read table, a table nothing reads, an incremental table, the widest table, the table that reads the most others, a table whose column meanings are unknown |
| Where does this value come from? | a column of the most-read table, of a middle table, the last column of the widest table, a column that reads a nested field, a column of an incremental table |
| What breaks if I change this? | drop a column of the most-read table, rename a column of a middle table, change how a column is computed, drop the most-read table, a column nothing reads |
| Does one already exist? | a table like the most-read one, a draft query, a computation that appears in several models (`find_existing` with `expression`: copies and variants), a table or view that carries two given columns (`find_tables` with `has_columns`) |
| Several calls | can I delete a table nothing reads (describe, then impact), orient me in an unfamiliar table (describe, trace, impact) |

The tables and columns are chosen by fixed rules from the project's own table cards (most readers, no readers, widest, and so on), so the same questions are asked every run. Questions for tools that do not exist yet are listed as `waiting` and do not fail. The questions for `find_tables`, `profile_table`, `check_query` and `compare_queries` are in the list (no BigQuery is touched: the dry-run and run paths are not part of this floor).

## What is measured and what fails the floor

For each task: the number of calls, the bytes of every answer (compact JSON, as the server sends it), and the latency of each call after the one-time project load.

| Bound | Value | Why |
| --- | ---: | --- |
| Bytes of one answer | 2,000 | the server's default; the roadmap's "about 2 KB" |
| Calls per task | 3 | an agent should not need a long conversation for one question |
| Latency of one call after the load | 1,000 ms | a regression guard, not a benchmark of the machine; the median is recorded |
| An answer that is an error | none | a question the server cannot answer is a failure here |

The run also measures the alternatives on the same project, for scale: the bytes of every `.sqlx` file and of the `pipeline-report` JSON. `tests/test_agent_floor.py` additionally requires a median task to cost under 2% of the `.sqlx` bytes and under 0.5% of the report.

## Run it

```
python tools/agent_floor.py                  # print every task
python tools/agent_floor.py --json           # the full result
python tools/agent_floor.py --write-results  # write benchmarks/results/agent-floor.json and regenerate the scoreboard page
```

The result file is `agent-floor`. The test is `tests/test_agent_floor.py` (an eval floor, run nightly).

## Results

Measured on 2026-11-28, with the hops of `trace_column` ([#944](https://github.com/walterogozaly/KumoSQL/issues/944)): 41 of 41 questions inside their bounds, largest answer 1,999 bytes, median task 1,182 bytes in total, at most 3 calls, median latency about 2 ms per task after a 2 s load. The questions use fourteen of the server's tools. The asset-index tools and `check_malloy` have no question here, and neither have the three migration tools added with the hops (`crosswalk_lookup`, `rules_list`, `reconcile_summary`), because the fixture has no saved crosswalk, rules or reconcile results. (The first run, with four tools, was 20 of 20, median 1,036 bytes; three `list_tables` and two `clean_query` questions took it from 26, one `project_checks` question made it 32 and one `check_query` question about a reserved word used as an alias, added with the static checks, 33, the expression and link-table questions 35, one plan-only `join_profile` question 36, and two `rows_filtered` questions 38, one `check_query` question about comparing column types 39, one about the silent UTC default of `CURRENT_DATE()` 40, and one `deployed_status` question 41; the fixture has no schema snapshot, so that answer is the short `unknown` one.) Reading every `.sqlx` file costs 141,354 bytes and the `pipeline-report` JSON 955,979 bytes. Numbers are bytes of JSON, not tokens. The run was made on a copy of the fixture with Unix line endings and an empty KumoSQL data folder (`KUMOSQL_HOME`); a Windows checkout with `core.autocrlf` adds 3,981 carriage returns to the `.sqlx` files and measures 145,335 bytes for them.

The [definition conflicts](../pipeline-analysis.md#one-name-several-definitions) check (2026-11-28) moved the sizes, not the score: `describe_table` now names the columns of a table that other tables define differently. Cards with room grew (the most-read table's by 154 bytes); cards near the bound list fewer columns to make room (the incremental table's card shows 2 of its 7 columns instead of 5, the rest one `offset=` call away). The largest answer went from 1,995 to 1,989 bytes and the median task from 1,037 to 1,046, and the `project_checks` answer went from 630 to 1,636 bytes because it now lists the 38 column names (such as `day`, `TIMESTAMP_TRUNC(..., DAY)` in some models and `EXTRACT(DATE FROM ...)` in others) that this project defines in more than one way. The `pipeline-report` figure had grown from 894,869 bytes before that change; this run only recorded it again.

The hops of `trace_column` (2026-11-28) also moved the sizes, not the score. A trace now lists its path hop by hop (the expression, the grain and the filters at each model, and the scheduled job and step when one computes it), so four of the five `trace_column` questions grew by 267 to 552 bytes (the widest table's last column from 1,042 to 1,594); the nested-field one went from 1,023 to 1,010. `describe_table` for the table with unknown column meanings grew from 1,978 to 1,999 bytes, because an unknown column now says what `unresolved_column` means (the column could not be matched to one table the query reads), and to make room the card shows 3 of its 6 columns, the rest one `offset=` call away. The largest answer went from 1,989 to 1,999 bytes and the median task from 1,046 to 1,182, both measured on `master` just before the change, the same way. The `pipeline-report` figure did not move.

The [partition pruning](../partition-pruning.md) checks (2026-11-28) move one size and no recorded figure: `project_checks` now names two more checks in `checked` (`partition_filter_required`, `partition_not_pruned`), so its answer grows from 1,636 to 1,687 bytes. Of the 19 `.sqlx` files of this project that set `partitionBy`, none is read with a filter the check reports (its `${vars.days}` filters are masked Dataform expressions, so they are unknown), so no finding is added; the largest answer, the median task and the score stay as above (`python tools/eval_diff.py --only agent-floor`, the only difference).

## Limits of the evidence

- One public project with no source schemas and no job history, so `impact` cannot read readers seen only in query history and `safe_to_delete` stays unknown.
- Many answers say `unknown` with a reason (45 of 626 column meanings are unknown on this project, and `find_existing` can compare 54 of its 106 models; see [the agent server's limits](../mcp-server.md#limits)). An honest unknown fits its bound, so this floor does not measure how useful an answer is, only how big and how fast. Correctness is tested in `tests/test_mcp_server.py`.
- Calls are made in process, so transfer over stdio is not included.
- No language model is involved. How many turns and tokens a real agent spends with and without the server is the [field trial](../roadmap.md#7-field-trial), a periodic report and never a gate.
