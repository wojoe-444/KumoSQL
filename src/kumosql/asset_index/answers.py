"""The six questions of the asset index, each one bounded answer (about 2 KB) that lists what it could not see.

``writers(table)``, ``readers(table, since)``, ``freshness(table)``, ``owner(table)``, ``where_defined(column)`` and
``references(name)`` read an index opened read-only and return an :class:`~kumosql.mcp_answers.Answer`, rendered the same
way by the command line (``python -m kumosql assets``) and the agent-facing server (``python -m kumosql mcp``). Every
answer has an ``unknown`` list: job history for a project that was not ingested or not accessible, a history window
that does not reach back far enough, files that were too large to scan, custom SQL that did not parse.

Why a gap is named per project: BigQuery logs a query in the project that *runs* it, not in the project that owns the
table it reads. "Who outside its project read table X" is therefore only as complete as the job history of the other
projects, and the answer names each project it knows of whose history is missing.
"""

from __future__ import annotations

import difflib
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from ..mcp_answers import Answer, ToolError, clip
from . import principals as P
from .references import NameBook, Target, file_name_references, scan_text
from .store import AssetIndex, iso, parse_time, project_of, table_name

#: projects named one by one in a coverage gap; the rest are counted
NAMED_PROJECTS = 4
_SINCE = re.compile(r"^\s*(?P<n>\d+(?:\.\d+)?)\s*(?P<unit>h|d|w|m|y)\s*$", re.I)
_UNITS = {"h": 1 / 24, "d": 1, "w": 7, "m": 30, "y": 365}


def parse_since(text: object, now: datetime) -> datetime | None:
    """``90d``, ``12w``, ``6m``, ``24h``, ``1y`` (before ``now``), or an ISO date or time; ``None`` for no limit."""

    if text in (None, ""):
        return None
    match = _SINCE.match(str(text))
    if match:
        return now - timedelta(days=float(match.group("n")) * _UNITS[match.group("unit").lower()])
    parsed = parse_time(str(text))
    if parsed is None:
        raise ToolError(f"since {clip(text, 40)!r} is not a time", ["Give a duration back from now (90d, 12w, 6m, 24h) or a date (2026-09-01)."])
    return parsed


class Asker:
    """Answers over one index. ``principals`` is how job-history identities are shown (:mod:`.principals`)."""

    def __init__(self, index: AssetIndex, *, principals: str = "show", now: datetime | None = None) -> None:
        self.index = index
        self.mode = principals if principals in P.MODES else "redact"
        self.salt = index.meta("salt")
        self.now = now or datetime.now(timezone.utc)

    # ------------------------------------------------------------- shared

    def need_table(self, text: object) -> str:
        key, close = self.index.resolve(text)
        if key is not None:
            return key
        if not self.index.rows("SELECT 1 FROM assets LIMIT 1"):
            raise ToolError("the asset index is empty", ["Ingest a source first: python -m kumosql assets ingest dataform|dbt|sql-jobs|jobs|workbooks PATH."])
        if close:
            raise ToolError(f"no single table matches {clip(text, 80)!r}", [f"Did you mean {close[0]}? Give the table as dataset.table or the full key."],
                            candidates=close)
        raise ToolError(f"no table named {clip(text, 80)!r} in the asset index", ["Check the spelling, or ingest the source that defines or reads it."])

    def principal(self, principal: str, kind: str) -> str | None:
        return P.shown(principal, kind, mode=self.mode, salt=self.salt)

    def _marks(self, values) -> str:
        return ",".join("?" for _ in values)

    def _history(self) -> dict:
        """What job history the index holds: per project the jobs and their window, declared covers, and unavailable projects."""

        projects = {row["project"].casefold(): {"jobs": row["jobs"], "first": row["first"], "last": row["last"]}
                    for row in self.index.rows("SELECT project, COUNT(*) AS jobs, MIN(created) AS first, MAX(created) AS last FROM jobs GROUP BY project")}
        covers: set[str] = set()
        no_tables = 0
        sources = 0
        for source in self.index.sources():
            if source["kind"] != "job_history" or source["location"].startswith("coverage:"):
                continue
            sources += 1
            covers.update(source["summary"].get("covers", []))
            no_tables += int(source["summary"].get("no_tables", 0))
        unavailable = {row["scope"].split(":", 1)[1]: row["reason"] for row in self.index.rows(
            "SELECT scope, reason FROM gaps WHERE scope LIKE 'project:%' AND what = 'job history'")}
        known = {row[0].casefold() for row in self.index.rows("SELECT DISTINCT project FROM assets WHERE project != ''")}
        known |= {row[0].casefold() for row in self.index.rows("SELECT DISTINCT actor_project FROM edges WHERE actor_project != ''")}
        known |= {row[0].casefold() for row in self.index.rows("SELECT DISTINCT project FROM sources WHERE project != ''")}
        known |= set(projects) | set(unavailable) | covers
        known.discard("")
        return {"projects": projects, "covers": covers, "unavailable": unavailable, "known": known, "sources": sources, "no_tables": no_tables}

    def _coverage(self, answer: Answer, history: dict, *, table_project: str, since: datetime | None, what: str,
                  outside_only: bool = False) -> None:
        """Name what job history could not show for this question (``what``: ``reads`` or ``loads``)."""

        covered = set(history["projects"]) | history["covers"]
        if not history["sources"] and not covered:
            answer.unknown(f"observed {what}", "no job history in the index, so only code is listed; ingest an INFORMATION_SCHEMA.JOBS export "
                           "(python -m kumosql assets ingest jobs FILE)")
            return
        for project, reason in sorted(history["unavailable"].items()):
            if outside_only and project == table_project:
                continue
            answer.unknown(f"job history for project {project}", f"not accessible: {reason}")
        missing = sorted(p for p in history["known"] - covered - set(history["unavailable"]) if not (outside_only and p == table_project))
        if table_project and table_project in missing:
            missing.remove(table_project)
            answer.unknown(f"job history for project {table_project}", f"not ingested: {what} run in {table_project} (the table's own project) are not seen")
        for project in missing[:NAMED_PROJECTS]:
            answer.unknown(f"job history for project {project}", f"not ingested: {what} run in {project} are not seen")
        if len(missing) > NAMED_PROJECTS:
            answer.unknown(f"job history for {len(missing) - NAMED_PROJECTS} more projects", f"not ingested: {', '.join(missing[NAMED_PROJECTS:NAMED_PROJECTS + 6])}")
        if what == "reads":
            answer.unknown("reads run in other projects", "a query is logged in the project that runs it, so a read run from a project whose "
                           "job history is not in the index is not seen")
        windows = [(p, v["first"], v["last"]) for p, v in history["projects"].items() if v["first"] and not (outside_only and p == table_project)]
        if since is not None:
            late = sorted((p, first) for p, first, _ in windows if parse_time(first) and parse_time(first) > since)
            if late:
                project, first = late[0]
                more = f" ({len(late) - 1} more projects start late too)" if len(late) > 1 else ""
                answer.unknown(f"{what} before {first[:10]} in project {project}", f"its job history starts at {first}; earlier {what} are not seen{more}")
        lasts = [parse_time(last) for _, _, last in windows if parse_time(last)]
        if lasts and self.now - max(lasts) > timedelta(days=2):
            answer.unknown(f"{what} after {iso(max(lasts))[:10]}", f"the newest job in the index is from {iso(max(lasts))}; later {what} are not seen "
                           "(export a newer job history and ingest it)")
        if history["no_tables"]:
            answer.unknown("tables of some jobs", f"{history['no_tables']} job(s) had neither referenced tables nor query text that could be read")

    def _source_gaps(self, answer: Answer, keys: list[str], *, limit: int = 3) -> None:
        scopes = [f"table:{k}" for k in keys]
        for row in self.index.gaps(scopes)[:limit]:
            answer.unknown(row["what"], row["reason"])

    def _definitions(self, keys: list[str]) -> list[dict]:
        rows = self.index.rows(
            f"SELECT d.*, s.kind AS source_kind, s.location FROM definitions d JOIN sources s ON s.id = d.source WHERE d.asset IN ({self._marks(keys)}) "
            "ORDER BY d.kind = 'codeowners', d.path", keys)
        return [dict(row) for row in rows]

    def _key_fields(self, answer: Answer, key: str, keys: list[str]) -> None:
        row = self.index.asset(key)
        answer.fields["table"] = row["name"] if row else key
        if len(keys) > 1:
            answer.fields["also_matched"] = keys[1:]

    # ------------------------------------------------------------- writers

    def writers(self, table: object, *, offset: int = 0) -> Answer:
        key = self.need_table(table)
        keys = self.index.aliases(key)
        code = self._code_actors(keys, "writes")
        observed = self.index.rows(
            f"SELECT actor, actor_project, MAX(json_extract(detail, '$.principal_kind')) AS kind, SUM(count) AS jobs, MIN(first_seen) AS first, "
            f"MAX(last_seen) AS last, MIN(confidence) AS confidence, MAX(json_extract(detail, '$.role')) AS role FROM edges "
            f"WHERE asset IN ({self._marks(keys)}) AND relation = 'writes' AND origin = 'observed' GROUP BY actor, actor_project ORDER BY jobs DESC, actor", keys)
        observed_items = self._principal_items(observed, role_note=True)
        definitions = [d for d in self._definitions(keys) if d["kind"] != "codeowners"]
        parts = []
        if code:
            parts.append(f"{len(code)} in code")
        if observed_items:
            parts.append(f"{len(observed_items)} in job history")
        summary = f"{answer_name(self.index, key)} is written by " + (" and ".join(parts) if parts else "nothing the index has seen")
        answer = Answer(summary)
        self._key_fields(answer, key, keys)
        if definitions:
            answer.add_list("defined_in", [_definition_item(d) for d in definitions])
        answer.add_list("code_writers", code[offset:], total=len(code), offset=offset, primary=True)
        answer.add_list("observed_writers", observed_items)
        answer.counts = {"code_writers": len(code), "observed_writers": len(observed_items),
                         "observed_jobs": sum(int(r["jobs"] or 0) for r in observed)}
        history = self._history()
        self._coverage(answer, history, table_project=project_of(key), since=None, what="writes")
        if not definitions and not code:
            answer.unknown("code that builds it", "no ingested project or job folder writes this table (it may be loaded by a tool outside them)")
        self._source_gaps(answer, keys)
        answer.next(f"freshness(table={answer.fields['table']!r}) for when it was last loaded; owner(...) for who answers for it.")
        return answer

    def _code_actors(self, keys: list[str], relation: str, *, outside: str = "") -> list[dict]:
        rows = self.index.rows(
            f"SELECT actor_kind, actor, actor_project, path, origin, confidence, first_seen, last_seen, detail FROM edges "
            f"WHERE asset IN ({self._marks(keys)}) AND relation = ? AND origin != 'observed' ORDER BY actor_kind, actor", [*keys, relation])
        grouped: dict[tuple, dict] = {}
        for row in rows:
            identity = (row["actor_kind"], row["actor"], row["actor_project"])
            item = grouped.setdefault(identity, {"actor": row["actor"], "kind": row["actor_kind"], "project": row["actor_project"] or None,
                                                 "origin": [], "confidence": "low", "path": row["path"] or None, "first_seen": row["first_seen"]})
            if row["origin"] not in item["origin"]:
                item["origin"].append(row["origin"])
            item["confidence"] = _best(item["confidence"], row["confidence"])
            item["first_seen"] = min(item["first_seen"], row["first_seen"])
            detail = json.loads(row["detail"] or "{}")
            for name in ("kind", "via", "statement", "schedule", "disabled", "type"):
                if detail.get(name) and name not in ("kind",):
                    item[name if name != "type" else "exposure_type"] = detail[name]
        items = []
        for item in grouped.values():
            if outside and (item["project"] or "").casefold() == outside:
                continue
            if "declared" in item["origin"] and "parsed" in item["origin"]:
                item["confidence"] = "high"
            item["origin"] = sorted(item["origin"])
            item["seen_since"] = item.pop("first_seen")[:10]  # when this index first read the edge from code
            items.append({k: v for k, v in item.items() if v not in (None, "", [])})
        return items

    def _principal_items(self, rows, *, role_note: bool = False) -> list[dict]:
        items: dict[tuple, dict] = {}
        for row in rows:
            raw = row["actor"] if "actor" in row.keys() else row["principal"]
            shown = self.principal(raw, row["kind"] or "unknown")
            project = row["actor_project"] if "actor_project" in row.keys() else row["project"]
            identity = (raw if self.mode == "hide" else shown, project)
            item = items.setdefault(identity, {"principal": shown, "project": project or None, "jobs": 0, "first": row["first"] or None,
                                               "last": row["last"] or None, "confidence": row["confidence"]})
            item["jobs"] += int(row["jobs"] or 0)
            item["first"] = min(filter(None, [item["first"], row["first"]]), default=None)
            item["last"] = max(filter(None, [item["last"], row["last"]]), default=None)
            if role_note and row["role"] == "define":
                item["defines_view"] = True
        out = sorted(items.values(), key=lambda i: (-i["jobs"], str(i["principal"]), str(i["project"])))
        for item in out:
            if item["principal"] is None:
                item.pop("principal")
        return [{k: v for k, v in item.items() if v is not None} for item in out]

    # ------------------------------------------------------------- readers

    def readers(self, table: object, *, since: object = None, outside_project: bool = False, code: bool = True, offset: int = 0) -> Answer:
        key = self.need_table(table)
        keys = self.index.aliases(key)
        project = project_of(key)
        if outside_project and not project:
            raise ToolError(f"{clip(table, 80)!r} is known only without its project, so readers outside its project cannot be told apart",
                            ["Ingest the source with its project (--project P), or ask without outside_project."])
        start = parse_since(since, self.now)
        params: list = [*keys]
        where = f"r.asset IN ({self._marks(keys)}) AND r.role = 'read' AND j.failed = 0"
        if start is not None:
            where += " AND j.created >= ?"
            params.append(iso(start))
        if outside_project:
            where += " AND lower(j.project) != ?"
            params.append(project)
        rows = self.index.rows(
            f"SELECT j.principal, j.principal_kind AS kind, j.project, COUNT(DISTINCT j.job_key) AS jobs, MIN(j.created) AS first, MAX(j.created) AS last, "
            f"CASE WHEN MIN(CASE j.refs_from WHEN 'job' THEN 1 ELSE 0 END) = 1 THEN 'high' ELSE 'medium' END AS confidence "
            f"FROM job_refs r JOIN jobs j ON j.job_key = r.job_key WHERE {where} GROUP BY j.principal, j.project ORDER BY jobs DESC", params)
        untimed = 0
        if start is not None:
            untimed = self.index.rows(
                f"SELECT COUNT(DISTINCT j.job_key) FROM job_refs r JOIN jobs j ON j.job_key = r.job_key WHERE r.asset IN ({self._marks(keys)}) "
                "AND r.role = 'read' AND j.created IS NULL", keys)[0][0]
        observed = self._principal_items(rows)
        by_project: dict[str, dict] = defaultdict(lambda: {"readers": 0, "jobs": 0})
        for item in observed:
            entry = by_project[item.get("project") or "(unknown)"]
            entry["readers"] += 1
            entry["jobs"] += item["jobs"]
        code_items = self._code_actors(keys, "reads", outside=project if outside_project else "") if code else []
        unknown_project = [i for i in code_items if not i.get("project")] if outside_project else []
        jobs = sum(item["jobs"] for item in observed)
        window = f" since {iso(start)[:10]}" if start else ""
        scope = f" outside {project}" if outside_project else ""
        history = self._history()
        parts = []
        if not history["sources"]:
            parts.append("no job history in the index, so who ran queries on it is unknown")
        elif self.mode == "hide":
            parts.append(f"read{window} from {len(by_project)} project(s){scope} in job history ({jobs} jobs)")
        else:
            parts.append(f"read{window} by {len(observed)} principal(s) in {len(by_project)} project(s){scope} in job history ({jobs} jobs)")
        if code:
            parts.append(f"{len(code_items)} reader(s) in code{scope}")
        answer = Answer(f"{answer_name(self.index, key)}: " + "; ".join(parts))
        self._key_fields(answer, key, keys)
        if start is not None:
            answer.fields["since"] = iso(start)
        if outside_project:
            answer.fields["outside_project"] = project
        answer.fields["principals"] = self.mode
        if self.mode != "hide":
            answer.add_list("readers", observed[offset:], total=len(observed), offset=offset, primary=True)
        answer.add_list("by_project", [{"project": p, **v} for p, v in sorted(by_project.items(), key=lambda kv: -kv[1]["jobs"])],
                        primary=self.mode == "hide")
        answer.add_list("code_readers", code_items)
        answer.counts = {"observed_readers": len(observed), "observed_jobs": jobs, "projects": len(by_project), "code_readers": len(code_items)}
        self._coverage(answer, history, table_project=project, since=start, what="reads", outside_only=outside_project)
        if untimed:
            answer.unknown("jobs without a time", f"{untimed} job(s) that read it carry no creation time, so whether they fall in the window is unknown")
        if unknown_project:
            answer.unknown("project of some code readers", f"{len(unknown_project)} reader(s) in code (workbooks without a billing project) run in an "
                           "unknown project; they are listed, though they may run inside it")
        self._source_gaps(answer, keys)
        answer.next(f"writers(table={answer.fields['table']!r}) for what builds it; references(name=...) for where it is named in code and docs.")
        return answer

    # ------------------------------------------------------------- freshness

    def freshness(self, table: object) -> Answer:
        key = self.need_table(table)
        keys = self.index.aliases(key)
        definitions = self._definitions(keys)
        if any(d["kind"] == "view" for d in definitions):
            return self._view_freshness(key, keys)
        loads = self.index.rows(
            f"SELECT j.job_key, COALESCE(j.ended, j.created) AS at, j.principal, j.principal_kind AS kind, j.project, j.statement_type, j.job_type, j.failed "
            f"FROM job_refs r JOIN jobs j ON j.job_key = r.job_key WHERE r.asset IN ({self._marks(keys)}) AND r.role = 'write' "
            "ORDER BY at DESC", keys)
        good = [row for row in loads if not row["failed"] and row["at"]]
        failed = [row for row in loads if row["failed"]]
        history = self._history()
        if not good:
            answer = Answer(f"no load of {answer_name(self.index, key)} was seen in job history" + (f" ({len(failed)} failed attempts)" if failed else ""))
            self._key_fields(answer, key, keys)
            answer.counts = {"loads": 0, "failed_loads": len(failed)}
            self._coverage(answer, history, table_project=project_of(key), since=None, what="loads")
            answer.unknown("freshness", "only observed loads are counted: a table loaded by streaming inserts, a transfer service or a project whose job "
                           "history is not ingested shows no load here")
            answer.next(f"writers(table={answer.fields['table']!r}) for what is meant to build it.")
            return answer
        times = sorted(parse_time(row["at"]) for row in good)
        last = times[-1]
        recent = times[-51:]
        gaps_hours = [(b - a).total_seconds() / 3600 for a, b in zip(recent, recent[1:]) if b > a]
        typical = round(median(gaps_hours), 1) if len(gaps_hours) >= 2 else None
        newest = max((parse_time(v["last"]) for v in history["projects"].values() if v["last"]), default=None)
        age = round((self.now - last).total_seconds() / 3600, 1)
        if typical is None:
            status = "unknown"
            why = "fewer than three loads were seen, so no schedule can be told"
        elif newest is not None and (newest - last).total_seconds() / 3600 > 2 * typical:
            status, why = "late", f"job history runs to {iso(newest)} and shows no load in more than twice the typical {typical} h"
        elif age > 2 * typical:
            status, why = "unknown", f"no load in {age} h, but job history ends at {iso(newest) if newest else 'an unknown time'}; later loads are not seen"
        else:
            status, why = "on_schedule", f"last load {age} h ago, typical interval {typical} h"
        failed_after = [row for row in failed if row["at"] and parse_time(row["at"]) > last]
        if failed_after:
            status, why = "failing", f"{len(failed_after)} load attempt(s) after the last good one failed, the newest at {failed_after[0]['at']}"
        by: dict[tuple, dict] = {}
        for row in good:
            shown = self.principal(row["principal"], row["kind"])
            item = by.setdefault((shown, row["project"]), {"principal": shown, "project": row["project"] or None, "loads": 0, "last": row["at"]})
            item["loads"] += 1
        answer = Answer(f"{answer_name(self.index, key)} was last loaded {iso(last)} ({age} h ago); {status.replace('_', ' ')}: {why}")
        self._key_fields(answer, key, keys)
        answer.fields.update({"last_load": iso(last), "age_hours": age, "status": status, "typical_interval_hours": typical})
        if failed:
            answer.fields["last_failed_attempt"] = failed[0]["at"]
        answer.counts = {"loads": len(good), "failed_loads": len(failed), "first_load": iso(times[0])}
        statements = defaultdict(int)
        for row in good:
            statements[row["statement_type"] or row["job_type"] or "unknown"] += 1
        answer.fields["statements"] = dict(sorted(statements.items(), key=lambda kv: -kv[1]))
        answer.add_list("loaded_by", [{k: v for k, v in i.items() if v is not None} for i in sorted(by.values(), key=lambda i: -i["loads"])])
        self._coverage(answer, history, table_project=project_of(key), since=None, what="loads")
        answer.unknown("other ways in", "streaming inserts, transfer services and loads run in projects whose job history is not ingested do not appear")
        answer.next(f"readers(table={answer.fields['table']!r}, since='30d') for who used it since.")
        return answer

    def _view_freshness(self, key: str, keys: list[str]) -> Answer:
        inputs = self.index.rows(
            f"SELECT DISTINCT e2.asset FROM edges e2 WHERE e2.relation = 'reads' AND e2.origin != 'observed' AND e2.actor IN "
            f"(SELECT actor FROM edges WHERE relation = 'writes' AND origin != 'observed' AND asset IN ({self._marks(keys)}))", keys)
        items = []
        for row in inputs:
            last = self.index.rows("SELECT MAX(COALESCE(j.ended, j.created)) FROM job_refs r JOIN jobs j ON j.job_key = r.job_key "
                                   "WHERE r.asset = ? AND r.role = 'write' AND j.failed = 0", (row["asset"],))[0][0]
            items.append({"table": answer_name(self.index, row["asset"]), "last_load": last})
        items.sort(key=lambda i: (i["last_load"] is None, i["last_load"] or ""))
        oldest = next((i for i in items if i["last_load"]), None)
        answer = Answer(f"{answer_name(self.index, key)} is a view: it stores no rows, so it is as fresh as the tables it reads"
                        + (f"; the stalest seen was loaded {oldest['last_load']}" if oldest else ""))
        self._key_fields(answer, key, keys)
        answer.add_list("inputs", items, primary=True)
        missing = [i["table"] for i in items if not i["last_load"]]
        if missing:
            answer.unknown("loads of some inputs", f"{len(missing)} input(s) show no load in job history, e.g. {missing[0]}")
        self._coverage(answer, self._history(), table_project=project_of(key), since=None, what="loads")
        answer.next("freshness(table=...) on an input for its schedule.")
        return answer

    # ------------------------------------------------------------- owner

    def owner(self, table: object) -> Answer:
        key = self.need_table(table)
        keys = self.index.aliases(key)
        definitions = self._definitions(keys)
        owners = []
        for d in definitions:
            if d["owner"]:
                owners.append({"owner": d["owner"], "origin": "declared", "via": d["owner_origin"] or d["kind"], "path": d["path"] or None,
                               "confidence": "high" if d["kind"] != "codeowners" else "medium"})
        writers = self.index.rows(
            f"SELECT actor, actor_project, MAX(json_extract(detail, '$.principal_kind')) AS kind, SUM(count) AS jobs, MAX(last_seen) AS last FROM edges "
            f"WHERE asset IN ({self._marks(keys)}) AND relation = 'writes' AND origin = 'observed' GROUP BY actor, actor_project ORDER BY jobs DESC LIMIT 3", keys)
        for row in writers:
            shown = self.principal(row["actor"], row["kind"] or "unknown")
            if shown is None:
                continue
            owners.append({"owner": shown, "origin": "observed", "via": f"wrote it in {row['jobs']} job(s), last {row['last'] or 'at an unknown time'}",
                           "project": row["actor_project"] or None, "confidence": "low"})
        changed = sorted((d for d in definitions if d.get("last_author") and d["kind"] != "codeowners"), key=lambda d: d.get("last_changed") or "", reverse=True)
        for d in changed[:2]:
            owners.append({"owner": d["last_author"], "origin": "git", "via": f"last changed {d['path']} on {(d['last_changed'] or '')[:10]} ({d['last_commit']})",
                           "confidence": "low"})
        declared = [o for o in owners if o["origin"] == "declared"]
        if declared:
            summary = f"{answer_name(self.index, key)} is owned by {declared[0]['owner']} (declared: {declared[0]['via']})"
        elif owners:
            summary = f"{answer_name(self.index, key)} has no declared owner; the closest signal is {owners[0]['owner']} ({owners[0]['origin']}: {owners[0]['via']})"
        else:
            summary = f"no owner of {answer_name(self.index, key)} is known"
        answer = Answer(summary)
        self._key_fields(answer, key, keys)
        answer.add_list("owners", [{k: v for k, v in o.items() if v is not None} for o in owners], primary=True)
        if not declared:
            answer.unknown("declared owner", "nothing declares one: no dbt meta.owner or group, no owner/team label in a SQLX config, no job manifest "
                           "owner and no CODEOWNERS line covers its file")
        if not definitions:
            answer.unknown("defining file", "no ingested code defines this table, so neither CODEOWNERS nor git history can be consulted")
        answer.next(f"writers(table={answer.fields['table']!r}) for the code and jobs that build it.")
        return answer

    # ------------------------------------------------------------- where_defined

    def where_defined(self, column: object, *, table: object = None, offset: int = 0) -> Answer:
        text = str(column or "").strip().strip("`")
        if not text:
            raise ToolError("missing column", ["Pass column: a column name, or table.column."])
        keys: list[str] | None = None
        if table:
            keys = self.index.aliases(self.need_table(table))
        elif "." in text:
            head, _, tail = text.rpartition(".")
            found, _ = self.index.resolve(head)
            if found is not None:
                keys, text = self.index.aliases(found), tail
        params: list = [text.casefold()]
        where = "c.column_folded = ?"
        if keys:
            where += f" AND c.asset IN ({self._marks(keys)})"
            params += keys
        rows = [dict(r) for r in self.index.rows(f"SELECT c.*, a.name AS table_name_spelled FROM columns c JOIN assets a ON a.key = c.asset WHERE {where} "
                                                  "ORDER BY c.asset, c.origin", params)]
        if not rows:
            names = [r[0] for r in self.index.rows("SELECT DISTINCT column_name FROM columns")]
            close = difflib.get_close_matches(text, names, n=5, cutoff=0.7)
            raise ToolError(f"no table in the index has a column named {clip(text, 60)!r}",
                            [f"Did you mean {close[0]}?" if close else "Column lists come from ingested projects (model outputs, declared schemas and docs)."],
                            **({"candidates": close} if close else {}))
        computed, passed, declared, unknown_role = [], [], [], []
        for row in rows:
            item = {"table": row["table_name_spelled"], "path": row["path"] or None}
            if row["origin"] == "declared":
                item.update({k: v for k, v in (("type", row["data_type"]), ("description", clip(row["description"], 120) if row["description"] else "")) if v})
                declared.append(item)
            elif row["role"] in ("computed", "renamed"):
                sources = json.loads(row["from_columns"] or "[]")
                item.update({"how": row["role"], **({"from": sources} if sources else {})})
                computed.append(item)
            elif row["role"] == "passthrough":
                item["from"] = json.loads(row["from_columns"] or "[]")
                passed.append(item)
            else:
                unknown_role.append(item)
        clean = lambda items: [{k: v for k, v in i.items() if v not in (None, "", [])} for i in items]  # noqa: E731
        answer = Answer(f"{text}: computed in {len(computed)} table(s), declared in {len(declared)}, passed through by {len(passed)}"
                        + (f", {len(unknown_role)} not traced" if unknown_role else ""))
        answer.fields["column"] = rows[0]["column_name"]
        answer.add_list("computed_in", clean(computed)[offset:], total=len(computed), offset=offset, primary=True)
        answer.add_list("declared_in", clean(declared))
        answer.add_list("passed_through", clean(passed))
        answer.add_list("not_traced", clean(unknown_role))
        answer.counts = {"tables": len({r["asset"] for r in rows})}
        if unknown_role:
            answer.unknown("how some tables build it", f"{len(unknown_role)} table(s) output the column but its lineage could not be traced")
        observed_only = self.index.rows("SELECT COUNT(*) FROM assets a WHERE NOT EXISTS (SELECT 1 FROM columns c WHERE c.asset = a.key)")[0][0]
        if observed_only:
            answer.unknown("columns of other tables", f"{observed_only} known table(s) have no column list (seen only in job history, workbooks or as "
                           "undeclared sources), so they may carry this column too")
        answer.next("trace_column(table=..., column=...) on the agent server follows a computed column to its sources.")
        return answer

    # ------------------------------------------------------------- references

    def references(self, name: object, *, kind: str | None = None, generated: bool = True, exact: bool = False, offset: int = 0) -> Answer:
        text = str(name or "").strip().strip("`")
        if not text:
            raise ToolError("missing name", ["Pass name: a table as table, dataset.table or project.dataset.table."])
        key, close = self.index.resolve(text)
        scanned_now = False
        if key is None and self.index.ending_with(text):
            raise ToolError(f"no single table matches {clip(text, 80)!r}", [f"Did you mean {close[0]}? Give the table as dataset.table or the full key."],
                            candidates=close)
        if key is None:
            records, problems = self._scan_now(text)
            scanned_now = True
            keys = [text.casefold()]
        else:
            keys = self.index.aliases(key)
            records = [dict(r) for r in self.index.rows(
                f"SELECT r.*, s.location FROM refs r JOIN sources s ON s.id = r.source WHERE r.asset IN ({self._marks(keys)}) "
                "ORDER BY r.generated, r.source, r.path, r.line, r.col", keys)]
            problems = []
        if kind:
            records = [r for r in records if r["kind"] == kind]
        if not generated:
            records = [r for r in records if not r["generated"]]
        locations: dict[str, int] = {}
        items = []
        for record in records:
            number = locations.setdefault(record["location"], len(locations) + 1)
            item = {"s": number, "path": record["path"], "line": record["line"], "col": record["col"], "kind": record["kind"],
                    "text": clip(record["text"], 120)}
            if record["generated"]:
                item["generated"] = True
            if record.get("ambiguity", 1) > 1:
                item["ambiguity"] = record["ambiguity"]
            if exact:
                item.update({"offset": record["offset"], "length": record["length"],
                             "parts": json.loads(record["parts"]) if isinstance(record["parts"], str) else record["parts"],
                             "file_sha256": record["file_sha256"], "form": record["form"]})
            items.append(item)
        by_kind: dict[str, int] = defaultdict(int)
        for record in records:
            by_kind[record["kind"]] += 1
        files = {(r["location"], r["path"]) for r in records}
        label = answer_name(self.index, key) if key else text
        answer = Answer(f"{label} is named {len(records)} time(s) in {len(files)} file(s)"
                        + (f": {', '.join(f'{n} {k}' for k, n in sorted(by_kind.items(), key=lambda kv: -kv[1]))}" if records else "")
                        + (" (scanned now: the name is not a table the index knows)" if scanned_now else ""))
        if key:
            self._key_fields(answer, key, keys)
        else:
            answer.fields["name"] = text
            if close:
                answer.fields["close_tables"] = close[:3]
        answer.fields["roots"] = {str(n): loc for loc, n in locations.items()}
        answer.counts = {"references": len(records), "files": len(files), "generated": sum(1 for r in records if r["generated"]),
                         "by_kind": dict(by_kind)}
        answer.add_list("references", items[offset:], total=len(items), offset=offset, primary=True)
        for problem in problems:
            answer.unknown(*problem)
        gap_rows = self.index.rows(
            "SELECT * FROM gaps WHERE what = 'references' "
            "ORDER BY CASE WHEN scope = 'source' THEN 0 WHEN scope LIKE 'source:%' THEN 1 ELSE 2 END, scope"
        )
        for row in gap_rows[:3]:
            answer.unknown(f"references in {row['scope']}", row["reason"])
        if len(gap_rows) > 3:
            answer.unknown("more reference gaps", f"{len(gap_rows) - 3} more reference gap(s) in the index were omitted")
        scanned = self.index.rows("SELECT COUNT(*) FROM files WHERE scanned = 1")[0][0]
        answer.unknown("files outside the ingested folders", f"only the {scanned} text file(s) under the ingested projects and docs folders are searched; "
                       "BI workbooks are read for their data sources only")
        answer.next("exact=true adds each reference's character offsets, name parts and file hash (what a rename needs); "
                    "kind=framework_ref (or qualified_name, yaml_name, markdown_link, ...) narrows the list.")
        answer.next("To rename the table everywhere: python -m kumosql rename-asset OLD NEW --plan (then --apply and --check).")
        return answer

    def _scan_now(self, text: str) -> tuple[list[dict], list[tuple[str, str]]]:
        name = table_name(text)
        if name is None:
            raise ToolError(f"{clip(text, 80)!r} is not a table name", ["Give it as table, dataset.table or project.dataset.table."])
        target = Target(name.key, tuple(part.casefold() for part in name.parts), frozenset({name.table.casefold()}))
        book = NameBook([target])
        records, problems, budget = [], [], 50_000_000
        for row in self.index.rows("SELECT f.*, s.location FROM files f JOIN sources s ON s.id = f.source WHERE f.scanned = 1 ORDER BY f.source, f.path"):
            path = Path(row["location"])
            file = Path(row["path"]) if Path(row["path"]).is_absolute() else (path if path.is_dir() else path.parent) / row["path"]
            try:
                data = file.read_bytes()
            except OSError:
                continue
            budget -= len(data)
            if budget < 0:
                problems.append(("later files", "the search stopped after 50 MB of files"))
                break
            content = data.decode("utf-8", "replace").lstrip("﻿")
            found = scan_text(content, book, path=row["path"], kind_of_file=row["file_kind"], generated=bool(row["generated"]), digest=row["sha256"])
            found += file_name_references(row["path"], book, kind_of_file=row["file_kind"], generated=bool(row["generated"]), digest=row["sha256"])
            for ref in found:
                records.append({**ref.to_json(), "location": row["location"]})
        return records, problems


def _best(a: str, b: str) -> str:
    order = {"low": 0, "medium": 1, "high": 2}
    return a if order.get(a, 0) >= order.get(b, 0) else b


def answer_name(index: AssetIndex, key: str) -> str:
    row = index.asset(key)
    return row["name"] if row else key


def _definition_item(d: dict) -> dict:
    item = {"path": d["path"] or None, "kind": d["kind"], "model": d["model"] or None, "source": d["source_kind"]}
    if d.get("last_changed"):
        item["last_changed"] = f"{d['last_changed'][:10]} {d['last_commit'] or ''} {d['last_author'] or ''}".strip()
    return {k: v for k, v in item.items() if v is not None}


__all__ = ["Asker", "parse_since"]
