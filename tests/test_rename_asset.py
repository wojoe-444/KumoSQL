"""``python -m kumosql rename-asset``: plan, apply and check a rename of tables across SQL, Dataform and dbt code, YAML, Markdown
docs and generated files, from the reference records of the asset index (#946)."""

import json
import shutil
from pathlib import Path

import pytest

from kumosql.asset_index import ingest as I
from kumosql.asset_index.rename import KIND_ORDER, RenameError, apply_plan, check, main, make_plan, read_pairs, resolve_pairs
from kumosql.asset_index.store import AssetIndex

ROOT = Path(__file__).resolve().parent.parent
WORKBOOK = ROOT / "tests" / "fixtures" / "bi_workbooks" / "sales_overview.twb"

COMPILED = "dbt/target/compiled/shop/models/payments.sql"
REPO = {
    "dataform/workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
    "dataform/definitions/raw.sqlx": 'config { type: "declaration", database: "acme-core", schema: "raw", name: "orders_raw" }\n',
    "dataform/definitions/orders.sqlx": 'config { type: "table" }\nSELECT order_id, customer_id, amount FROM ${ref("orders_raw")}\n',
    "dataform/definitions/dim_customers.sqlx": (
        'config { type: "table", name: "customers" }\nSELECT customer_id, MAX(order_id) AS last_order FROM ${ref("orders")} GROUP BY 1\n'),
    "dataform/definitions/order_facts.sqlx": (
        'config { type: "table" }\n'
        'SELECT o.order_id, c.last_order FROM ${ref("orders")} o JOIN ${ref("sales", "customers")} c USING (customer_id)\n'
        "-- legacy: acme-core.sales.orders and sales.customers\n"),
    "dbt/dbt_project.yml": "name: shop\nmodel-paths: [models]\nmodels:\n  shop:\n    payments:\n      +materialized: table\n",
    "dbt/models/payments.sql": "select id, amount from {{ source('stripe', 'charges') }}\n",
    "dbt/models/revenue.sql": "select sum(amount) as total from {{ ref('payments') }}\n",
    "dbt/models/schema.yml": (
        "version: 2\nmodels:\n  - name: payments\n    description: One row per payment\n    columns:\n      - name: charges\n"
        "  - name: revenue\nsources:\n  - name: stripe\n    database: raw-proj\n    schema: stripe_raw\n    tables:\n      - name: charges\n"),
    COMPILED: "select id, amount from `raw-proj`.`stripe_raw`.`charges`\n",
    "docs/tables.md": (
        "# Tables\n\n## orders\n\nBuilt in [orders](../dataform/definitions/orders.sqlx); see also "
        "[the customers table](../dataform/definitions/dim_customers.sqlx).\n"
        "Query `acme-core.sales.orders` or sales.customers; `payments` feeds `revenue`.\n"
        "Payments come from raw-proj.stripe_raw.charges.\nThe orders and the customers in a sentence are prose.\n"),
}
FOUR = ["acme-core.sales.orders", "orders_v2", "sales.customers", "clients", "shop-prod.analytics.payments", "payments_v2",
        "raw-proj.stripe_raw.charges", "charges_v2"]


def write_files(folder: Path, files: dict) -> Path:
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")  # CR LF on Windows: the edits must keep the file's line ends
    return folder


def build(base: Path, files: dict = REPO, *, docs: bool = True, scan_docs_twice: bool = False) -> Path:
    repo = write_files(base / "repo", files)
    path = base / "assets.sqlite"
    index = AssetIndex.open(path)
    I.ingest_dataform(index, repo / "dataform", git=False)
    if (repo / "dbt").is_dir():
        I.ingest_dbt(index, repo / "dbt", project="shop-prod", dataset="analytics", git=False)
    if docs and (repo / "docs").is_dir():
        I.ingest_docs(index, repo / "docs")
    if scan_docs_twice:
        I.ingest_docs(index, repo / "dataform" / "docs")
    I.rescan_references(index)
    index.close()
    return path


def snapshot(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def run(capsys, *args):
    code = main([str(a) for a in args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def read(repo: Path, name: str) -> str:
    return (repo / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------ the issue's "done when"


def test_a_four_table_rename_is_one_plan_one_apply_and_a_clean_check(tmp_path, capsys):
    index = build(tmp_path)
    repo = tmp_path / "repo"
    before = snapshot(repo)
    plan_file = tmp_path / "rename.json"
    code, out, _ = run(capsys, "--index", index, *FOUR, "--plan", "--edit-generated", "-o", plan_file)
    assert code == 0 and "READY" in out
    assert snapshot(repo) == before  # a plan writes nothing
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    assert [r["new"] for r in plan["renames"]] == ["acme-core.sales.orders_v2", "acme-core.sales.clients", "shop-prod.analytics.payments_v2",
                                                    "raw-proj.stripe_raw.charges_v2"]
    assert set(plan["summary"]["by_kind"]) == {"framework_ref", "framework_source", "qualified_name", "partial_name", "config_name", "yaml_name",
                                               "yaml_key", "markdown_link", "markdown_heading", "markdown_code", "file_name", "generated"}
    groups = ["generated" if r.get("generated") else r["kind"] for r in plan["references"]]
    assert groups == sorted(groups, key=KIND_ORDER.index)  # sorted by kind, generated files last
    titles = [out.index(title) for title in ("framework references", "dbt source()", "project.dataset.table", "dataset.table names",
                                             "config names", "YAML names", "YAML keys", "Markdown links", "Markdown headings",
                                             "Markdown inline code", "file names", "generated files")]
    assert titles == sorted(titles)
    assert {r["action"] for r in plan["references"]} == {"edit", "rename_file"}
    assert plan["summary"]["files_to_rename"] == 3 and all(len(f["sha256"]) == 64 for f in plan["files"])

    code, out, _ = run(capsys, "--apply", plan_file)
    assert code == 0 and "APPLIED: 8 file(s) edited, 3 renamed" in out and "CHECK PASSED" in out
    assert not (repo / "dataform/definitions/orders.sqlx").exists()
    assert read(repo, "dataform/definitions/orders_v2.sqlx") == REPO["dataform/definitions/orders.sqlx"]
    assert read(repo, "dataform/definitions/dim_customers.sqlx") == (
        'config { type: "table", name: "clients" }\nSELECT customer_id, MAX(order_id) AS last_order FROM ${ref("orders_v2")} GROUP BY 1\n')
    assert read(repo, "dataform/definitions/order_facts.sqlx") == (
        'config { type: "table" }\n'
        'SELECT o.order_id, c.last_order FROM ${ref("orders_v2")} o JOIN ${ref("sales", "clients")} c USING (customer_id)\n'
        "-- legacy: acme-core.sales.orders_v2 and sales.clients\n")
    assert read(repo, "dbt/dbt_project.yml") == "name: shop\nmodel-paths: [models]\nmodels:\n  shop:\n    payments_v2:\n      +materialized: table\n"
    assert not (repo / "dbt/models/payments.sql").exists()
    assert read(repo, "dbt/models/payments_v2.sql") == "select id, amount from {{ source('stripe', 'charges_v2') }}\n"
    assert read(repo, "dbt/models/revenue.sql") == "select sum(amount) as total from {{ ref('payments_v2') }}\n"
    schema = read(repo, "dbt/models/schema.yml")
    assert "  - name: payments_v2\n" in schema and "      - name: charges_v2\n" in schema
    assert "    columns:\n      - name: charges\n" in schema  # a column named like a table is not a reference
    assert read(repo, "dbt/target/compiled/shop/models/payments_v2.sql") == "select id, amount from `raw-proj`.`stripe_raw`.`charges_v2`\n"
    assert read(repo, "docs/tables.md") == (
        "# Tables\n\n## orders_v2\n\nBuilt in [orders_v2](../dataform/definitions/orders_v2.sqlx); see also "
        "[the customers table](../dataform/definitions/dim_customers.sqlx).\n"
        "Query `acme-core.sales.orders_v2` or sales.clients; `payments_v2` feeds `revenue`.\n"
        "Payments come from raw-proj.stripe_raw.charges_v2.\nThe orders and the customers in a sentence are prose.\n")

    # the check doubles as a CI check: from the plan, from the names and the index, and from the names alone
    assert run(capsys, "--check", plan_file)[0] == 0
    assert run(capsys, "--index", index, *FOUR, "--check")[0] == 0
    code, out, _ = run(capsys, *FOUR, "--check", "--root", repo, "--json")
    assert code == 0 and json.loads(out)["passed"]
    refreshed = AssetIndex.open(index)
    assert {r["status"] for r in I.refresh(refreshed)} == {"read"}
    defined = {row["asset"] for row in refreshed.rows("SELECT asset FROM definitions")}
    assert "acme-core.sales.orders_v2" in defined and "acme-core.sales.orders" not in defined
    assert refreshed.rows("SELECT * FROM refs WHERE asset = 'acme-core.sales.orders'") == []
    refreshed.close()
    assert run(capsys, "--index", index, *FOUR, "--check")[0] == 0  # and the refreshed index agrees


def test_the_check_fails_while_any_old_reference_is_left(tmp_path, capsys):
    index = build(tmp_path)
    repo = tmp_path / "repo"
    plan_file = tmp_path / "rename.json"
    assert run(capsys, "--index", index, *FOUR, "--plan", "--edit-generated", "-o", plan_file)[0] == 0
    assert run(capsys, "--apply", plan_file)[0] == 0
    (repo / "dbt/models/late.sql").write_text("select * from {{ ref('payments') }} join `acme-core.sales.orders` using (id)\n", encoding="utf-8")
    code, out, _ = run(capsys, "--check", plan_file, "--json")
    result = json.loads(out)
    assert code == 1 and not result["passed"]
    assert {(i["path"], i["kind"], i["should_be"]) for i in result["left"]} == {
        ("models/late.sql", "framework_ref", "ref('payments_v2')"), ("models/late.sql", "qualified_name", "`acme-core.sales.orders_v2`")}
    code, out, _ = run(capsys, "--check", plan_file)
    assert code == 1 and "CHECK FAILED" in out and "models/late.sql:1:" in out


# ------------------------------------------------------------------ safety


def test_a_file_changed_after_the_plan_refuses_the_whole_apply(tmp_path, capsys):
    index = build(tmp_path)
    repo = tmp_path / "repo"
    plan_file = tmp_path / "rename.json"
    assert run(capsys, "--index", index, *FOUR, "--plan", "-o", plan_file)[0] == 0
    changed = repo / "dbt/models/revenue.sql"
    changed.write_text(changed.read_text(encoding="utf-8") + "-- edited by someone else\n", encoding="utf-8")
    before = snapshot(repo)
    code, out, _ = run(capsys, "--apply", plan_file)
    assert code == 3 and "REFUSED: nothing was written" in out and "revenue.sql: changed since the plan was made" in out
    assert snapshot(repo) == before  # not one file written, not one renamed

    code, out, _ = run(capsys, "--index", index, *FOUR, "--plan")  # the index still has the old hash
    assert code == 3 and "NOT READY" in out and "changed since the index read it" in out
    code, out, _ = run(capsys, "--index", index, *FOUR, "--apply", "--rescan", "--edit-generated")
    assert code == 0, out
    assert read(repo, "dbt/models/revenue.sql") == "select sum(amount) as total from {{ ref('payments_v2') }}\n-- edited by someone else\n"


def test_a_file_rename_never_replaces_an_existing_file(tmp_path, capsys):
    index = build(tmp_path)
    repo = tmp_path / "repo"
    plan_file = tmp_path / "rename.json"
    assert run(capsys, "--index", index, "acme-core.sales.orders", "orders_v2", "--plan", "-o", plan_file)[0] == 0
    squatter = repo / "dataform/definitions/orders_v2.sqlx"
    squatter.write_text("-- someone else's file\n", encoding="utf-8")
    before = snapshot(repo)
    code, out, _ = run(capsys, "--apply", plan_file)
    assert code == 3 and "a file of that name exists" in out and snapshot(repo) == before
    code, out, _ = run(capsys, "--index", index, "acme-core.sales.orders", "orders_v2", "--plan", "--json")
    plan = json.loads(out)
    assert code == 3 and not plan["ready"] and any("already exists" in r["reason"] for r in plan["refused"])
    assert [r["action"] for r in plan["references"] if r["kind"] == "file_name"] == ["conflict"]


def test_byte_order_marks_and_crlf_line_ends_are_kept(tmp_path, capsys):
    files = {
        "dataform/workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
        "dataform/definitions/orders.sqlx": b'\xef\xbb\xbfconfig { type: "table" }\r\nSELECT 1 AS id\r\n',
        "dataform/definitions/report.sqlx": b'\xef\xbb\xbfconfig { type: "view" }\r\n-- r\xc3\xa9sum\xc3\xa9\r\nSELECT id FROM ${ref("orders")}\r\n',
    }
    index = build(tmp_path, files)
    assert run(capsys, "--index", index, "sales.orders", "orders_v2", "--apply")[0] == 0
    assert (tmp_path / "repo/dataform/definitions/report.sqlx").read_bytes() == (
        b'\xef\xbb\xbfconfig { type: "view" }\r\n-- r\xc3\xa9sum\xc3\xa9\r\nSELECT id FROM ${ref("orders_v2")}\r\n')
    assert (tmp_path / "repo/dataform/definitions/orders_v2.sqlx").read_bytes() == files["dataform/definitions/orders.sqlx"]


def test_one_file_seen_by_two_sources_is_edited_once(tmp_path, capsys):
    files = {
        "dataform/workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
        "dataform/definitions/orders.sqlx": 'config { type: "table" }\nSELECT 1 AS id\n',
        "dataform/docs/orders.md": "## orders\n\nSee acme-core.sales.orders and `orders`.\n",
    }
    index = build(tmp_path, files, scan_docs_twice=True)  # docs/ is in the project and also a docs source of its own
    opened = AssetIndex.open_read_only(index)
    assert len(opened.rows("SELECT * FROM refs WHERE kind = 'markdown_heading'")) == 2
    plan = make_plan(opened, [("acme-core.sales.orders", "orders_v2")])
    opened.close()
    assert plan["ready"] and sum(1 for r in plan["references"] if r["kind"] == "markdown_heading") == 1
    assert [f["rename_to"].rsplit("/", 1)[1] for f in plan["files"] if f["rename_to"]] == ["orders_v2.sqlx", "orders_v2.md"]
    result = apply_plan(plan)
    assert result["applied"] and not result["failed"]
    assert read(tmp_path / "repo", "dataform/docs/orders_v2.md") == "## orders_v2\n\nSee acme-core.sales.orders_v2 and `orders_v2`.\n"


def test_overlapping_edits_refuse_the_file_and_identical_ones_collapse():
    from kumosql.asset_index.rename import _File, _Planner

    planner = _Planner.__new__(_Planner)
    planner.refused = []
    same = _File(Path("a.sql"), "a.sql", 1, "", False, edits=[(4, 10, "orders", "o2"), (4, 10, "orders", "o2")])
    planner.overlaps(same)
    assert same.edits == [(4, 10, "orders", "o2")] and planner.refused == []
    clash = _File(Path("b.sql"), "b.sql", 1, "", False, edits=[(0, 10, "ds.orders", "ds.o2"), (3, 10, "orders", "o3")])
    planner.overlaps(clash)
    assert clash.edits == [] and "two edits overlap" in planner.refused[0]["reason"]


def test_a_new_name_that_contains_another_old_name_is_renamed_once(tmp_path):
    index = build(tmp_path)
    pairs = [("acme-core.sales.orders", "customers_by_order"), ("acme-core.sales.customers", "clients")]
    opened = AssetIndex.open_read_only(index)
    plan = make_plan(opened, pairs)
    opened.close()
    assert apply_plan(plan)["applied"]
    facts = read(tmp_path / "repo", "dataform/definitions/order_facts.sqlx")
    assert "${ref(\"customers_by_order\")} o JOIN ${ref(\"sales\", \"clients\")}" in facts
    assert "-- legacy: acme-core.sales.customers_by_order and sales.clients\n" in facts
    roots = [Path(r) for r in plan["roots"]]
    assert check(resolve_pairs(None, pairs), roots, ignore_generated=True)["passed"]


def test_an_unready_plan_is_never_applied():
    result = apply_plan({"ready": False, "refused": [{"reason": "stale"}], "files": [{"file": "x"}]})
    assert not result["applied"] and result["refused"] == [{"reason": "stale"}] and result["written"] == []


# ------------------------------------------------------------------ what a plan leaves alone


def test_generated_files_are_left_to_regenerate_and_the_check_says_so(tmp_path, capsys):
    index = build(tmp_path)
    repo = tmp_path / "repo"
    code, out, _ = run(capsys, "--index", index, *FOUR, "--plan", "--json")
    plan = json.loads(out)
    generated = [r for r in plan["references"] if r.get("generated")]
    assert code == 0 and {r["action"] for r in generated} == {"regenerate"} and {r["kind"] for r in generated} == {"file_name", "qualified_name"}
    code, out, _ = run(capsys, "--index", index, *FOUR, "--apply")
    assert code == 1 and "2 to regenerate" in out and "in generated files (2)" in out and "regenerate the generated files" in out
    assert read(repo, COMPILED) == REPO[COMPILED]  # not edited by hand
    assert run(capsys, "--index", index, *FOUR, "--check", "--ignore-generated")[0] == 0
    (repo / COMPILED).unlink()  # what dbt compile writes after the rename
    write_files(repo, {"dbt/target/compiled/shop/models/payments_v2.sql": "select id, amount from `raw-proj`.`stripe_raw`.`charges_v2`\n"})
    assert run(capsys, "--index", index, *FOUR, "--check")[0] == 0


AMBIGUOUS = {
    "dataform/workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
    "dataform/definitions/orders.sqlx": 'config { type: "table" }\nSELECT 1 AS id\n',
    "dataform/definitions/archive_orders.sqlx": 'config { type: "table", schema: "archive", name: "orders" }\nSELECT 2 AS id\n',
    "dataform/definitions/report.sqlx": 'config { type: "view" }\nSELECT * FROM ${ref("orders")} JOIN `acme-core.sales.orders` USING (id)\n',
}


def test_a_reference_that_may_name_another_table_is_left_unless_asked(tmp_path, capsys):
    index = build(tmp_path, AMBIGUOUS)
    repo = tmp_path / "repo"
    code, out, _ = run(capsys, "--index", index, "acme-core.sales.orders", "orders_v2", "--plan", "--json")
    plan = json.loads(out)
    actions = {(r["path"], r["kind"]): r for r in plan["references"]}
    ref = actions[("definitions/report.sqlx", "framework_ref")]
    assert ref["action"] == "ambiguous" and ref["may_also_name"] == ["acme-core.archive.orders"] and "--include-ambiguous" in ref["reason"]
    assert actions[("definitions/report.sqlx", "qualified_name")]["action"] == "edit"
    assert actions[("definitions/orders.sqlx", "file_name")]["action"] == "rename_file"  # the file that defines it names it
    assert ("definitions/archive_orders.sqlx", "config_name") not in actions  # that name: is the other table's
    code, out, _ = run(capsys, "--index", index, "acme-core.sales.orders", "orders_v2", "--apply")
    assert code == 0 and "ambiguous (not counted" in out  # listed, and not a failure: it may name the other table
    assert read(repo, "dataform/definitions/report.sqlx") == (
        'config { type: "view" }\nSELECT * FROM ${ref("orders")} JOIN `acme-core.sales.orders_v2` USING (id)\n')
    assert read(repo, "dataform/definitions/archive_orders.sqlx") == AMBIGUOUS["dataform/definitions/archive_orders.sqlx"]


def test_include_ambiguous_renames_them_too(tmp_path, capsys):
    index = build(tmp_path, AMBIGUOUS)
    assert run(capsys, "--index", index, "acme-core.sales.orders", "orders_v2", "--apply", "--include-ambiguous")[0] == 0
    assert '${ref("orders_v2")}' in read(tmp_path / "repo", "dataform/definitions/report.sqlx")


def test_a_dataset_move_edits_qualified_names_keeps_bare_ones_and_names_the_definition(tmp_path):
    index = build(tmp_path)
    opened = AssetIndex.open_read_only(index)
    plan = make_plan(opened, [("acme-core.sales.orders", "acme-core.archive.orders")])
    opened.close()
    by = {(r["path"], r["kind"], r["line"], r["col"]): r for r in plan["references"]}
    assert {r["action"] for k, r in by.items() if k[1] in ("framework_ref", "file_name", "markdown_heading")} == {"keep"}
    edited = sorted(r["new"] for r in plan["references"] if r["action"] == "edit")
    assert edited == ["`acme-core.archive.orders`", "acme-core.archive.orders"]
    assert [(c["path"], c["table"]) for c in plan["check_by_hand"]] == [("definitions/orders.sqlx", "acme-core.sales.orders")]
    assert apply_plan(plan)["applied"]
    roots = [Path(r) for r in plan["roots"]]
    assert check(resolve_pairs(None, [("acme-core.sales.orders", "acme-core.archive.orders")]), roots)["passed"]


def test_a_model_name_that_is_not_the_table_name_stays(tmp_path, capsys):
    files = {
        "dataform/workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
        "dbt/dbt_project.yml": "name: shop\n",
        "dbt/models/payments_daily.sql": "{{ config(alias='daily_payments') }}\nselect 1 as day\n",
        "dbt/models/report.sql": "select * from {{ ref('payments_daily') }}\n",
    }
    index = build(tmp_path, files)
    code, out, _ = run(capsys, "--index", index, "shop-prod.analytics.daily_payments", "payments_by_day", "--apply", "--json")
    result = json.loads(out)
    assert code == 0 and result["check"]["passed"] and result["check"]["kept"] == 2  # ref('payments_daily') and the file name
    repo = tmp_path / "repo"
    assert read(repo, "dbt/models/payments_daily.sql") == "{{ config(alias='payments_by_day') }}\nselect 1 as day\n"
    assert read(repo, "dbt/models/report.sql") == files["dbt/models/report.sql"]


def test_markdown_links_follow_the_file_they_point_to(tmp_path, capsys):
    files = {
        "dataform/workflow_settings.yaml": "defaultProject: acme-core\ndefaultDataset: sales\n",
        "dataform/definitions/orders.sqlx": 'config { type: "table" }\nSELECT 1 AS id\n',
        "docs/specs/orders.pdf": b"%PDF-1.4\n",
        "docs/index.md": ("[orders](../dataform/definitions/orders.sqlx)\n[the spec](specs/orders.pdf)\n[old page](wiki/orders.md)\n"
                          "[console](https://console.example.com/acme-core.sales.orders)\n"),
    }
    index = build(tmp_path, files)
    opened = AssetIndex.open_read_only(index)
    plan = make_plan(opened, [("acme-core.sales.orders", "orders_v2")])
    opened.close()
    links = {(r["line"], r["col"]): r for r in plan["references"] if r["kind"] == "markdown_link"}
    assert links[(1, 2)]["action"] == "edit" and links[(1, 34)]["action"] == "edit"  # the text, and the target of a renamed file
    assert links[(2, 18)]["action"] == "keep" and "does not rename" in links[(2, 18)]["reason"]  # an existing file that keeps its name
    assert links[(3, 17)]["action"] == "edit"  # not a file here
    assert links[(4, 39)]["action"] == "keep" and "URL" in links[(4, 39)]["reason"]
    assert apply_plan(plan)["applied"]
    assert read(tmp_path / "repo", "docs/index.md") == (
        "[orders_v2](../dataform/definitions/orders_v2.sqlx)\n[the spec](specs/orders.pdf)\n[old page](wiki/orders_v2.md)\n"
        "[console](https://console.example.com/acme-core.sales.orders)\n")
    assert run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", tmp_path / "repo")[0] == 0


def test_workbook_data_sources_are_routed_to_workbook_patch(tmp_path, capsys):
    from kumosql.bi_workbook.cli import main as workbook

    books = tmp_path / "books"
    books.mkdir()
    book = books / "sales_overview.twb"
    shutil.copy(WORKBOOK, book)
    docs = write_files(tmp_path / "docs", {"orders.md": "Read from acme-analytics.sales.orders.\n"})
    index = AssetIndex.open(tmp_path / "assets.sqlite")
    I.ingest_workbooks(index, [books])
    I.ingest_docs(index, docs)
    I.rescan_references(index)
    index.close()
    pairs = ["--index", tmp_path / "assets.sqlite", "acme-analytics.sales.orders", "orders_v2"]
    plan_file = tmp_path / "rename.json"
    code, out, _ = run(capsys, *pairs, "--plan", "-o", plan_file)
    assert code == 0 and "BI workbook data sources (1)" in out
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    [routed] = plan["workbooks"]
    assert routed["datasource"] == "Orders (sales)" and routed["command"].endswith(
        'swap-datasource "Orders (sales)" --table acme-analytics.sales.orders=acme-analytics.sales.orders_v2 --apply')
    before = book.read_bytes()
    code, out, _ = run(capsys, "--apply", plan_file)
    assert code == 1 and "workbook data sources still reading an old table (1)" in out
    assert book.read_bytes() == before  # rename-asset never edits a workbook
    assert read(tmp_path, "docs/orders.md") == "Read from acme-analytics.sales.orders_v2.\n"  # its name may mean acme-bi's orders
    assert [r["action"] for r in plan["references"] if r["kind"] == "file_name"] == ["ambiguous"]
    assert run(capsys, "--check", plan_file, "--ignore-workbooks")[0] == 0
    assert workbook(["patch", str(book), "swap-datasource", "Orders (sales)", "--table",
                     "acme-analytics.sales.orders=acme-analytics.sales.orders_v2", "--apply"]) == 0
    capsys.readouterr()
    assert run(capsys, "--check", plan_file)[0] == 0


# ------------------------------------------------------------------ names and usage


def test_batches_the_check_could_not_tell_apart_are_refused(tmp_path, capsys):
    index = build(tmp_path)
    for names, message in [
        (["acme-core.sales.orders", "customers", "acme-core.sales.customers", "orders"], "a chain or a swap"),
        (["acme-core.sales.orders", "payments", "shop-prod.analytics.payments", "payments_v2"], "rename in two batches"),
        (["acme-core.sales.orders", "orders_v2", "acme-core.sales.orders", "orders_v3"], "named twice"),
        (["acme-core.sales.orders", "x", "acme-core.sales.customers", "x"], "would both be renamed to"),
        (["sales.orders", "Sales.Orders"], "changes only the case"),
        (["sales.orders", "sales.orders"], "renamed to itself"),
        (["sales.orders", "orders v2"], "is not a table name"),
        (["sales.nope", "x"], "not a table the asset index knows"),
        (["sales.orders"], "names come in pairs"),
    ]:
        code, out, err = run(capsys, "--index", index, *names, "--plan")
        assert code == 2 and message in err and out == "", (names, err)
    plan_file = tmp_path / "p.json"
    plan_file.write_text("{}", encoding="utf-8")
    assert "not a rename plan" in run(capsys, "--apply", plan_file)[2]
    assert "not both" in run(capsys, "--apply", plan_file, "a", "b")[2]
    assert "cannot be read" in run(capsys, "--apply", tmp_path / "missing.json")[2]
    code, _, err = run(capsys, "--index", tmp_path / "none.sqlite", "a", "b", "--plan")
    assert code == 2 and "no asset index" in err and not (tmp_path / "none.sqlite").exists()
    assert "needs a plan file" in run(capsys, "--check")[2]


def test_pairs_come_from_the_command_line_and_from_files(tmp_path):
    (tmp_path / "pairs.txt").write_text("# renames\nsales.orders orders_v2\nsales.customers,clients\nraw.a = raw.b\nx -> y  # trailing\n", encoding="utf-8")
    (tmp_path / "pairs.json").write_text('{"renames": [{"old": "a.b", "new": "a.c"}, ["d.e", "d.f"]]}', encoding="utf-8")
    (tmp_path / "pairs.yml").write_text("sales.orders: orders_v2\nsales.customers: clients\n", encoding="utf-8")
    assert read_pairs(["p.d.t", "t2"], tmp_path / "pairs.txt") == [
        ("p.d.t", "t2"), ("sales.orders", "orders_v2"), ("sales.customers", "clients"), ("raw.a", "raw.b"), ("x", "y")]
    assert read_pairs([], tmp_path / "pairs.json") == [("a.b", "a.c"), ("d.e", "d.f")]
    assert read_pairs([], tmp_path / "pairs.yml") == [("sales.orders", "orders_v2"), ("sales.customers", "clients")]
    (tmp_path / "bad.txt").write_text("one two three\n", encoding="utf-8")
    with pytest.raises(RenameError, match="line 1"):
        read_pairs([], tmp_path / "bad.txt")


def test_new_names_keep_the_parts_they_leave_out():
    [rename] = resolve_pairs(None, [("acme-core.sales.orders", "orders_v2")])
    assert rename.new == "acme-core.sales.orders_v2"
    [rename] = resolve_pairs(None, [("acme-core.sales.orders", "archive.orders")])
    assert rename.new_parts == ("acme-core", "archive", "orders")
    [rename] = resolve_pairs(None, [("`acme-core`.`sales`.`orders`", "other-proj:sales.orders")])
    assert rename.new == "other-proj.sales.orders"


def test_a_ci_check_needs_no_index(tmp_path, capsys):
    repo = write_files(tmp_path / "repo", {"models/a.sql": "select * from `acme-core.sales.orders`\n", "README.md": "## orders\n"})
    code, out, _ = run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", repo)
    assert code == 1 and "2 old reference(s) left" in out
    write_files(repo, {"models/a.sql": "select * from `acme-core.sales.orders_v2`\n", "README.md": "## orders_v2\n"})
    assert run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", repo)[0] == 0


def test_help_says_it_previews_by_default(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert stop.value.code == 0 and "PREVIEW BY DEFAULT" in text and "Only --apply edits the project folder" in text


def test_check_fails_when_root_is_missing_or_workbook_is_unreadable(tmp_path, capsys):
    missing = tmp_path / "does_not_exist"
    code, out, _ = run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", missing, "--json")
    result = json.loads(out)
    assert code == 1 and result["passed"] is False and result["check"] == "incomplete"
    assert any("gone" in item["reason"] for item in result["not_searched"])
    code, out, _ = run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", missing)
    assert code == 1 and "CHECK FAILED" in out and "CHECK PASSED" not in out and "not searched" in out

    repo = write_files(tmp_path / "repo", {"models/a.sql": "select * from `acme-core.sales.orders_v2`\n", "bad.twb": "not xml <<<"})
    code, out, _ = run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", repo, "--json")
    result = json.loads(out)
    assert code == 1 and result["passed"] is False and result["check"] == "incomplete"
    assert any("workbook not read" in item["reason"] for item in result["not_searched"])
    code, out, _ = run(capsys, "acme-core.sales.orders", "orders_v2", "--check", "--root", repo)
    assert code == 1 and "CHECK FAILED" in out and "CHECK PASSED" not in out


def test_plan_prioritizes_source_gaps_and_renders_unknown_warnings(tmp_path, capsys):
    index_path = build(tmp_path)
    index = AssetIndex.open(index_path)
    sid = index.sources()[0]["id"]
    for i in range(25):
        index.add_gap(sid, f"file:aaa_big_{i:02d}.sql", "references", "larger than 2 MB, not scanned")
    index.add_gap(sid, "source", "references", "the folder has more files or bytes than one scan reads; later files were not scanned")
    index.commit()
    plan = make_plan(index, [("acme-core.sales.orders", "orders_v2")])
    index.close()

    whats = [item["what"] for item in plan["unknown"]]
    assert whats[0] == "references in source"
    assert any("more reference gap" in w for w in whats)

    code, out, _ = run(capsys, "--index", index_path, "acme-core.sales.orders", "orders_v2", "--plan")
    assert code == 0 and "unknown:" in out and "references in source" in out
