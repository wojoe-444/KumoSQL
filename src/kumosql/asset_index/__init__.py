"""A local-first index of data assets: who writes and reads each table, how fresh it is, who owns it, where a column is
defined and where a name is used, in one SQLite file refreshed on demand.

Sources (:mod:`.ingest`): Dataform and dbt projects, folders of scheduled-job SQL, warehouse job history (query text
hash, destination, referenced tables, project, principal), BI workbook data sources, boundary files and docs folders.
Each edge records its origin (``declared``, ``parsed`` or ``observed``), when it was first and last seen, and a
confidence. When each model's file last changed comes from one ``git log`` walk (date, commit, author name).

Questions (:mod:`.answers`), each about 2 KB and each listing what it could not see: ``writers(table)``,
``readers(table, since)`` with project and principal, ``freshness(table)``, ``owner(table)``, ``where_defined(column)``
and ``references(name)``. The command line is ``python -m kumosql assets``; the agent-facing server
(``python -m kumosql mcp --asset-index FILE``) serves the same answers read-only, with people's identities redacted
by default (:mod:`.principals`). The reference records (:mod:`.references`) carry exact offsets for a rename, which
:mod:`.rename` (``python -m kumosql rename-asset OLD NEW --plan|--apply|--check``) plans, applies and checks.

>>> from kumosql.asset_index import AssetIndex, Asker, ingest      # doctest: +SKIP
>>> index = AssetIndex.open("assets.sqlite")                       # doctest: +SKIP
>>> ingest.ingest_dataform(index, Path("my-project")); ingest.rescan_references(index)   # doctest: +SKIP
>>> Asker(index).readers("sales.orders", since="90d", outside_project=True)              # doctest: +SKIP
"""

from __future__ import annotations

from .answers import Asker, parse_since
from .store import AssetIndex, AssetIndexError, TableName, table_name

__all__ = ["Asker", "AssetIndex", "AssetIndexError", "TableName", "parse_since", "table_name"]
