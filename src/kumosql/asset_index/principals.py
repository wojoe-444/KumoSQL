"""Who ran a job: how a warehouse principal is stored in the index and how much of it an answer shows.

Job history names the person or service account behind every job. :mod:`kumosql.observed_usage` hashes those names away
because its facts may travel (into reports, into an agent's context). The asset index answers a different question,
"who read this table?", for the person who exported the job history and keeps the index on their own machine, so it
separates two decisions:

**Storage** (chosen once, when the index file is created):

``raw`` (default)
    The principal as the export spells it (``ana@example.com``, ``etl@proj.iam.gserviceaccount.com``). The index file then
    holds the same identities as the export it was built from, and should be kept like that export.
``hashed`` (``--hash-principals``)
    Only ``sha256:`` plus a salted digest is stored, so the file can be shared without the names in it. No answer can
    show a name the file does not hold; ``show`` then shows the pseudonym.

**Exposure** (chosen per answer):

``show`` (the local command line's default)
    The stored principal.
``redact`` (the agent-facing server's default)
    Service accounts are shown in full: they name jobs and pipelines, not people, and are what "which job reads this?"
    needs. A person becomes ``user:<8 hex>`` plus the domain of their address (``user:3f2a9c1d@example.com``): stable within
    one index, so an agent can tell that the same person read two tables, but not who it is. The pseudonym is a salted
    hash whose salt lives only in the index file.
``hide``
    No principal at all; answers count readers by project only.

The agent-facing server starts in ``redact`` and an operator can choose ``--principals show`` or ``hide``; a tool argument
can make an answer stricter (``hide``) but never looser than the server's setting. Git authors (``last_changed``) are
names from the repository's own history, which anyone with the repository can read; they are shown by name, never with an
e-mail address, in every mode.
"""

from __future__ import annotations

import hashlib

MODES = ("show", "redact", "hide")
_STRICTNESS = {"show": 0, "redact": 1, "hide": 2}


def kind(principal: str) -> str:
    """``service_account``, ``user``, ``group`` or ``unknown`` for a principal as job history spells it."""

    text = principal.strip().casefold()
    if not text or text.startswith("sha256:"):
        return "unknown"
    if text.startswith("group:"):
        return "group"
    if text.startswith("serviceaccount:") or text.endswith("gserviceaccount.com"):
        return "service_account"
    if "@" in text:
        return "user"
    return "unknown"


def normalise(principal: object) -> str:
    """The principal without a ``user:`` / ``serviceAccount:`` prefix (``principal_subject`` spells it with one)."""

    text = str(principal or "").strip()
    lowered = text.casefold()
    for prefix in ("serviceaccount:", "user:", "group:"):
        if lowered.startswith(prefix):
            return text[len(prefix):]
    return text


def stored(principal: str, *, storage: str, salt: str) -> str:
    """What the index keeps for ``principal`` under ``storage`` (``raw`` or ``hashed``)."""

    if not principal or storage != "hashed":
        return principal
    digest = hashlib.sha256(f"{salt}\0{principal.casefold()}".encode("utf-8")).hexdigest()
    return f"sha256:{digest[:32]}"


def stricter(server_mode: str, asked: str | None) -> str:
    """The mode an answer uses: the server's, or a stricter one an argument asked for (never a looser one)."""

    if asked is None or asked not in _STRICTNESS:
        return server_mode
    return asked if _STRICTNESS[asked] >= _STRICTNESS[server_mode] else server_mode


def shown(principal: str, principal_kind: str, *, mode: str, salt: str) -> str | None:
    """How an answer names ``principal`` under ``mode``; ``None`` under ``hide``."""

    if mode == "hide":
        return None
    if not principal:
        return "(no principal recorded)"
    if principal.startswith("sha256:"):  # stored hashed: the pseudonym is all there is, in every mode
        return ("serviceAccount:" if principal_kind == "service_account" else "user:") + principal[7:15]
    if mode == "show" or principal_kind == "service_account":
        return principal
    digest = hashlib.sha256(f"{salt}\0shown\0{principal.casefold()}".encode("utf-8")).hexdigest()[:8]
    domain = principal.rpartition("@")[2] if "@" in principal else ""
    return f"user:{digest}@{domain}" if domain else f"user:{digest}"


__all__ = ["MODES", "kind", "normalise", "shown", "stored", "stricter"]
