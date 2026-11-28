"""``trace_column`` hop by hop (issue 944): each step's expression, grain, filters, scheduled job and step, and where it stops."""

import json
import socket
from pathlib import Path

import pytest

from kumosql import bigquery_catalog, load_compiled_graph, mcp_answers, mcp_server, schema_fetch
from kumosql.job_sql import load_job_sql, with_jobs
from kumosql.mcp_session import Session
from kumosql.pipeline_loading import load_sqlx_project

BOUND = mcp_answers.DEFAULT_BYTES
JOBS = Path(__file__).parent / "fixtures" / "job_lineage"

SMALL = {
    "raw.sqlx": 'config { type: "table" }\nSELECT 1 AS id, 2 AS amount, "eu" AS region, 7 AS spare\n',
    "totals.sqlx": 'config { type: "table" }\nSELECT id, SUM(amount) AS total FROM ${ref("raw")} WHERE amount > 0 GROUP BY id\n',
    "report.sqlx": 'config { type: "view" }\nSELECT id, total FROM ${ref("totals")} WHERE total > 10\n',
    "ranked.sqlx": 'config { type: "table" }\nSELECT id, ROW_NUMBER() OVER (PARTITION BY region ORDER BY amount) AS rn FROM ${ref("raw")}\n',
}

VIEW_GRAPH = {
    "projectConfig": {"defaultDatabase": "p", "defaultSchema": "m"},
    "declarations": [{"target": {"database": "p", "schema": "rep", "name": "v_seg"}}],
    "tables": [{"target": {"database": "p", "schema": "m", "name": "out"}, "query": "SELECT customer_id, segment FROM `p.rep.v_seg`"}],
}


def write_project(folder, files):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "workflow_settings.yaml").write_text("defaultProject: p\ndefaultDataset: ds\n")
    for name, text in files.items():
        path = folder / "definitions" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return folder


def ask(server, name, **arguments):
    """The parsed answer, whether it is an error, and its size in bytes."""

    result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})["result"]
    text = result["content"][0]["text"]
    return json.loads(text), result["isError"], len(text.encode("utf-8"))


def refuse_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the server opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture(scope="module")
def small(tmp_path_factory):
    return mcp_server.AgentServer(Session(load_sqlx_project(write_project(tmp_path_factory.mktemp("hops"), SMALL))))


@pytest.fixture(scope="module")
def jobs():
    pipeline = with_jobs(load_sqlx_project(JOBS / "dataform"), [load_job_sql(JOBS / "jobs")])
    return mcp_server.AgentServer(Session(pipeline, root=JOBS / "dataform"))


@pytest.fixture()
def clean_catalog():
    bigquery_catalog.clear_cache()
    schema_fetch._DENIED.clear()
    schema_fetch._NO_CREDENTIALS.clear()
    yield
    bigquery_catalog.clear_cache()


def view_server(source_schema=None):
    pipeline = load_compiled_graph(json.loads(json.dumps(VIEW_GRAPH)), source_schema=source_schema)
    pipeline.table_types["p.rep.v_seg"] = "VIEW"  # known to be a view, its definition not loaded
    return mcp_server.AgentServer(Session(pipeline))


# ------------------------------------------------------------------ each hop


def test_each_hop_says_how_the_value_is_computed_at_what_grain_and_what_limits_it(small):
    body, failed, used = ask(small, "trace_column", table="report", column="total")
    assert not failed and used <= BOUND
    assert body["hops"] == [
        {"column": "p.ds.report.total", "transform": "passthrough", "from": ["p.ds.totals.total"], "filters": 1},
        {"column": "p.ds.totals.total", "transform": "aggregate", "expression": "SUM(amount)", "aggregation_keys": ["id"],
         "from": ["p.ds.raw.amount"], "filters": 1},
        {"column": "p.ds.raw.amount", "transform": "constant", "expression": "2"},
    ]
    assert body["counts"]["hops"] == 3 and "job_steps" not in body["counts"]
    # the conditions themselves are said once per model, not repeated under each hop
    assert body["filters_by_model"] == [
        {"model": "p.ds.report", "filters": ["where: totals.total > 10"]},
        {"model": "p.ds.totals", "filters": ["where: raw.amount > 0"]},
    ]
    assert "more" not in body


def test_a_window_hop_names_its_partition(small):
    body, _, _ = ask(small, "trace_column", table="ranked", column="rn")
    first = body["hops"][0]
    assert first["transform"] == "window" and first["partition_keys"] == ["region"]
    assert first["expression"].startswith("ROW_NUMBER() OVER") and "aggregation_keys" not in first


# ------------------------------------------------------------------ the cross-job chain


def test_the_trace_runs_through_each_step_of_a_scheduled_job(jobs):
    body, failed, used = ask(jobs, "trace_column", table="daily_revenue", column="daily_revenue")
    assert not failed and used <= BOUND and body["complete"] is True
    chain = [(hop["column"], hop.get("job_id"), hop.get("step")) for hop in body["hops"]]
    assert chain == [
        ("shop-analytics.marts.daily_revenue.daily_revenue", None, None),
        ("shop-legacy.sandbox.orders_daily.revenue", "daily_orders", 2),
        ("shop-legacy.sandbox.orders_clean.amount", "daily_orders", 1),
    ]
    daily = body["hops"][1]
    assert daily["transform"] == "aggregate" and daily["aggregation_keys"] == ["order_day"] and daily["expression"] == "SUM(amount)"
    assert body["counts"]["job_steps"] == 2
    assert "scheduled job daily_orders (steps 2, 1)" in body["answer"]
    assert body["sources"] == ["shop-legacy.raw.orders.amount"]
    assert "Open daily_orders.sql (job daily_orders step 2) for the scheduled job's SQL." in body["next"]


def test_a_view_reached_through_an_old_job_stops_there_and_says_why(tmp_path, clean_catalog, monkeypatch):
    (tmp_path / "j.sql").write_text("CREATE OR REPLACE TABLE sandbox.orders_daily AS\nSELECT order_day, revenue FROM reporting.v_revenue;", encoding="utf-8")
    (tmp_path / "jobs.yaml").write_text("defaults: {project: shop-legacy}\njobs:\n  - {job_id: j, script: j.sql}\n", encoding="utf-8")
    pipeline = with_jobs(load_sqlx_project(JOBS / "dataform"), [load_job_sql(tmp_path)])
    pipeline.table_types["shop-legacy.reporting.v_revenue"] = "VIEW"
    server = mcp_server.AgentServer(Session(pipeline))
    refuse_network(monkeypatch)

    body, failed, used = ask(server, "trace_column", table="daily_revenue", column="daily_revenue")
    assert not failed and used <= BOUND and body["complete"] is False
    assert [(hop["column"].rsplit(".", 1)[0], hop.get("job_id"), hop.get("status")) for hop in body["hops"]] == [
        ("shop-analytics.marts.daily_revenue", None, None),
        ("shop-legacy.sandbox.orders_daily", "j", None),
        ("shop-legacy.reporting.v_revenue", None, "unknown"),
    ]
    stop = body["hops"][-1]
    assert stop["reason"].startswith("opaque_view: a view whose definition is not loaded") and "transform" not in stop
    assert "scheduled job j (step 1)" in body["answer"] and "stops at view v_revenue" in body["answer"]
    assert body["counts"]["opaque_views"] == 1 and body["counts"]["job_steps"] == 1
    assert any(item["reason"].startswith("opaque_view") for item in body["unknown"])
    hint = next(step for step in body["next"] if "v_revenue" in step)
    assert "KUMOSQL_SCHEMA_FETCH=1" in hint and "Nothing is fetched otherwise" in hint


def test_an_opaque_view_stop_names_the_opt_in_lookup_and_fetches_nothing(clean_catalog, monkeypatch):
    server = view_server()
    refuse_network(monkeypatch)
    body, failed, used = ask(server, "trace_column", table="out", column="segment")
    assert not failed and used <= BOUND and body["complete"] is False
    assert body["hops"][-1] == {
        "column": "p.rep.v_seg.segment", "status": "unknown",
        "reason": "opaque_view: a view whose definition is not loaded, so the tables and columns it reads are not seen",
    }
    assert "opaque_view" in body["answer"] and body["counts"]["opaque_views"] == 1
    assert any("--fetch-views-billed" in step for step in body["next"])


def test_asking_about_a_column_of_an_opaque_view_says_what_is_not_seen(clean_catalog, monkeypatch):
    server = view_server({"p.rep.v_seg": {"customer_id": "INT64", "segment": "STRING"}})
    refuse_network(monkeypatch)
    body, failed, _ = ask(server, "trace_column", table="v_seg", column="segment")
    assert not failed and body["computed_by"] == "view column (definition not loaded)"
    assert "view whose definition is not loaded" in body["answer"] and "1 model computes" in body["answer"]
    assert body["unknown"] == [{"what": "what v_seg reads", "reason": "opaque_view: a view whose definition is not loaded, so the tables and columns it reads are not seen"}]
    assert "KUMOSQL_SCHEMA_FETCH=1" in body["next"][0]


def test_a_plain_source_column_is_still_a_source(tmp_path):
    pipeline = load_compiled_graph(json.loads(json.dumps(VIEW_GRAPH)), source_schema={"p.rep.v_seg": {"segment": "STRING"}})
    server = mcp_server.AgentServer(Session(pipeline))  # the table's type is not known: a source, not an opaque view
    body, failed, _ = ask(server, "trace_column", table="v_seg", column="segment")
    assert not failed and body["computed_by"] == "source column" and "unknown" not in body
    body, _, _ = ask(server, "trace_column", table="out", column="segment")
    assert body["complete"] is True and body["sources"] == ["p.rep.v_seg.segment"] and "opaque_views" not in body["counts"]


# ------------------------------------------------------------------ bounded


def chain(n_models: int, where: bool) -> dict[str, str]:
    files = {"m00.sqlx": 'config { type: "table" }\nSELECT 1 AS x, 2 AS y\n'}
    for n in range(1, n_models):
        files[f"m{n:02d}.sqlx"] = (
            f'config {{ type: "table" }}\nSELECT CASE WHEN x > {n} THEN x * {n} + y ELSE x - {n} END AS x, y '
            f'FROM ${{ref("m{n - 1:02d}")}}' + (f" WHERE y > {n}" if where else "") + "\n"
        )
    return files


def test_a_long_chain_is_cut_from_its_farthest_hops_and_says_how_to_see_them(tmp_path):
    server = mcp_server.AgentServer(Session(load_sqlx_project(write_project(tmp_path, chain(30, where=False)))))
    body, failed, used = ask(server, "trace_column", table="m29", column="x")
    assert not failed and used <= BOUND
    total = body["counts"]["hops"]
    assert total > 29 and 0 < len(body["hops"]) < total and body["hops_shown"] == f"1-{len(body['hops'])} of {total}"
    assert body["hops"][0]["column"] == "p.ds.m29.x"  # the asked column first; the farthest are cut
    assert "max_bytes=" in body["more"] and body["counts"]["source_columns"] == 0 and body["next"]
    assert len(body["via_models"]) == 29  # the other lists give way only once the hops are gone
    wide, _, wide_used = ask(server, "trace_column", table="m29", column="x", max_bytes=mcp_answers.MAX_BYTES)
    assert len(wide["hops"]) > len(body["hops"]) and wide_used > used
    assert all(len(hop.get("expression", "")) <= 120 for hop in wide["hops"])


def test_the_hops_give_way_to_the_conditions_that_limit_the_rows(tmp_path):
    server = mcp_server.AgentServer(Session(load_sqlx_project(write_project(tmp_path, chain(30, where=True)))))
    body, failed, used = ask(server, "trace_column", table="m29", column="x")
    assert not failed and used <= BOUND
    assert body["filters_by_model"][0] == {"model": "p.ds.m29", "filters": ["where: m28.y > 29"]}
    assert body["hops_shown"].endswith(f"of {body['counts']['hops']}") and "max_bytes=" in body["more"]  # cut, and it says so


def test_a_cut_first_list_is_cut_before_the_plain_ones_and_still_says_so():
    answer = mcp_answers.Answer("summary")
    answer.add_list("filters", [f"where: condition number {n:02d} on a column" for n in range(12)], primary=True)
    answer.add_list("hops", [{"column": f"p.ds.m{n:02d}.x", "expression": "x + 1"} for n in range(12)], cut_first=True)
    answer.next("do this")
    assert mcp_answers.size(mcp_answers.render(answer, max_bytes=mcp_answers.MAX_BYTES)) > mcp_answers.MIN_BYTES
    out = mcp_answers.render(answer, max_bytes=mcp_answers.MIN_BYTES)
    assert mcp_answers.size(out) <= mcp_answers.MIN_BYTES and len(out["filters"]) == 12  # the plain list is whole
    assert 0 < len(out["hops"]) < 12 and out["hops_shown"] == f"1-{len(out['hops'])} of 12" and "max_bytes=" in out["more"]
    tight = mcp_answers.render(answer, max_bytes=650)
    assert mcp_answers.size(tight) <= 650 and "hops" not in tight and tight["hops_shown"] == "0 of 12" and tight["filters"]
