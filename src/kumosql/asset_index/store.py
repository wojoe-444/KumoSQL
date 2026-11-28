"""The one SQLite file behind the asset index: its tables, canonical table names, and lookups.

Everything the index knows lives in one file (SQLite, from the standard library, so nothing extra is installed). A writer
(:mod:`kumosql.asset_index.ingest`) opens it read-write; every answer opens it read-only, so an agent-facing server can
never change it. The tables:

``meta``
    ``schema_version``, ``created_at``, ``principal_storage`` (``raw`` or ``hashed``) and ``salt`` (random, for the
    pseudonyms shown to agents; never shown).
``sources``
    One row per ingested source (a Dataform or dbt project, a folder of scheduled-job SQL, a job-history export, BI
    workbooks, a boundary file): its kind, location, the options to read it again (``refresh``), its default warehouse
    project, when it was first and last read, and the coverage gaps found while reading it.
``assets``
    One row per warehouse table, keyed by its canonical name (lower case ``project.dataset.table``; fewer parts when the
    source did not say).
``definitions``
    Which file defines (builds or declares) a table: model kind, path, model name, declared owner, tags, and when the file
    last changed in git (date, short commit, author *name*; never an e-mail address).
``columns``
    Columns per table with the origin of the fact: ``parsed`` (a model's query outputs it), ``declared`` (a schema file or
    a ``columns`` config says so), with a type and description when given and, for parsed columns, whether the model
    computes the value or passes it through.
``edges``
    Who reads or writes a table: ``relation`` (``reads`` or ``writes``), the ``actor`` (a model, a job file, a warehouse
    principal, a workbook data source, a boundary producer or consumer, a dbt exposure) with the warehouse project it runs
    in, and the evidence: ``origin`` (``declared``, ``parsed`` or ``observed``), ``first_seen``, ``last_seen``,
    ``confidence`` and ``count``.
``jobs`` and ``job_refs``
    Observed job history, one row per job (deduplicated by project and job id) and one per table it read or wrote. Query
    text is never stored, only a hash of it. Principals are stored as given, or hashed with ``--hash-principals``.
``files`` and ``refs``
    The text files of each code source (path, size, sha256, kind, generated or not) and every place a known table is named
    in them: the schema :func:`kumosql.asset_index.references.scan_text` fills, which ``references(name)`` reads and a
    rename can build on (exact character offsets of each name part).
``gaps``
    What could not be seen, per source and scope (``project:P``, ``table:K``, ``file:F``): job history for a project not
    accessible, a workbook's custom SQL that did not parse, a file too large to scan. Answers repeat the relevant ones.
"""

from __future__ import annotations

import difflib
import json
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from ..identity import normalize_table_reference

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    location TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '{}',
    project TEXT NOT NULL DEFAULT '',
    first_ingested TEXT NOT NULL,
    last_ingested TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',
    summary TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS assets (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    dataset TEXT NOT NULL DEFAULT '',
    table_name TEXT NOT NULL DEFAULT '',
    partial INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'table'
);
CREATE TABLE IF NOT EXISTS definitions (
    asset TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    owner_origin TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    last_changed TEXT,
    last_commit TEXT,
    last_author TEXT,
    PRIMARY KEY (asset, source, path, kind)
);
CREATE TABLE IF NOT EXISTS columns (
    asset TEXT NOT NULL,
    column_name TEXT NOT NULL,
    column_folded TEXT NOT NULL,
    source TEXT NOT NULL,
    origin TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    data_type TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    from_columns TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (asset, column_folded, source, origin)
);
CREATE INDEX IF NOT EXISTS columns_by_name ON columns (column_folded);
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY,
    relation TEXT NOT NULL,
    asset TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    actor_project TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL,
    source TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    confidence TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    detail TEXT NOT NULL DEFAULT '{}',
    UNIQUE (relation, asset, actor_kind, actor, actor_project, origin, source)
);
CREATE INDEX IF NOT EXISTS edges_by_asset ON edges (asset, relation);
CREATE TABLE IF NOT EXISTS jobs (
    job_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    principal TEXT NOT NULL DEFAULT '',
    principal_kind TEXT NOT NULL DEFAULT 'unknown',
    created TEXT,
    ended TEXT,
    statement_type TEXT NOT NULL DEFAULT '',
    job_type TEXT NOT NULL DEFAULT '',
    destination TEXT NOT NULL DEFAULT '',
    query_hash TEXT NOT NULL DEFAULT '',
    failed INTEGER NOT NULL DEFAULT 0,
    refs_from TEXT NOT NULL DEFAULT 'none'
);
CREATE INDEX IF NOT EXISTS jobs_by_time ON jobs (created);
CREATE TABLE IF NOT EXISTS job_refs (
    job_key TEXT NOT NULL,
    asset TEXT NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY (job_key, asset, role)
);
CREATE INDEX IF NOT EXISTS job_refs_by_asset ON job_refs (asset, role);
CREATE TABLE IF NOT EXISTS files (
    source TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    file_kind TEXT NOT NULL,
    generated INTEGER NOT NULL DEFAULT 0,
    scanned INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (source, path)
);
CREATE TABLE IF NOT EXISTS refs (
    id INTEGER PRIMARY KEY,
    asset TEXT NOT NULL,
    source TEXT NOT NULL,
    path TEXT NOT NULL,
    line INTEGER NOT NULL,
    col INTEGER NOT NULL,
    end_col INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL,
    text TEXT NOT NULL,
    parts TEXT NOT NULL,
    kind TEXT NOT NULL,
    form TEXT NOT NULL,
    file_kind TEXT NOT NULL,
    generated INTEGER NOT NULL DEFAULT 0,
    file_sha256 TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    ambiguity INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS refs_by_asset ON refs (asset);
CREATE TABLE IF NOT EXISTS gaps (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    what TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (source, scope, what)
);
"""

#: anonymous, session and script datasets: a query's temporary results, never a table anyone reads by name
_TEMPORARY_DATASET = re.compile(r"^_")
#: a date shard suffix (``events_20260101``): folded to ``events_*`` for observed job references
_SHARD = re.compile(r"^(?P<base>.+?_)\d{8}$")


class AssetIndexError(Exception):
    """The index file cannot be opened or is not an asset index; the message says why."""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_time(value: object) -> datetime | None:
    """A timestamp (ISO text, epoch seconds or milliseconds, or a ``datetime``) in UTC, or ``None``."""

    if value in (None, ""):
        return None
    try:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, (int, float)) or re.fullmatch(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", str(value).strip()):
            number = float(value)  # type: ignore[arg-type]  # epoch seconds, or milliseconds as the API writes them
            parsed = datetime.fromtimestamp(number / 1000 if number > 1e11 else number, timezone.utc)
        else:
            text = str(value).strip()
            text = re.sub(r"\s*(?:UTC|Z)$", "+00:00", text)  # BigQuery CSV exports write "2026-11-20 10:00:00.123000 UTC"
            parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError, OSError, TypeError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------ canonical table names


@dataclass(frozen=True)
class TableName:
    """A warehouse table as the index keys it: ``key`` is lower case, ``name`` keeps the spelling it was first seen with."""

    key: str
    name: str
    project: str
    dataset: str
    table: str
    partial: bool
    kind: str = "table"  # "table" or "wildcard"
    folded_shard: bool = False

    @property
    def parts(self) -> tuple[str, ...]:
        return tuple(part for part in (self.project, self.dataset, self.table) if part)


def table_name(
    reference: object,
    *,
    default_project: str = "",
    default_dataset: str = "",
    fold_shards: bool = False,
) -> TableName | None:
    """The canonical name of a table reference, or ``None`` for one that is no table anyone reads by name.

    ``None`` is returned for system views (``INFORMATION_SCHEMA``), temporary and anonymous results (a dataset starting
    with ``_``) and anything that does not read as a table name. Partition and snapshot decorators are dropped. With
    ``fold_shards`` a date-sharded name (``events_20260101``) becomes its wildcard (``events_*``), so a year of daily
    shards is one table, as :mod:`kumosql.observed_usage` counts them.
    """

    identity = normalize_table_reference(reference, default_project=default_project, default_dataset=default_dataset)
    if identity is None or identity.kind == "system" or not identity.parts:
        return None
    parts = [part.strip().strip("`") for part in identity.parts]
    if any(not part for part in parts) or len(parts) > 3:
        return None
    if len(parts) >= 2 and _TEMPORARY_DATASET.match(parts[-2]):
        return None
    if len(parts) == 1 and parts[0].startswith("_"):
        return None
    folded_shard = False
    kind = "wildcard" if identity.kind == "wildcard" else "table"
    if fold_shards and kind == "table" and (match := _SHARD.match(parts[-1])):
        parts[-1] = match.group("base") + "*"
        kind, folded_shard = "wildcard", True
    padded = [""] * (3 - len(parts)) + parts
    name = ".".join(parts)
    return TableName(
        key=name.casefold(),
        name=name,
        project=padded[0],
        dataset=padded[1],
        table=padded[2],
        partial=len(parts) < 3,
        kind=kind,
        folded_shard=folded_shard,
    )


def project_of(key: str) -> str:
    """The project part of a canonical key, or ``""`` when the key has fewer than three parts."""

    parts = key.split(".")
    return parts[0] if len(parts) == 3 else ""


# ------------------------------------------------------------------ the file


class AssetIndex:
    """One open index file. Use :meth:`open` (read-write, creates the file) or :meth:`open_read_only`."""

    def __init__(self, connection: sqlite3.Connection, path: Path | None, read_only: bool) -> None:
        self.db = connection
        self.db.row_factory = sqlite3.Row
        self.path = path
        self.read_only = read_only
        self.lock = threading.RLock()

    # -------------------------------------------------------------- opening

    @classmethod
    def open(cls, path: str | Path, *, hash_principals: bool | None = None) -> "AssetIndex":
        """Open ``path`` for writing, creating it (and its folder) when missing.

        ``hash_principals`` decides how a *new* index stores principals; an existing index keeps the choice it was made
        with, and asking for the other one is an error rather than a silent mix of the two.
        """

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            connection = sqlite3.connect(str(path), check_same_thread=False)
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if tables and "meta" not in tables:
                connection.close()
                raise AssetIndexError(f"{path.name} is a SQLite file but not an asset index; no table was added to it")
            connection.executescript(_SCHEMA)
        except sqlite3.DatabaseError as exc:
            raise AssetIndexError(f"{path.name} is not an asset index ({exc})") from exc
        index = cls(connection, path, read_only=False)
        index._init_meta(hash_principals)
        return index

    @classmethod
    def open_read_only(cls, path: str | Path) -> "AssetIndex":
        """Open an existing index for reading only: nothing done through this object can change the file."""

        path = Path(path)
        if not path.is_file():
            raise AssetIndexError(f"no asset index at {path}; build one with: python -m kumosql assets ingest ...")
        try:
            connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
            connection.execute("PRAGMA query_only = ON")
            version = connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlite3.DatabaseError as exc:
            raise AssetIndexError(f"{path.name} is not an asset index ({exc})") from exc
        if version is None or int(version[0]) != SCHEMA_VERSION:
            raise AssetIndexError(f"{path.name} was written by another version of the asset index; rebuild it with python -m kumosql assets refresh")
        return cls(connection, path, read_only=True)

    @classmethod
    def in_memory(cls) -> "AssetIndex":
        """A throwaway index in memory (the agent server builds one from the loaded project when no file is given)."""

        connection = sqlite3.connect(":memory:", check_same_thread=False)
        connection.executescript(_SCHEMA)
        index = cls(connection, None, read_only=False)
        index._init_meta(False)
        return index

    def _init_meta(self, hash_principals: bool | None) -> None:
        existing = dict(self.db.execute("SELECT key, value FROM meta").fetchall())
        if not existing:
            storage = "hashed" if hash_principals else "raw"
            rows = {
                "schema_version": str(SCHEMA_VERSION),
                "created_at": now_iso(),
                "principal_storage": storage,
                "salt": secrets.token_hex(16),
            }
            self.db.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", rows.items())
            self.db.commit()
            return
        if int(existing.get("schema_version", 0)) != SCHEMA_VERSION:
            raise AssetIndexError("the index file was written by another version of the asset index; remove it and ingest again")
        if hash_principals is not None and (existing.get("principal_storage") == "hashed") != hash_principals:
            raise AssetIndexError(
                f"this index stores principals {existing.get('principal_storage')}; it cannot also store them "
                f"{'hashed' if hash_principals else 'raw'} (start a new index file for that)"
            )

    def close(self) -> None:
        self.db.close()

    def meta(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    # -------------------------------------------------------------- writing helpers

    def _writable(self) -> None:
        if self.read_only:
            raise AssetIndexError("this index was opened read-only")

    def add_asset(self, name: TableName) -> str:
        self._writable()
        self.db.execute(
            "INSERT INTO assets (key, name, project, dataset, table_name, partial, kind) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO NOTHING",
            (name.key, name.name, name.project, name.dataset, name.table, int(name.partial), name.kind),
        )
        return name.key

    def upsert_source(self, source_id: str, kind: str, location: str, options: dict, project: str, when: str) -> None:
        self._writable()
        self.db.execute(
            "INSERT INTO sources (id, kind, location, options, project, first_ingested, last_ingested) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, location = excluded.location, options = excluded.options, "
            "project = excluded.project, last_ingested = excluded.last_ingested",
            (source_id, kind, location, json.dumps(options, sort_keys=True), project, when, when),
        )

    def finish_source(self, source_id: str, status: str, summary: dict) -> None:
        self.db.execute("UPDATE sources SET status = ?, summary = ? WHERE id = ?", (status, json.dumps(summary, sort_keys=True), source_id))

    def clear_code_rows(self, source_id: str) -> dict[tuple, str]:
        """Remove what a code source said last time, keeping each edge's ``first_seen`` to carry over.

        Returns ``{edge identity: first_seen}``: an edge the new reading finds again keeps the time it was first seen.
        """

        self._writable()
        kept = {
            (row["relation"], row["asset"], row["actor_kind"], row["actor"], row["actor_project"], row["origin"]): row["first_seen"]
            for row in self.db.execute("SELECT * FROM edges WHERE source = ?", (source_id,))
        }
        for table in ("edges", "definitions", "columns", "files", "refs", "gaps"):
            self.db.execute(f"DELETE FROM {table} WHERE source = ?", (source_id,))  # noqa: S608 - fixed table names
        return kept

    def add_edge(
        self,
        relation: str,
        asset: str,
        actor_kind: str,
        actor: str,
        origin: str,
        source: str,
        *,
        actor_project: str = "",
        path: str = "",
        first_seen: str,
        last_seen: str,
        confidence: str,
        count: int = 1,
        detail: dict | None = None,
    ) -> None:
        self._writable()
        self.db.execute(
            "INSERT INTO edges (relation, asset, actor_kind, actor, actor_project, origin, source, path, first_seen, last_seen, "
            "confidence, count, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(relation, asset, actor_kind, actor, actor_project, origin, source) DO UPDATE SET "
            "first_seen = MIN(edges.first_seen, excluded.first_seen), last_seen = MAX(edges.last_seen, excluded.last_seen), "
            "count = edges.count + excluded.count, "
            "confidence = CASE WHEN excluded.confidence = 'high' OR edges.confidence = 'high' THEN 'high' "
            "WHEN excluded.confidence = 'medium' OR edges.confidence = 'medium' THEN 'medium' ELSE 'low' END",
            (relation, asset, actor_kind, actor, actor_project, origin, source, path, first_seen, last_seen, confidence, count,
             json.dumps(detail or {}, sort_keys=True)),
        )

    def add_gap(self, source: str, scope: str, what: str, reason: str) -> None:
        self._writable()
        self.db.execute(
            "INSERT INTO gaps (source, scope, what, reason) VALUES (?, ?, ?, ?) ON CONFLICT(source, scope, what) DO UPDATE SET reason = excluded.reason",
            (source, scope, what, reason),
        )

    def commit(self) -> None:
        self.db.commit()

    # -------------------------------------------------------------- reading

    def rows(self, sql: str, parameters: Sequence[object] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, tuple(parameters)).fetchall()

    def sources(self) -> list[dict]:
        out = []
        for row in self.rows("SELECT * FROM sources ORDER BY first_ingested, id"):
            item = dict(row)
            item["options"] = json.loads(item["options"] or "{}")
            item["summary"] = json.loads(item["summary"] or "{}")
            out.append(item)
        return out

    def asset(self, key: str) -> sqlite3.Row | None:
        found = self.rows("SELECT * FROM assets WHERE key = ?", (key,))
        return found[0] if found else None

    def resolve(self, text: object) -> tuple[str | None, list[str]]:
        """The one table ``text`` names (``table``, ``dataset.table`` or the full key, any case), or ``(None, candidates)``.

        A date shard (``events_20260101``) also finds its folded wildcard. Candidates are the tables with that ending when
        several match, else the closest names.
        """

        raw = str(text or "").strip().strip("`").strip()
        if not raw:
            return None, []
        names = [table_name(raw)]
        names.append(table_name(raw, fold_shards=True))
        for name in names:
            if name is not None and self.asset(name.key) is not None:
                return name.key, []
        folded = raw.casefold().replace("`", "")
        keys = self.ending_with(raw)
        if len(keys) == 1:
            return keys[0], []
        if keys:
            return None, keys[:10]
        everything = [row["key"] for row in self.rows("SELECT key FROM assets")]
        close = difflib.get_close_matches(folded, everything, n=5, cutoff=0.6)
        tails = {key.rsplit(".", 1)[-1]: key for key in everything}
        close += [tails[t] for t in difflib.get_close_matches(folded.rsplit(".", 1)[-1], list(tails), n=5, cutoff=0.7) if tails[t] not in close]
        return None, close[:5]

    def ending_with(self, text: object) -> list[str]:
        """Keys equal to ``text`` or ending with ``.text`` (any case): the tables a partial name may mean."""

        folded = str(text or "").strip().strip("`").casefold().replace("`", "")
        if not folded:
            return []
        rows = self.rows("SELECT key FROM assets WHERE key = ? OR key LIKE ? ESCAPE '\\' ORDER BY key", (folded, "%." + _like(folded)))
        return [row["key"] for row in rows]

    def aliases(self, key: str) -> list[str]:
        """``key`` and the partial names it ends with (``ds.t`` for ``p.ds.t``), which other sources may have used."""

        parts = key.split(".")
        found = [key]
        for start in range(1, len(parts)):
            shorter = ".".join(parts[start:])
            if self.asset(shorter) is not None:
                found.append(shorter)
        return found

    def gaps(self, scopes: Iterable[str] = ()) -> list[sqlite3.Row]:
        scopes = list(scopes)
        if not scopes:
            return self.rows("SELECT * FROM gaps ORDER BY scope, what")
        marks = ",".join("?" for _ in scopes)
        return self.rows(f"SELECT * FROM gaps WHERE scope IN ({marks}) ORDER BY scope, what", scopes)  # noqa: S608


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


__all__ = ["AssetIndex", "AssetIndexError", "SCHEMA_VERSION", "TableName", "iso", "now_iso", "parse_time", "project_of", "table_name"]
