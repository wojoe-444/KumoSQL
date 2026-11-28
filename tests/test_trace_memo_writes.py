"""Scripts that write tables (``DELETE``, ``UPDATE``, ``TRUNCATE``, DDL, ``MERGE``, ``INSERT``, pre and post operations), and the trace memo.

A write into a declared source puts that source in the analysis order although it is no model, and the memo used to look
it up as one (``KeyError`` at ``trace_memo._closure_of``), on every start of the agent server, ``--no-cache`` included.
Each test compares a run with the memo to a cold one (no memo at all) field by field and in order: records, direct
lineage, outputs, consumed and condition columns, opaque readers, diagnostics and the table schemas tracing built. A
write that puts no column into the table keeps the memo on, so the models are replayed; a final ``MERGE`` or ``INSERT``
into another table turns it off, so they are traced every time. Every project here is generated.
"""

from dataclasses import fields

import pytest

from kumosql import mcp_cache, mcp_server, trace_memo
from kumosql.mcp_session import Session, load_project
from kumosql.trace_memo import TraceMemo

#: ``{t}`` is the table written, ``{r}`` a table the statement reads
STATEMENTS = {
    "delete": "DELETE FROM {t} WHERE id IN (SELECT id FROM {r})",
    "update": "UPDATE {t} SET amount = 0 WHERE id IN (SELECT id FROM {r})",
    "truncate": "TRUNCATE TABLE {t}",
    "create": "CREATE OR REPLACE TABLE {t} AS SELECT id, 0 AS amount FROM {r}",
    "insert_then_select": "INSERT INTO {t} (id, amount) SELECT id, 1 FROM {r};\nSELECT 1",
    "merge": (
        "MERGE {t} AS t USING (SELECT id, 1 AS amount FROM {r}) AS s ON t.id = s.id "
        "WHEN MATCHED THEN UPDATE SET amount = s.amount WHEN NOT MATCHED THEN INSERT (id, amount) VALUES (s.id, s.amount)"
    ),
    "insert": "INSERT INTO {t} (id, amount) SELECT id, 1 FROM {r}",
    "insert_positional": "INSERT INTO {t} SELECT id, 1 FROM {r}",
    "insert_values": "INSERT INTO {t} (id, amount) VALUES (1, 2)",
}
#: (statement, where it is written): writes that put no column into the table they write, so nothing stops reuse
REPLAYED = [(kind, "operations") for kind in ("delete", "update", "truncate", "create", "insert_then_select")] + [
    (kind, "post_operations") for kind in ("delete", "update", "merge", "insert")
] + [("delete", "pre_operations")]
#: the last statement of an ``operations`` script puts columns into another table: the memo is off for the project
TRACED_EVERY_TIME = [(kind, "operations") for kind in ("merge", "insert", "insert_positional", "insert_values")]
TARGETS = ("declared_source", "model")

SOURCE, TARGET, READ, OTHER, WIDE = "p.raw.src", "p.ds.target", "p.raw.ref_ids", "p.raw.other_ids", "p.raw.wide"


def definitions(kind, where, target, read="wide", extra=""):
    """``{file: text}``: three declared sources with columns and one without (``wide``), five models, and the writing script.

    ``target`` is the table written: the declared source ``src`` or the model ``target``. The statement first reads
    ``wide``, which a model also reads with ``SELECT *`` (both make it an opaque reader), so an edit to the script that
    reads another table leaves ``wide`` opaque only through that model. ``extra`` is added to ``m_src``'s select list.
    """

    written = '${ref("raw", "src")}' if target == "declared_source" else '${ref("target")}'
    sql = STATEMENTS[kind].format(t=written, r='${ref("raw", "%s")}' % read)
    files = {
        "src.sqlx": 'config { type: "declaration", schema: "raw", name: "src", columns: { id: "the id", amount: "the amount" } }\n',
        "ref_ids.sqlx": 'config { type: "declaration", schema: "raw", name: "ref_ids", columns: { id: "the id" } }\n',
        "other_ids.sqlx": 'config { type: "declaration", schema: "raw", name: "other_ids", columns: { id: "the id" } }\n',
        "wide.sqlx": 'config { type: "declaration", schema: "raw", name: "wide" }\n',
        "m_src.sqlx": f'config {{ type: "table" }}\nSELECT id, SUM(amount) AS amount{extra} FROM ${{ref("raw", "src")}} WHERE amount > 0 GROUP BY id\n',
        "m_down.sqlx": 'config { type: "table" }\nSELECT id, amount FROM ${ref("m_src")} WHERE amount > 1\n',
        "target.sqlx": 'config { type: "table" }\nSELECT id, amount FROM ${ref("raw", "src")}\n',
        "m_target.sqlx": 'config { type: "table" }\nSELECT id, amount * 2 AS doubled FROM ${ref("target")}\n',
        "m_star.sqlx": 'config { type: "table" }\nSELECT * FROM ${ref("raw", "wide")}\n',
    }
    if where == "operations":
        files["ops.sqlx"] = f'config {{ type: "operations" }}\n{sql}\n'
    else:
        files["writer.sqlx"] = f'config {{ type: "table" }}\nSELECT 1 AS one\n{where} {{\n  {sql}\n}}\n'
    return files


def write_project(folder, files):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "workflow_settings.yaml").write_text("defaultProject: p\ndefaultDataset: ds\n")
    (folder / "definitions").mkdir(exist_ok=True)
    for path in (folder / "definitions").iterdir():
        path.unlink()
    for name, text in files.items():
        (folder / "definitions" / name).write_text(text)
    return folder


class Spy(TraceMemo):
    """A trace memo that keeps the containers the analysis handed it, so the schemas tracing built can be compared too."""

    def start(self, state, special_texts, eligible):
        self.seen = state
        return super().start(state, special_texts, eligible)


def analyse(root, memo=None):
    pipeline = load_project(root)
    if memo is not None:
        pipeline.trace_memo = memo
    return pipeline._analyse()


def snapshot(analysis):
    """Every field of the analysis; mappings in order (a replay puts each model where its trace would), except the
    reverse lineage, which is built from sets."""

    found = {}
    for item in fields(analysis):
        value = getattr(analysis, item.name)
        if item.name == "parsed":
            value = sorted(value)
        elif isinstance(value, dict) and item.name != "reverse_lineage":
            value = list(value.items())
        found[item.name] = value
    return found


def schemas(memo):
    return list(memo.seen.schema.items()), memo.seen.sqlglot_schema.mapping


def saved_run(root):
    """A first run that saves its traces: ``(analysis, memo, (fingerprint, entries))``."""

    saved = []
    memo = Spy(on_finish=lambda fingerprint, entries: saved.append((fingerprint, entries)))
    analysis = analyse(root, memo)
    assert len(saved) == 1
    return analysis, memo, saved[0]


def traceable(analysis):
    return set(analysis.parsed)


# ------------------------------------------------------------------ writes that keep the memo on


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(("kind", "where"), REPLAYED)
def test_a_write_that_puts_no_column_into_a_table_is_analysed_and_a_warm_run_replays_every_model_and_equals_a_cold_one(tmp_path, kind, where, target):
    root = write_project(tmp_path / "proj", definitions(kind, where, target))
    cold = analyse(root)
    if target == "declared_source":
        assert SOURCE in cold.order and SOURCE in cold.upstream  # the written source is in the order, though it is no model
    plain = Spy(reuse=False)
    assert snapshot(analyse(root, plain)) == snapshot(cold)  # a memo that only counts progress changes nothing

    first, memo, (fingerprint, entries) = saved_run(root)
    assert snapshot(first) == snapshot(cold) and memo.state == "done"
    if target == "declared_source":
        assert memo.closures[SOURCE] is None  # the written source has no key of its own
    assert all(memo.closures[key] is not None for key in traceable(cold))  # its readers still do

    warm_memo = Spy(entries, fingerprint)
    warm = analyse(root, warm_memo)
    assert warm_memo.traced == [] and set(warm_memo.reused) == traceable(cold)
    assert snapshot(warm) == snapshot(cold)
    assert schemas(warm_memo) == schemas(plain) == schemas(memo)


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(("kind", "where"), REPLAYED)
def test_after_an_edit_to_the_writing_script_or_to_a_reader_only_the_models_it_reaches_are_traced_again(tmp_path, kind, where, target):
    root = write_project(tmp_path / "proj", definitions(kind, where, target))
    _, _, (fingerprint, entries) = saved_run(root)

    # the script reads another table: the written table's parents change, so a model written into and its readers are
    # traced again; a declared source has no trace, so its readers are replayed
    write_project(root, definitions(kind, where, target, read="ref_ids"))
    memo = Spy(entries, fingerprint)
    edited = analyse(root, memo)
    plain = Spy(reuse=False)
    cold = analyse(root, plain)
    assert snapshot(edited) == snapshot(cold)
    assert schemas(memo) == schemas(plain)
    reads = "{r}" in STATEMENTS[kind]
    changed = {TARGET, "p.ds.m_target"} if target == "model" and reads else set()
    if where != "operations":
        changed.add("p.ds.writer")  # the script is part of the writing model's own definition
    assert set(memo.traced) == changed and set(memo.reused) == traceable(cold) - changed
    if reads and where == "operations":
        # ``wide`` was an opaque reader through the script and through m_star's SELECT *; it still is through m_star alone
        assert WIDE in cold.opaque_readers_of and WIDE in edited.opaque_readers_of

    # a model that reads the written table changes: it and the model below it are traced again, nothing else
    _, _, (fingerprint, entries) = saved_run(root)
    write_project(root, definitions(kind, where, target, read="ref_ids", extra=", MAX(amount) AS peak"))
    memo = Spy(entries, fingerprint)
    edited = analyse(root, memo)
    cold = analyse(root)
    assert snapshot(edited) == snapshot(cold)
    assert set(memo.traced) == {"p.ds.m_src", "p.ds.m_down"}


@pytest.mark.parametrize("target", TARGETS)
def test_a_script_that_stops_reading_a_table_another_model_reads_with_a_star_leaves_that_table_an_opaque_reader(tmp_path, target):
    """The opaque readers a replayed model adds are all the tables it reads, not only those new when it was traced."""

    root = write_project(tmp_path / "proj", definitions("delete", "operations", target))
    first, _, (fingerprint, entries) = saved_run(root)
    assert WIDE in first.opaque_readers_of
    write_project(root, definitions("delete", "operations", target, read="other_ids"))
    memo = Spy(entries, fingerprint)
    edited = analyse(root, memo)
    assert "p.ds.m_star" in memo.reused  # replayed, and it still makes ``wide`` opaque, as a cold run does
    assert WIDE in edited.opaque_readers_of and edited.opaque_readers_of == analyse(root).opaque_readers_of


# ------------------------------------------------------------------ writes that turn the memo off


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(("kind", "where"), TRACED_EVERY_TIME)
def test_a_merge_or_insert_into_another_table_is_traced_every_time_and_equals_a_cold_run(tmp_path, kind, where, target):
    root = write_project(tmp_path / "proj", definitions(kind, where, target))
    cold = analyse(root)
    saved = []
    memo = TraceMemo(on_finish=lambda *args: saved.append(args))
    assert snapshot(analyse(root, memo)) == snapshot(cold)
    assert memo.state == "off" and memo.closures is None and saved == []  # nothing is keyed, so nothing is saved
    again = TraceMemo({key: {"closure": "x", "delta": {}} for key in cold.order}, "anything")
    assert snapshot(analyse(root, again)) == snapshot(cold)
    assert again.reused == [] and set(again.traced) == traceable(cold) | ({SOURCE} if target == "declared_source" else {TARGET})


# ------------------------------------------------------------------ the memo itself


def test_a_memo_that_only_counts_progress_computes_no_key_and_saves_nothing(tmp_path, monkeypatch):
    root = write_project(tmp_path / "proj", definitions("delete", "operations", "declared_source"))
    cold = analyse(root)

    def no_keys(*_args):
        raise AssertionError("a progress-only memo computed a key")

    monkeypatch.setattr(trace_memo, "definition_digest", no_keys)
    monkeypatch.setattr(trace_memo, "project_fingerprint", no_keys)
    finished = []
    memo = TraceMemo({"p.ds.m_src": {"closure": "c", "delta": {}}}, "fp", on_finish=lambda *args: finished.append(args), reuse=False)
    assert snapshot(analyse(root, memo)) == snapshot(cold)
    assert memo.reused == [] and set(memo.traced) == traceable(cold) and memo.entries == {} and finished == []
    assert memo.state == "off" and memo.done == memo.total == len(cold.order) and memo.closures is None


# ------------------------------------------------------------------ the agent-facing server


def start(root, cache, *, reuse=True):
    session = Session(loader=lambda: load_project(root), root=root)
    index = mcp_cache.Index(
        session, cache=mcp_cache.cache_file(cache, root) if cache is not None else None,
        watch=lambda: mcp_cache.project_files(root), wait_seconds=60, log=lambda _text: None, reuse=reuse,
    )
    server = mcp_server.AgentServer(session)
    index.start()
    assert index.wait_ready(60)
    return server, index


def answers(server):
    import json

    def ask(name, **arguments):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        result = server.handle(message)["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    # the source's columns are described, not typed, and m_star has only ``*``: neither has a column to trace
    found = {("describe_table", table): ask("describe_table", table=table) for table in ("src", "m_star")}
    for table, column in (("m_src", "amount"), ("m_down", "amount"), ("target", "amount"), ("m_target", "doubled")):
        found[("describe_table", table)] = ask("describe_table", table=table)
        found[("trace_column", table)] = ask("trace_column", table=table, column=column)
        found[("impact", table)] = ask("impact", table=table, column=column)
    return found


@pytest.mark.parametrize("target", TARGETS)
def test_the_server_answers_a_project_whose_operations_delete_from_a_table_cold_warm_and_with_no_cache(tmp_path, target):
    root = write_project(tmp_path / "proj", definitions("delete", "operations", target))
    cache = tmp_path / "cache"
    first, index = start(root, cache)
    expected = answers(first)
    models = len(first.session.pipeline()._analyse().parsed)  # m_src, m_down, target, m_target, m_star
    assert models == 5 and index.status()["last_reused"] == 0 and index.status()["last_traced"] == models
    assert [key for key, (_body, failed) in expected.items() if failed] == []

    second, index = start(root, cache)  # a restart replays every model and every saved result
    assert (index.status()["last_traced"], index.status()["last_reused"]) == (0, models)
    assert index.status()["last_profiles_computed"] == 0 and index.status()["last_types_computed"] == 0
    assert answers(second) == expected

    for reuse in (False, True):  # --no-cache, and a cache-less index that still reuses in memory
        server, index = start(root, None, reuse=reuse)
        assert answers(server) == expected and index.status()["last_reused"] == 0
