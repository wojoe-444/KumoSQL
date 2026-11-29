"""The asset-index tools of the agent-facing server: read-only, bounded, redacted by default, usable with no project."""

import hashlib
import json
import shutil

import pytest

from kumosql import mcp_server

mcp_server.load_tools()  # register the tools in the server's order before any tool module is imported on its own

from kumosql import mcp_answers  # noqa: E402
from kumosql.asset_index import ingest as I  # noqa: E402
from kumosql.asset_index.store import AssetIndex  # noqa: E402
from kumosql.mcp_session import Session  # noqa: E402
from kumosql.pipeline_loading import load_sqlx_project  # noqa: E402

from test_asset_index import DATAFORM, ETL, jobs_export, write_files  # noqa: E402

ASSET_TOOLS = ("writers", "readers", "freshness", "owner", "where_defined", "references")


def rpc(server, method, params=None, ident=1):
    message = {"jsonrpc": "2.0", "method": method, "id": ident}
    if params is not None:
        message["params"] = params
    return server.handle(message)


def ask(server, tool, **arguments):
    result = rpc(server, "tools/call", {"name": tool, "arguments": arguments})["result"]
    text = result["content"][0]["text"]
    return json.loads(text), result["isError"], len(text.encode("utf-8"))


@pytest.fixture(scope="module")
def index_file(tmp_path_factory):
    base = tmp_path_factory.mktemp("mcp_assets")
    project = write_files(base / "project", DATAFORM)
    index = AssetIndex.open(base / "assets.sqlite")
    I.ingest_dataform(index, project, git=False)
    I.ingest_jobs(index, jobs_export(base), covers=["acme-core", "acme-bi"], unavailable={"acme-marketing": "403 access denied"})
    I.rescan_references(index)
    index.close()
    return base / "assets.sqlite"


def test_the_asset_tools_answer_from_the_index_file_with_no_project_and_never_change_it(index_file):
    before = hashlib.sha256(index_file.read_bytes()).hexdigest()
    server = mcp_server.AgentServer(Session(asset_index=index_file))
    listed = {tool["name"]: tool for tool in rpc(server, "tools/list")["result"]["tools"]}
    for name in ASSET_TOOLS:
        assert listed[name]["annotations"]["readOnlyHint"] and not listed[name]["annotations"]["openWorldHint"]
    calls = [("writers", {"table": "stg_orders"}), ("readers", {"table": "customer_totals", "since": "3650d", "outside_project": True}),
             ("freshness", {"table": "stg_orders"}), ("owner", {"table": "stg_orders"}), ("where_defined", {"column": "amount_eur"}),
             ("references", {"name": "customer_totals"}), ("references", {"name": "customer_totals", "exact": True})]
    for name, arguments in calls:
        body, failed, size = ask(server, name, **arguments)
        assert not failed, (name, body)
        assert size <= mcp_answers.DEFAULT_BYTES, (name, size)
        assert body["next"], name
    assert hashlib.sha256(index_file.read_bytes()).hexdigest() == before
    # a tool that needs the project still says none is loaded
    body, failed, _ = ask(server, "describe_table", table="stg_orders")
    assert failed and "project" in json.dumps(body)


def test_people_are_pseudonymised_for_agents_unless_the_operator_says_otherwise(index_file):
    server = mcp_server.AgentServer(Session(asset_index=index_file))
    body, _, _ = ask(server, "readers", table="customer_totals", since="3650d", outside_project=True)
    principals = [r["principal"] for r in body["readers"]]
    assert principals and all(p.startswith("user:") and "ana" not in p for p in principals)
    assert body["principals"] == "redact"
    writers, _, _ = ask(server, "writers", table="stg_orders")
    assert writers["observed_writers"][0]["principal"] == ETL
    # an argument can make an answer stricter, never looser
    loose, _, _ = ask(server, "readers", table="customer_totals", principals="show")
    assert loose["principals"] == "redact" and "ana@" not in json.dumps(loose)
    hidden, _, _ = ask(server, "readers", table="customer_totals", principals="hide")
    assert "@" not in json.dumps(hidden["by_project"]) and "readers" not in hidden
    shown_server = mcp_server.AgentServer(Session(asset_index=index_file, principals="show"))
    body, _, _ = ask(shown_server, "readers", table="customer_totals", since="3650d", outside_project=True)
    assert "ana@acme.example" in {r["principal"] for r in body["readers"]}


def test_the_gap_from_the_issue_reaches_the_agent(index_file):
    server = mcp_server.AgentServer(Session(asset_index=index_file))
    body, failed, _ = ask(server, "readers", table="customer_totals", since="90d", outside_project=True)
    assert not failed
    assert {"what": "job history for project acme-marketing", "reason": "not accessible: 403 access denied"} in body["unknown"]


def test_without_a_file_the_tools_read_the_loaded_projects_code(tmp_path):
    project = write_files(tmp_path / "project", DATAFORM)
    server = mcp_server.AgentServer(Session(load_sqlx_project(project), root=project))
    body, failed, _ = ask(server, "writers", table="stg_orders")
    assert not failed and body["code_writers"][0]["actor"] == "acme-core.sales.stg_orders"
    assert any(u["what"] == "observed writes" for u in body["unknown"])  # no job history: said, not guessed
    refs, failed, _ = ask(server, "references", name="customer_totals")
    assert not failed and refs["counts"]["by_kind"]["framework_ref"] == 1


def test_bad_arguments_and_unknown_tables_are_errors_with_a_next_step(index_file):
    server = mcp_server.AgentServer(Session(asset_index=index_file))
    body, failed, _ = ask(server, "readers", table="no_such_table")
    assert failed and "no table named" in body["error"] and body["next"]
    body, failed, _ = ask(server, "readers", table="customer_totals", since="whenever")
    assert failed and "not a time" in body["error"]
    body, failed, _ = ask(server, "readers", table="customer_totals", bogus=1)
    assert failed and "unknown argument" in body["error"]


def test_the_server_refuses_a_file_that_is_not_an_index(tmp_path):
    bogus = tmp_path / "not-an-index.sqlite"
    bogus.write_text("hello", encoding="utf-8")
    with pytest.raises(SystemExit):
        mcp_server.main(["--asset-index", str(bogus)])
    with pytest.raises(SystemExit):
        mcp_server.main(["--asset-index", str(tmp_path / "missing.sqlite")])


def test_a_copy_of_the_index_is_read_where_it_is(tmp_path, index_file):
    copy = tmp_path / "copy.sqlite"
    shutil.copy(index_file, copy)
    server = mcp_server.AgentServer(Session(asset_index=copy))
    body, failed, _ = ask(server, "owner", table="stg_orders")
    assert not failed and body["owners"][0]["owner"] == "team-sales"


def test_readers_hide_reports_distinct_reader_count_per_project(tmp_path):
    from test_asset_index import job

    rows = [
        job(f"r{i}", f"2026-11-2{i}T10:00:00Z", project="acme-bi", user=f"reader{i}@acme.example",
            reads=["acme-core.sales.orders"])
        for i in range(1, 6)
    ]
    jobs_file = tmp_path / "jobs.jsonl"
    jobs_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    path = tmp_path / "assets.sqlite"
    index = AssetIndex.open(path)
    I.ingest_jobs(index, jobs_file, covers=["acme-core", "acme-bi"])
    index.close()

    server = mcp_server.AgentServer(Session(asset_index=path))
    hidden, failed, _ = ask(server, "readers", table="acme-core.sales.orders", principals="hide")
    assert not failed
    assert "readers" not in hidden
    assert hidden["counts"]["observed_readers"] == 5
    assert hidden["by_project"] == [{"project": "acme-bi", "readers": 5, "jobs": 5}]
    assert "@" not in json.dumps(hidden)
