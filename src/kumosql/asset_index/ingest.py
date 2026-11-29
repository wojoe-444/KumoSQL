"""Reading sources into the asset index: code (Dataform, dbt, scheduled-job SQL), job history, BI workbooks, docs.

Every function here takes an index opened for writing (:meth:`AssetIndex.open`), reads local files only and records the
source with the options that read it, so :func:`refresh` can read every source again on demand. Nothing here reaches a
network; job history comes from an exported file (``INFORMATION_SCHEMA.JOBS`` rows or API job resources, as JSON, JSON
lines or CSV, the formats :func:`kumosql.costs.load_jobs` reads).

Edges and their evidence:

* **declared**: the code or a file states it: a Dataform config's target and ``dependencies``, a ``${ref()}``, a dbt
  ``ref()``/``source()``/exposure, a job manifest's destination, a workbook connection's table, a boundary file. Confidence
  ``high`` (``medium`` for dbt without a manifest, whose table names follow dbt's defaults).
* **parsed**: read from SQL: tables a query or script reads or writes, custom SQL in a workbook. Confidence ``medium``,
  ``low`` when part of the SQL could not be read.
* **observed**: job history saw it happen. Confidence ``high`` when the warehouse listed the tables (``referenced_tables``,
  ``destination_table``), ``medium`` when they were read from the job's query text.

``first_seen`` and ``last_seen`` are job times for observed edges, and the times this index first and last read the edge
from code for declared and parsed ones (an edge the code still has keeps its ``first_seen`` across refreshes).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence

from . import principals as P
from .references import NameBook, Target, walk_and_scan
from .store import AssetIndex, TableName, iso, now_iso, parse_time, table_name

GIT_TIMEOUT_SECONDS = 60
JOB_MANIFEST_NAMES = ("jobs.yml", "jobs.yaml", "jobs.json")
CODEOWNERS_PLACES = ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS")
_OWNER_LABEL = re.compile(r"""(?<![\w$])["']?(?P<key>owner|team|data_owner|maintainer|steward)["']?\s*:\s*(?P<q>["'])(?P<v>[^"'\n]{1,200})(?P=q)""")
_VIEW_STATEMENTS = {"CREATE_VIEW", "ALTER_VIEW", "DROP_VIEW", "CREATE_MATERIALIZED_VIEW"}


class IngestError(ValueError):
    """A source cannot be read at all; the message names it and why."""


def source_id(kind: str, location: Path | str) -> str:
    text = str(location)
    if not text.startswith(("coverage:", "memory:")):
        text = Path(text).resolve().as_posix()
    return f"{kind}:{text}"


@dataclass
class _Code:
    """One code source being read: the rows it adds and what it could not see."""

    index: AssetIndex
    source: str
    when: str
    kept: dict
    project: str = ""
    dataset: str = ""
    gaps: list[tuple[str, str, str]] = field(default_factory=list)
    counts: dict = field(default_factory=lambda: defaultdict(int))

    def name(self, reference: object, *, project: str | None = None, dataset: str | None = None) -> TableName | None:
        return table_name(reference, default_project=self.project if project is None else project,
                          default_dataset=self.dataset if dataset is None else dataset)

    def edge(self, relation: str, asset: TableName, actor_kind: str, actor: str, origin: str, confidence: str, *,
             actor_project: str = "", path: str = "", detail: dict | None = None) -> None:
        self.index.add_asset(asset)
        identity = (relation, asset.key, actor_kind, actor, actor_project, origin)
        first = self.kept.get(identity, self.when)
        self.index.add_edge(relation, asset.key, actor_kind, actor, origin, self.source, actor_project=actor_project, path=path,
                            first_seen=min(first, self.when), last_seen=self.when, confidence=confidence, detail=detail)
        self.counts[f"{relation}_{origin}"] += 1

    def define(self, asset: TableName, kind: str, *, path: str = "", model: str = "", owner: str = "", owner_origin: str = "",
               tags: Sequence[str] = ()) -> None:
        self.index.add_asset(asset)
        self.index.db.execute(
            "INSERT INTO definitions (asset, source, kind, path, model, owner, owner_origin, tags) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(asset, source, path, kind) DO UPDATE SET model = excluded.model, owner = excluded.owner, "
            "owner_origin = excluded.owner_origin, tags = excluded.tags",
            (asset.key, self.source, kind, path, model, owner, owner_origin, json.dumps(sorted(set(tags)))),
        )
        self.counts["definitions"] += 1

    def column(self, asset: str, name: str, origin: str, *, path: str = "", data_type: str = "", description: str = "",
               role: str = "", from_columns: Sequence[str] = ()) -> None:
        self.index.db.execute(
            "INSERT INTO columns (asset, column_name, column_folded, source, origin, path, data_type, description, role, from_columns) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(asset, column_folded, source, origin) DO UPDATE SET "
            "data_type = CASE WHEN excluded.data_type != '' THEN excluded.data_type ELSE columns.data_type END, "
            "description = CASE WHEN excluded.description != '' THEN excluded.description ELSE columns.description END, "
            "role = CASE WHEN excluded.role != '' THEN excluded.role ELSE columns.role END, "
            "from_columns = CASE WHEN excluded.from_columns != '[]' THEN excluded.from_columns ELSE columns.from_columns END",
            (asset, name, name.casefold(), self.source, origin, path, data_type or "", description or "", role, json.dumps(list(from_columns)[:5])),
        )
        self.counts["columns"] += 1

    def gap(self, scope: str, what: str, reason: str) -> None:
        self.gaps.append((scope, what, reason))

    def finish(self, root: Path | None, *, git: bool, status: str = "ok", extra: dict | None = None) -> dict:
        if git and root is not None:
            self._git_dates(root)
        if root is not None:
            self._codeowners(root)
        for scope, what, reason in self.gaps:
            self.index.add_gap(self.source, scope, what, reason)
        summary = {**dict(self.counts), "gaps": len(self.gaps), **(extra or {})}
        self.index.finish_source(self.source, status if not self.gaps or status != "ok" else "partial", summary)
        self.index.commit()
        return summary

    def _git_dates(self, root: Path) -> None:
        paths = sorted({row["path"] for row in self.index.rows("SELECT path FROM definitions WHERE source = ? AND path != ''", (self.source,))})
        if not paths:
            return
        found, problem = git_last_changed(root, paths)
        if problem:
            self.gap("source", "last changed", problem)
            return
        for path, (date, commit, author) in found.items():
            self.index.db.execute("UPDATE definitions SET last_changed = ?, last_commit = ?, last_author = ? WHERE source = ? AND path = ?",
                                  (date, commit, author, self.source, path))
        missing = [p for p in paths if p not in found]
        if missing:
            self.gap("source", "last changed", f"{len(missing)} file(s) have no commit in git yet (new or ignored), e.g. {missing[0]}")

    def _codeowners(self, root: Path) -> None:
        rules = read_codeowners(root)
        if rules is None:
            return
        file, base, entries = rules
        for row in self.index.rows("SELECT DISTINCT path FROM definitions WHERE source = ? AND path != ''", (self.source,)):
            relative = _relative_to(root / row["path"], base)
            if relative is None:
                continue
            owners = codeowners_match(entries, relative)
            if owners:
                self.index.db.execute(
                    "INSERT INTO definitions (asset, source, kind, path, model, owner, owner_origin) "
                    "SELECT asset, source, 'codeowners', path, model, ?, ? FROM definitions WHERE source = ? AND path = ? AND kind != 'codeowners' "
                    "ON CONFLICT(asset, source, path, kind) DO UPDATE SET owner = excluded.owner, owner_origin = excluded.owner_origin",
                    (" ".join(owners[1]), f"{file} line {owners[0]}", self.source, row["path"]),
                )


def _start(index: AssetIndex, kind: str, location: Path | str, options: dict, project: str = "", *, sid: str | None = None) -> _Code:
    sid = sid or source_id(kind, location)
    when = now_iso()
    shown = str(location) if str(location).startswith(("coverage:", "memory:")) else Path(location).resolve().as_posix()
    index.upsert_source(sid, kind, shown, options, project, when)
    kept = index.clear_code_rows(sid)
    return _Code(index, sid, when, kept, project=project)


# ------------------------------------------------------------------ Dataform (and folders of .sql models)


def ingest_dataform(index: AssetIndex, root: Path, *, source_schema: Path | None = None, git: bool = True,
                    scan: Sequence[Path] = ()) -> dict:
    """A Dataform project folder (``definitions/**.sqlx``) or the JSON of ``dataform compile --json``."""

    from ..pipeline_loading import load_compiled_graph, load_sqlx_project
    from ..resilience import PipelineLoadError, parse_json_or_raise

    root = Path(root)
    if not root.exists():
        raise IngestError(f"{root} was not found")
    schema = parse_json_or_raise(source_schema, "source schema file") if source_schema else None
    try:
        pipeline = load_compiled_graph(root, source_schema=schema) if root.is_file() else load_sqlx_project(root, source_schema=schema)
    except PipelineLoadError as exc:
        raise IngestError(f"{root.name}: {exc}") from exc
    options = {"source_schema": _absolute(source_schema), "git": git}
    return ingest_pipeline(index, pipeline, kind="dataform", location=root, options=options, git=git, scan=scan)


def ingest_pipeline(index: AssetIndex, pipeline, *, kind: str = "dataform", location: Path | None, options: dict | None = None,
                    git: bool = True, scan: Sequence[Path] = (), sid: str | None = None) -> dict:
    """The tables, edges and columns of a loaded :class:`~kumosql.pipeline.Pipeline` (shared by the CLI and the agent server).

    ``location`` is the project folder (or compiled graph file) it was loaded from; ``None`` for a project with no folder,
    which then has no git dates, no CODEOWNERS and no files to search for references.
    """

    from ..graph import build_query_graph

    root = None if location is None else (location.parent if location.is_file() else location)
    shown: Path | str = location if location is not None else "memory:project"
    code = _start(index, kind, shown, {**(options or {}), "scan": [_absolute(p) for p in scan]}, pipeline.default_project, sid=sid)
    code.dataset = pipeline.default_dataset
    project = pipeline.default_project

    analysis = pipeline._analyse()
    incomplete = {d.model for d in analysis.diagnostics if d.code in {"parse_error", "no_query", "qualify_error", "unparsed_operation"}}
    actors: dict[str, tuple[str, str]] = {}  # model key -> (actor label, its project)
    for key, model in sorted(pipeline.models.items()):
        name = code.name(key)
        model_project = model.target.database or project
        actors[key] = (key, model_project)
        if model.kind == "sql":
            continue  # a plain .sql file: what it writes comes from its statements below, not from its file name
        if name is None:
            code.gap(f"file:{model.path or key}", "target", "the table it builds is not a table name")
            continue
        owner, via = _sqlx_owner(root, model.path)
        kind_of = "declaration" if model.kind == "declaration" else model.kind
        code.define(name, kind_of, path=model.path or "", model=(model.logical[2] if len(model.logical) == 3 else model.target.name) or "",
                    owner=owner, owner_origin=via, tags=model.tags)
        if model.kind == "declaration":
            continue
        if model.kind == "operations" and not model.has_output:
            continue
        code.edge("writes", name, "model", key, "declared", "high", actor_project=model_project, path=model.path or "",
                  detail={"kind": model.kind, **({"disabled": True} if model.disabled else {})})
    for key, target in sorted(pipeline.sources.items()):
        name = code.name(key)
        if name is not None:
            code.define(name, "declaration", model=target.name)  # declared as a source: read by the project, built elsewhere

    for edge in build_query_graph(pipeline).edges:
        downstream = edge.downstream.key
        if downstream not in pipeline.models or edge.upstream.kind not in ("table", "wildcard"):
            continue
        upstream = code.name(".".join(edge.upstream.parts))
        if upstream is None or upstream.key == (code.name(downstream).key if code.name(downstream) else None):
            continue
        actor, actor_project = actors[downstream]
        model = pipeline.models[downstream]
        if edge.declared:
            code.edge("reads", upstream, "model", actor, "declared", "high", actor_project=actor_project, path=model.path or "")
        if edge.parsed:
            code.edge("reads", upstream, "model", actor, "parsed", "low" if downstream in incomplete else "medium",
                      actor_project=actor_project, path=model.path or "")
    for key, tables in sorted(pipeline.table_writes().items()):
        model = pipeline.models.get(key)
        if model is None:
            continue
        actor, actor_project = actors[key]
        for table in sorted(tables):
            name = code.name(table)
            if name is None:
                continue
            code.edge("writes", name, "model", actor, "parsed", "low" if key in incomplete else "medium", actor_project=actor_project,
                      path=model.path or "", detail={"by": "a statement of its script"})
            if model.kind == "sql":
                code.define(name, "script", path=model.path or "", model=model.target.name)

    records = pipeline.explain_lineage()
    for (key, model) in sorted(pipeline.models.items()):
        if model.kind in ("declaration", "assertion", "sql", "operations"):
            continue
        name = code.name(key)
        if name is None:
            continue
        for column in pipeline.output_columns(key):
            record = records.get(_column_ref(key, column))
            role, sources = _role(record)
            code.column(name.key, column, "parsed", path=model.path or "", role=role,
                        from_columns=[f"{s.table}.{s.column}" for s in sorted(sources)])
    for key, columns in sorted((pipeline.source_schema or {}).items()):
        name = code.name(key)
        if name is None or not isinstance(columns, Mapping):
            continue
        index.add_asset(name)
        for column, data_type in columns.items():
            code.column(name.key, str(column), "declared", data_type=str(data_type or ""))
    for key, columns in sorted((getattr(pipeline, "column_docs", None) or {}).items()):
        name = code.name(key)
        if name is None:
            continue
        model = pipeline.models.get(key)
        for column, attributes in columns.items():
            description = (attributes or {}).get("description", "") if isinstance(attributes, Mapping) else ""
            code.column(name.key, str(column), "declared", path=(model.path or "") if model else "", description=str(description))
    for diagnostic in analysis.diagnostics:
        if diagnostic.code in ("parse_error", "unparsed_operation", "unknown_reads", "unresolved_template", "dynamic_config"):
            code.gap(f"file:{getattr(pipeline.models.get(diagnostic.model), 'path', '') or diagnostic.model}", diagnostic.code,
                     diagnostic.message[:200])
    return code.finish(root, git=git, extra={"models": len(pipeline.models)})


def _column_ref(key: str, column: str):
    from ..pipeline_types import ColumnRef

    return ColumnRef(key, column)


def _role(record) -> tuple[str, frozenset]:
    if record is None:
        return "unknown", frozenset()
    transform = getattr(record, "transform", "unknown")
    if record.status == "unknown":
        return "unknown", record.sources
    if transform == "passthrough":
        return "passthrough", record.sources
    if transform == "renamed":
        return "renamed", record.sources
    return "computed", record.sources


def _config_block(text: str) -> str:
    """The text of a SQLX file's ``config { ... }`` block (strings respected), or ``""``."""

    match = re.search(r"(?<![\w$])config\s*\{", text)
    if not match:
        return ""
    depth, i, quote = 0, match.end() - 1, ""
    while i < len(text):
        char = text[i]
        if quote:
            if char == "\\":
                i += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[match.end():i]
        i += 1
    return ""


def _sqlx_owner(root: Path | None, path: str | None) -> tuple[str, str]:
    """An owner the SQLX config states in its ``labels`` (``owner``, ``team``, ...), with where it was found."""

    if root is None or not path or not path.endswith(".sqlx"):
        return "", ""
    try:
        text = (root / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", ""
    config = _config_block(text)
    labels = re.search(r"labels\s*:\s*\{(?P<body>[^}]*)\}", config)
    if not labels:
        return "", ""
    owner = _OWNER_LABEL.search(labels.group("body"))
    return (owner.group("v").strip(), f"labels.{owner.group('key')} in the config of {path}") if owner else ("", "")


# ------------------------------------------------------------------ dbt


def ingest_dbt(index: AssetIndex, root: Path, *, manifest: Path | None = None, project: str = "", dataset: str = "",
               git: bool = True, scan: Sequence[Path] = ()) -> dict:
    """A dbt project: its ``target/manifest.json`` when present (exact), else its ``.sql`` and YAML files (dbt's defaults).

    ``project`` and ``dataset`` are the warehouse project and the target dataset (``schema`` of the profile) dbt builds
    into; a manifest names both itself.
    """

    root = Path(root)
    if not root.is_dir():
        raise IngestError(f"{root} is not a folder")
    options = {"manifest": _absolute(manifest), "project": project, "dataset": dataset, "git": git, "scan": [_absolute(p) for p in scan]}
    code = _start(index, "dbt", root, options, project)
    code.dataset = dataset
    manifest_path = manifest or (root / "target" / "manifest.json")
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IngestError(f"{manifest_path.name} cannot be read as JSON ({type(exc).__name__})") from exc
        nodes = _dbt_manifest(data)
        confidence, how = "high", "manifest"
    else:
        nodes = _dbt_files(root, project, dataset, code)
        confidence, how = "medium", "files"
        code.gap("source", "relation names",
                 "no target/manifest.json: table names follow dbt's defaults (generate_schema_name, alias), which a project may "
                 "override; run dbt parse and ingest again for exact names")
    by_id = {node["id"]: node for node in nodes}
    for node in nodes:
        if node["type"] == "exposure":
            for dependency in node["depends_on"]:
                upstream = by_id.get(dependency)
                if upstream is None or upstream.get("name_obj") is None:
                    continue
                code.edge("reads", upstream["name_obj"], "exposure", node["name"], "declared", confidence, path=node["path"],
                          detail={"type": node.get("exposure_type", ""), **({"owner": node["owner"]} if node.get("owner") else {})})
            continue
        name = node.get("name_obj")
        if name is None:
            continue
        code.define(name, node["kind"], path=node["path"], model=node["model"], owner=node.get("owner", ""), owner_origin=node.get("owner_via", ""),
                    tags=node.get("tags", ()))
        if node["type"] != "source":
            code.edge("writes", name, "model", node["model_id"], "declared", confidence, actor_project=name.project, path=node["path"],
                      detail={"kind": node["kind"]})
        for column in node.get("columns", ()):
            code.column(name.key, column["name"], "declared", path=node.get("columns_path", node["path"]), data_type=column.get("data_type", ""),
                        description=column.get("description", ""))
        for dependency in node["depends_on"]:
            upstream = by_id.get(dependency)
            if upstream is None:
                if dependency:
                    code.gap(f"file:{node['path']}", "dependency", f"depends on {dependency}, which the project does not define")
                continue
            if upstream.get("name_obj") is None:
                continue
            code.edge("reads", upstream["name_obj"], "model", node["model_id"], "declared", confidence, actor_project=name.project,
                      path=node["path"])
    return code.finish(root, git=git, extra={"read_from": how, "nodes": len(nodes)})


def _owner_of(meta: object) -> str:
    if isinstance(meta, Mapping):
        value = meta.get("owner") or meta.get("team")
        if isinstance(value, Mapping):
            value = value.get("name") or value.get("email")
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value)
        return str(value) if value else ""
    return ""


def _dbt_manifest(data: dict) -> list[dict]:
    groups = {}
    for group in (data.get("groups") or {}).values():
        if isinstance(group, Mapping):
            owner = group.get("owner") or {}
            groups[group.get("name")] = (owner.get("name") or owner.get("email") or "") if isinstance(owner, Mapping) else str(owner)
    nodes: list[dict] = []
    for unique_id, node in (data.get("nodes") or {}).items():
        if not isinstance(node, Mapping) or node.get("resource_type") not in ("model", "seed", "snapshot"):
            continue
        config = node.get("config") or {}
        relation = ".".join(str(p) for p in (node.get("database"), node.get("schema"), node.get("alias") or node.get("name")) if p)
        owner = _owner_of(node.get("meta")) or _owner_of(config.get("meta"))
        via = "meta.owner" if owner else ""
        if not owner and node.get("group") in groups and groups[node.get("group")]:
            owner, via = groups[node["group"]], f"group {node['group']}"
        nodes.append({
            "id": unique_id, "type": node["resource_type"], "kind": str(config.get("materialized") or node["resource_type"]),
            "name_obj": table_name(relation), "model": str(node.get("name") or ""), "model_id": str(node.get("name") or unique_id),
            "path": str(node.get("original_file_path") or "").replace("\\", "/"),
            "columns_path": str(node.get("patch_path") or "").split("://", 1)[-1].replace("\\", "/") or str(node.get("original_file_path") or ""),
            "depends_on": [str(d) for d in ((node.get("depends_on") or {}).get("nodes") or [])],
            "columns": [{"name": str(c.get("name") or n), "data_type": str(c.get("data_type") or ""), "description": str(c.get("description") or "")}
                        for n, c in (node.get("columns") or {}).items() if isinstance(c, Mapping)],
            "owner": owner, "owner_via": f"dbt {via}" if via else "", "tags": [str(t) for t in node.get("tags") or []],
        })
    for unique_id, node in (data.get("sources") or {}).items():
        if not isinstance(node, Mapping):
            continue
        relation = ".".join(str(p) for p in (node.get("database"), node.get("schema"), node.get("identifier") or node.get("name")) if p)
        owner = _owner_of(node.get("meta")) or _owner_of(node.get("source_meta"))
        nodes.append({
            "id": unique_id, "type": "source", "kind": "dbt_source", "name_obj": table_name(relation),
            "model": f"{node.get('source_name')}.{node.get('name')}", "model_id": unique_id,
            "path": str(node.get("original_file_path") or "").replace("\\", "/"), "depends_on": [],
            "columns": [{"name": str(c.get("name") or n), "data_type": str(c.get("data_type") or ""), "description": str(c.get("description") or "")}
                        for n, c in (node.get("columns") or {}).items() if isinstance(c, Mapping)],
            "owner": owner, "owner_via": "dbt meta.owner" if owner else "", "tags": [str(t) for t in node.get("tags") or []],
        })
    for unique_id, node in (data.get("exposures") or {}).items():
        if not isinstance(node, Mapping):
            continue
        owner = node.get("owner") or {}
        nodes.append({
            "id": unique_id, "type": "exposure", "name": str(node.get("name") or unique_id), "exposure_type": str(node.get("type") or ""),
            "path": str(node.get("original_file_path") or "").replace("\\", "/"),
            "depends_on": [str(d) for d in ((node.get("depends_on") or {}).get("nodes") or [])],
            "owner": (owner.get("name") or owner.get("email") or "") if isinstance(owner, Mapping) else "",
        })
    return nodes


_DBT_REF = re.compile(r"""\{\{-?\s*ref\(\s*(["'])(?P<a>[^"']+)\1\s*(?:,\s*(["'])(?P<b>[^"']+)\3\s*)?(?:,[^)]*)?\)\s*-?\}\}""")
_DBT_SOURCE = re.compile(r"""\{\{-?\s*source\(\s*(["'])(?P<a>[^"']+)\1\s*,\s*(["'])(?P<b>[^"']+)\3\s*\)\s*-?\}\}""")
_DBT_CONFIG = re.compile(r"""\{\{-?\s*config\((?P<body>.*?)\)\s*-?\}\}""", re.S)
_DBT_KW = re.compile(r"""(?P<key>alias|schema|database|materialized)\s*=\s*(["'])(?P<v>[^"']+)\2""")
_DBT_SNAPSHOT = re.compile(r"""\{%-?\s*snapshot\s+(?P<name>\w+)\s*-?%\}""")


def _yaml_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.suffix.lower() in (".yml", ".yaml") and p.is_file()) if folder.is_dir() else []


def _dbt_files(root: Path, project: str, dataset: str, code: _Code) -> list[dict]:
    import yaml

    try:
        settings = yaml.safe_load((root / "dbt_project.yml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        settings = {}
        code.gap("source", "dbt_project.yml", "dbt_project.yml is missing or not valid YAML; the default folders were read")
    model_paths = [str(p) for p in settings.get("model-paths") or settings.get("source-paths") or ["models"]]
    seed_paths = [str(p) for p in settings.get("seed-paths") or settings.get("data-paths") or ["seeds"]]
    snapshot_paths = [str(p) for p in settings.get("snapshot-paths") or ["snapshots"]]

    def relation(name: str, config: Mapping) -> TableName | None:
        custom = config.get("schema")
        schema = f"{dataset}_{custom}" if custom and dataset else (custom or dataset)
        return table_name(".".join(p for p in (config.get("database") or project, schema, config.get("alias") or name) if p))

    models: dict[str, dict] = {}
    for folder in model_paths + snapshot_paths:
        for path in sorted((root / folder).rglob("*.sql")) if (root / folder).is_dir() else []:
            text = path.read_text(encoding="utf-8", errors="replace")
            relative = path.relative_to(root).as_posix()
            snapshots = list(_DBT_SNAPSHOT.finditer(text))
            names = [m.group("name") for m in snapshots] or [path.stem]
            config: dict[str, str] = {}
            for block in _DBT_CONFIG.finditer(text):
                config.update({m.group("key"): m.group("v") for m in _DBT_KW.finditer(block.group("body"))})
            refs = [f"model:{m.group('b') or m.group('a')}" for m in _DBT_REF.finditer(text)]
            sources = [f"source:{m.group('a')}.{m.group('b')}" for m in _DBT_SOURCE.finditer(text)]
            for name in names:
                models[name] = {"id": f"model:{name}", "type": "snapshot" if snapshots else "model",
                                "kind": config.get("materialized") or ("snapshot" if snapshots else "view"), "model": name, "model_id": name,
                                "path": relative, "config": config, "depends_on": refs + sources, "columns": [], "tags": []}
    for folder in seed_paths:
        for path in sorted((root / folder).rglob("*.csv")) if (root / folder).is_dir() else []:
            name = path.stem
            models[name] = {"id": f"model:{name}", "type": "seed", "kind": "seed", "model": name, "model_id": name,
                            "path": path.relative_to(root).as_posix(), "config": {}, "depends_on": [], "columns": [], "tags": []}
    sources: dict[str, dict] = {}
    exposures: list[dict] = []
    groups: dict[str, str] = {}
    for folder in model_paths + seed_paths + snapshot_paths:
        for path in _yaml_files(root / folder):
            relative = path.relative_to(root).as_posix()
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                code.gap(f"file:{relative}", "schema file", "not valid YAML; its models, sources and columns were not read")
                continue
            if not isinstance(data, Mapping):
                continue
            for group in data.get("groups") or []:
                if isinstance(group, Mapping) and group.get("name"):
                    owner = group.get("owner") or {}
                    groups[str(group["name"])] = (owner.get("name") or owner.get("email") or "") if isinstance(owner, Mapping) else str(owner)
            for entry in (data.get("models") or []) + (data.get("seeds") or []) + (data.get("snapshots") or []):
                if not isinstance(entry, Mapping) or not entry.get("name"):
                    continue
                model = models.setdefault(str(entry["name"]), {"id": f"model:{entry['name']}", "type": "model", "kind": "view", "model": str(entry["name"]),
                                                               "model_id": str(entry["name"]), "path": relative, "config": {}, "depends_on": [],
                                                               "columns": [], "tags": []})
                config = entry.get("config") or {}
                model["config"] = {**{k: str(v) for k, v in config.items() if k in ("alias", "schema", "database", "materialized") and v}, **model["config"]}
                owner = _owner_of(entry.get("meta")) or _owner_of(config.get("meta"))
                group = config.get("group") or entry.get("group")
                model["owner"], model["owner_via"] = (owner, "dbt meta.owner") if owner else (model.get("owner", ""), model.get("owner_via", ""))
                if not model["owner"] and group:
                    model["owner_group"] = str(group)
                model["columns_path"] = relative
                model["columns"] = [{"name": str(c.get("name")), "data_type": str(c.get("data_type") or ""), "description": str(c.get("description") or "")}
                                    for c in entry.get("columns") or [] if isinstance(c, Mapping) and c.get("name")]
                tags = entry.get("tags") or config.get("tags") or []
                model["tags"] = [str(t) for t in (tags if isinstance(tags, list) else [tags])]
            for source in data.get("sources") or []:
                if not isinstance(source, Mapping) or not source.get("name"):
                    continue
                for table in source.get("tables") or []:
                    if not isinstance(table, Mapping) or not table.get("name"):
                        continue
                    key = f"{source['name']}.{table['name']}"
                    relation_name = ".".join(str(p) for p in (source.get("database") or project, source.get("schema") or source["name"],
                                                               table.get("identifier") or table["name"]) if p)
                    owner = _owner_of(table.get("meta")) or _owner_of(source.get("meta"))
                    sources[key] = {"id": f"source:{key}", "type": "source", "kind": "dbt_source", "name_obj": table_name(relation_name),
                                    "model": key, "model_id": f"source:{key}", "path": relative, "depends_on": [],
                                    "columns": [{"name": str(c.get("name")), "data_type": str(c.get("data_type") or ""),
                                                 "description": str(c.get("description") or "")}
                                                for c in table.get("columns") or [] if isinstance(c, Mapping) and c.get("name")],
                                    "owner": owner, "owner_via": "dbt meta.owner" if owner else "", "tags": []}
            for exposure in data.get("exposures") or []:
                if not isinstance(exposure, Mapping) or not exposure.get("name"):
                    continue
                depends = []
                for item in exposure.get("depends_on") or []:
                    text = str(item)
                    if (m := re.search(r"ref\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]+)['\"])?\s*\)", text)):
                        depends.append(f"model:{m.group(2) or m.group(1)}")
                    elif (m := re.search(r"source\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", text)):
                        depends.append(f"source:{m.group(1)}.{m.group(2)}")
                owner = exposure.get("owner") or {}
                exposures.append({"id": f"exposure:{exposure['name']}", "type": "exposure", "name": str(exposure["name"]),
                                  "exposure_type": str(exposure.get("type") or ""), "path": relative, "depends_on": depends,
                                  "owner": (owner.get("name") or owner.get("email") or "") if isinstance(owner, Mapping) else ""})
    nodes = []
    for model in models.values():
        model["name_obj"] = relation(model["model"], model["config"])
        if not model.get("owner") and model.get("owner_group") in groups and groups[model["owner_group"]]:
            model["owner"], model["owner_via"] = groups[model["owner_group"]], f"dbt group {model['owner_group']}"
        model.setdefault("owner", "")
        model.setdefault("owner_via", "")
        nodes.append(model)
    return nodes + list(sources.values()) + exposures


# ------------------------------------------------------------------ scheduled-job SQL


@dataclass
class JobDefinition:
    """One scheduled job's SQL, from a folder of ``.sql`` files or any other loader.

    ``destination`` is a destination table set outside the SQL (a scheduled query's destination setting); ``project`` and
    ``dataset`` qualify the SQL's unqualified names; ``owner`` and ``schedule`` are shown as given.
    """

    path: str
    sql: str | None
    name: str = ""
    destination: str = ""
    project: str = ""
    dataset: str = ""
    owner: str = ""
    schedule: str = ""
    disabled: bool = False


def read_job_folder(folder: Path, manifest: Path | None = None) -> tuple[list[JobDefinition], list[str]]:
    """The ``.sql`` files of ``folder`` as job definitions, with what a manifest (``jobs.yml``/``.json``) says about each.

    A manifest is a list (or ``{jobs: [...]}``) of ``{file, destination, project, dataset, owner, schedule, name,
    disabled}``; ``file`` is relative to the manifest. The ``jobs.yaml`` that ``--job-sql`` reads (:mod:`kumosql.job_sql`)
    is read too: ``script`` for ``file``, ``job_id`` for ``name``, and ``defaults`` giving ``project`` and ``dataset`` to
    every job that sets neither; its ``steps`` are left to the SQL, whose statements write those tables. A file the
    manifest names that does not exist is a problem, not a guess. Returns the definitions and the problems found.
    """

    folder = Path(folder)
    problems: list[str] = []
    entries: dict[str, dict] = {}
    if manifest is None:
        manifest = next((folder / name for name in JOB_MANIFEST_NAMES if (folder / name).is_file()), None)
    base = manifest.parent if manifest else folder
    if manifest is not None:
        try:
            raw = manifest.read_text(encoding="utf-8")
            if manifest.suffix.lower() == ".json":
                data = json.loads(raw)
            else:
                import yaml

                data = yaml.safe_load(raw)
        except Exception as exc:  # noqa: BLE001 - json and yaml raise their own families
            raise IngestError(f"{manifest.name} is not valid YAML or JSON ({type(exc).__name__})") from exc
        items = data.get("jobs") if isinstance(data, Mapping) else data
        defaults = data.get("defaults") if isinstance(data, Mapping) and isinstance(data.get("defaults"), Mapping) else {}
        for number, item in enumerate(items or [], 1):
            file = (item.get("file") or item.get("path") or item.get("script")) if isinstance(item, Mapping) else None
            if not file:
                problems.append(f"{manifest.name} entry {number} has no file")
                continue
            path = (base / str(file)).resolve()
            entries[path.as_posix().casefold()] = {**{key: defaults[key] for key in ("project", "dataset") if defaults.get(key)},
                                                   **{key: value for key, value in item.items() if value not in (None, "")}, "file": str(file)}
    definitions: list[JobDefinition] = []
    seen: set[str] = set()
    for path in sorted(folder.rglob("*.sql")):
        if any(part in (".git", "node_modules") for part in path.parts):
            continue
        key = path.resolve().as_posix().casefold()
        seen.add(key)
        item = entries.get(key, {})
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            problems.append(f"{path.relative_to(folder).as_posix()} cannot be read")
            text = None
        definitions.append(JobDefinition(
            path=path.relative_to(folder).as_posix(), sql=text, name=str(item.get("name") or item.get("job_id") or path.stem),
            destination=str(item.get("destination") or item.get("destination_table") or ""),
            project=str(item.get("project") or ""), dataset=str(item.get("dataset") or ""), owner=str(item.get("owner") or ""),
            schedule=str(item.get("schedule") or ""), disabled=bool(item.get("disabled")),
        ))
    for key, item in entries.items():
        if key not in seen:
            problems.append(f"the manifest names {item['file']}, which is not a .sql file in the folder")
    return definitions, problems


def ingest_sql_jobs(index: AssetIndex, folder: Path, *, manifest: Path | None = None, project: str = "", dataset: str = "",
                    git: bool = True, scan: Sequence[Path] = ()) -> dict:
    """A folder of scheduled-job SQL (scheduled queries, Airflow or cron SQL), optionally with a ``jobs.yml`` manifest."""

    folder = Path(folder)
    if not folder.is_dir():
        raise IngestError(f"{folder} is not a folder")
    definitions, problems = read_job_folder(folder, manifest)
    options = {"manifest": _absolute(manifest), "project": project, "dataset": dataset, "git": git, "scan": [_absolute(p) for p in scan]}
    return ingest_job_definitions(index, definitions, kind="sql_jobs", location=folder, options=options, project=project, dataset=dataset,
                                  git=git, problems=problems)


def ingest_job_definitions(index: AssetIndex, definitions: Iterable[JobDefinition], *, kind: str, location: Path, options: dict,
                           project: str = "", dataset: str = "", git: bool = True, problems: Sequence[str] = ()) -> dict:
    """Job definitions from any loader: what each job's SQL writes and reads, and its declared destination and owner."""

    from ..scripts import UNKNOWN, analyse_script

    code = _start(index, kind, location, options, project)
    code.dataset = dataset
    for problem in problems:
        code.gap("source", "manifest", problem)
    count = 0
    for job in definitions:
        count += 1
        job_project = job.project or project
        job_dataset = job.dataset or dataset
        actor = job.path
        detail = {k: v for k, v in (("schedule", job.schedule), ("name", job.name if job.name != PurePosixPath(job.path).stem else ""),
                                    ("disabled", job.disabled)) if v}
        written: set[str] = set()
        if job.destination:
            name = code.name(job.destination, project=job_project, dataset=job_dataset)
            if name is None:
                code.gap(f"file:{job.path}", "destination", f"the manifest's destination {job.destination!r} is not a table name")
            else:
                code.define(name, "job", path=job.path, model=job.name, owner=job.owner, owner_origin="the job manifest" if job.owner else "")
                code.edge("writes", name, "job_file", actor, "declared", "high", actor_project=job_project, path=job.path, detail=detail)
                written.add(name.key)
        if job.sql is None:
            code.gap(f"file:{job.path}", "sql", "the file could not be read")
            continue
        analysis = analyse_script(job.sql)
        unknown = [s for s in analysis.statements if s.disposition == UNKNOWN and not s.definition]
        confidence = "low" if unknown else "medium"
        if unknown:
            code.gap(f"file:{job.path}", "statements", f"{len(unknown)} statement(s) could not be read; the tables they use may be missing")
        for write in analysis.writes:
            name = code.name(write.table, project=job_project, dataset=job_dataset)
            if name is None:
                continue
            if name.key not in written:
                code.define(name, "job", path=job.path, model=job.name, owner=job.owner, owner_origin="the job manifest" if job.owner else "")
            code.edge("writes", name, "job_file", actor, "parsed", confidence, actor_project=job_project, path=job.path,
                      detail={**detail, "statement": write.kind})
            written.add(name.key)
        for table in analysis.all_reads():
            name = code.name(table, project=job_project, dataset=job_dataset)
            if name is None:
                continue
            code.edge("reads", name, "job_file", actor, "parsed", confidence, actor_project=job_project, path=job.path, detail=detail)
        if not written:
            code.gap(f"file:{job.path}", "destination", "the SQL writes no table and the manifest names no destination (a scheduled "
                     "query's destination setting lives outside the SQL: add it to jobs.yml)")
    return code.finish(Path(location), git=git, extra={"jobs": count})


# ------------------------------------------------------------------ job history


def read_job_file(path: Path) -> list[Mapping]:
    """The raw rows of a job-history export (JSON array, JSON lines or CSV); see :func:`kumosql.costs.read_job_records`."""

    from ..costs import read_job_records

    try:
        return read_job_records(path)
    except (OSError, ValueError, UnicodeError) as exc:
        raise IngestError(f"{Path(path).name} cannot be read as job history ({type(exc).__name__}: {str(exc)[:120]})") from exc


def _api_extras(record: Mapping) -> dict:
    """Load, copy and extract jobs of an API job resource: the tables they read and write, and the job type."""

    configuration = record.get("configuration") if isinstance(record.get("configuration"), Mapping) else {}
    extras: dict = {}
    if configuration.get("jobType"):
        extras["job_type"] = configuration["jobType"]
    for kind in ("load", "copy", "extract", "query"):
        section = configuration.get(kind)
        if isinstance(section, Mapping):
            extras.setdefault("job_type", kind.upper())
            if section.get("destinationTable"):
                extras["destination_table"] = section["destinationTable"]
            if kind == "copy":
                extras["copy_sources"] = list(section.get("sourceTables") or ([section["sourceTable"]] if section.get("sourceTable") else []))
            if kind == "extract" and section.get("sourceTable"):
                extras["copy_sources"] = [section["sourceTable"]]
    statistics = record.get("statistics") if isinstance(record.get("statistics"), Mapping) else {}
    if statistics.get("endTime"):
        extras["end_time"] = statistics["endTime"]
    return extras


def ingest_jobs(index: AssetIndex, path: Path | None, *, project: str = "", covers: Sequence[str] = (),
                unavailable: Mapping[str, str] | None = None) -> dict:
    """One job-history export. ``covers`` names projects the export covers completely (``JOBS_BY_PROJECT`` of each);
    ``unavailable`` maps a project to why its job history could not be read, so answers name that gap.

    Jobs are deduplicated by project and job id, so ingesting an overlapping export again adds only the new jobs. Dry runs
    and script parents whose child jobs are present are skipped (their children carry the reads, as in
    :mod:`kumosql.costs`). Query text is hashed, never stored.
    """

    from ..costs import ObservedJob, flatten_job_resource
    from ..scripts import analyse_script

    location: Path | str = Path(path) if path is not None else "coverage:declared"
    options = {"project": project, "covers": list(covers), "unavailable": dict(unavailable or {})}
    sid = source_id("job_history", location)
    when = now_iso()
    index.upsert_source(sid, "job_history", Path(location).resolve().as_posix() if path is not None else str(location), options, project, when)
    index.db.execute("DELETE FROM gaps WHERE source = ?", (sid,))
    for name, reason in (unavailable or {}).items():
        index.add_gap(sid, f"project:{name.casefold()}", "job history", reason or "not accessible")
    if path is None:
        index.finish_source(sid, "ok", {"declared_unavailable": sorted(unavailable or {})})
        index.commit()
        return {"declared_unavailable": sorted(unavailable or {})}
    records = read_job_file(Path(path))
    storage, salt = index.meta("principal_storage", "raw"), index.meta("salt")
    counts: dict[str, int] = defaultdict(int)
    flats = []
    for raw in records:
        if not isinstance(raw, Mapping):
            counts["invalid_record"] += 1
            continue
        flat = dict(flatten_job_resource(raw))
        for key, value in _api_extras(raw).items():
            flat.setdefault(key, value)
        flats.append(flat)
    parents = {str(f.get("parent_job_id")) for f in flats if f.get("parent_job_id")}
    seen_projects: set[str] = set()
    times: list[str] = []
    for flat in flats:
        try:
            job = ObservedJob.from_record(flat)
        except (ValueError, TypeError):
            counts["invalid_record"] += 1
            continue
        if job.dry_run:
            counts["dry_run"] += 1
            continue
        if job.job_id and job.job_id in parents:
            counts["script_parent"] += 1
            continue
        job_project = job.project or project
        if job_project:
            seen_projects.add(job_project.casefold())
        raw_principal = next((flat.get(k) for k in ("user_email", "principal_subject", "principal", "user", "service_account", "reader")
                              if flat.get(k) not in (None, "")), "")
        principal = P.normalise(raw_principal)
        principal_kind = P.kind(str(raw_principal))
        if not principal:
            counts["no_principal"] += 1
        statement = (job.statement_type or "").upper()
        job_type = str(flat.get("job_type") or "").upper()
        # one spelling for every time (no microseconds, Z), whatever the export wrote: answers compare them as text
        created = iso(stamp) if (stamp := parse_time(flat.get("creation_time") or flat.get("creationTime") or job.creation_time)) else ""
        ended = iso(parsed) if (parsed := parse_time(flat.get("end_time"))) else ""
        if created:
            times.append(created)
        text = job.query or ""
        query_hash = hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()[:16] if text else ""
        failed = 1 if job.error_result not in (None, "", {}, "null") else 0
        reads: set[str] = set()
        writes: set[str] = set()
        refs_from = "none"

        def add(reference: object, into: set[str]) -> None:
            name = table_name(reference, default_project=job_project, fold_shards=True)
            if name is not None:
                index.add_asset(name)
                into.add(name.key)

        for reference in job.referenced_tables:
            add(reference, reads)
        for reference in flat.get("copy_sources") or []:
            add(reference, reads)
        destination_name = table_name(job.destination_table, default_project=job_project, fold_shards=True) if job.destination_table not in (None, "") else None
        if reads:
            refs_from = "job"
        if destination_name is not None:  # an anonymous result table (a dataset starting with _) is no destination
            index.add_asset(destination_name)
            writes.add(destination_name.key)
            refs_from = "job"
        if not reads and text:
            if flat.get("query_truncated") or flat.get("truncated"):
                counts["truncated_text"] += 1
            analysis = analyse_script(text)
            for table in analysis.all_reads():
                add(table, reads)
            for write in analysis.writes:
                add(write.table, writes)
            refs_from = "parsed_text" if reads or writes else refs_from
        if refs_from == "none":
            counts["no_tables"] += 1
        role_write = "define" if statement in _VIEW_STATEMENTS else "write"
        if statement in _VIEW_STATEMENTS:
            reads = set()  # a view definition moves no data: it reads nothing
        stored_principal = P.stored(principal, storage=storage, salt=salt)
        if job.job_id:
            job_key = f"{job_project}:{job.job_id}"
        else:
            job_key = "row:" + hashlib.sha256(repr((job_project, created, principal, query_hash, sorted(reads), sorted(writes))).encode()).hexdigest()[:24]
        inserted = index.db.execute(
            "INSERT INTO jobs (job_key, source, project, principal, principal_kind, created, ended, statement_type, job_type, destination, "
            "query_hash, failed, refs_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(job_key) DO NOTHING",
            (job_key, sid, job_project, stored_principal, principal_kind, created or None, ended or None, statement, job_type,
             destination_name.key if destination_name else "", query_hash, failed, refs_from),
        ).rowcount
        if not inserted:
            counts["already_indexed"] += 1
            continue
        counts["jobs"] += 1
        counts["failed"] += failed
        index.db.executemany("INSERT OR IGNORE INTO job_refs (job_key, asset, role) VALUES (?, ?, ?)",
                             [(job_key, key, "read") for key in sorted(reads)] + [(job_key, key, role_write) for key in sorted(writes)])
    rebuild_observed_edges(index)
    summary = {
        **dict(counts), "records": len(records), "projects": sorted(seen_projects | {c.casefold() for c in covers}),
        "covers": sorted(c.casefold() for c in covers), "first_job": min(times) if times else None, "last_job": max(times) if times else None,
    }
    index.finish_source(sid, "ok", summary)
    index.commit()
    return summary


def rebuild_observed_edges(index: AssetIndex) -> None:
    """Observed edges, recomputed from every stored job: one per table, role, principal, project and source."""

    index.db.execute("DELETE FROM edges WHERE origin = 'observed'")
    index.db.execute(
        """
        INSERT INTO edges (relation, asset, actor_kind, actor, actor_project, origin, source, path, first_seen, last_seen, confidence, count, detail)
        SELECT CASE r.role WHEN 'read' THEN 'reads' ELSE 'writes' END, r.asset, 'principal', j.principal, j.project, 'observed', j.source, '',
               COALESCE(MIN(COALESCE(j.ended, j.created)), ''), COALESCE(MAX(COALESCE(j.ended, j.created)), ''),
               CASE WHEN MIN(CASE j.refs_from WHEN 'job' THEN 1 ELSE 0 END) = 1 THEN 'high' ELSE 'medium' END,
               COUNT(DISTINCT j.job_key),
               json_object('principal_kind', MAX(j.principal_kind), 'role', r.role)
        FROM job_refs r JOIN jobs j ON j.job_key = r.job_key
        WHERE j.failed = 0
        GROUP BY r.role, r.asset, j.principal, j.project, j.source
        """
    )


# ------------------------------------------------------------------ BI workbooks


def ingest_workbooks(index: AssetIndex, paths: Sequence[Path]) -> dict:
    """Tableau workbooks (``.twb``, ``.twbx``, or folders of them): the tables each data source reads."""

    from .. import bi_workbook

    files: list[Path] = []
    for path in paths:
        path = Path(path)
        if path.is_dir():
            files += sorted(p for p in path.rglob("*") if p.suffix.lower() in bi_workbook.SUFFIXES)
        elif path.is_file():
            files.append(path)
        else:
            raise IngestError(f"{path} was not found")
    location = Path(paths[0]) if len(paths) == 1 else Path(os.path.commonpath([str(Path(p).resolve()) for p in paths]))
    code = _start(index, "workbook", location, {"paths": [_absolute(p) for p in paths]})
    base = location if location.is_dir() else location.parent
    for file in files:
        label = _relative_to(file, base) or file.resolve().as_posix()
        try:
            book = bi_workbook.open_workbook(file)
            view = book.view()
        except bi_workbook.WorkbookError as exc:
            code.gap(f"file:{label}", "workbook", str(exc)[:200])
            continue
        billing = {}
        for datasource in view.get("datasources", []):
            projects = sorted({c.get("billing_project") or c.get("project") or "" for c in datasource.get("connections", []) if isinstance(c, Mapping)} - {""})
            billing[datasource.get("name")] = projects[0] if len(projects) == 1 else ""
        for entry in bi_workbook.tables_read(view):
            actor = f"{label}!{entry['datasource']}"
            for table in entry["tables"]:
                name = table_name(table["table"])
                if name is None:
                    continue
                via = table.get("via")
                completed = table.get("completed_from")
                confidence = "medium" if (via == "custom_sql" or completed) else "high"
                code.edge("reads", name, "workbook", actor, "declared" if via == "table" else "parsed", confidence,
                          actor_project=billing.get(entry["name"], ""), path=label,
                          detail={"relation": table.get("relation", ""), "via": via, **({"completed_from": completed} if completed else {})})
                index.db.execute(
                    "INSERT INTO refs (asset, source, path, line, col, end_col, offset, length, text, parts, kind, form, file_kind, generated, "
                    "file_sha256, context, ambiguity) VALUES (?, ?, ?, 0, 0, 0, -1, 0, ?, '[]', 'workbook_relation', ?, 'workbook', 0, '', ?, 1)",
                    (name.key, code.source, label, str(table.get("relation", "")), "project.dataset.table" if not name.partial else "dataset.table",
                     f"data source {entry['datasource']}"),
                )
            for unparsed in entry["unparsed"]:
                code.gap(f"file:{label}", f"data source {entry['datasource']}", f"custom SQL {unparsed['relation']!r}: {unparsed['reason']}"[:200])
    return code.finish(None, git=False, extra={"workbooks": len(files)})


# ------------------------------------------------------------------ boundary files and docs


def ingest_boundary(index: AssetIndex, path: Path) -> dict:
    """A boundary file (``--boundary`` of the agent server): producers outside the repository write, consumers read."""

    from ..boundary import BoundaryError, read_file
    from ..scripts import analyse_script

    try:
        spec = read_file(Path(path))
    except BoundaryError as exc:
        raise IngestError(str(exc)) from exc
    code = _start(index, "boundary", Path(path), {})
    for producer in spec.producers:
        name = table_name(producer.table)
        if name is None:
            continue
        actor = producer.label or "producer"
        code.edge("writes", name, "producer", actor, "declared", "high", detail={k: v for k, v in (("url", producer.url),) if v})
        code.define(name, "producer", path=producer.sql.path if producer.sql else "", model=actor)
        for sql in producer.sqls:
            for table in analyse_script(sql.text).all_reads():
                upstream = table_name(table)
                if upstream is not None:
                    code.edge("reads", upstream, "producer", actor, "parsed", "medium", path=sql.path)
        if not producer.sqls:
            code.gap(f"table:{name.key}", f"producer {actor}", producer.no_sql_reason)
    for consumer in spec.consumers:
        if consumer.sql is not None:
            for table in analyse_script(consumer.sql.text).all_reads():
                name = table_name(table)
                if name is not None:
                    code.edge("reads", name, "consumer", f"{consumer.kind} {consumer.name}", "parsed", "medium", path=consumer.sql.path)
        elif consumer.patterns:
            code.gap("source", f"consumer {consumer.name}", "its files are matched by pattern; the index reads only a consumer's sql")
    return code.finish(None, git=False, extra={"producers": len(spec.producers), "consumers": len(spec.consumers)})


def ingest_docs(index: AssetIndex, folder: Path) -> dict:
    """A folder of docs (Markdown, YAML, text) searched by ``references(name)``; it defines nothing."""

    folder = Path(folder)
    if not folder.exists():
        raise IngestError(f"{folder} was not found")
    code = _start(index, "docs", folder, {})
    return code.finish(None, git=False)


# ------------------------------------------------------------------ references, after every ingest


def rescan_references(index: AssetIndex) -> dict:
    """Scan the files of every code and docs source for every table the index now knows.

    Run after each ingest, so a table one source adds is found in the files of every other. A source whose folder is gone
    keeps its earlier references and gets a gap that says so.
    """

    targets = name_targets(index)
    book = NameBook(targets)
    totals = {"files": 0, "references": 0}
    for source in index.sources():
        searched = source_roots(source)
        if searched is None:
            continue
        roots, main = searched
        index.db.execute("DELETE FROM gaps WHERE source = ? AND what = 'references'", (source["id"],))
        missing = [root for root in roots if not root.exists()]
        if missing:
            index.add_gap(source["id"], "source", "references", f"{missing[0]} is gone; its earlier references are kept")
            continue
        index.db.execute("DELETE FROM files WHERE source = ?", (source["id"],))
        index.db.execute("DELETE FROM refs WHERE source = ? AND kind != 'workbook_relation'", (source["id"],))
        budget = [200_000_000]
        too_large: list[str] = []
        unreadable: list[str] = []
        truncated = False
        for root in roots:
            prefix = "" if root == main else _prefix_for(root, main)
            walk = walk_and_scan(root, book, label_prefix=prefix, budget=budget)
            index.db.executemany(
                "INSERT OR REPLACE INTO files (source, path, size, sha256, file_kind, generated, scanned) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(source["id"], f.path, f.size, f.sha256, f.kind, int(f.generated), int(f.scanned)) for f in walk.files],
            )
            index.db.executemany(
                "INSERT INTO refs (asset, source, path, line, col, end_col, offset, length, text, parts, kind, form, file_kind, generated, "
                "file_sha256, context, ambiguity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r.asset, source["id"], r.path, r.line, r.col, r.end_col, r.offset, r.length, r.text, json.dumps(r.parts), r.kind, r.form,
                  r.file_kind, int(r.generated), r.file_sha256, r.context, r.ambiguity) for r in walk.references],
            )
            totals["files"] += len(walk.files)
            totals["references"] += len(walk.references)
            too_large.extend(walk.too_large)
            unreadable.extend(walk.unreadable)
            truncated = truncated or walk.truncated
        for label in too_large[:20]:
            index.add_gap(source["id"], f"file:{label}", "references", "larger than 2 MB, not scanned")
        if len(too_large) > 20:
            index.add_gap(source["id"], "source:too_large", "references",
                          f"{len(too_large) - 20} more file(s) larger than 2 MB were not scanned")
        for label in unreadable[:20]:
            index.add_gap(source["id"], f"file:{label}", "references", "could not be read, not scanned")
        if len(unreadable) > 20:
            index.add_gap(source["id"], "source:unreadable", "references",
                          f"{len(unreadable) - 20} more file(s) could not be read and were not scanned")
        if truncated:
            index.add_gap(source["id"], "source", "references", "the folder has more files or bytes than one scan reads; later files were not scanned")
    index.commit()
    return totals


def source_roots(source: Mapping) -> tuple[list[Path], Path | None] | None:
    """The folders (or files) :func:`rescan_references` searches for one recorded source, and the folder its reference
    paths are relative to (``None``: they are absolute); ``None`` for a source with no text files to search."""

    if source["kind"] not in ("dataform", "dbt", "sql_jobs", "docs"):
        return None
    scan = [Path(p) for p in source["options"].get("scan", [])]
    if source["location"].startswith(("memory:", "coverage:")) and not scan:
        return None
    location = Path(source["location"])
    roots = [location if location.is_dir() else location.parent if source["kind"] != "docs" else location]
    if source["location"].startswith("memory:"):
        roots = []
    if source["kind"] == "dataform" and location.is_file():
        roots = []  # a compiled graph: no source folder to scan unless --scan names one
    roots = [root for root in roots + scan if str(root)]
    main = location if location.is_dir() and roots and roots[0] == location else None  # paths are relative to it; others absolute
    return roots, main


def _prefix_for(root: Path, main: Path | None) -> str:
    if main is not None:
        relative = _relative_to(root, main)
        if relative is not None:
            return relative.rstrip("/") + "/" if root.is_dir() else (relative.rsplit("/", 1)[0] + "/" if "/" in relative else "")
    base = root if root.is_dir() else root.parent
    return base.resolve().as_posix().rstrip("/") + "/"


def name_targets(index: AssetIndex) -> list[Target]:
    names: dict[str, set[str]] = defaultdict(set)
    sources: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for row in index.rows("SELECT asset, kind, model FROM definitions WHERE model != ''"):
        if row["kind"] == "dbt_source" and "." in row["model"]:
            source_name, _, table = row["model"].partition(".")
            sources[row["asset"]].add((source_name.casefold(), table.casefold()))
        elif row["kind"] not in ("codeowners", "producer"):
            names[row["asset"]].add(row["model"].casefold())
    targets = []
    for row in index.rows("SELECT key, kind FROM assets"):
        parts = tuple(part for part in row["key"].split("."))
        targets.append(Target(row["key"], parts, frozenset(names.get(row["key"], ())), frozenset(sources.get(row["key"], ()))))
    return targets


# ------------------------------------------------------------------ refresh


def refresh(index: AssetIndex) -> list[dict]:
    """Read every recorded source again, then rescan references. A source that cannot be read keeps its rows and says why."""

    results = []
    for source in index.sources():
        options, location, kind = source["options"], Path(source["location"]), source["kind"]
        try:
            if kind == "dataform":
                summary = ingest_dataform(index, location, source_schema=Path(options["source_schema"]) if options.get("source_schema") else None,
                                          git=options.get("git", True), scan=[Path(p) for p in options.get("scan", [])])
            elif kind == "dbt":
                summary = ingest_dbt(index, location, manifest=Path(options["manifest"]) if options.get("manifest") else None,
                                     project=options.get("project", ""), dataset=options.get("dataset", ""), git=options.get("git", True),
                                     scan=[Path(p) for p in options.get("scan", [])])
            elif kind == "sql_jobs":
                summary = ingest_sql_jobs(index, location, manifest=Path(options["manifest"]) if options.get("manifest") else None,
                                          project=options.get("project", ""), dataset=options.get("dataset", ""), git=options.get("git", True),
                                          scan=[Path(p) for p in options.get("scan", [])])
            elif kind == "job_history":
                summary = ingest_jobs(index, None if source["location"].startswith("coverage:") else location, project=options.get("project", ""),
                                      covers=options.get("covers", []), unavailable=options.get("unavailable", {}))
            elif kind == "workbook":
                summary = ingest_workbooks(index, [Path(p) for p in options.get("paths", [location])])
            elif kind == "boundary":
                summary = ingest_boundary(index, location)
            elif kind == "docs":
                summary = ingest_docs(index, location)
            else:
                continue
            results.append({"source": source["id"], "status": "read", **{k: v for k, v in summary.items() if isinstance(v, (int, str))}})
        except IngestError as exc:
            index.add_gap(source["id"], "source", "refresh", str(exc)[:200])
            index.commit()
            results.append({"source": source["id"], "status": "kept (could not read it again)", "reason": str(exc)[:200]})
    rescan_references(index)
    return results


# ------------------------------------------------------------------ git and CODEOWNERS


def _git_env() -> dict:
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GCM_INTERACTIVE": "never", "GIT_ASKPASS": "", "SSH_ASKPASS": "",
                "GIT_OPTIONAL_LOCKS": "0"})
    return env


def git_last_changed(root: Path, paths: Sequence[str]) -> tuple[dict[str, tuple[str, str, str]], str]:
    """``{path: (date, short commit, author name)}`` of the last commit that changed each file, and a problem or ``""``.

    One ``git log --name-only`` walk from the newest commit, stopped as soon as every file is found; paths are relative
    to ``root``. Only the author's name is read, never an e-mail address. Local only: git is never asked to fetch.
    """

    if not _is_git(root):
        return {}, "the folder is not in a git repository (or git is not installed), so when each file last changed is unknown"
    wanted = {p.casefold(): p for p in paths}
    found: dict[str, tuple[str, str, str]] = {}
    command = ["git", "-c", "core.quotepath=off", "-C", str(root), "log", "--no-renames", "--relative",
               "--format=%x1e%h%x1f%cI%x1f%an", "--name-only", "--", "."]
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=_git_env())
    except FileNotFoundError:
        return {}, "git was not found on PATH, so when each file last changed is unknown"
    current: tuple[str, str, str] | None = None
    try:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("\x1e"):
                commit, date, author = (line[1:].split("\x1f") + ["", "", ""])[:3]
                current = (date, commit, author)
                continue
            if not line or current is None:
                continue
            key = line.casefold()
            if key in wanted and wanted[key] not in found:
                found[wanted[key]] = current
                if len(found) == len(wanted):
                    break
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
    return found, ""


def _is_git(root: Path) -> bool:
    try:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"], capture_output=True, timeout=GIT_TIMEOUT_SECONDS,
                              env=_git_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and done.stdout.strip() == b"true"


def _git_top(root: Path) -> Path | None:
    try:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, timeout=GIT_TIMEOUT_SECONDS,
                              env=_git_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(done.stdout.decode("utf-8", "replace").strip()) if done.returncode == 0 and done.stdout.strip() else None


def read_codeowners(root: Path) -> tuple[str, Path, list[tuple[int, re.Pattern, list[str]]]] | None:
    """The CODEOWNERS file that governs ``root`` (searched in the project folder, then the repository's top), parsed."""

    for base in [root, *([top] if (top := _git_top(root)) and top.resolve() != root.resolve() else [])]:
        for place in CODEOWNERS_PLACES:
            file = base / place
            if file.is_file():
                try:
                    lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    return None
                entries = []
                for number, line in enumerate(lines, 1):
                    text = line.split("#", 1)[0].strip()
                    if not text or text.startswith("["):
                        continue
                    pattern, *owners = text.split()
                    if owners:
                        entries.append((number, _codeowners_pattern(pattern), owners))
                return place, base, entries
    return None


def _codeowners_pattern(pattern: str) -> re.Pattern:
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    body = pattern.strip("/")
    directory = pattern.endswith("/")
    regex = ""
    i = 0
    while i < len(body):
        if body.startswith("**/", i):
            regex += "(?:.*/)?"
            i += 3
        elif body.startswith("**", i):
            regex += ".*"
            i += 2
        elif body[i] == "*":
            regex += "[^/]*"
            i += 1
        elif body[i] == "?":
            regex += "[^/]"
            i += 1
        else:
            regex += re.escape(body[i])
            i += 1
    prefix = "^" if anchored else "^(?:.*/)?"
    suffix = "/.*$" if directory else "(?:/.*)?$"
    return re.compile(prefix + regex + suffix)


def codeowners_match(entries: list[tuple[int, re.Pattern, list[str]]], path: str) -> tuple[int, list[str]] | None:
    """The owners of ``path`` (relative to the CODEOWNERS base): the last matching line wins, as on GitHub and GitLab."""

    found = None
    for number, pattern, owners in entries:
        if pattern.match(path):
            found = (number, owners)
    return found


def _absolute(path: Path | str | None) -> str:
    """A path as recorded in a source's options: absolute, so ``refresh`` works from any folder (``""`` for none)."""

    return Path(path).resolve().as_posix() if path not in (None, "") else ""


def _relative_to(path: Path, base: Path) -> str | None:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return None


__all__ = [
    "IngestError", "JobDefinition", "codeowners_match", "git_last_changed", "ingest_boundary", "ingest_dataform", "ingest_dbt",
    "ingest_docs", "ingest_job_definitions", "ingest_jobs", "ingest_pipeline", "ingest_sql_jobs", "ingest_workbooks", "read_codeowners",
    "read_job_folder", "rebuild_observed_edges", "refresh", "rescan_references", "source_id", "source_roots",
]
