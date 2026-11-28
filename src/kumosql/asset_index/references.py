"""Where a table is named in code, docs, YAML and Markdown: the records behind ``references(name)``.

:func:`scan_text` reads one file's text and returns a :class:`Reference` for every place it names one of the known tables.
Each record is exact enough for a rename to act on without searching again:

``path``, ``line``, ``col``, ``end_col``
    The file (relative to the source's folder, with forward slashes) and the 1-based line and character columns of the
    whole reference (``end_col`` is one past its last character).
``offset``, ``length``, ``text``
    The character offset of the reference in the file's text (as read with ``utf-8``, newlines as written) and the exact
    text there.
``parts``
    ``[[role, start, end], ...]``: the character offsets in the file of each name part the reference spells, ``role``
    being ``project``, ``dataset`` or ``table`` (a dbt ``source('raw', 'orders')`` spells ``source`` and ``table``).
    A rename replaces exactly these spans.
``kind``
    What sort of reference it is:

    ============================  ==============================================================================
    ``framework_ref``             ``${ref("orders")}``, ``ref("sales", "orders")`` (Dataform), ``{{ ref('orders') }}``
    ``framework_source``          ``{{ source('raw', 'orders') }}`` (dbt)
    ``qualified_name``            a hard-coded ``project.dataset.table`` (backticks and ``project:dataset.table`` too)
    ``partial_name``              a hard-coded ``dataset.table``
    ``config_name``               ``name: "orders"`` or ``alias="orders"`` in a SQLX config or a dbt ``config()``
    ``yaml_name``                 ``name: orders`` / ``identifier:`` / ``alias:`` in a YAML file (dbt schema files)
    ``yaml_key``                  ``orders:`` as a key of a YAML mapping (dbt ``models:`` config)
    ``markdown_link``             the name as a link's text, and as the file a link points to (both are
                                  recorded for ``[orders](orders.md)``)
    ``markdown_heading``          a heading that is the name (docs pages name tables this way)
    ``markdown_code``             the bare name in inline code (`` `orders` ``)
    ``file_name``                 a file named after the table (``definitions/orders.sqlx``); ``offset`` and
                                  ``parts`` then count characters in ``path``, and ``line`` is 0
    ``workbook_relation``         a BI workbook data source reads the table (from
                                  :func:`kumosql.bi_workbook.tables_read`; edit it with ``workbook patch``)
    ============================  ==============================================================================

``form``
    Which spelling matched: ``project.dataset.table``, ``dataset.table`` or ``table``.
``generated``
    The file is produced by a tool (dbt's ``target/``, ``dbt_packages/``, a compiled graph, ``manifest.json``): a
    rename regenerates it rather than editing it.
``file_sha256``
    The file's hash when it was scanned, so a later edit can check the file has not changed since.
``ambiguity``
    How many known tables the same text could name (a bare ``ref("orders")`` when two datasets have an ``orders``).
    1 means the reference is unambiguous.

Matching ignores case; ``text`` keeps the spelling found. Bare one-part names are matched only where a tool reads them
as a table name (refs, configs, YAML names, Markdown headings, links and inline code, file names), never in prose, so
the word "orders" in a sentence is not a reference.
"""

from __future__ import annotations

import bisect
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator

MAX_FILE_BYTES = 2_000_000
MAX_FILES = 20_000
MAX_TOTAL_BYTES = 200_000_000

FILE_KINDS = {
    ".sqlx": "sqlx", ".sql": "sql", ".js": "js", ".py": "python", ".yml": "yaml", ".yaml": "yaml", ".json": "json",
    ".md": "markdown", ".markdown": "markdown", ".lkml": "lookml", ".malloy": "malloy", ".txt": "text", ".toml": "config",
    ".cfg": "config", ".ini": "config", ".ipynb": "notebook", ".twb": "workbook", ".sh": "shell", ".tf": "terraform",
}
#: folders never walked (tools, caches, other repositories)
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".pytest_cache",
             ".tox", ".idea", ".vscode", ".dataform"}
#: folders and files a tool writes: scanned, but marked generated
GENERATED_DIRS = {"target", "dbt_packages", "dbt_modules", "logs", "compiled"}
GENERATED_FILES = {"manifest.json", "catalog.json", "run_results.json", "sources.json", "graph.gpickle", "semantic_manifest.json"}

_IDENT = r"[A-Za-z_][A-Za-z0-9_\-]*"
_SEGMENT = rf"(?:`[^`\n]+`|{_IDENT})"
_QUALIFIED = re.compile(rf"(?<![\w`.\-$])({_SEGMENT}(?:[.:]{_SEGMENT}){{0,2}})(?![\w`\-])(?!\.[\w`])")
_REF = re.compile(r"""(?<![\w.$])(?P<fn>ref|resolve)\(\s*(?P<q1>["'`])(?P<a>[^"'`\n]+)(?P=q1)(?:\s*,\s*(?P<q2>["'`])(?P<b>[^"'`\n]+)(?P=q2))?\s*\)""")
_SOURCE = re.compile(r"""(?<![\w.$])source\(\s*(?P<q1>["'])(?P<a>[^"'\n]+)(?P=q1)\s*,\s*(?P<q2>["'])(?P<b>[^"'\n]+)(?P=q2)\s*\)""")
_CONFIG_NAME = re.compile(r"""(?<![\w$.])(?P<key>name|alias)\s*[:=]\s*(?P<q>["'])(?P<v>[^"'\n]+)(?P=q)""")
_YAML_LINE = re.compile(r"""^(?P<indent>[ \t]*(?:-[ \t]+)?)(?P<key>[\w\-]+|"[^"\n]+"|'[^'\n]+')[ \t]*:(?:[ \t]+(?P<value>[^#\r\n]*?))?[ \t]*(?:#[^\r\n]*)?\r?$""", re.M)  # CR LF files too
_MD_LINK = re.compile(r"(?<!!)\[(?P<text>[^\]\n]{1,200})\]\((?P<target>[^)\s]{1,400})(?:\s+\"[^\"\n]*\")?\)")
_MD_HEADING = re.compile(r"^(?P<marks>#{1,6})[ \t]+(?P<text>.+?)[ \t]*#*[ \t]*$", re.M)
_MD_CODE = re.compile(r"(?<!`)`(?P<code>[^`\n]{1,200})`(?!`)")
_FENCE = re.compile(r"^(```|~~~)", re.M)
#: YAML keys whose entries name columns, tests, tags or constraints, never tables
_NOT_TABLES = {"columns", "tests", "data_tests", "tags", "constraints", "meta", "arguments", "macros", "metrics", "dimensions", "measures", "entities"}


@dataclass(frozen=True)
class Target:
    """One known table and the names a reference may use for it (all folded to lower case)."""

    asset: str
    parts: tuple[str, ...]  # (project, dataset, table) or fewer, folded
    ref_names: frozenset[str] = frozenset()  # names a ref() / config / YAML / heading may use: the table, its model names
    sources: frozenset[tuple[str, str]] = frozenset()  # dbt (source name, table name)

    @property
    def table(self) -> str:
        return self.parts[-1]


@dataclass
class Reference:
    asset: str
    path: str
    line: int
    col: int
    end_col: int
    offset: int
    length: int
    text: str
    parts: list[list]
    kind: str
    form: str
    file_kind: str
    generated: bool
    file_sha256: str
    context: str = ""
    ambiguity: int = 1

    def to_json(self) -> dict:
        return {
            "asset": self.asset, "path": self.path, "line": self.line, "col": self.col, "end_col": self.end_col,
            "offset": self.offset, "length": self.length, "text": self.text, "parts": self.parts, "kind": self.kind,
            "form": self.form, "file_kind": self.file_kind, "generated": self.generated, "file_sha256": self.file_sha256,
            "ambiguity": self.ambiguity,
        }


class NameBook:
    """Lookups from every spelling to the known tables it may name."""

    def __init__(self, targets: Iterable[Target]) -> None:
        self.full: dict[tuple[str, ...], set[str]] = {}
        self.pair: dict[tuple[str, str], set[str]] = {}
        self.bare: dict[str, set[str]] = {}
        self.ref_pair: dict[tuple[str, str], set[str]] = {}
        self.source: dict[tuple[str, str], set[str]] = {}
        for target in targets:
            parts = target.parts
            if len(parts) == 3:
                self.full.setdefault(parts, set()).add(target.asset)
            if len(parts) >= 2:
                self.pair.setdefault(parts[-2:], set()).add(target.asset)
                self.ref_pair.setdefault(parts[-2:], set()).add(target.asset)
            for name in {target.table, *target.ref_names}:
                if name and "*" not in name:
                    self.bare.setdefault(name, set()).add(target.asset)
            for pair in target.sources:
                self.source.setdefault(pair, set()).add(target.asset)

    def __bool__(self) -> bool:
        return bool(self.bare or self.full or self.pair)


def file_kind(path: str) -> str | None:
    return FILE_KINDS.get(PurePosixPath(path).suffix.lower())


def is_generated(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.name.lower() in GENERATED_FILES or any(part.lower() in GENERATED_DIRS for part in pure.parts[:-1])


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ scanning one text


def scan_text(text: str, book: NameBook, *, path: str, kind_of_file: str | None = None, generated: bool | None = None,
              digest: str = "") -> list[Reference]:
    """Every reference to a known table in ``text`` (one file), in file order."""

    kind_of_file = kind_of_file or file_kind(path) or "text"
    generated = is_generated(path) if generated is None else generated
    starts = [0] + [match.end() for match in re.finditer(r"\n", text)]
    found: list[Reference] = []
    taken_starts: list[int] = []  # sorted starts of the spans already reported, with their ends
    taken_ends: list[int] = []

    def where(offset: int) -> tuple[int, int, str]:
        line = bisect.bisect_right(starts, offset)
        start = starts[line - 1]
        end = text.find("\n", start)
        line_text = text[start: end if end >= 0 else len(text)]
        return line, offset - start + 1, line_text.strip()[:160]

    def add(assets: set[str], start: int, end: int, parts: list[list], kind: str, form: str) -> None:
        if not assets:
            return
        at = bisect.bisect_right(taken_starts, start)
        if (at and taken_ends[at - 1] > start) or (at < len(taken_starts) and taken_starts[at] < end):
            return  # overlaps a reference already reported (a qualified name inside a ref, a link's text)
        taken_starts.insert(at, start)
        taken_ends.insert(at, end)
        line, col, context = where(start)
        for asset in sorted(assets):
            found.append(Reference(asset, path, line, col, col + (end - start), start, end - start, text[start:end], parts,
                                   kind, form, kind_of_file, generated, digest, context, len(assets)))

    markdown = kind_of_file == "markdown"
    code_like = kind_of_file in ("sqlx", "sql", "js", "python", "lookml", "malloy", "notebook", "shell", "terraform", "text", "json", "config")

    # framework refs first: their quoted names would otherwise not be seen as one reference
    if not markdown or "ref(" in text:
        for match in _REF.finditer(text):
            a, b = match.group("a").strip(), (match.group("b") or "").strip()
            if b:
                pair = (a.casefold(), b.casefold())
                assets = set(book.ref_pair.get(pair, ()))
                if assets:
                    add(assets, match.start(), match.end(),
                        [["dataset", match.start("a"), match.end("a")], ["table", match.start("b"), match.end("b")]], "framework_ref", "dataset.table")
                    continue
                assets = set(book.bare.get(b.casefold(), ()))  # dbt: ref('package', 'model')
                add(assets, match.start(), match.end(), [["table", match.start("b"), match.end("b")]], "framework_ref", "table")
                continue
            if "." in a:
                assets = _dotted(book, a)
                add(assets, match.start(), match.end(), [["table", match.start("a"), match.end("a")]], "framework_ref", _form(a))
                continue
            add(set(book.bare.get(a.casefold(), ())), match.start(), match.end(), [["table", match.start("a"), match.end("a")]],
                "framework_ref", "table")
        for match in _SOURCE.finditer(text):
            pair = (match.group("a").strip().casefold(), match.group("b").strip().casefold())
            add(set(book.source.get(pair, ())), match.start(), match.end(),
                [["source", match.start("a"), match.end("a")], ["table", match.start("b"), match.end("b")]], "framework_source", "table")

    links: list[tuple[int, int]] = []
    headings: list[tuple[int, int]] = []
    fenced: list[tuple[int, int]] = []
    if markdown:
        fences = [m.start() for m in _FENCE.finditer(text)]
        fenced = [(fences[i], fences[i + 1]) for i in range(0, len(fences) - 1, 2)]
        for match in _MD_LINK.finditer(text):
            if _inside(match.start(), fenced):
                continue
            links.append((match.start(), match.end()))
            label = match.group("text").strip().strip("`")
            label_start = match.start("text") + match.group("text").find(label) if label else match.start("text")
            if label and (assets := _named(book, label)):
                add(assets, label_start, label_start + len(label), _parts_of(label, label_start), "markdown_link", _form(label))
            # the file a link points to as well, even when its text names the table: a rename must change both
            target = match.group("target").split("#", 1)[0]
            stem = PurePosixPath(target).stem if target and not re.match(r"^[a-z]+:", target) else ""
            if stem and (assets := set(book.bare.get(stem.casefold(), ()))):
                begin = match.start("target") + target.rfind(stem)
                add(assets, begin, begin + len(stem), [["table", begin, begin + len(stem)]], "markdown_link", "table")
        for match in _MD_HEADING.finditer(text):
            if _inside(match.start(), fenced):
                continue
            headings.append((match.start(), match.end()))
            heading = match.group("text").strip().strip("`").strip()
            begin = match.start("text") + match.group("text").find(heading)
            if heading and (assets := _named(book, heading)):
                add(assets, begin, begin + len(heading), _parts_of(heading, begin), "markdown_heading", _form(heading))

    # hard-coded qualified names, everywhere (in Markdown too: prose, tables, code blocks)
    for match in _QUALIFIED.finditer(text):
        written = match.group(1)
        if "." not in written and ":" not in written and "`" not in written:
            continue
        pieces = _split_qualified(written, match.start(1))
        if pieces is None or len(pieces) < 2:
            continue
        names = tuple(name.casefold() for name, _, _ in pieces)
        if len(names) == 3:
            assets = set(book.full.get(names, ()))
            roles = ("project", "dataset", "table")
        else:
            assets = set(book.pair.get(names, ())) if len(names) == 2 else set()
            roles = ("dataset", "table")
            if assets:
                assets = {a for a in assets if not _has_other_project(text, match.start(1))}
        if not assets:
            continue
        kind = "qualified_name" if len(names) == 3 else "partial_name"
        if _inside(match.start(1), links):
            kind = "markdown_link"
        elif _inside(match.start(1), headings):
            kind = "markdown_heading"
        add(assets, match.start(1), match.end(1), [[role, s, e] for role, (_, s, e) in zip(roles, pieces)], kind,
            "project.dataset.table" if len(names) == 3 else "dataset.table")

    if kind_of_file in ("sqlx", "js", "sql"):  # a SQLX config's name:, a dbt config(alias=...); never a Python keyword argument
        for match in _CONFIG_NAME.finditer(text):
            value = match.group("v").strip()
            add(set(book.bare.get(value.casefold(), ())), match.start("v"), match.end("v"), [["table", match.start("v"), match.end("v")]],
                "config_name", "table")

    if kind_of_file == "yaml":
        keyed: list[tuple[int, str]] = []  # (indent, key) of the mapping keys above the current line
        for match in _YAML_LINE.finditer(text):
            key = match.group("key").strip("\"'")
            value = (match.group("value") or "").strip().strip("\"'")
            indent = len(match.group("indent"))
            while keyed and keyed[-1][0] >= indent:
                keyed.pop()
            parent = keyed[-1][1].casefold() if keyed else ""
            keyed.append((indent, key))
            if parent in _NOT_TABLES:
                continue  # a column, test or tag named like a table is not a reference to it
            if value and key.casefold() in ("name", "identifier", "alias", "table", "model"):
                begin = match.start("value") + match.group("value").find(value)
                add(set(book.bare.get(value.casefold(), ())) if "." not in value else _dotted(book, value), begin, begin + len(value),
                    _parts_of(value, begin), "yaml_name", _form(value))
            elif not value and (assets := set(book.bare.get(key.casefold(), ()))):
                begin = match.start("key") + (1 if match.group("key")[0] in "\"'" else 0)
                add(assets, begin, begin + len(key), [["table", begin, begin + len(key)]], "yaml_key", "table")

    if markdown:
        for match in _MD_CODE.finditer(text):
            code = match.group("code").strip()
            if "." in code or not code or _inside(match.start(), fenced):
                continue
            add(set(book.bare.get(code.casefold(), ())), match.start("code"), match.end("code"),
                [["table", match.start("code"), match.end("code")]], "markdown_code", "table")

    found.sort(key=lambda ref: (ref.offset, ref.asset))
    return found


def file_name_references(path: str, book: NameBook, *, kind_of_file: str, generated: bool, digest: str) -> list[Reference]:
    """A file named after a table (``definitions/orders.sqlx``, ``models/orders.sql``, ``docs/orders.md``)."""

    if kind_of_file not in ("sqlx", "sql", "yaml", "markdown", "python", "js"):
        return []
    pure = PurePosixPath(path)
    stem = pure.stem
    assets = set(book.bare.get(stem.casefold(), ()))
    if not assets:
        return []
    begin = len(path) - len(pure.name)
    return [Reference(asset, path, 0, 0, 0, begin, len(stem), pure.name, [["table", begin, begin + len(stem)]], "file_name", "table",
                      kind_of_file, generated, digest, "", len(assets)) for asset in sorted(assets)]


def _inside(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


def _form(text: str) -> str:
    count = len([part for part in re.split(r"[.:]", text.replace("`", "")) if part])
    return {3: "project.dataset.table", 2: "dataset.table"}.get(count, "table")


def _dotted(book: NameBook, text: str) -> set[str]:
    names = tuple(part.casefold() for part in re.split(r"[.:]", text.replace("`", "")) if part)
    if len(names) == 3:
        return set(book.full.get(names, ()))
    if len(names) == 2:
        return set(book.pair.get(names, ()))
    return set(book.bare.get(names[0], ())) if names else set()


def _named(book: NameBook, text: str) -> set[str]:
    """Tables a heading or link text names: a qualified name, or exactly a table or model name."""

    text = text.strip().strip("`").strip()
    if not text or " " in text:
        return set()
    return _dotted(book, text) if ("." in text or ":" in text) else set(book.bare.get(text.casefold(), ()))


def _parts_of(text: str, begin: int) -> list[list]:
    pieces = _split_qualified(text, begin) or [(text, begin, begin + len(text))]
    roles = {3: ("project", "dataset", "table"), 2: ("dataset", "table"), 1: ("table",)}[min(len(pieces), 3)]
    return [[role, start, end] for role, (_, start, end) in zip(roles, pieces[-3:])]


def _split_qualified(written: str, base: int) -> list[tuple[str, int, int]] | None:
    """``[(name, start, end), ...]`` for each part of ``a.b.c``, `` `a.b.c` ``, `` `a`.`b`.`c` `` or ``a:b.c``."""

    pieces: list[tuple[str, int, int]] = []
    i = 0
    while i < len(written):
        char = written[i]
        if char == "`":
            close = written.find("`", i + 1)
            if close < 0:
                return None
            inner_start = i + 1
            for name in re.finditer(r"[^.:]+", written[inner_start:close]):
                pieces.append((name.group().strip(), base + inner_start + name.start(), base + inner_start + name.end()))
            i = close + 1
        elif char in ".:":
            i += 1
        else:
            match = re.match(r"[A-Za-z0-9_\-]+", written[i:])
            if not match:
                return None
            pieces.append((match.group(), base + i, base + i + match.end()))
            i += match.end()
    if len(pieces) > 3 or any(not name for name, _, _ in pieces):
        return None
    return pieces


def _has_other_project(text: str, start: int) -> bool:
    """A ``dataset.table`` match that is the tail of a longer name (``other-project.dataset.table``) is not this table."""

    return start > 0 and text[start - 1] in ".:"


# ------------------------------------------------------------------ walking folders


@dataclass
class FileSeen:
    path: str  # relative to the root, forward slashes (absolute for a root outside the source's folder)
    size: int
    sha256: str
    kind: str
    generated: bool
    scanned: bool


@dataclass
class Walk:
    files: list[FileSeen] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)
    too_large: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    truncated: bool = False


def walk_and_scan(root: Path, book: NameBook, *, label_prefix: str = "", budget: list[int] | None = None) -> Walk:
    """Scan every text file under ``root`` (a folder or one file); paths are relative to ``root``, after ``label_prefix``."""

    result = Walk()
    budget = budget if budget is not None else [MAX_TOTAL_BYTES]
    for file_path, relative in _files(root):
        if len(result.files) >= MAX_FILES or budget[0] <= 0:
            result.truncated = True
            break
        label = f"{label_prefix}{relative}"
        kind = file_kind(relative)
        if kind is None:
            continue
        generated = is_generated(relative)
        try:
            size = file_path.stat().st_size
        except OSError:
            result.unreadable.append(label)
            continue
        if size > MAX_FILE_BYTES:
            result.too_large.append(label)
            result.files.append(FileSeen(label, size, "", kind, generated, False))
            continue
        try:
            data = file_path.read_bytes()
        except OSError:
            result.unreadable.append(label)
            continue
        budget[0] -= len(data)
        digest = sha256(data)
        text = data.decode("utf-8", "replace")
        if text.startswith("﻿"):
            text = text[1:]
        result.files.append(FileSeen(label, size, digest, kind, generated, True))
        if kind == "workbook":
            continue  # a workbook's tables come from its data sources (workbook_relation), not from its XML text
        result.references.extend(scan_text(text, book, path=label, kind_of_file=kind, generated=generated, digest=digest))
        result.references.extend(file_name_references(label, book, kind_of_file=kind, generated=generated, digest=digest))
    return result


def _files(root: Path) -> Iterator[tuple[Path, str]]:
    if root.is_file():
        yield root, root.name
        return
    for current, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".git"))
        for name in sorted(names):
            path = Path(current) / name
            yield path, path.relative_to(root).as_posix()


__all__ = ["FileSeen", "NameBook", "Reference", "Target", "Walk", "file_kind", "file_name_references", "is_generated", "scan_text",
           "walk_and_scan"]
