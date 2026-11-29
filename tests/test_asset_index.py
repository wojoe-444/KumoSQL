"""The local asset index (``python -m kumosql assets``): ingest, edges with evidence, the six bounded answers, references."""

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kumosql import mcp_answers
from kumosql.asset_index import principals as P
from kumosql.asset_index import ingest as I
from kumosql.asset_index.answers import Asker, parse_since
from kumosql.asset_index.cli import main as cli
from kumosql.asset_index.references import NameBook, Target, scan_text
from kumosql.asset_index.store import AssetIndex, AssetIndexError, table_name
from kumosql.mcp_answers import ToolError, render, size

ROOT = Path(__file__).resolve().parent.parent
WORKBOOK = ROOT / "tests" / "fixtures" / "bi_workbooks" / "sales_overview.twb"
NOW = datetime(2026, 11, 28, tzinfo=timezone.utc)
BOUND = mcp_answers.DEFAULT_BYTES
ETL = "etl@acme-core.iam.gserviceaccount.com"

DATAFORM = {
    "workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
    "definitions/raw_orders.sqlx": 'config { type: "declaration", database: "acme-core", schema: "raw", name: "orders_raw" }\n',
    "definitions/stg_orders.sqlx": (
        'config {\n  type: "table",\n  bigquery: { labels: { owner: "team-sales" } },\n'
        '  columns: { amount_eur: "Order amount in euros" }\n}\n'
        'SELECT order_id, customer_id, amount * 1.1 AS amount_eur FROM ${ref("orders_raw")}\n'
    ),
    "definitions/customer_totals.sqlx": 'config { type: "table" }\nSELECT customer_id, SUM(amount_eur) AS total FROM ${ref("stg_orders")} GROUP BY customer_id\n',
    "definitions/report.sqlx": 'config { type: "view" }\nSELECT customer_id, total FROM ${ref("customer_totals")} WHERE total > 10\n',
    "docs/tables.md": (
        "# Sales tables\n\n## customer_totals\n\n"
        "One row per customer, built from [stg_orders](../definitions/stg_orders.sqlx) and read by `report`.\n"
        "Query it as acme-core.sales.customer_totals or `acme-core`.sales.customer_totals.\n"
        "The word customer_totals in a sentence is prose, not a reference. Sales. Orders are summed.\n"
    ),
    "CODEOWNERS": "# owners\n/definitions/ @acme/data-eng\n*.md @acme/docs\n",
}


def write_files(folder: Path, files: dict) -> Path:
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return folder


def git_commit(folder: Path, author: str = "Ana Writer") -> bool:
    if shutil.which("git") is None:
        return False
    run = lambda *a: subprocess.run(["git", "-C", str(folder), "-c", f"user.name={author}", "-c", "user.email=ana@acme.example", *a],  # noqa: E731
                                    capture_output=True, check=True, stdin=subprocess.DEVNULL)
    run("init", "-q")
    run("add", "-A")
    run("commit", "-q", "-m", "first")
    return True


def job(job_id, when, *, project="acme-core", user="bob@acme.example", reads=(), dest=None, statement="SELECT", query="", **extra):
    def ref(key):
        p, d, t = key.split(".")
        return {"project_id": p, "dataset_id": d, "table_id": t}

    row = {"job_id": job_id, "creation_time": when, "project_id": project, "user_email": user, "statement_type": statement,
           "referenced_tables": [ref(k) for k in reads], "total_bytes_billed": 10, "query": query}
    if dest:
        row["destination_table"] = ref(dest)
    row.update(extra)
    return row


def jobs_export(folder: Path) -> Path:
    rows = [job(f"load{d}", f"2026-11-{d:02d}T06:00:00Z", user=ETL, reads=["acme-core.raw.orders_raw"], dest="acme-core.sales.stg_orders",
                statement="CREATE_TABLE_AS_SELECT") for d in range(17, 27)]
    rows += [
        job("loadfail", "2026-11-27T06:00:00Z", user=ETL, reads=["acme-core.raw.orders_raw"], dest="acme-core.sales.stg_orders",
            statement="CREATE_TABLE_AS_SELECT", error_result={"reason": "invalidQuery"}),
        job("a1", "2026-10-01T10:00:00Z", project="acme-bi", user="ana@acme.example", reads=["acme-core.sales.customer_totals"]),
        job("a2", "2026-11-20T10:00:00Z", project="acme-bi", user="ana@acme.example", reads=["acme-core.sales.customer_totals"]),
        job("a3", "2026-11-25T10:00:00Z", project="acme-bi", user="ana@acme.example", reads=["acme-core.sales.customer_totals"]),
        job("c1", "2026-06-01T10:00:00Z", project="acme-bi", user="carol@partner.example", reads=["acme-core.sales.customer_totals"]),
        job("b1", "2026-11-21T10:00:00Z", user="bob@acme.example", reads=["acme-core.sales.customer_totals"]),
        job("b2", "2026-11-22T10:00:00Z", user="bob@acme.example", reads=["acme-core.sales.customer_totals", "acme-core.sales.stg_orders"]),
        job("v1", "2026-11-01T00:00:00Z", user=ETL, dest="acme-core.sales.report", statement="CREATE_VIEW",
            reads=["acme-core.sales.customer_totals"]),
        job("d1", "2026-11-26T09:00:00Z", project="acme-bi", user="dave@acme.example", query="SELECT * FROM `acme-core.sales.customer_totals`"),
        job("dry", "2026-11-26T09:00:00Z", project="acme-bi", user="dave@acme.example", reads=["acme-core.sales.customer_totals"], dry_run=True),
        job("parent", "2026-11-23T09:00:00Z", user="eve@acme.example", statement="SCRIPT", reads=["acme-core.sales.customer_totals"]),
        job("child", "2026-11-23T09:00:01Z", user="eve@acme.example", reads=["acme-core.sales.customer_totals"], parent_job_id="parent"),
        job("blank", "2026-11-23T09:00:01Z", user="eve@acme.example"),
        job("anon", "2026-11-24T09:00:00Z", user="bob@acme.example", reads=["acme-core.sales.stg_orders"], dest="acme-core._abc123.anon"),
    ]
    path = folder / "jobs.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """A Dataform project in git, job history, a workbook, all in one index."""

    base = tmp_path_factory.mktemp("assets")
    project = write_files(base / "project", DATAFORM)
    has_git = git_commit(project)
    jobs = jobs_export(base)
    books = base / "books"
    books.mkdir()
    shutil.copy(WORKBOOK, books / "sales_overview.twb")
    path = base / "index.sqlite"
    index = AssetIndex.open(path)
    I.ingest_dataform(index, project)
    I.ingest_jobs(index, jobs, covers=["acme-core", "acme-bi"], unavailable={"acme-marketing": "403 access denied"})
    I.ingest_workbooks(index, [books])
    I.rescan_references(index)
    index.close()
    return {"base": base, "project": project, "jobs": jobs, "path": path, "git": has_git}


@pytest.fixture()
def asker(built):
    index = AssetIndex.open_read_only(built["path"])
    yield Asker(index, now=NOW)
    index.close()


def shown(answer, max_bytes=BOUND):
    out = render(answer, max_bytes=max_bytes)
    assert size(out) <= max_bytes
    return out


# ------------------------------------------------------------------ the question from the issue


def test_who_outside_its_project_read_a_table_in_the_last_90_days_is_one_call_and_names_the_gaps(asker):
    out = shown(asker.readers("customer_totals", since="90d", outside_project=True))
    assert out["outside_project"] == "acme-core" and out["since"].startswith("2026-08-30")
    readers = {r["principal"]: r for r in out["readers"]}
    assert set(readers) == {"ana@acme.example", "dave@acme.example"}  # bob and eve run inside acme-core; carol read in June
    assert readers["ana@acme.example"]["jobs"] == 3 and readers["ana@acme.example"]["project"] == "acme-bi"
    assert readers["ana@acme.example"]["confidence"] == "high"  # the warehouse listed the table
    assert readers["dave@acme.example"]["confidence"] == "medium"  # read from the query text
    unknown = {u["what"]: u["reason"] for u in out["unknown"]}
    assert unknown["job history for project acme-marketing"] == "not accessible: 403 access denied"
    assert "not ingested" in unknown["job history for project acme-analytics"]  # the workbook's tables live there
    assert "logged in the project that runs it" in unknown["reads run in other projects"]
    assert "1 job(s) had neither referenced tables" in unknown["tables of some jobs"]
    assert out["by_project"] == [{"project": "acme-bi", "readers": 2, "jobs": 4}]
    assert not any("acme-core" in u["what"] for u in out["unknown"])  # the table's own project is not "outside"


def test_readers_inside_and_out_with_code_readers(asker):
    out = shown(asker.readers("acme-core.sales.customer_totals"), 6000)
    names = {r["principal"] for r in out["readers"]}
    assert {"bob@acme.example", "eve@acme.example", "carol@partner.example"} <= names
    eve = next(r for r in out["readers"] if r["principal"] == "eve@acme.example")
    assert eve["jobs"] == 1  # the script's child job, not its parent as well
    code = {(c["actor"], tuple(c["origin"])) for c in out["code_readers"]}
    assert ("acme-core.sales.report", ("declared", "parsed")) in code
    report = next(c for c in out["code_readers"] if c["actor"] == "acme-core.sales.report")
    assert report["confidence"] == "high" and report["path"] == "definitions/report.sqlx"


def test_a_view_definition_job_is_not_a_read(asker):
    out = shown(asker.readers("customer_totals", since="2026-11-01"))
    assert all(r.get("jobs") for r in out["readers"])
    etl = [r for r in out["readers"] if r["principal"] == ETL]
    assert etl == []  # CREATE VIEW moved no data


def test_since_takes_durations_and_dates():
    assert parse_since("90d", NOW).isoformat().startswith("2026-08-30")
    assert parse_since("12w", NOW).isoformat().startswith("2026-09-05")
    assert parse_since("2026-09-01", NOW).isoformat().startswith("2026-09-01")
    assert parse_since(None, NOW) is None
    with pytest.raises(ToolError, match="not a time"):
        parse_since("last tuesday", NOW)


def test_a_window_older_than_the_history_is_named(asker):
    out = shown(asker.readers("customer_totals", since="2y"))
    assert any(u["what"].startswith("reads before 2026-") for u in out["unknown"])


# ------------------------------------------------------------------ principals


def test_the_agent_default_redacts_people_but_not_service_accounts(asker):
    asker.mode = "redact"
    out = shown(asker.readers("customer_totals", since="90d", outside_project=True))
    principals = [r["principal"] for r in out["readers"]]
    assert all(p.startswith("user:") and p.endswith("@acme.example") and "ana" not in p for p in principals)
    assert len(set(principals)) == 2  # two people stay two pseudonyms
    again = shown(asker.readers("customer_totals", since="90d", outside_project=True))
    assert [r["principal"] for r in again["readers"]] == principals  # stable within one index
    writers = shown(asker.writers("stg_orders"))
    assert writers["observed_writers"][0]["principal"] == ETL  # a service account names a job, not a person
    asker.mode = "hide"
    hidden = shown(asker.readers("customer_totals", since="90d", outside_project=True))
    assert "readers" not in hidden and hidden["by_project"][0]["project"] == "acme-bi"
    assert "@" not in json.dumps(hidden)


def test_principal_modes_can_only_get_stricter():
    assert P.stricter("redact", "show") == "redact"
    assert P.stricter("redact", "hide") == "hide"
    assert P.stricter("show", "redact") == "redact"
    assert P.stricter("redact", None) == "redact"
    assert P.kind("serviceAccount:x@p.iam.gserviceaccount.com") == "service_account"
    assert P.kind("user:ana@acme.example") == "user" and P.kind("") == "unknown"
    assert P.normalise("user:ana@acme.example") == "ana@acme.example"


def test_hashed_storage_keeps_no_identity_in_the_file(tmp_path, built):
    path = tmp_path / "hashed.sqlite"
    index = AssetIndex.open(path, hash_principals=True)
    I.ingest_jobs(index, built["jobs"], covers=["acme-core"])
    index.close()
    assert b"ana@acme.example" not in path.read_bytes() and b"acme.example" not in path.read_bytes()
    index = AssetIndex.open_read_only(path)
    out = shown(Asker(index, principals="show", now=NOW).readers("customer_totals", since="90d"))
    assert all(r["principal"].startswith(("user:", "serviceAccount:")) for r in out["readers"])
    index.close()
    with pytest.raises(AssetIndexError, match="stores principals hashed"):
        AssetIndex.open(path, hash_principals=False)


# ------------------------------------------------------------------ writers, freshness, owner


def test_writers_name_the_model_its_file_and_the_job_that_loads_it(asker, built):
    out = shown(asker.writers("stg_orders"))
    [code] = out["code_writers"]
    assert code == {"actor": "acme-core.sales.stg_orders", "kind": "model", "project": "acme-core", "origin": ["declared"],
                    "confidence": "high", "path": "definitions/stg_orders.sqlx", "seen_since": code["seen_since"]}
    assert len(code["seen_since"]) == 10
    [observed] = out["observed_writers"]
    assert observed["jobs"] == 10 and observed["project"] == "acme-core"  # the failed attempt is not a write
    [defined] = out["defined_in"]
    assert defined["path"] == "definitions/stg_orders.sqlx" and defined["kind"] == "table"
    if built["git"]:
        assert "Ana Writer" in defined["last_changed"] and "@" not in defined["last_changed"]
    assert any(u["what"] == "job history for project acme-marketing" for u in out["unknown"])


def test_freshness_from_observed_loads(asker):
    out = shown(asker.freshness("stg_orders"))
    assert out["last_load"] == "2026-11-26T06:00:00Z" and out["typical_interval_hours"] == 24.0
    assert out["counts"]["loads"] == 10 and out["counts"]["failed_loads"] == 1
    assert out["last_failed_attempt"].startswith("2026-11-27")
    assert out["status"] == "failing" and "after the last good one failed" in out["answer"]  # 11-27's attempt failed
    assert out["loaded_by"][0] == {"principal": ETL, "project": "acme-core", "loads": 10, "last": "2026-11-26T06:00:00Z"}


def test_freshness_of_a_view_is_that_of_its_inputs(asker):
    out = shown(asker.freshness("report"))
    assert "is a view" in out["answer"]
    assert out["inputs"] == [{"table": "acme-core.sales.customer_totals", "last_load": None}]
    assert any("show no load" in u["reason"] for u in out["unknown"])


def test_a_table_never_loaded_in_the_history_says_what_it_could_not_see(asker):
    out = shown(asker.freshness("customer_totals"))
    assert out["counts"]["loads"] == 0 and "no load" in out["answer"]
    assert any("streaming inserts" in u["reason"] for u in out["unknown"])


def test_owner_puts_declared_owners_first(asker, built):
    out = shown(asker.owner("stg_orders"))
    owners = out["owners"]
    assert owners[0]["owner"] == "team-sales" and owners[0]["origin"] == "declared" and "labels.owner" in owners[0]["via"]
    assert any(o["owner"] == "@acme/data-eng" and "CODEOWNERS" in o["via"] for o in owners)
    assert any(o["owner"] == ETL and o["origin"] == "observed" for o in owners)
    if built["git"]:
        assert any(o["origin"] == "git" and o["owner"] == "Ana Writer" for o in owners)
    assert "unknown" not in out or not any(u["what"] == "declared owner" for u in out["unknown"])


def test_owner_without_a_declaration_says_so(asker):
    out = shown(asker.owner("acme-analytics.sales.orders"))
    assert any(u["what"] == "declared owner" for u in out["unknown"])
    assert any(u["what"] == "defining file" for u in out["unknown"])


# ------------------------------------------------------------------ where_defined


def test_where_defined_tells_computed_from_passed_through(asker):
    out = shown(asker.where_defined("amount_eur"))
    assert out["computed_in"] == [{"table": "acme-core.sales.stg_orders", "path": "definitions/stg_orders.sqlx", "how": "computed",
                                   "from": ["acme-core.raw.orders_raw.amount"]}]
    assert out["declared_in"][0]["description"] == "Order amount in euros"
    out = shown(asker.where_defined("customer_id"))
    passed = {p["table"] for p in out["passed_through"]}
    assert {"acme-core.sales.customer_totals", "acme-core.sales.report", "acme-core.sales.stg_orders"} <= passed
    out = shown(asker.where_defined("customer_totals.total"))
    assert [c["table"] for c in out["computed_in"]] == ["acme-core.sales.customer_totals"]
    with pytest.raises(ToolError, match="no table in the index has a column") as caught:
        asker.where_defined("amount_euro")
    assert caught.value.extra["candidates"][0] == "amount_eur"


# ------------------------------------------------------------------ references


def test_references_across_code_docs_and_workbooks_with_exact_spans(asker, built):
    out = shown(asker.references("customer_totals", exact=True), 6000)
    kinds = out["counts"]["by_kind"]
    assert kinds["framework_ref"] == 1 and kinds["file_name"] == 1 and kinds["markdown_heading"] == 1 and kinds["qualified_name"] == 2
    root = Path(out["roots"]["1"])
    for ref in out["references"]:
        if ref["kind"] == "file_name":
            assert ref["path"] == "definitions/customer_totals.sqlx" and ref["line"] == 0
            continue
        text = (root / ref["path"]).read_bytes().decode("utf-8")  # offsets count the file's characters, CR LF included
        assert text[ref["offset"]:ref["offset"] + ref["length"]] == ref["text"]
        table_part = [p for p in ref["parts"] if p[0] == "table"][0]
        assert text[table_part[1]:table_part[2]].casefold() == "customer_totals"
    prose = [r for r in out["references"] if r["path"] == "docs/tables.md" and r["line"] == 7]
    assert prose == []  # the bare word in a sentence is not a reference
    workbook = shown(asker.references("acme-analytics.sales.orders"))
    assert workbook["references"][0]["kind"] == "workbook_relation"


def test_references_to_a_name_the_index_does_not_know_are_scanned_now(asker, built):
    out = shown(asker.references("legacy.customer_totals_old"))
    assert "scanned now" in out["answer"] and out["counts"]["references"] == 0
    with pytest.raises(ToolError, match="no single table matches") as caught:
        asker.references("sales.orders")  # two workbook tables end with it
    assert len(caught.value.extra["candidates"]) == 2


def test_scanner_reads_every_reference_form():
    book = NameBook([Target("p.ds.orders", ("p", "ds", "orders"), frozenset({"orders"}), frozenset({("raw", "orders")}))])
    sql = ("SELECT * FROM `p.ds.orders` JOIN `p`.`ds`.`orders` USING (id) JOIN p:ds.orders USING (id) JOIN ds.orders USING (id)\n"
           "-- ${ref(\"orders\")} ${ref(\"ds\", \"orders\")} {{ ref('pkg', 'orders') }} {{ source('raw', 'orders') }}\n"
           "SELECT other.ds.orders, x.p.ds.orders.y FROM p.ds.orders_v2\n")
    found = scan_text(sql, book, path="q.sql")
    assert [(r.kind, r.form) for r in found] == [
        ("qualified_name", "project.dataset.table"), ("qualified_name", "project.dataset.table"), ("qualified_name", "project.dataset.table"),
        ("partial_name", "dataset.table"), ("framework_ref", "table"), ("framework_ref", "dataset.table"), ("framework_ref", "table"),
        ("framework_source", "table")]
    for ref in found:
        assert sql[ref.offset:ref.offset + ref.length] == ref.text
    yaml_text = "models:\n  - name: orders\n    columns:\n      - name: id\n  orders:\n    +materialized: table\n"
    assert [r.kind for r in scan_text(yaml_text, book, path="models/schema.yml")] == ["yaml_name", "yaml_key"]
    md = "## orders\n\nSee [the table](models/orders.md) or `orders`. Orders are counted.\n```\nds.orders\n```\n"
    assert [r.kind for r in scan_text(md, book, path="README.md")] == ["markdown_heading", "markdown_link", "markdown_code", "partial_name"]
    assert scan_text("config { name: \"orders\" }", book, path="definitions/x.sqlx")[0].kind == "config_name"
    generated = scan_text("`p.ds.orders`", book, path="target/compiled/x.sql")
    assert generated[0].generated


def test_yaml_keys_are_found_in_crlf_files_and_links_record_their_text_and_target():
    book = NameBook([Target("p.ds.orders", ("p", "ds", "orders"), frozenset({"orders"}))])
    for newline in ("\n", "\r\n"):  # files saved on Windows end their lines with CR LF
        yaml_text = newline.join(["models:", "  shop:", "    orders:", "      +materialized: table", "  - name: orders  # the model", ""])
        found = scan_text(yaml_text, book, path="dbt_project.yml")
        assert [(r.kind, r.text) for r in found] == [("yaml_key", "orders"), ("yaml_name", "orders")], newline
    md = "[orders](definitions/orders.sqlx) and [orders](https://example.com/orders)\n"
    found = scan_text(md, book, path="README.md")
    assert [(r.kind, r.col) for r in found] == [("markdown_link", 2), ("markdown_link", 22), ("markdown_link", 40)]  # a URL's path is not a file


def test_columns_tags_and_python_keywords_named_like_a_table_are_not_references():
    book = NameBook([Target("p.ds.orders", ("p", "ds", "orders"))])
    yaml_text = "\n".join(["models:", "  - name: customers", "    columns:", "      - name: orders", "        tests: [not_null]",
                           "    tags:", "      - orders", ""])
    assert scan_text(yaml_text, book, path="models/schema.yml") == []
    assert scan_text('report(name="orders", alias="orders")', book, path="tools/report.py") == []
    assert [r.kind for r in scan_text("{{ config(alias='orders') }}", book, path="models/x.sql")] == ["config_name"]


def test_an_unrelated_sqlite_file_is_never_written_to(tmp_path):
    import sqlite3

    other = tmp_path / "app.db"
    with sqlite3.connect(other) as db:
        db.execute("CREATE TABLE users (id INTEGER)")
    before = other.read_bytes()
    with pytest.raises(AssetIndexError, match="not an asset index"):
        AssetIndex.open(other)
    assert other.read_bytes() == before


def test_recorded_options_are_absolute_so_refresh_works_from_anywhere(tmp_path, monkeypatch):
    project = write_files(tmp_path / "project", DATAFORM)
    docs = write_files(tmp_path / "wiki", {"page.md": "See acme-core.sales.customer_totals."})
    monkeypatch.chdir(tmp_path)
    index = AssetIndex.open(tmp_path / "i.sqlite")
    I.ingest_dataform(index, Path("project"), git=False, scan=[Path("wiki")])
    I.rescan_references(index)
    [source] = index.sources()
    assert Path(source["location"]).is_absolute() and all(Path(p).is_absolute() for p in source["options"]["scan"])
    monkeypatch.chdir(docs)
    assert {r["status"] for r in I.refresh(index)} == {"read"}
    wiki = index.rows("SELECT path FROM refs WHERE path LIKE '%page.md'")
    assert wiki and wiki[0]["path"].endswith("wiki/page.md")  # a --scan folder outside the project is recorded by its full path
    index.close()


def test_two_tables_with_one_name_mark_a_bare_ref_ambiguous():
    book = NameBook([Target("p.a.orders", ("p", "a", "orders")), Target("p.b.orders", ("p", "b", "orders"))])
    found = scan_text('${ref("orders")}', book, path="x.sqlx")
    assert {r.asset for r in found} == {"p.a.orders", "p.b.orders"} and all(r.ambiguity == 2 for r in found)


# ------------------------------------------------------------------ edges, refresh, idempotence


def test_edges_carry_origin_first_and_last_seen_and_confidence(built):
    index = AssetIndex.open_read_only(built["path"])
    rows = [dict(r) for r in index.rows("SELECT * FROM edges WHERE asset = 'acme-core.sales.stg_orders'")]
    origins = {(r["relation"], r["actor_kind"], r["origin"]) for r in rows}
    assert ("writes", "model", "declared") in origins and ("writes", "principal", "observed") in origins
    assert ("reads", "model", "declared") in origins and ("reads", "model", "parsed") in origins
    observed = next(r for r in rows if r["origin"] == "observed" and r["relation"] == "writes")
    assert observed["first_seen"] == "2026-11-17T06:00:00Z" and observed["last_seen"] == "2026-11-26T06:00:00Z"
    assert observed["confidence"] == "high" and observed["count"] == 10
    assert all(r["first_seen"] and r["last_seen"] and r["confidence"] in ("high", "medium", "low") for r in rows)
    index.close()


def test_refresh_keeps_first_seen_and_jobs_are_not_counted_twice(tmp_path, built):
    path = tmp_path / "again.sqlite"
    shutil.copy(built["path"], path)
    index = AssetIndex.open(path)
    before = {(r["relation"], r["actor"], r["origin"]): r["first_seen"] for r in index.rows("SELECT * FROM edges WHERE origin != 'observed'")}
    jobs_before = index.rows("SELECT COUNT(*) FROM jobs")[0][0]
    results = I.refresh(index)
    assert {r["status"] for r in results} == {"read"}
    after = {(r["relation"], r["actor"], r["origin"]): r["first_seen"] for r in index.rows("SELECT * FROM edges WHERE origin != 'observed'")}
    assert after == before
    assert index.rows("SELECT COUNT(*) FROM jobs")[0][0] == jobs_before
    summary = next(s for s in index.sources() if s["kind"] == "job_history" and not s["location"].startswith("coverage:"))["summary"]
    assert summary["already_indexed"] == jobs_before and summary.get("jobs", 0) == 0
    index.close()


def test_csv_exports_and_api_job_resources_are_read(tmp_path):
    import csv

    path = tmp_path / "jobs.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, ["job_id", "creation_time", "project_id", "user_email", "statement_type", "referenced_tables",
                                         "destination_table", "query"])
        writer.writeheader()
        writer.writerow({"job_id": "j1", "creation_time": "2026-11-20 10:00:00.123000 UTC", "project_id": "acme-bi", "user_email": "ana@acme.example",
                         "statement_type": "SELECT", "query": "SELECT 1",
                         "referenced_tables": json.dumps([{"project_id": "acme-core", "dataset_id": "sales", "table_id": "orders"}]),
                         "destination_table": json.dumps({"project_id": "acme-bi", "dataset_id": "_6f1c", "table_id": "anon123"})})
    resource = tmp_path / "jobs.json"
    resource.write_text(json.dumps([{
        "jobReference": {"projectId": "acme-core", "jobId": "load_1"}, "user_email": ETL,
        "configuration": {"jobType": "LOAD", "load": {"destinationTable": {"projectId": "acme-core", "datasetId": "raw", "tableId": "events_20261120"}}},
        "statistics": {"creationTime": "1763632800000", "endTime": "1763632860000"},
    }]), encoding="utf-8")
    index = AssetIndex.open(tmp_path / "i.sqlite")
    I.ingest_jobs(index, path)
    I.ingest_jobs(index, resource)
    asker = Asker(index, now=NOW)
    out = shown(asker.readers("acme-core.sales.orders", since="30d"))
    assert out["readers"][0] == {"principal": "ana@acme.example", "project": "acme-bi", "jobs": 1, "first": "2026-11-20T10:00:00Z",
                                 "last": "2026-11-20T10:00:00Z", "confidence": "high"}
    assert index.rows("SELECT COUNT(*) FROM job_refs WHERE role = 'write'")[0][0] == 1  # the anonymous result table is no write
    fresh = shown(asker.freshness("acme-core.raw.events_20261120"))  # a daily shard answers for its folded table
    assert fresh["table"] == "acme-core.raw.events_*" and fresh["last_load"] == "2025-11-20T10:01:00Z"
    assert fresh["statements"] == {"LOAD": 1}
    index.close()


def test_a_source_that_is_gone_keeps_its_rows_and_says_why(tmp_path):
    project = write_files(tmp_path / "gone", DATAFORM)
    index = AssetIndex.open(tmp_path / "i.sqlite")
    I.ingest_dataform(index, project, git=False)
    I.rescan_references(index)
    shutil.rmtree(project)
    results = I.refresh(index)
    assert results[0]["status"].startswith("kept")
    assert index.rows("SELECT COUNT(*) FROM edges")[0][0] > 0
    assert any("is gone" in g["reason"] or "was not found" in g["reason"] for g in index.gaps())
    index.close()


def test_read_only_opening_cannot_change_the_file(built):
    index = AssetIndex.open_read_only(built["path"])
    with pytest.raises(Exception):
        index.db.execute("DELETE FROM edges")
    index.close()
    with pytest.raises(AssetIndexError, match="no asset index"):
        AssetIndex.open_read_only(built["base"] / "missing.sqlite")


def test_table_names_fold_case_skip_temporary_results_and_fold_shards():
    assert table_name("`Acme-Core.Sales.Orders`").key == "acme-core.sales.orders"
    assert table_name("acme-core._abc123.anon") is None and table_name("p.ds.INFORMATION_SCHEMA.JOBS") is None
    shard = table_name("p.ds.events_20260101", fold_shards=True)
    assert shard.key == "p.ds.events_*" and shard.folded_shard
    assert table_name("p.ds.events_20260101").key == "p.ds.events_20260101"
    assert table_name("ds.t", default_project="p").key == "p.ds.t"


# ------------------------------------------------------------------ dbt, scheduled-job SQL


DBT = {
    "dbt_project.yml": "name: shop\nmodel-paths: [models]\n",
    "models/staging/stg_payments.sql": "select id, amount from {{ source('stripe', 'payments') }}\n",
    "models/marts/payments_daily.sql": "{{ config(alias='daily_payments', materialized='table') }}\nselect date(created) as day, sum(amount) as total "
                                       "from {{ ref('stg_payments') }} group by 1\n",
    "models/schema.yml": (
        "version: 2\nmodels:\n  - name: payments_daily\n    meta: {owner: finance-team}\n    columns:\n      - name: total\n"
        "        description: Sum of payments\n  - name: stg_payments\n    config: {group: finance}\n"
        "sources:\n  - name: stripe\n    database: raw-proj\n    schema: stripe_raw\n    tables:\n      - name: payments\n"
        "groups:\n  - name: finance\n    owner: {name: Finance Analytics}\n"
        "exposures:\n  - name: revenue_dashboard\n    type: dashboard\n    owner: {name: BI team}\n    depends_on: [\"ref('payments_daily')\"]\n"
    ),
}


def test_dbt_without_a_manifest_uses_defaults_and_says_so(tmp_path):
    project = write_files(tmp_path / "dbt", DBT)
    index = AssetIndex.open(tmp_path / "i.sqlite")
    I.ingest_dbt(index, project, project="shop-prod", dataset="analytics", git=False)
    I.rescan_references(index)
    asker = Asker(index, now=NOW)
    out = shown(asker.writers("daily_payments"))
    assert out["table"] == "shop-prod.analytics.daily_payments" and out["code_writers"][0]["confidence"] == "medium"
    assert any("manifest" in u["reason"] for u in out["unknown"]) or any(g["what"] == "relation names" for g in index.gaps())
    readers = shown(asker.readers("raw-proj.stripe_raw.payments"))
    assert [c["actor"] for c in readers["code_readers"]] == ["stg_payments"]
    exposure = shown(asker.readers("daily_payments"))
    assert any(c["kind"] == "exposure" and c["actor"] == "revenue_dashboard" for c in exposure["code_readers"])
    assert shown(asker.owner("daily_payments"))["owners"][0]["owner"] == "finance-team"
    assert shown(asker.owner("stg_payments"))["owners"][0]["owner"] == "Finance Analytics"  # through the group
    refs = shown(asker.references("raw-proj.stripe_raw.payments"))
    assert refs["counts"]["by_kind"].get("framework_source") == 1
    index.close()


def test_dbt_manifest_is_read_exactly(tmp_path):
    project = write_files(tmp_path / "dbt", {"dbt_project.yml": "name: shop\n"})
    manifest = {
        "nodes": {
            "model.shop.orders": {"resource_type": "model", "name": "orders", "alias": "orders_v2", "database": "prod", "schema": "marts",
                                  "original_file_path": "models/orders.sql", "depends_on": {"nodes": ["source.shop.raw.orders"]},
                                  "config": {"materialized": "incremental", "meta": {"owner": "orders-team"}},
                                  "columns": {"id": {"name": "id", "data_type": "int64", "description": "Order id"}}},
            "test.shop.unique_orders_id": {"resource_type": "test", "name": "unique_orders_id"},
        },
        "sources": {"source.shop.raw.orders": {"source_name": "raw", "name": "orders", "identifier": "orders_raw", "database": "prod",
                                               "schema": "landing", "original_file_path": "models/sources.yml"}},
        "exposures": {},
    }
    write_files(project, {"target/manifest.json": json.dumps(manifest)})
    index = AssetIndex.open(tmp_path / "i.sqlite")
    summary = I.ingest_dbt(index, project, git=False)
    assert summary["read_from"] == "manifest"
    asker = Asker(index, now=NOW)
    out = shown(asker.writers("prod.marts.orders_v2"))
    assert out["code_writers"][0]["confidence"] == "high" and out["defined_in"][0]["kind"] == "incremental"
    assert shown(asker.owner("orders_v2"))["owners"][0]["owner"] == "orders-team"
    assert shown(asker.where_defined("id"))["declared_in"] == [{"table": "prod.marts.orders_v2", "path": "models/orders.sql",
                                                                  "type": "int64", "description": "Order id"}]
    index.close()


def test_scheduled_job_sql_folder_with_a_manifest(tmp_path):
    folder = write_files(tmp_path / "jobs", {
        "nightly/refresh_dim.sql": "CREATE OR REPLACE TABLE `acme-core.marts.dim_customer` AS SELECT customer_id FROM sales.customer_totals;\n",
        "exports/weekly.sql": "SELECT customer_id, total FROM `acme-core.sales.customer_totals` WHERE total > 100\n",
        "broken.sql": "SELEC oops FROM\n",
        "jobs.yml": "jobs:\n  - file: exports/weekly.sql\n    destination: acme-core.exports.weekly_top\n    owner: crm-team\n    schedule: every monday 06:00\n"
                    "  - file: missing.sql\n",
    })
    index = AssetIndex.open(tmp_path / "i.sqlite")
    I.ingest_sql_jobs(index, folder, project="acme-core", git=False)
    asker = Asker(index, now=NOW)
    dim = shown(asker.writers("dim_customer"))
    assert dim["code_writers"] == [{"actor": "nightly/refresh_dim.sql", "kind": "job_file", "project": "acme-core", "origin": ["parsed"],
                                    "confidence": "medium", "path": "nightly/refresh_dim.sql", "seen_since": dim["code_writers"][0]["seen_since"],
                                    "statement": dim["code_writers"][0]["statement"]}]
    weekly = shown(asker.writers("weekly_top"))
    assert weekly["code_writers"][0]["origin"] == ["declared"] and weekly["code_writers"][0]["schedule"] == "every monday 06:00"
    assert shown(asker.owner("weekly_top"))["owners"][0]["owner"] == "crm-team"
    readers = shown(asker.readers("acme-core.sales.customer_totals"))
    assert {c["actor"] for c in readers["code_readers"]} == {"nightly/refresh_dim.sql", "exports/weekly.sql"}
    gaps = {(g["scope"], g["what"]): g["reason"] for g in index.gaps()}
    assert "missing.sql" in gaps[("source", "manifest")]
    assert "writes no table" in gaps[("file:broken.sql", "destination")] and "could not be read" in gaps[("file:broken.sql", "statements")]
    index.close()


def test_the_job_sql_manifest_reads_the_same_as_for_job_sql(tmp_path):
    # the jobs.yaml that --job-sql reads (job_id, script, defaults, steps) names the same jobs here, with its default dataset
    index = AssetIndex.open(tmp_path / "i.sqlite")
    I.ingest_sql_jobs(index, ROOT / "tests" / "fixtures" / "job_lineage" / "jobs", git=False)
    asker = Asker(index, now=NOW)
    daily = shown(asker.writers("shop-legacy.sandbox.orders_daily"))
    assert daily["table"] == "shop-legacy.sandbox.orders_daily"
    assert [(w["actor"], w.get("project")) for w in daily["code_writers"]] == [("daily_orders.sql", "shop-legacy")]
    assert [d["model"] for d in daily["defined_in"]] == ["daily_orders"]
    clean = shown(asker.writers("orders_clean"))  # unqualified in the script: the manifest's defaults qualify it
    assert clean["table"] == "shop-legacy.sandbox.orders_clean"
    totals = shown(asker.writers("shop-legacy.sandbox.customer_totals"))
    assert {w["actor"] for w in totals["code_writers"]} == {"customer_totals.sql", "customer_totals_backfill.sql"}
    assert not [g for g in index.gaps() if g["what"] == "manifest"]
    index.close()


# ------------------------------------------------------------------ the command line


def test_command_line_end_to_end(tmp_path, capsys):
    project = write_files(tmp_path / "project", DATAFORM)
    jobs = jobs_export(tmp_path)
    index = str(tmp_path / "cli.sqlite")
    assert cli(["--index", index, "ingest", "dataform", str(project), "--no-git"]) == 0
    assert json.loads(capsys.readouterr().out)["read"]["definitions"] >= 4
    assert cli(["--index", index, "ingest", "jobs", str(jobs), "--covers", "acme-core", "--unavailable", "acme-marketing=403 access denied"]) == 0
    capsys.readouterr()
    assert cli(["--index", index, "readers", "customer_totals", "--since", "90d", "--outside-project", "--now", "2026-11-28T00:00:00Z"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {r["principal"] for r in out["readers"]} == {"ana@acme.example", "dave@acme.example"}
    assert any(u["what"] == "job history for project acme-marketing" for u in out["unknown"])
    assert cli(["--index", index, "readers", "customer_totals", "--principals", "redact", "--now", "2026-11-28T00:00:00Z"]) == 0
    assert "ana@" not in capsys.readouterr().out
    assert cli(["--index", index, "references", "stg_orders", "--exact"]) == 0
    refs = json.loads(capsys.readouterr().out)
    assert all("offset" in r for r in refs["references"])
    assert cli(["--index", index, "writers", "no_such_table"]) == 1
    assert "no table named" in json.loads(capsys.readouterr().out)["error"]
    assert cli(["--index", index, "sources"]) == 0
    sources = json.loads(capsys.readouterr().out)
    assert {s["kind"] for s in sources["sources"]} == {"dataform", "job_history"}
    assert cli(["--index", str(tmp_path / "none.sqlite"), "owner", "x"]) == 2
    assert not (tmp_path / "none.sqlite").exists()  # asking never creates an index


def test_codeowners_patterns_follow_last_match_wins(tmp_path):
    write_files(tmp_path, {"CODEOWNERS": "* @all\n/definitions/ @eng\ndefinitions/marts/*.sqlx @marts\n**/legacy/ @legacy\n"})
    _, base, entries = I.read_codeowners(tmp_path)
    assert I.codeowners_match(entries, "README.md")[1] == ["@all"]
    assert I.codeowners_match(entries, "definitions/x.sqlx")[1] == ["@eng"]
    assert I.codeowners_match(entries, "definitions/marts/y.sqlx")[1] == ["@marts"]
    assert I.codeowners_match(entries, "definitions/marts/sub/y.sqlx")[1] == ["@eng"]
    assert I.codeowners_match(entries, "a/legacy/b.sql")[1] == ["@legacy"]


def test_readers_and_writers_under_hide_count_distinct_principals_per_project(tmp_path):
    rows = [
        job(f"r{i}", f"2026-11-2{i}T10:00:00Z", project="acme-bi", user=f"reader{i}@acme.example",
            reads=["acme-core.sales.orders"])
        for i in range(1, 6)
    ] + [
        job(f"w{i}", f"2026-11-2{i}T11:00:00Z", project="acme-bi", user=f"writer{i}@acme.example",
            reads=["acme-core.raw.orders_raw"], dest="acme-core.sales.orders", statement="CREATE_TABLE_AS_SELECT")
        for i in range(1, 6)
    ]
    jobs_file = tmp_path / "jobs.jsonl"
    jobs_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    index = AssetIndex.open(tmp_path / "index.sqlite")
    I.ingest_jobs(index, jobs_file, covers=["acme-core", "acme-bi"])
    asker = Asker(index, principals="hide", now=NOW)

    readers_out = shown(asker.readers("acme-core.sales.orders"))
    assert "readers" not in readers_out
    assert readers_out["counts"]["observed_readers"] == 5
    assert readers_out["by_project"] == [{"project": "acme-bi", "readers": 5, "jobs": 5}]
    assert "@" not in json.dumps(readers_out)

    writers_out = shown(asker.writers("acme-core.sales.orders"))
    assert writers_out["counts"]["observed_writers"] == 5
    assert len(writers_out["observed_writers"]) == 5
    assert all("principal" not in w for w in writers_out["observed_writers"])
    assert "@" not in json.dumps(writers_out)
    index.close()


def test_rescan_records_unreadable_and_too_large_overflow_and_keeps_source_gaps_first(tmp_path, monkeypatch):
    from kumosql.asset_index.references import FileSeen, Walk

    project = write_files(tmp_path / "project", DATAFORM)
    index = AssetIndex.open(tmp_path / "index.sqlite")
    I.ingest_dataform(index, project, git=False)

    fake_walk = Walk(
        files=[FileSeen("definitions/stg_orders.sqlx", 10, "abc", "sqlx", False, True)],
        too_large=[f"aaa_big_{i:02d}.sql" for i in range(25)],
        unreadable=["aaa_secret.sql"],
        truncated=True,
    )
    monkeypatch.setattr(I, "walk_and_scan", lambda *a, **kw: fake_walk)
    I.rescan_references(index)

    gaps = {(g["scope"], g["what"]): g["reason"] for g in index.gaps()}
    assert gaps[("file:aaa_secret.sql", "references")] == "could not be read, not scanned"
    assert "5 more file(s) larger than 2 MB" in gaps[("source:too_large", "references")]
    assert "more files or bytes" in gaps[("source", "references")]

    out = shown(Asker(index, now=NOW).references("stg_orders"))
    unknown_whats = [u["what"] for u in out["unknown"]]
    assert unknown_whats[0] == "references in source"
    assert unknown_whats[1] == "references in source:too_large"
    assert any(u["what"] == "more reference gaps" for u in out["unknown"])
    index.close()
