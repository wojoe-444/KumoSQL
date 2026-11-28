"""The asset-index questions of the agent-facing server: writers, readers, freshness, owner, where_defined, references.

They read the index file given with ``python -m kumosql mcp --asset-index FILE`` (opened read-only: no call can change it),
and answer even when no project is loaded. Without a file they read an index built in memory from the loaded project:
its code only, so every answer about reads and loads says no job history was given.

Principals from job history are shown as the server was started with ``--principals`` (default ``redact``: people as
stable pseudonyms with their domain, service accounts in full; see :mod:`kumosql.asset_index.principals`). A call's
``principals`` argument can make one answer stricter, never looser.
"""

from __future__ import annotations

from .asset_index import principals as P
from .asset_index.answers import Asker
from .mcp_answers import ToolError, offset_wanted, tool
from .mcp_session import Session

TABLE = {"type": "string", "description": "A table: table, dataset.table or project.dataset.table (any case)."}
PRINCIPALS = {
    "type": "string",
    "enum": list(P.MODES),
    "description": "How job-history principals are shown in this answer; it can only be stricter than the server's setting "
    "(redact: people as pseudonyms with their domain, service accounts in full; hide: counts by project only).",
}


def _asker(session: Session, args: dict) -> Asker:
    index = session.asset_index()
    if index is None:
        raise ToolError(session.asset_index_error or "no asset index is loaded",
                        ["Start the server with --asset-index FILE (built by python -m kumosql assets ingest ...), or with a project folder."])
    return Asker(index, principals=P.stricter(getattr(session, "principals", "redact"), args.get("principals")))


@tool(
    "writers",
    "What writes this table?",
    "The models, job files, boundary producers and job-history principals that write a table, each with its origin (declared, "
    "parsed, observed), first and last seen and a confidence, plus the files that define it and when they last changed in git. "
    "Lists the job history it could not see.",
    {"table": TABLE, "principals": PRINCIPALS},
    required=("table",),
    standalone=True,
)
def writers(session: Session, args: dict):
    return _asker(session, args).writers(args["table"], offset=offset_wanted(args))


@tool(
    "readers",
    "Who reads this table?",
    "Principals and projects that read a table in job history (since a time; only those outside the table's own project with "
    "outside_project=true), and the models, job files, workbooks and dbt exposures that read it in code. Names each project whose "
    "job history is not in the index or not accessible, because a read is logged only in the project that runs it.",
    {
        "table": TABLE,
        "since": {"type": "string", "description": "Only reads since then: 90d, 12w, 6m, 24h, or a date such as 2026-09-01."},
        "outside_project": {"type": "boolean", "description": "Only readers that run outside the table's own project."},
        "code": {"type": "boolean", "description": "Include readers in code (default true)."},
        "principals": PRINCIPALS,
    },
    required=("table",),
    standalone=True,
)
def readers(session: Session, args: dict):
    return _asker(session, args).readers(args["table"], since=args.get("since"), outside_project=bool(args.get("outside_project")),
                                         code=args.get("code", True), offset=offset_wanted(args))


@tool(
    "freshness",
    "How fresh is this table?",
    "When a table was last loaded according to job history, the typical interval between loads, whether it is late, the last "
    "failed attempt and who loads it. A view answers with the loads of the tables it reads. Says which loads cannot be seen.",
    {"table": TABLE, "principals": PRINCIPALS},
    required=("table",),
    standalone=True,
)
def freshness(session: Session, args: dict):
    return _asker(session, args).freshness(args["table"])


@tool(
    "owner",
    "Who owns this table?",
    "Declared owners (dbt meta.owner or group, a SQLX labels.owner or team, a job manifest, CODEOWNERS) first, then weaker signals: "
    "who writes it in job history and who last changed its file in git (names only).",
    {"table": TABLE, "principals": PRINCIPALS},
    required=("table",),
    standalone=True,
)
def owner(session: Session, args: dict):
    return _asker(session, args).owner(args["table"])


@tool(
    "where_defined",
    "Where is this column defined?",
    "The tables that compute a column (with the columns it is built from), declare it (schema files, columns configs, docs) or "
    "pass it through unchanged. Give column as name or table.name.",
    {"column": {"type": "string", "description": "A column name, or table.column to look in one table."},
     "table": {"type": "string", "description": "Only this table (optional)."}},
    required=("column",),
    standalone=True,
)
def where_defined(session: Session, args: dict):
    return _asker(session, args).where_defined(args["column"], table=args.get("table"), offset=offset_wanted(args))


@tool(
    "references",
    "Where is this table named?",
    "Every place a table is named in the ingested code, docs, YAML and Markdown: Dataform and dbt refs and sources, hard-coded "
    "qualified names, config and YAML names, Markdown links, headings and inline code, file names and workbook data sources, "
    "with file, line and column; generated files are marked. exact=true adds character offsets and name parts (for a rename).",
    {
        "name": {"type": "string", "description": "The table: table, dataset.table or project.dataset.table."},
        "kind": {"type": "string", "description": "Only references of this kind (framework_ref, framework_source, qualified_name, partial_name, "
                 "config_name, yaml_name, yaml_key, markdown_link, markdown_heading, markdown_code, file_name, workbook_relation)."},
        "generated": {"type": "boolean", "description": "Include generated files such as dbt's target/ (default true)."},
        "exact": {"type": "boolean", "description": "Add offset, length, name parts and the file's sha256 to each reference."},
    },
    required=("name",),
    standalone=True,
)
def references(session: Session, args: dict):
    return _asker(session, args).references(args["name"], kind=args.get("kind"), generated=args.get("generated", True),
                                            exact=bool(args.get("exact")), offset=offset_wanted(args))
