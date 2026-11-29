"""``python -m kumosql rename-asset OLD NEW [OLD NEW ...]``: rename tables in code, YAML, docs and generated files.

PREVIEW BY DEFAULT. Three steps, one command each:

``--plan`` (the default)
    Reads every reference to each OLD table from the asset index (``python -m kumosql assets``), whose records give the
    exact characters of each name part, and lists the edit each reference needs, grouped by kind: framework references,
    hard-coded qualified and partial names, config names, YAML names and keys, Markdown links, headings and inline code,
    file names, then generated files and BI workbooks. It writes nothing; ``-o PLAN.json`` saves the plan.
``--apply [PLAN.json]``
    Writes the edits of a saved plan, or of a plan made now from the names. Before any file is written every file is
    read again and its SHA-256 compared with the plan's: one changed file refuses the whole apply and nothing is written.
    Each file is replaced whole (a temporary file renamed over it, :func:`kumosql.resilience.replace_file`), so no file is
    ever half written, and a file named after a table is renamed only where no file of the new name exists. Then it runs
    the check.
``--check [PLAN.json]``
    Searches the folders again for every OLD name and exits 1 when any reference still needs the rename. With a plan
    file, or ``--root DIR``, it needs no index, so it doubles as a CI check.

All edits of one plan are computed from the files as they were planned and applied together, so a batch never renames a
name twice and never edits inside a span another edit already changed. What a plan never changes on its own: a generated
file (dbt ``target/``, manifests: listed to regenerate, edited with ``--edit-generated``), a reference that may name
another table too (``ambiguity`` above 1: listed, edited with ``--include-ambiguous``), a name that is a model's rather
than the table's (dbt ``ref('model')`` when an ``alias`` names the table), and a BI workbook (listed with the
``workbook patch ... swap-datasource`` command that changes it). It renames names in files, not the table in the
warehouse.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence
from urllib.parse import unquote

from .. import resilience
from . import references as R
from .store import AssetIndex, AssetIndexError, now_iso, table_name

PLAN_VERSION = 1
EXIT_OK, EXIT_LEFT, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3

#: the order a plan lists references in; generated files and workbooks come last
KIND_ORDER = ("framework_ref", "framework_source", "qualified_name", "partial_name", "config_name", "yaml_name", "yaml_key",
              "markdown_link", "markdown_heading", "markdown_code", "file_name", "generated", "workbook_relation")
KIND_TITLES = {
    "framework_ref": "framework references (Dataform ${ref()}, dbt ref())",
    "framework_source": "dbt source() references",
    "qualified_name": "hard-coded project.dataset.table names",
    "partial_name": "hard-coded dataset.table names",
    "config_name": "config names (SQLX name:, dbt alias=)",
    "yaml_name": "YAML names (name:, identifier:, alias:)",
    "yaml_key": "YAML keys",
    "markdown_link": "Markdown links (text and target)",
    "markdown_heading": "Markdown headings",
    "markdown_code": "Markdown inline code",
    "file_name": "file names",
    "generated": "generated files",
    "workbook_relation": "BI workbook data sources",
}
#: what a plan does with each reference
ACTIONS = {
    "edit": "edited by --apply",
    "rename_file": "file renamed by --apply",
    "regenerate": "generated file: regenerate it, or plan with --edit-generated",
    "ambiguous": "may name another table too: left as it is",
    "keep": "needs no change",
    "by_hand": "change it by hand",
    "stale": "the file changed since the index read it",
    "conflict": "refused: see the plan's refused list",
    "workbook": "changed with workbook patch",
}
_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_\-]*")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_PAIR_SPLIT = re.compile(r"\s*(?:->|=>|=|,)\s*|\s+")
WORKBOOK_SUFFIXES = (".twb", ".twbx")


class RenameError(ValueError):
    """The names, the index or the plan file cannot be used; the message says why (exit 2)."""


# ------------------------------------------------------------------ the tables to rename


@dataclass(frozen=True)
class Rename:
    """One table to rename: its index key, the names references may spell it with, and the new name part by part."""

    old: str  # the canonical key (lower case)
    old_parts: tuple[str, str, str]  # (project, dataset, table), "" where the key has fewer parts
    new_parts: tuple[str, str, str]
    aliases: tuple[str, ...] = ()  # the key and the partial keys other sources used for it
    names: frozenset[str] = frozenset()  # model names a ref() or config may use for it (folded)
    sources: frozenset[tuple[str, str]] = frozenset()  # dbt (source name, table name)

    @property
    def new(self) -> str:
        return ".".join(part for part in self.new_parts if part)

    @property
    def keys(self) -> tuple[str, ...]:
        return self.aliases or (self.old,)

    def target(self) -> R.Target:
        return R.Target(self.old, tuple(part.casefold() for part in self.old_parts if part),
                        frozenset(self.names | {self.old_parts[2].casefold()}), self.sources)

    def to_json(self) -> dict:
        return {"old": self.old, "new": self.new, "old_parts": list(self.old_parts), "new_parts": list(self.new_parts),
                "aliases": list(self.keys), "names": sorted(self.names), "sources": sorted([list(s) for s in self.sources])}

    @classmethod
    def from_json(cls, data: Mapping) -> "Rename":
        try:
            return cls(str(data["old"]), tuple(str(p) for p in data["old_parts"]), tuple(str(p) for p in data["new_parts"]),  # type: ignore[arg-type]
                       tuple(str(a) for a in data.get("aliases") or [data["old"]]), frozenset(str(n) for n in data.get("names") or ()),
                       frozenset((str(a), str(b)) for a, b in data.get("sources") or ()))
        except (KeyError, TypeError, ValueError) as exc:
            raise RenameError(f"the plan's renames are not readable ({type(exc).__name__})") from exc


def read_pairs(names: Sequence[str], pairs_file: Path | None = None) -> list[tuple[str, str]]:
    """``OLD NEW OLD NEW ...`` from the command line, then the pairs of ``pairs_file``."""

    if len(names) % 2:
        raise RenameError(f"names come in pairs, OLD NEW [OLD NEW ...]; {len(names)} name(s) were given")
    pairs = [(str(a), str(b)) for a, b in zip(names[::2], names[1::2])]
    if pairs_file is not None:
        pairs += _pairs_from_file(Path(pairs_file))
    return pairs


def _pairs_from_file(path: Path) -> list[tuple[str, str]]:
    """One ``OLD NEW`` per line (or ``OLD,NEW``, ``OLD=NEW``, ``OLD -> NEW``; ``#`` starts a comment), or JSON/YAML:
    ``{old: new}``, ``[{old, new}]``, ``[[old, new]]``, either alone or under ``renames:``."""

    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RenameError(f"{path} cannot be read ({type(exc).__name__})") from exc
    suffix = path.suffix.lower()
    if suffix in (".json", ".yml", ".yaml"):
        try:
            if suffix == ".json":
                data = json.loads(text)
            else:
                import yaml

                data = yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 - json and yaml raise their own families
            raise RenameError(f"{path.name} is not valid {'JSON' if suffix == '.json' else 'YAML'} ({type(exc).__name__})") from exc
        if isinstance(data, Mapping) and isinstance(data.get("renames"), (list, Mapping)):
            data = data["renames"]
        if isinstance(data, Mapping):
            return [(str(old), str(new)) for old, new in data.items()]
        if isinstance(data, list):
            out = []
            for number, item in enumerate(data, 1):
                if isinstance(item, Mapping) and "old" in item and "new" in item:
                    out.append((str(item["old"]), str(item["new"])))
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    out.append((str(item[0]), str(item[1])))
                else:
                    raise RenameError(f"{path.name} entry {number} is not {{old, new}} or [old, new]")
            return out
        raise RenameError(f"{path.name} holds no renames: expected {{old: new}} or a list of {{old, new}}")
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [part for part in _PAIR_SPLIT.split(line) if part]
        if len(parts) != 2:
            raise RenameError(f"{path.name} line {number}: expected OLD NEW, got {line!r}")
        out.append((parts[0], parts[1]))
    return out


def _split_name(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[.:]", str(text or "").strip().replace("`", ""))]


def _new_parts(new_text: str, old_parts: tuple[str, str, str]) -> tuple[str, str, str]:
    """NEW part by part; parts NEW leaves out (``orders_v2`` alone) are OLD's."""

    parts = _split_name(new_text)
    if not 1 <= len(parts) <= 3 or not all(_PART.fullmatch(part) for part in parts):
        raise RenameError(f"{new_text!r} is not a table name: give table, dataset.table or project.dataset.table "
                          "(letters, digits, _ and -)")
    padded = list(old_parts)
    padded[3 - len(parts):] = parts
    return tuple(padded)  # type: ignore[return-value]


def resolve_pairs(index: AssetIndex | None, pairs: Sequence[tuple[str, str]], *, targets: Mapping[str, R.Target] | None = None,
                  lenient: bool = False) -> list[Rename]:
    """Each ``(OLD, NEW)`` as a :class:`Rename`: OLD must be one table the index knows (``lenient``: else its name alone,
    for a check after the index was refreshed). Raises :class:`RenameError` for names that cannot be one batch."""

    if not pairs:
        raise RenameError("no tables to rename: give OLD NEW [OLD NEW ...] or --pairs FILE")
    if index is not None and targets is None:
        from .ingest import name_targets

        targets = {t.asset: t for t in name_targets(index)}
    renames = []
    for old_text, new_text in pairs:
        key = None
        if index is not None:
            key, close = index.resolve(old_text)
            if key is not None:
                longer = [k for k in index.ending_with(key) if k != key]
                if key.count(".") < 2 and len(longer) == 1:
                    key = longer[0]  # a partial name one source used, and the one full table it ends
            elif close and not (lenient and not index.ending_with(old_text)):
                raise RenameError(f"{old_text!r} is not one table the asset index knows; did you mean {', '.join(close[:3])}? "
                                  "Give dataset.table or the full name.")
            elif not lenient:
                raise RenameError(f"{old_text!r} is not a table the asset index knows; ingest the project that defines or reads it "
                                  "(python -m kumosql assets ingest ...)")
        if key is not None:
            row = index.asset(key)  # type: ignore[union-attr]
            if row["kind"] == "wildcard":
                raise RenameError(f"{key} is a wildcard over date shards; rename the tables it matches one by one")
            old_parts = (row["project"], row["dataset"], row["table_name"])
            aliases = tuple(index.aliases(key))  # type: ignore[union-attr]
        else:
            name = table_name(old_text)
            if name is None or name.kind != "table":
                raise RenameError(f"{old_text!r} is not a table name: give table, dataset.table or project.dataset.table")
            key, old_parts, aliases = name.key, (name.project, name.dataset, name.table), (name.key,)
        names: set[str] = set()
        sources: set[tuple[str, str]] = set()
        for alias in aliases:
            target = (targets or {}).get(alias)
            if target is not None:
                names |= target.ref_names
                sources |= target.sources
        renames.append(Rename(key, old_parts, _new_parts(new_text, old_parts), aliases, frozenset(names), frozenset(sources)))
    _validate(renames)
    return renames


def _folded(parts: Iterable[str]) -> tuple[str, ...]:
    return tuple(part.casefold() for part in parts)


def _validate(renames: Sequence[Rename]) -> None:
    olds: dict[str, Rename] = {}
    news: dict[str, Rename] = {}
    for rename in renames:
        if rename.new_parts == rename.old_parts:
            raise RenameError(f"{rename.old} would be renamed to itself")
        if _folded(rename.new_parts) == _folded(rename.old_parts):
            raise RenameError(f"{rename.old} -> {rename.new} changes only the case: names are matched ignoring case, so the check could "
                              "never tell the new spelling from the old")
        if rename.old in olds:
            raise RenameError(f"{rename.old} is named twice in one batch")
        olds[rename.old] = rename
        if rename.new.casefold() in news:
            raise RenameError(f"{news[rename.new.casefold()].old} and {rename.old} would both be renamed to {rename.new}")
        news[rename.new.casefold()] = rename
    for rename in renames:
        for other in renames:
            if other is rename:
                continue
            if rename.new.casefold() in other.keys:
                raise RenameError(f"{rename.old} -> {rename.new} renames onto {other.old}, which this batch also renames (a chain or a swap): "
                                  "the check could not tell a renamed reference from one left over; rename in two batches")
            new_table, old_table = rename.new_parts[2].casefold(), rename.old_parts[2].casefold()
            if new_table != old_table and new_table in {other.old_parts[2].casefold(), *other.names}:
                raise RenameError(f"{rename.old} -> {rename.new} takes the name {rename.new_parts[2]!r}, which {other.old} (also renamed in "
                                  "this batch) is known by: the check could not tell a renamed reference from one left over; rename in two batches")


def _others(targets: Iterable[R.Target], renames: Sequence[Rename]) -> list[R.Target]:
    """Known tables outside the batch that share a spelling with a renamed one: a reference may name either."""

    targets = list(targets)
    book = R.NameBook(targets)
    mine = {alias for rename in renames for alias in rename.keys}
    by_key = {target.asset: target for target in targets}
    hits: set[str] = set()
    for rename in renames:
        target = rename.target()
        for name in {target.table, *target.ref_names}:
            hits |= book.bare.get(name, set())
        if len(target.parts) >= 2:
            hits |= book.pair.get(target.parts[-2:], set())
        if len(target.parts) == 3:
            hits |= book.full.get(target.parts, set())
        for pair in target.sources:
            hits |= book.source.get(pair, set())
    return [by_key[asset] for asset in sorted(hits - mine) if asset in by_key]


def _target_json(target: R.Target) -> dict:
    return {"asset": target.asset, "parts": list(target.parts), "names": sorted(target.ref_names), "sources": sorted([list(s) for s in target.sources])}


def _target_from_json(data: Mapping) -> R.Target:
    return R.Target(str(data["asset"]), tuple(str(p) for p in data["parts"]), frozenset(str(n) for n in data.get("names") or ()),
                    frozenset((str(a), str(b)) for a, b in data.get("sources") or ()))


# ------------------------------------------------------------------ what one reference needs


@dataclass
class _Verdict:
    action: str
    edits: list[tuple[int, int, str, str]]  # (start, end, old, new) in the file's text, or in the path for a file name
    renames: list[Rename]
    reason: str = ""
    outside: list[str] = field(default_factory=list)


def _mapped(role: str, written: str, rename: Rename) -> str | None:
    """The new spelling of one name part; ``None`` for a table part that is a model's name rather than the table's."""

    position = {"project": 0, "dataset": 1, "table": 2}.get(role)
    if position is None:
        return written  # a dbt source() name is the source's own name, not the dataset
    old, new = rename.old_parts[position], rename.new_parts[position]
    if not old or written.casefold() != old.casefold():
        return None if role == "table" else written
    return written if new.casefold() == old.casefold() else new


def _part_edits(parts: Sequence[Sequence], source: str, rename: Rename) -> tuple[list[tuple[int, int, str, str]], str]:
    edits, note = [], ""
    for role, start, end in parts:
        written = source[start:end]
        new = _mapped(str(role), written, rename)
        if new is None:
            note = (f"names {written!r} (a model or source name), not the table {rename.old_parts[2]!r}: that name stays when the "
                    "table is renamed")
            continue
        if new != written:
            edits.append((int(start), int(end), written, new))
    return edits, note


def _judge(kind: str, parts: Sequence[Sequence], source: str, assets: Iterable[str], by_asset: Mapping[str, Rename], *,
           generated: bool, edit_generated: bool, include_ambiguous: bool) -> _Verdict | None:
    mine: list[Rename] = []
    for asset in sorted(assets):
        rename = by_asset.get(asset)
        if rename is not None and rename not in mine:
            mine.append(rename)
    if not mine:
        return None
    outside = sorted(asset for asset in assets if asset not in by_asset)
    options = [(rename, *_part_edits(parts, source, rename)) for rename in mine]
    if len({tuple(edits) for _, edits, _ in options}) > 1:
        return _Verdict("ambiguous", [], mine, f"may name {' or '.join(r.old for r in mine)}, which this batch renames differently; "
                        "edit it by hand", outside)
    _, edits, note = options[0]
    if not edits:
        return _Verdict("keep", [], mine, note or "reads the same after the rename (this spelling does not name the dataset or "
                        "project that changes)", outside)
    named = f"{', '.join(outside[:3])}{' and more' if len(outside) > 3 else ''}"
    if outside and not include_ambiguous:
        return _Verdict("ambiguous", edits, mine, f"may also name {named}; left as it is (--include-ambiguous renames it)", outside)
    reason = f"may also name {named}; renamed because of --include-ambiguous" if outside else (
        f"names {' and '.join(r.old for r in mine)}, renamed alike" if len(mine) > 1 else "")
    if generated and not edit_generated:
        return _Verdict("regenerate", edits, mine, "a generated file: regenerate it (dbt compile, dataform compile) rather than edit "
                        "it, or plan with --edit-generated", outside)
    return _Verdict("rename_file" if kind == "file_name" else "edit", edits, mine, reason, outside)


def _link_target(text: str, offset: int) -> str | None:
    """The target of the Markdown link whose target holds ``offset``, before any ``#anchor``; ``None`` elsewhere."""

    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    for match in R._MD_LINK.finditer(text, start, len(text) if end < 0 else end):
        if match.start("target") <= offset < match.end("target"):
            return match.group("target").split("#", 1)[0]
    return None


def _resolve_link(file: Path, target: str) -> Path | None:
    path = unquote(target)
    if not path or path.startswith("/"):
        return None  # relative to a site's root, not to this folder
    try:
        return (file.parent / path).resolve()
    except (OSError, ValueError):
        return None


def _key(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _with_edits(source: str, edits: Sequence[tuple[int, int, str, str]], start: int = 0, end: int | None = None) -> str:
    """``source[start:end]`` with the edits inside it applied."""

    end = len(source) if end is None else end
    out, at = [], start
    for edit_start, edit_end, _, new in sorted(edits):
        if edit_start < at or edit_end > end:
            continue
        out += [source[at:edit_start], new]
        at = edit_end
    out.append(source[at:end])
    return "".join(out)


def _clip(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _absolute_file(location: str, path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    base = Path(location)
    return (base if base.is_dir() else base.parent) / path


def _workbook_command(file: Path | str, datasource: str, rename: Rename) -> str:
    return (f'python -m kumosql workbook patch "{Path(file)}" swap-datasource "{datasource}" '
            f"--table {rename.old}={rename.new} --apply")


# ------------------------------------------------------------------ the plan


@dataclass
class _File:
    path: Path
    label: str
    s: int
    sha256: str
    generated: bool
    rows: list[dict] = field(default_factory=list)
    text: str | None = None
    bom: bool = False
    stale: str = ""  # why its offsets cannot be used: the plan cannot be applied
    unreadable: str = ""  # why its text cannot be edited (not UTF-8): its references are left to a person
    edits: list[tuple[int, int, str, str]] = field(default_factory=list)
    rename_to: Path | None = None

    def load(self) -> None:
        try:
            data = self.path.read_bytes()
        except OSError:
            self.stale = "cannot be read now (moved or deleted since the index read it)"
            return
        if R.sha256(data) != self.sha256:
            self.stale = "changed since the index read it (its sha256 no longer matches)"
            return
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.unreadable = "not UTF-8 text, so the index's character offsets cannot be trusted for an edit"
            return
        self.bom = text.startswith("﻿")
        self.text = text[1:] if self.bom else text


class _Planner:
    def __init__(self, index: AssetIndex, renames: Sequence[Rename], *, edit_generated: bool, include_ambiguous: bool) -> None:
        self.index = index
        self.renames = list(renames)
        self.by_asset = {alias: rename for rename in renames for alias in rename.keys}
        self.edit_generated = edit_generated
        self.include_ambiguous = include_ambiguous
        self.locations: dict[str, int] = {}
        self.items: list[dict] = []
        self.workbooks: list[dict] = []
        self.refused: list[dict] = []
        self.rename_targets: dict[str, _File] = {}

    def number(self, location: str) -> int:
        return self.locations.setdefault(location, len(self.locations) + 1)

    def build(self, targets: Mapping[str, R.Target]) -> dict:
        keys = sorted(self.by_asset)
        marks = ",".join("?" for _ in keys)
        rows = [dict(row) for row in self.index.rows(
            f"SELECT r.*, s.location FROM refs r JOIN sources s ON s.id = r.source WHERE r.asset IN ({marks}) "  # noqa: S608
            "ORDER BY r.source, r.path, r.offset", keys)]
        defined: dict[tuple[str, str], set[str]] = {}
        for row in self.index.rows("SELECT source, path, asset FROM definitions WHERE path != ''"):
            defined.setdefault((row["source"], row["path"]), set()).add(row["asset"])
        files: dict[str, _File] = {}
        for row in rows:
            row["assets"] = {row["asset"]}
            if row["ambiguity"] > 1:  # the index keeps one row per table the spelling may name
                row["assets"] |= {other["asset"] for other in self.index.rows(
                    "SELECT asset FROM refs WHERE source = ? AND path = ? AND offset = ? AND kind = ?",
                    (row["source"], row["path"], row["offset"], row["kind"]))}
                own = defined.get((row["source"], row["path"]), set()) & row["assets"]
                if row["kind"] in ("file_name", "config_name") and len(own) == 1:
                    row["assets"] = own  # the file that defines one of them names that one (orders.sqlx builds sales.orders)
            s = self.number(row["location"])
            if row["kind"] == "workbook_relation":
                self.workbook(row, s)
                continue
            absolute = _absolute_file(row["location"], row["path"])
            file = files.get(_key(absolute))
            if file is None:
                file = files[_key(absolute)] = _File(absolute, row["path"], s, row["file_sha256"], bool(row["generated"]))
            elif row["file_sha256"] != file.sha256:
                file.stale = "two searches of it disagree (it changed between them)"
            file.rows.append(row)
        for file in files.values():
            if not file.stale:
                file.load()
        for file in files.values():  # file names first: a link to a renamed file follows it
            self.file_names(file)
        renamed = {_key(file.path): file.rename_to for file in files.values() if file.rename_to is not None}
        for file in files.values():
            self.contents(file, renamed)
            self.overlaps(file)
        return self.assemble(files, targets)

    # -------------------------------------------------------------- references

    def item(self, row: Mapping, file: _File, verdict: _Verdict | None, *, text: str, new: str | None, action: str = "",
             reason: str = "") -> dict:
        kind = row["kind"]
        item = {"kind": kind, "s": file.s, "path": row["path"], "line": row["line"], "col": row["col"], "text": _clip(text),
                "action": action or (verdict.action if verdict else "by_hand"),
                "table": ", ".join(r.old for r in verdict.renames) if verdict else ", ".join(sorted(row["assets"]))}
        if new is not None and new != text:
            item["new"] = _clip(new)
        if file.generated:
            item["generated"] = True
        reason = reason or (verdict.reason if verdict else "")
        if reason:
            item["reason"] = reason
        if verdict and verdict.outside:
            item["may_also_name"] = verdict.outside[:5]
        self.items.append(item)
        return item

    def file_names(self, file: _File) -> None:
        listed: set[tuple[str, str]] = set()  # one file seen by two sources (a docs folder inside a project) is listed once
        for row in [r for r in file.rows if r["kind"] == "file_name"]:
            label = row["path"]
            name = PurePosixPath(label).name
            verdict = _judge("file_name", json.loads(row["parts"]), label, row["assets"], self.by_asset, generated=file.generated,
                             edit_generated=self.edit_generated, include_ambiguous=self.include_ambiguous)
            if verdict is None:
                continue
            new_name = PurePosixPath(_with_edits(label, verdict.edits)).name if verdict.edits else name
            if (verdict.action, new_name) in listed:
                continue
            listed.add((verdict.action, new_name))
            if file.stale:
                self.item(row, file, verdict, text=name, new=new_name, action="stale", reason=file.stale)
                continue
            item = self.item(row, file, verdict, text=name, new=new_name)
            if verdict.action != "rename_file":
                continue
            target = file.path.with_name(new_name)
            taken = self.rename_targets.get(_key(target))
            if file.rename_to is not None and _key(file.rename_to) != _key(target):
                self.refuse(item, f"{file.label} would be renamed to both {file.rename_to.name} and {new_name}")
            elif taken is not None and taken is not file:
                self.refuse(item, f"{taken.label} and {file.label} would both be renamed to {new_name}")
            elif target.exists() and _key(target) != _key(file.path):
                self.refuse(item, f"{file.label} cannot be renamed to {new_name}: a file of that name already exists")
            else:
                file.rename_to = target
                self.rename_targets[_key(target)] = file

    def contents(self, file: _File, renamed: Mapping[str, Path]) -> None:
        groups: dict[tuple[int, str], list[dict]] = {}
        for row in file.rows:
            if row["kind"] != "file_name":
                groups.setdefault((row["offset"], row["kind"]), []).append(row)
        for (offset, kind), group in sorted(groups.items()):
            row = dict(group[0])
            row["assets"] = set().union(*(r["assets"] for r in group))
            parts = json.loads(row["parts"])
            if file.stale or file.unreadable:
                verdict = _judge(kind, [], "", row["assets"], self.by_asset, generated=file.generated, edit_generated=True,
                                 include_ambiguous=True)
                self.item(row, file, verdict, text=row["text"], new=None, action="stale" if file.stale else "by_hand",
                          reason=file.stale or file.unreadable)
                continue
            text = file.text or ""
            if text[offset: offset + row["length"]] != row["text"]:
                self.item(row, file, None, text=row["text"], new=None, action="stale",
                          reason="the text at the recorded offset is not what the index read")
                file.stale = file.stale or "the text at a recorded offset is not what the index read"
                continue
            verdict = _judge(kind, parts, text, row["assets"], self.by_asset, generated=file.generated, edit_generated=self.edit_generated,
                             include_ambiguous=self.include_ambiguous)
            if verdict is None:
                continue
            if kind == "markdown_link" and verdict.edits:
                verdict = self.link(file, row, verdict, renamed)
            new = _with_edits(text, verdict.edits, offset, offset + row["length"])
            self.item(row, file, verdict, text=row["text"], new=new)
            if verdict.action == "edit":
                file.edits.extend(verdict.edits)

    def link(self, file: _File, row: Mapping, verdict: _Verdict, renamed: Mapping[str, Path]) -> _Verdict:
        """A name inside a link's target follows the file it points to: renamed with it, else left alone."""

        target = _link_target(file.text or "", row["offset"])
        if target is None:
            return verdict  # the link's text
        if _SCHEME.match(target):
            return _Verdict("keep", [], verdict.renames, f"inside the URL {_clip(target, 60)}; change it by hand if that page moves")
        resolved = _resolve_link(file.path, target)
        if resolved is not None and _key(resolved) in renamed:
            new_stem = renamed[_key(resolved)].stem
            edits = [(row["offset"], row["offset"] + row["length"], row["text"], new_stem)]
            action = verdict.action if verdict.action in ("edit", "regenerate", "ambiguous") else "edit"
            return _Verdict(action, edits, verdict.renames, verdict.reason or f"follows {resolved.name} -> {renamed[_key(resolved)].name}",
                            verdict.outside)
        if resolved is not None and resolved.exists():
            return _Verdict("keep", [], verdict.renames, f"points to {target}, a file this plan does not rename")
        return _Verdict(verdict.action, verdict.edits, verdict.renames,
                        verdict.reason or f"the link's target {target} is not a file here; renamed with the table", verdict.outside)

    def overlaps(self, file: _File) -> None:
        file.edits = sorted(set(file.edits))
        for first, second in zip(file.edits, file.edits[1:]):
            if second[0] < first[1]:
                self.refused.append({"file": file.label, "s": file.s,
                                     "reason": f"two edits overlap at offset {second[0]} ({first[2]!r} -> {first[3]!r} and "
                                               f"{second[2]!r} -> {second[3]!r}); edit this file by hand"})
                file.edits = []
                return

    def refuse(self, item: dict, reason: str) -> None:
        item["action"] = "conflict"
        item["reason"] = reason
        self.refused.append({"file": item["path"], "s": item["s"], "reason": reason})

    def workbook(self, row: Mapping, s: int) -> None:
        rename = self.by_asset[row["asset"]]
        location = Path(row["location"])
        file = Path(row["path"]) if Path(row["path"]).is_absolute() else (location if location.is_dir() else location.parent) / row["path"]
        datasource = str(row["context"] or "").removeprefix("data source ")
        entry = {"s": s, "path": row["path"], "file": file.as_posix(), "datasource": datasource, "relation": row["text"],
                 "table": rename.old, "new": rename.new, "command": _workbook_command(file, datasource, rename)}
        if entry not in self.workbooks:
            self.workbooks.append(entry)

    # -------------------------------------------------------------- the plan as one JSON document

    def assemble(self, files: Mapping[str, _File], targets: Mapping[str, R.Target]) -> dict:
        stale = sorted({(file.s, file.label, file.stale) for file in files.values() if file.stale})
        refused = [{"s": s, "file": label, "reason": reason} for s, label, reason in stale] + self.refused
        written = [file for file in files.values() if (file.edits or file.rename_to) and not file.stale]
        file_entries = []
        for file in sorted(written, key=lambda f: (f.s, f.label)):
            entry = {"file": file.path.as_posix(), "s": file.s, "path": file.label, "sha256": file.sha256, "generated": file.generated,
                     "edits": [{"offset": start, "length": end - start, "old": old, "new": new} for start, end, old, new in file.edits],
                     "rename_to": file.rename_to.as_posix() if file.rename_to else None}
            file_entries.append(entry)
        order = {kind: number for number, kind in enumerate(KIND_ORDER)}
        self.items.sort(key=lambda i: (order.get("generated" if i.get("generated") else i["kind"], 99), i["s"], i["path"], i["line"], i["col"]))
        for entry in self.workbooks:
            self.items.append({"kind": "workbook_relation", "s": entry["s"], "path": entry["path"], "line": 0, "col": 0,
                               "text": _clip(f"{entry['datasource']}: {entry['relation']}"), "action": "workbook", "table": entry["table"],
                               "reason": entry["command"]})
        by_action: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        for item in self.items:
            by_action[item["action"]] = by_action.get(item["action"], 0) + 1
            group = "generated" if item.get("generated") else item["kind"]
            by_kind[group] = by_kind.get(group, 0) + 1
        warnings = []
        for rename in self.renames:
            if self.index.asset(rename.new.casefold()) is not None:
                warnings.append(f"{rename.new} is already a table the index knows: after the rename its references and the renamed "
                                f"table's read the same")
        if self.edit_generated and any(f.generated for f in written):
            warnings.append("generated files are edited by hand (--edit-generated): regenerate them when you can")
        gap_rows = self.index.rows(
            "SELECT * FROM gaps WHERE what = 'references' "
            "ORDER BY CASE WHEN scope = 'source' THEN 0 WHEN scope LIKE 'source:%' THEN 1 ELSE 2 END, scope"
        )
        unknown = [{"what": f"references in {row['scope']}", "reason": row["reason"]} for row in gap_rows[:20]]
        if len(gap_rows) > 20:
            unknown.append({"what": f"{len(gap_rows) - 20} more reference gap(s)",
                            "reason": "more unscanned or unreadable files in the index were omitted from this list"})
        unknown.append({"what": "files outside the ingested folders",
                        "reason": "only the files the index searched are planned; --check searches the same folders again, so a "
                                  "reference added since the index read them is caught there"})
        roots = _index_roots(self.index)
        others = _others(targets.values(), self.renames)
        by_hand = self.check_by_hand()  # before the folders are listed: it may number another one
        return {
            "rename_asset_plan": PLAN_VERSION,
            "created": now_iso(),
            "index": str(self.index.path) if self.index.path else None,
            "options": {"edit_generated": self.edit_generated, "include_ambiguous": self.include_ambiguous},
            "actions": ACTIONS,
            "renames": [rename.to_json() for rename in self.renames],
            "ready": not refused,
            "refused": refused,
            "summary": {"references": len(self.items), "files": len({(i["s"], i["path"]) for i in self.items}),
                        "edits": sum(len(e["edits"]) for e in file_entries), "files_to_edit": sum(1 for e in file_entries if e["edits"]),
                        "files_to_rename": sum(1 for e in file_entries if e["rename_to"]), "by_action": by_action, "by_kind": by_kind},
            "locations": {str(n): location for location, n in self.locations.items()},
            "files": file_entries,
            "references": self.items,
            "workbooks": self.workbooks,
            "check_by_hand": by_hand,
            "warnings": warnings,
            "unknown": unknown,
            "roots": [root.as_posix() for root in roots],
            "others": [_target_json(target) for target in others],
        }

    def check_by_hand(self) -> list[dict]:
        out = []
        for rename in self.renames:
            if _folded(rename.new_parts[:2]) == _folded(rename.old_parts[:2]):
                continue
            keys = list(rename.keys)
            rows = self.index.rows(
                f"SELECT DISTINCT d.path, d.kind, s.location FROM definitions d JOIN sources s ON s.id = d.source "  # noqa: S608
                f"WHERE d.asset IN ({','.join('?' for _ in keys)}) AND d.path != '' AND d.kind NOT IN ('codeowners', 'producer') "
                "ORDER BY d.path", keys)
            for row in rows:
                out.append({"s": self.number(row["location"]), "path": row["path"], "table": rename.old,
                            "reason": f"defines it ({row['kind']}): the dataset or project it builds into comes from its config "
                                      "(schema, database) or the project's defaults, which a rename of references does not change"})
            if not rows:
                out.append({"table": rename.old, "reason": "no ingested file defines it: its dataset or project is set outside the "
                                                           "ingested code (in the warehouse, or a job's destination setting)"})
        return out


def make_plan(index: AssetIndex, pairs: Sequence[tuple[str, str]], *, edit_generated: bool = False, include_ambiguous: bool = False) -> dict:
    """The rename plan of ``pairs`` from the index's reference records; reads every planned file to check its hash."""

    from .ingest import name_targets

    targets = {target.asset: target for target in name_targets(index)}
    renames = resolve_pairs(index, pairs, targets=targets)
    planner = _Planner(index, renames, edit_generated=edit_generated, include_ambiguous=include_ambiguous)
    return planner.build(targets)


def _index_roots(index: AssetIndex) -> list[Path]:
    from .ingest import source_roots

    roots: dict[str, Path] = {}
    for source in index.sources():
        found = source_roots(source)
        for root in (found[0] if found else []):
            roots.setdefault(_key(root), Path(root).resolve())
    return list(roots.values())


def _index_workbooks(index: AssetIndex, keys: Sequence[str]) -> list[Path]:
    if not keys:
        return []
    rows = index.rows(f"SELECT DISTINCT r.path, s.location FROM refs r JOIN sources s ON s.id = r.source WHERE r.kind = 'workbook_relation' "  # noqa: S608
                      f"AND r.asset IN ({','.join('?' for _ in keys)})", list(keys))
    return [_absolute_file(row["location"], row["path"]) for row in rows]


# ------------------------------------------------------------------ apply


def load_plan(path: Path) -> dict:
    try:
        plan = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RenameError(f"the plan file {path} cannot be read ({type(exc).__name__}); to plan and apply in one go, put --apply "
                          "after the names") from exc
    except ValueError as exc:
        raise RenameError(f"{Path(path).name} is not a rename plan (not JSON)") from exc
    if not isinstance(plan, dict) or plan.get("rename_asset_plan") != PLAN_VERSION:
        raise RenameError(f"{Path(path).name} is not a rename plan of this version; make one with --plan -o FILE")
    return plan


def apply_plan(plan: Mapping) -> dict:
    """Write a plan's edits and file renames, all or nothing at the check: every file must still have the plan's sha256.

    Returns ``applied`` (bool), ``written``, ``renamed``, ``refused`` (nothing was written) and ``failed`` (a write that
    the operating system refused after others went through: those are listed, the rest were not attempted).
    """

    if not plan.get("ready"):
        return {"applied": False, "refused": plan.get("refused") or [{"reason": "the plan is not ready"}], "written": [], "renamed": [], "failed": []}
    refused: list[dict] = []
    prepared: list[tuple[dict, Path, bytes | None, Path | None, int]] = []
    for entry in plan.get("files", []):
        path = Path(entry["file"])
        label = {"s": entry.get("s"), "file": entry.get("path") or entry["file"]}
        try:
            data = path.read_bytes()
        except OSError as exc:
            refused.append({**label, "reason": f"cannot be read ({type(exc).__name__})"})
            continue
        if R.sha256(data) != entry["sha256"]:
            refused.append({**label, "reason": "changed since the plan was made (its sha256 no longer matches)"})
            continue
        new_data = None
        if entry.get("edits"):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                refused.append({**label, "reason": "not UTF-8 text"})
                continue
            bom = text.startswith("﻿")
            body = text[1:] if bom else text
            ok = True
            for edit in sorted(entry["edits"], key=lambda e: e["offset"], reverse=True):
                start, length = int(edit["offset"]), int(edit["length"])
                if body[start: start + length] != edit["old"]:
                    refused.append({**label, "reason": f"offset {start} does not hold {edit['old']!r}"})
                    ok = False
                    break
                body = body[:start] + edit["new"] + body[start + length:]
            if not ok:
                continue
            new_data = (("﻿" if bom else "") + body).encode("utf-8")
        rename_to = Path(entry["rename_to"]) if entry.get("rename_to") else None
        if rename_to is not None and rename_to.exists() and _key(rename_to) != _key(path):
            refused.append({**label, "reason": f"cannot be renamed to {rename_to.name}: a file of that name exists"})
            continue
        prepared.append((label, path, new_data, rename_to, len(entry.get("edits") or ())))
    if refused:
        return {"applied": False, "refused": refused, "written": [], "renamed": [], "failed": []}
    written, renamed, failed = [], [], []
    for number, (label, path, new_data, rename_to, count) in enumerate(prepared):
        try:
            if new_data is not None:
                _write_atomic(path, new_data)
                written.append({**label, "edits": count})
            if rename_to is not None:
                _move_no_clobber(path, rename_to)
                renamed.append({**label, "to": rename_to.name})
        except OSError as exc:
            failed.append({**label, "reason": f"{type(exc).__name__}: {exc}"[:200]})
            failed += [{**later[0], "reason": "not attempted after the failure above"} for later in prepared[number + 1:]]
            break
    return {"applied": not failed, "written": written, "renamed": renamed, "refused": [], "failed": failed}


def _write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` whole: written beside it, then renamed over it (readers see old or new, never half)."""

    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".rename.tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            shutil.copymode(path, temporary)  # mkstemp makes the file private; keep the original's mode
        except OSError:
            pass
        resilience.replace_file(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _move_no_clobber(source: Path, target: Path) -> None:
    """Rename ``source`` to ``target``, never replacing a file already there."""

    if target.exists():
        raise FileExistsError(f"{target.name} already exists")
    if sys.platform == "win32":
        os.rename(source, target)  # Windows refuses to rename onto an existing file
        return
    try:
        os.link(source, target)  # fails when target exists
    except FileExistsError:
        raise
    except OSError:
        os.rename(source, target)  # a file system without hard links; nothing was there a moment ago
        return
    os.unlink(source)


# ------------------------------------------------------------------ check


def check(renames: Sequence[Rename], roots: Sequence[Path], *, others: Sequence[R.Target] = (), workbooks: Sequence[Path] = (),
          ignore_generated: bool = False, ignore_workbooks: bool = False) -> dict:
    """Search ``roots`` again for every old name: what still needs the rename, in files, generated files and workbooks.

    ``passed`` is false when a reference needs the rename (in a generated file unless ``ignore_generated``; a workbook
    data source that still reads an old table unless ``ignore_workbooks``). A reference that may name another table too
    (``others``) is listed under ``ambiguous`` and does not fail the check; nor does a name that needs no change.
    """

    book = R.NameBook([rename.target() for rename in renames] + list(others))
    by_asset = {rename.old: rename for rename in renames}
    left: list[dict] = []
    generated: list[dict] = []
    ambiguous: list[dict] = []
    kept = 0
    not_searched: list[dict] = []
    seen: set[str] = set()
    found_books: dict[str, Path] = {_key(p): Path(p) for p in workbooks}
    numbers: dict[str, int] = {}
    files = 0
    budget = R.MAX_TOTAL_BYTES
    for root in roots:
        root = Path(root)
        s = numbers.setdefault(root.as_posix(), len(numbers) + 1)
        if not root.exists():
            not_searched.append({"s": s, "path": root.as_posix(), "reason": "the folder is gone"})
            continue
        for path, relative in R._files(root):
            key = _key(path)
            if key in seen:
                continue
            seen.add(key)
            if path.suffix.lower() in WORKBOOK_SUFFIXES:
                found_books.setdefault(key, path)
                continue
            kind = R.file_kind(relative)
            if kind is None:
                continue
            if files >= R.MAX_FILES or budget <= 0:
                not_searched.append({"s": s, "path": relative, "reason": "more files or bytes than one search reads; later files were not searched"})
                break
            try:
                size = path.stat().st_size
                if size > R.MAX_FILE_BYTES:
                    not_searched.append({"s": s, "path": relative, "reason": "larger than 2 MB"})
                    continue
                data = path.read_bytes()
            except OSError as exc:
                not_searched.append({"s": s, "path": relative, "reason": f"cannot be read ({type(exc).__name__})"})
                continue
            files += 1
            budget -= len(data)
            text = data.decode("utf-8", "replace")
            if text.startswith("﻿"):
                text = text[1:]
            is_generated = R.is_generated(relative)
            groups: dict[tuple[int, str], list[R.Reference]] = {}
            for ref in R.scan_text(text, book, path=relative, kind_of_file=kind, generated=is_generated):
                groups.setdefault((ref.offset, ref.kind), []).append(ref)
            for ref in R.file_name_references(relative, book, kind_of_file=kind, generated=is_generated, digest=""):
                groups.setdefault((ref.offset, "file_name"), []).append(ref)
            for (offset, kind_found), group in sorted(groups.items()):
                first = group[0]
                source = relative if kind_found == "file_name" else text
                verdict = _judge(kind_found, first.parts, source, {ref.asset for ref in group}, by_asset, generated=is_generated,
                                 edit_generated=True, include_ambiguous=False)
                if verdict is None:
                    continue
                if verdict.action in ("edit", "rename_file") and kind_found == "markdown_link":
                    target = _link_target(text, offset)
                    if target is not None:
                        resolved = None if _SCHEME.match(target) else _resolve_link(path, target)
                        if _SCHEME.match(target) or (resolved is not None and resolved.exists()):
                            verdict = _Verdict("keep", [], verdict.renames)
                if verdict.action == "keep":
                    kept += 1
                    continue
                shown = PurePosixPath(relative).name if kind_found == "file_name" else first.text
                item = {"s": s, "path": relative, "line": first.line, "col": first.col, "kind": kind_found, "text": _clip(shown),
                        "table": ", ".join(r.old for r in verdict.renames)}
                if verdict.edits:
                    new = (PurePosixPath(_with_edits(relative, verdict.edits)).name if kind_found == "file_name"
                           else _with_edits(text, verdict.edits, offset, offset + first.length))
                    item["should_be"] = _clip(new)
                if verdict.action == "ambiguous":
                    item["may_also_name"] = verdict.outside[:5]
                    ambiguous.append(item)
                elif is_generated:
                    generated.append(item)
                else:
                    left.append(item)
    books_left, book_problems = _workbooks_left(found_books.values(), renames)
    not_searched += book_problems
    passed = not left and (ignore_generated or not generated) and (ignore_workbooks or not books_left) and not not_searched
    counted = len(left) + (0 if ignore_generated else len(generated)) + (0 if ignore_workbooks else len(books_left))
    if passed:
        check_status = "clean"
        answer = f"clean: no reference to the old name(s) is left in {files} file(s) under {len(roots)} folder(s)"
    elif counted == 0:
        check_status = "incomplete"
        first_ns = not_searched[0]
        answer = (f"incomplete: {len(not_searched)} path(s) could not be searched "
                  f"({first_ns.get('path', '')}: {first_ns['reason']})")
    else:
        check_status = "old references left"
        answer = (f"{counted} old reference(s) left: {len(left)} in files, {len(generated)} in generated files, "
                  f"{len(books_left)} workbook data source(s)"
                  + (f"; {len(not_searched)} path(s) not searched" if not_searched else ""))
    nexts = []
    if left:
        nexts.append("plan again (python -m kumosql assets refresh, then rename-asset --plan) to rename what is left, or edit it by hand")
    if generated and not ignore_generated:
        nexts.append("regenerate the generated files (dbt compile, dataform compile), or plan with --edit-generated; --ignore-generated "
                     "lets the check pass over them")
    if books_left and not ignore_workbooks:
        nexts.append("change each workbook with the command listed under workbooks; --ignore-workbooks lets the check pass over them")
    if not_searched:
        nexts.append("fix the missing or unreadable paths listed under not_searched (or pass --root for the moved folder) and run --check again")
    return {
        "check": check_status,
        "passed": passed,
        "answer": answer,
        "renames": [{"old": rename.old, "new": rename.new} for rename in renames],
        "left": left,
        "generated": generated,
        "workbooks": books_left,
        "ambiguous": ambiguous,
        "kept": kept,
        "searched": {"files": files, "workbooks": len(found_books), "roots": {str(n): root for root, n in numbers.items()}},
        "not_searched": not_searched,
        "next": nexts,
    }


def _same_table(key: str, rename: Rename) -> bool:
    if key == rename.old or key in rename.keys:
        return True
    parts, old = key.split("."), [part.casefold() for part in rename.old_parts if part]
    return 2 <= len(parts) < len(old) and old[-len(parts):] == parts


def _workbooks_left(files: Iterable[Path], renames: Sequence[Rename]) -> tuple[list[dict], list[dict]]:
    from .. import bi_workbook

    left, problems = [], []
    for file in sorted(set(Path(f) for f in files), key=lambda p: p.as_posix()):
        if not file.exists():
            continue  # a workbook that is gone reads nothing
        try:
            view = bi_workbook.open_workbook(file).view()
        except (bi_workbook.WorkbookError, OSError) as exc:
            problems.append({"path": file.as_posix(), "reason": f"workbook not read: {str(exc)[:160]}"})
            continue
        for entry in bi_workbook.tables_read(view):
            for table in entry["tables"]:
                name = table_name(table["table"])
                if name is None:
                    continue
                for rename in renames:
                    if _same_table(name.key, rename):
                        item = {"file": file.as_posix(), "datasource": entry["datasource"], "relation": table.get("relation", ""),
                                "table": rename.old, "command": _workbook_command(file, entry["datasource"], rename)}
                        if item not in left:
                            left.append(item)
    return left, problems


# ------------------------------------------------------------------ text for people


def render_plan(plan: Mapping, *, limit: int = 50) -> str:
    summary = plan["summary"]
    lines = [f"RENAME PLAN: {len(plan['renames'])} table(s); {summary['references']} reference(s) in {summary['files']} file(s). "
             f"--apply would make {summary['edits']} edit(s) in {summary['files_to_edit']} file(s) and rename {summary['files_to_rename']} file(s)."]
    lines += [f"  {r['old']} -> {r['new']}" for r in plan["renames"]]
    groups: dict[str, list[dict]] = {}
    for item in plan["references"]:
        groups.setdefault("generated" if item.get("generated") else item["kind"], []).append(item)
    for group in sorted(groups, key=lambda g: KIND_ORDER.index(g) if g in KIND_ORDER else 99):
        items = groups[group]
        lines += ["", f"{KIND_TITLES.get(group, group)} ({len(items)}):"]
        for item in items[:limit]:
            where = f"[{item['s']}] {item['path']}" + (f":{item['line']}:{item['col']}" if item["line"] else "")
            change = f"{item['text']}  ->  {item['new']}" if "new" in item else item["text"]
            tag = "" if item["action"] in ("edit", "rename_file") else f"  [{item['action']}]"
            lines.append(f"  {where}  {change}{tag}")
            if item.get("reason"):
                lines.append(f"      {item['reason']}")
        if len(items) > limit:
            lines.append(f"  ... {len(items) - limit} more (raise --limit, or see --json / -o PLAN.json)")
    if plan.get("check_by_hand"):
        lines += ["", "check by hand:"]
        lines += [f"  {('[' + str(c['s']) + '] ' + c['path']) if c.get('path') else c['table']}: {c['reason']}" for c in plan["check_by_hand"]]
    if plan.get("warnings"):
        lines += ["", "warnings:"] + [f"  ! {w}" for w in plan["warnings"]]
    if plan.get("unknown"):
        lines += ["", "unknown:"] + [f"  ? {u['what']}: {u['reason']}" for u in plan["unknown"]]
    lines += ["", "folders:"] + [f"  [{n}] {location}" for n, location in plan["locations"].items()]
    lines.append("")
    if plan["ready"]:
        left_alone = _left_alone(summary["by_action"])
        lines.append("READY. Nothing was written (this is a plan)." + (f" Left alone by --apply: {left_alone}." if left_alone else ""))
    else:
        lines.append(f"NOT READY: --apply would refuse ({len(plan['refused'])} problem(s)); nothing was written:")
        lines += [f"  [{r.get('s', '')}] {r.get('file', '')}: {r['reason']}" for r in plan["refused"][:limit]]
        if any("changed since" in r["reason"] or "cannot be read now" in r["reason"] for r in plan["refused"]):
            lines.append("Read the changed files again (python -m kumosql assets refresh, or plan with --rescan) and plan again.")
    return "\n".join(lines)


def render_check(result: Mapping, *, limit: int = 50) -> str:
    lines = [("CHECK PASSED: " if result["passed"] else "CHECK FAILED: ") + result["answer"]]
    for title, key in (("left", "left"), ("in generated files", "generated"), ("ambiguous (not counted: they may name another table)", "ambiguous")):
        items = result[key]
        if not items:
            continue
        lines += ["", f"{title} ({len(items)}):"]
        for item in items[:limit]:
            where = f"[{item['s']}] {item['path']}" + (f":{item['line']}:{item['col']}" if item["line"] else "")
            lines.append(f"  {where}  {item['kind']}  {item['text']}" + (f"  (should be {item['should_be']})" if item.get("should_be") else ""))
        if len(items) > limit:
            lines.append(f"  ... {len(items) - limit} more (see --json)")
    if result["workbooks"]:
        lines += ["", f"workbook data sources still reading an old table ({len(result['workbooks'])}):"]
        lines += [f"  {w['file']}: {w['datasource']} reads {w['table']}\n      {w['command']}" for w in result["workbooks"][:limit]]
    if result["not_searched"]:
        lines += ["", f"not searched ({len(result['not_searched'])}):"]
        lines += [f"  {n.get('path', '')}: {n['reason']}" for n in result["not_searched"][:limit]]
        if len(result["not_searched"]) > limit:
            lines.append(f"  ... {len(result['not_searched']) - limit} more (see --json)")
    if result["searched"]["roots"]:
        lines += ["", "folders:"] + [f"  [{n}] {root}" for n, root in result["searched"]["roots"].items()]
    if result["next"]:
        lines += ["", "next:"] + [f"  {n}" for n in result["next"]]
    return "\n".join(lines)


def render_apply(result: Mapping, plan: Mapping) -> str:
    if result["refused"]:
        lines = ["REFUSED: nothing was written."]
        lines += [f"  [{r.get('s', '')}] {r.get('file', '')}: {r['reason']}" for r in result["refused"]]
        lines.append("Plan again (python -m kumosql assets refresh, or --rescan) and apply the new plan.")
        return "\n".join(lines)
    lines = [f"APPLIED: {len(result['written'])} file(s) edited, {len(result['renamed'])} renamed; each was checked against the plan's "
             "sha256 first and replaced whole." if result["applied"] else "APPLIED IN PART: the operating system refused a write."]
    lines += [f"  edited  [{w['s']}] {w['file']} ({w['edits']} edit(s))" for w in result["written"]]
    lines += [f"  renamed [{r['s']}] {r['file']} -> {r['to']}" for r in result["renamed"]]
    lines += [f"  FAILED  [{f['s']}] {f['file']}: {f['reason']}" for f in result["failed"]]
    alone = _left_alone(plan["summary"]["by_action"])
    if alone:
        lines.append(f"Left alone (see the plan): {alone}.")
    return "\n".join(lines)


def _left_alone(actions: Mapping[str, int]) -> str:
    words = {"regenerate": "to regenerate", "ambiguous": "ambiguous", "by_hand": "to change by hand",
             "workbook": "workbook data source(s) for workbook patch"}
    return "; ".join(f"{actions[action]} {words[action]}" for action in words if actions.get(action))


# ------------------------------------------------------------------ command line


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m kumosql rename-asset",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Rename tables in SQL, Dataform and dbt code, YAML, Markdown docs and generated files, from the references the "
                    "asset index recorded (python -m kumosql assets). PREVIEW BY DEFAULT: --plan only reads and prints. Only --apply "
                    "edits the project folder, and only files whose sha256 still matches the plan (one changed file refuses the "
                    "whole apply). --check searches again and exits 1 if an old name is left; it doubles as a CI check.",
        epilog="examples:\n"
               "  python -m kumosql rename-asset sales.orders orders_v2 sales.customers clients --plan -o rename.json\n"
               "  python -m kumosql rename-asset --apply rename.json          (writes, then checks)\n"
               "  python -m kumosql rename-asset --check rename.json          (CI: exit 1 if an old name is left)\n"
               "  python -m kumosql rename-asset sales.orders sales.orders_v2 --check --root .   (CI without an index)\n\n"
               "exit codes: 0 planned / applied and clean / check passed; 1 old references left; 2 a usage error, an unknown table "
               "or no index; 3 refused (a file changed since the plan, or a rename would replace a file): nothing was written.",
    )
    parser.add_argument("names", nargs="*", metavar="OLD NEW",
                        help="tables in pairs, OLD NEW [OLD NEW ...]; NEW may give only the parts that change (orders_v2 keeps OLD's "
                             "project and dataset)")
    parser.add_argument("--pairs", type=Path, metavar="FILE",
                        help="more pairs from a file: one 'OLD NEW' per line (OLD,NEW and OLD=NEW too; # comments), or JSON/YAML "
                             "{old: new} or [{old, new}]")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="list every reference, sorted by kind, with its edit; writes nothing (the default)")
    mode.add_argument("--apply", nargs="?", const=True, metavar="PLAN",
                      help="write the edits of PLAN (a saved plan), or with no PLAN of a plan made now from the names; then check")
    mode.add_argument("--check", nargs="?", const=True, metavar="PLAN",
                      help="search again for the old names of PLAN, or of the names given; exit 1 if any reference is left")
    parser.add_argument("--index", type=Path, metavar="FILE", help="the asset index (default: asset-index/assets.sqlite in the KumoSQL data folder)")
    parser.add_argument("-o", "--output", type=Path, metavar="PLAN", help="save the plan as JSON (for --apply PLAN and --check PLAN)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--edit-generated", action="store_true",
                        help="edit generated files too (dbt target/, manifests) instead of listing them to regenerate")
    parser.add_argument("--include-ambiguous", action="store_true",
                        help="also rename references that may name another table with the same name (ambiguity above 1)")
    parser.add_argument("--rescan", action="store_true",
                        help="search the index's recorded folders again before planning (updates the index file's references only)")
    parser.add_argument("--root", type=Path, action="append", default=[], metavar="DIR",
                        help="--check: search this folder (repeatable) instead of the plan's or the index's; with names and no "
                             "--index, the check needs no index and knows only the names given")
    parser.add_argument("--ignore-generated", action="store_true", help="--check: pass even if generated files still name an old table")
    parser.add_argument("--ignore-workbooks", action="store_true", help="--check: pass even if a workbook data source still reads an old table")
    parser.add_argument("--limit", type=int, default=50, help="references shown per kind in text output (default 50; --json and -o keep all)")
    return parser


def _index_path(args) -> Path:
    from .cli import default_index_path

    return args.index or default_index_path()


def _open_index(path: Path, *, writable: bool = False) -> AssetIndex:
    if not path.is_file():
        raise RenameError(f"no asset index at {path}; build one with: python -m kumosql assets ingest ...")
    try:
        return AssetIndex.open(path) if writable else AssetIndex.open_read_only(path)
    except AssetIndexError as exc:
        raise RenameError(str(exc)) from exc


def _print(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        pairs = read_pairs(args.names, args.pairs)
        if args.check is not None:
            return _run_check(args, pairs)
        if isinstance(args.apply, str):
            if pairs:
                raise RenameError("give a plan file (--apply PLAN.json) or the names (OLD NEW --apply), not both; to plan and apply "
                                  "in one go, put --apply after the names")
            plan = load_plan(Path(args.apply))
        else:
            plan = _plan_now(args, pairs)
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.apply is None:
            _print(json.dumps(plan, indent=2, ensure_ascii=False) if args.json else render_plan(plan, limit=args.limit)
                   + (f"\nSaved the plan to {args.output}; apply it with: python -m kumosql rename-asset --apply {args.output}" if args.output else ""))
            return EXIT_OK if plan["ready"] else EXIT_REFUSED
        return _run_apply(args, plan)
    except RenameError as exc:
        print(f"python -m kumosql rename-asset: {exc}", file=sys.stderr)
        return EXIT_USAGE


def _plan_now(args, pairs) -> dict:
    path = _index_path(args)
    index = _open_index(path, writable=args.rescan)
    try:
        if args.rescan:
            from .ingest import rescan_references

            rescan_references(index)
        return make_plan(index, pairs, edit_generated=args.edit_generated, include_ambiguous=args.include_ambiguous)
    finally:
        index.close()


def _plan_check(plan: Mapping, *, roots: Sequence[Path] = (), ignore_generated: bool = False, ignore_workbooks: bool = False) -> dict:
    renames = [Rename.from_json(r) for r in plan.get("renames", [])]
    try:
        others = [_target_from_json(t) for t in plan.get("others", [])]
    except (KeyError, TypeError) as exc:
        raise RenameError("the plan's other tables are not readable") from exc
    books = [Path(w["file"]) for w in plan.get("workbooks", [])]
    return check(renames, list(roots) or [Path(r) for r in plan.get("roots", [])], others=others, workbooks=books,
                 ignore_generated=ignore_generated, ignore_workbooks=ignore_workbooks)


def _run_apply(args, plan: dict) -> int:
    result = apply_plan(plan)
    checked = None
    if not result["refused"]:
        checked = _plan_check(plan, ignore_generated=args.ignore_generated, ignore_workbooks=args.ignore_workbooks)
    if args.json:
        _print(json.dumps({"apply": result, "check": checked, "renames": plan["renames"], "summary": plan["summary"]}, indent=2, ensure_ascii=False))
    else:
        text = render_apply(result, plan)
        if checked is not None:
            text += "\n\n" + render_check(checked, limit=args.limit)
            if result["written"] or result["renamed"]:
                text += "\n\nThe index still holds the old names: python -m kumosql assets refresh reads the renamed files again."
        _print(text)
    if result["refused"]:
        return EXIT_REFUSED
    if result["failed"]:
        return EXIT_REFUSED
    return EXIT_OK if checked and checked["passed"] else EXIT_LEFT


def _run_check(args, pairs) -> int:
    if isinstance(args.check, str):
        if pairs:
            raise RenameError("give a plan file (--check PLAN.json) or the names (OLD NEW --check), not both")
        result = _plan_check(load_plan(Path(args.check)), roots=args.root, ignore_generated=args.ignore_generated,
                             ignore_workbooks=args.ignore_workbooks)
    else:
        if not pairs:
            raise RenameError("--check needs a plan file (--check PLAN.json) or the names (OLD NEW --check)")
        if args.root and args.index is None:
            renames = resolve_pairs(None, pairs)
            result = check(renames, args.root, ignore_generated=args.ignore_generated, ignore_workbooks=args.ignore_workbooks)
        else:
            from .ingest import name_targets

            index = _open_index(_index_path(args))
            try:
                targets = {t.asset: t for t in name_targets(index)}
                renames = resolve_pairs(index, pairs, targets=targets, lenient=True)
                keys = [alias for rename in renames for alias in rename.keys]
                result = check(renames, args.root or _index_roots(index), others=_others(targets.values(), renames),
                               workbooks=_index_workbooks(index, keys), ignore_generated=args.ignore_generated,
                               ignore_workbooks=args.ignore_workbooks)
            finally:
                index.close()
    _print(json.dumps(result, indent=2, ensure_ascii=False) if args.json else render_check(result, limit=args.limit))
    return EXIT_OK if result["passed"] else EXIT_LEFT


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["Rename", "RenameError", "apply_plan", "check", "load_plan", "main", "make_plan", "read_pairs", "render_check", "render_plan",
           "resolve_pairs"]
