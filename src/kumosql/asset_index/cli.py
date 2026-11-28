"""``python -m kumosql assets``: build the local asset index and ask it one question per call.

Building (writes only the index file)::

    python -m kumosql assets ingest dataform PROJECT_DIR          # or a compiled graph JSON
    python -m kumosql assets ingest dbt PROJECT_DIR [--project P --dataset D]
    python -m kumosql assets ingest sql-jobs FOLDER [--manifest jobs.yml] [--project P --dataset D]
    python -m kumosql assets ingest jobs EXPORT.jsonl [--covers P] [--unavailable Q="403: no access"]
    python -m kumosql assets ingest workbooks FOLDER_OR_FILES...
    python -m kumosql assets ingest boundary BOUNDARY.yml
    python -m kumosql assets ingest docs FOLDER
    python -m kumosql assets refresh                              # read every recorded source again
    python -m kumosql assets sources                              # what the index holds, and its gaps

Asking (read-only; one bounded JSON answer, about 2 KB unless --max-bytes says otherwise)::

    python -m kumosql assets writers TABLE
    python -m kumosql assets readers TABLE --since 90d --outside-project
    python -m kumosql assets freshness TABLE
    python -m kumosql assets owner TABLE
    python -m kumosql assets where-defined COLUMN [--table T]
    python -m kumosql assets references NAME [--kind framework_ref] [--exact]

The index is one SQLite file: ``--index FILE``, else ``asset-index/assets.sqlite`` in the KumoSQL data folder. The
command line shows principals as stored (``--principals redact`` or ``hide`` to show less); the agent-facing server
redacts people by default.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .. import mcp_answers

DEFAULT_RELATIVE = ("asset-index", "assets.sqlite")


def default_index_path() -> Path:
    from ..state import data_dir

    return data_dir().joinpath(*DEFAULT_RELATIVE)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m kumosql assets",
        description="A local index of who reads and writes each table, how fresh it is, who owns it, where a column is defined and "
        "where a name is used. ingest/refresh write only the index file (never a project file); every question only reads it.",
    )
    parser.add_argument("--index", type=Path, metavar="FILE", help="the index file (default: asset-index/assets.sqlite in the KumoSQL data folder)")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    ingest = commands.add_parser("ingest", help="read one source into the index (writes only the index file)")
    kinds = ingest.add_subparsers(dest="kind", metavar="KIND")

    def hash_option(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--hash-principals", action="store_true",
                         help="store job-history principals only as salted hashes (decided when the index file is created)")

    def code_options(sub: argparse.ArgumentParser) -> None:
        hash_option(sub)
        sub.add_argument("--no-git", action="store_true", help="do not ask git when each file last changed")
        sub.add_argument("--scan", type=Path, action="append", default=[], metavar="DIR",
                         help="another folder (docs, a wiki export) searched by references(); repeatable")

    dataform = kinds.add_parser("dataform", help="a Dataform project folder, a folder of .sql models, or dataform compile --json output")
    dataform.add_argument("path", type=Path)
    dataform.add_argument("--source-schema", type=Path, help='JSON mapping of source tables to columns, e.g. {"p.d.t": {"id": "INT64"}}')
    code_options(dataform)

    dbt = kinds.add_parser("dbt", help="a dbt project (target/manifest.json when present, else its .sql and YAML files)")
    dbt.add_argument("path", type=Path)
    dbt.add_argument("--manifest", type=Path, help="the manifest.json to read (default: target/manifest.json)")
    dbt.add_argument("--project", default="", help="without a manifest: the warehouse project dbt builds into")
    dbt.add_argument("--dataset", default="", help="without a manifest: the target dataset (the profile's schema)")
    code_options(dbt)

    jobs_folder = kinds.add_parser("sql-jobs", help="a folder of scheduled-job SQL (scheduled queries, Airflow or cron SQL)")
    jobs_folder.add_argument("path", type=Path)
    jobs_folder.add_argument("--manifest", type=Path, help="jobs.yml / jobs.json naming each file's destination, project, dataset, owner, schedule "
                             "(default: jobs.yml, jobs.yaml or jobs.json in the folder)")
    jobs_folder.add_argument("--project", default="", help="the project the jobs run in (qualifies dataset.table names)")
    jobs_folder.add_argument("--dataset", default="", help="the dataset that qualifies bare table names")
    code_options(jobs_folder)

    history = kinds.add_parser("jobs", help="a job-history export: INFORMATION_SCHEMA.JOBS rows or API job resources (JSON, JSON lines, CSV)")
    history.add_argument("paths", type=Path, nargs="*", help="export files (none: only record --unavailable)")
    history.add_argument("--project", default="", help="the project of jobs whose rows do not say (also qualifies dataset.table references)")
    history.add_argument("--covers", action="append", default=[], metavar="PROJECT",
                         help="a project whose job history the export covers completely (JOBS_BY_PROJECT of it); repeatable")
    history.add_argument("--unavailable", action="append", default=[], metavar="PROJECT=REASON",
                         help='a project whose job history could not be read, e.g. "analytics-prod=403 access denied"; answers name the gap; repeatable')
    hash_option(history)

    workbooks = kinds.add_parser("workbooks", help="Tableau workbooks (.twb, .twbx) or folders of them")
    workbooks.add_argument("paths", type=Path, nargs="+")
    hash_option(workbooks)

    boundary = kinds.add_parser("boundary", help="a boundary file of producers and consumers outside the repository (YAML or JSON)")
    boundary.add_argument("path", type=Path)
    hash_option(boundary)

    docs = kinds.add_parser("docs", help="a folder of docs (Markdown, YAML) searched by references()")
    docs.add_argument("path", type=Path)
    hash_option(docs)

    commands.add_parser("refresh", help="read every recorded source again (writes only the index file)")
    commands.add_parser("sources", help="the sources in the index, when each was read, and the gaps found")

    def ask_options(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--max-bytes", type=int, default=mcp_answers.DEFAULT_BYTES,
                         help=f"size bound of the answer (default {mcp_answers.DEFAULT_BYTES}; up to {mcp_answers.MAX_BYTES})")
        sub.add_argument("--offset", type=int, default=0, help="skip this many items of the main list")
        sub.add_argument("--principals", choices=("show", "redact", "hide"), default="show",
                         help="how job-history principals are shown (default show; redact pseudonymises people; hide drops them)")
        sub.add_argument("--now", help=argparse.SUPPRESS)

    writers = commands.add_parser("writers", help="what writes a table: code, jobs and principals, with each edge's evidence")
    writers.add_argument("table")
    ask_options(writers)
    readers = commands.add_parser("readers", help="who reads a table: principals and projects from job history, and readers in code")
    readers.add_argument("table")
    readers.add_argument("--since", help="only reads since then: 90d, 12w, 6m, 24h or a date")
    readers.add_argument("--outside-project", action="store_true", help="only readers that run outside the table's own project")
    readers.add_argument("--no-code", action="store_true", help="leave out readers in code (models, job files, workbooks)")
    ask_options(readers)
    freshness = commands.add_parser("freshness", help="when a table was last loaded, its typical interval, and whether it is late")
    freshness.add_argument("table")
    ask_options(freshness)
    owner = commands.add_parser("owner", help="who owns a table: declared owners, CODEOWNERS, observed writers, git")
    owner.add_argument("table")
    ask_options(owner)
    where = commands.add_parser("where-defined", help="which tables compute, declare or pass through a column")
    where.add_argument("column")
    where.add_argument("--table", help="only this table")
    ask_options(where)
    refs = commands.add_parser("references", help="every place a table is named in code, docs, YAML and Markdown")
    refs.add_argument("name")
    refs.add_argument("--kind", help="only references of this kind (framework_ref, qualified_name, yaml_name, markdown_link, ...)")
    refs.add_argument("--no-generated", action="store_true", help="leave out generated files (dbt target/, manifests)")
    refs.add_argument("--exact", action="store_true", help="add character offsets, name parts and file hashes (what a rename needs)")
    ask_options(refs)
    return parser


def _unavailable(values: list[str]) -> dict[str, str]:
    out = {}
    for value in values:
        project, _, reason = value.partition("=")
        if not project.strip():
            raise ValueError(f"expected PROJECT=REASON, got {value!r}")
        out[project.strip()] = reason.strip() or "not accessible"
    return out


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.command or (args.command == "ingest" and not args.kind):
        parser.print_help()
        return 2
    from . import ingest as I
    from .store import AssetIndex, AssetIndexError

    path = args.index or default_index_path()
    try:
        if args.command in ("ingest", "refresh"):
            return _build(args, path)
        index = AssetIndex.open_read_only(path)
    except (AssetIndexError, I.IngestError, ValueError) as exc:
        print(f"python -m kumosql assets: {exc}", file=sys.stderr)
        return 2
    try:
        if args.command == "sources":
            print(json.dumps(_sources(index), indent=2, ensure_ascii=False))
            return 0
        return _ask(args, index)
    finally:
        index.close()


def _build(args, path: Path) -> int:
    from . import ingest as I
    from .store import AssetIndex

    index = AssetIndex.open(path, hash_principals=True if getattr(args, "hash_principals", False) else None)
    try:
        if args.command == "refresh":
            result: object = I.refresh(index)
        else:
            git = not getattr(args, "no_git", False)
            scan = getattr(args, "scan", [])
            if args.kind == "dataform":
                result = I.ingest_dataform(index, args.path, source_schema=args.source_schema, git=git, scan=scan)
            elif args.kind == "dbt":
                result = I.ingest_dbt(index, args.path, manifest=args.manifest, project=args.project, dataset=args.dataset, git=git, scan=scan)
            elif args.kind == "sql-jobs":
                result = I.ingest_sql_jobs(index, args.path, manifest=args.manifest, project=args.project, dataset=args.dataset, git=git, scan=scan)
            elif args.kind == "jobs":
                unavailable = _unavailable(args.unavailable)
                if not args.paths:
                    result = I.ingest_jobs(index, None, unavailable=unavailable)
                else:
                    result = [I.ingest_jobs(index, p, project=args.project, covers=args.covers, unavailable=unavailable) for p in args.paths]
            elif args.kind == "workbooks":
                result = I.ingest_workbooks(index, args.paths)
            elif args.kind == "boundary":
                result = I.ingest_boundary(index, args.path)
            else:
                result = I.ingest_docs(index, args.path)
            scanned = I.rescan_references(index)
            result = {"read": result, "references": scanned}
        print(json.dumps({"index": str(path), **(result if isinstance(result, dict) else {"sources": result})}, indent=2, ensure_ascii=False))
        return 0
    finally:
        index.close()


def _sources(index) -> dict:
    return {
        "index": str(index.path),
        "principal_storage": index.meta("principal_storage"),
        "sources": [{k: s[k] for k in ("id", "kind", "location", "project", "first_ingested", "last_ingested", "status", "summary")} for s in index.sources()],
        "gaps": [dict(row) for row in index.gaps()[:200]],
    }


def _ask(args, index) -> int:
    from .answers import Asker
    from .store import parse_time

    now = parse_time(args.now) if getattr(args, "now", None) else None
    asker = Asker(index, principals=args.principals, now=now)
    max_bytes = max(mcp_answers.MIN_BYTES, min(mcp_answers.MAX_BYTES, args.max_bytes))
    try:
        if args.command == "writers":
            answer = asker.writers(args.table, offset=args.offset)
        elif args.command == "readers":
            answer = asker.readers(args.table, since=args.since, outside_project=args.outside_project, code=not args.no_code, offset=args.offset)
        elif args.command == "freshness":
            answer = asker.freshness(args.table)
        elif args.command == "owner":
            answer = asker.owner(args.table)
        elif args.command == "where-defined":
            answer = asker.where_defined(args.column, table=args.table, offset=args.offset)
        else:
            answer = asker.references(args.name, kind=args.kind, generated=not args.no_generated, exact=args.exact, offset=args.offset)
    except mcp_answers.ToolError as exc:
        body = {"error": exc.message, **exc.extra, **({"next": exc.next_steps} if exc.next_steps else {})}
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(mcp_answers.render(answer, max_bytes=max_bytes), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
