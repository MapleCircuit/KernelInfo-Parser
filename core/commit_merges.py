"""core/commit_merges.py - Stored merge lines (`m_commit_merge`, core/API.md §4 row 80).

`m_commit_merge (commit_id, chain, merge_commit_id)` maps every commit of an ingested first-parent line to the
line merge that brought it in, or to itself for a commit of the line (pure algorithm:
`parser/git_ast/merge_lines.py`). The ingest step (`pipeline/git_ingest.py` `_record_merge_line()`) computes
the assignments of a mainline head and stores them here.

Coverage: rows are written line-oldest first, every merge's members before its self row, the head's self row
last, `STORE_CHUNK` rows per transaction. A self row therefore means that the line commit and everything
reachable from it (outside the heads excluded from its rev-list, themselves covered) is stored:
- a merge's members are complete once its self row exists (`merge_members(...)["covered"]`);
- a ref commit with a self row is a covered head (`covered_heads()`), excluded from the next head's rev-list.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from db_engine.errors import MissingTableError
from db_engine.spec import Col, Join

logger = logging.getLogger(__name__)

TABLE = "m_commit_merge"
COLUMNS = ("commit_id", "chain", "merge_commit_id")
STORE_CHUNK = 5000


def line_covered(db: Any, commit_id: int, *, chain: int = 1) -> bool:
    """True when `commit_id` has its self row on `chain` (it lies on a stored line, with its history)."""
    try:
        return bool(db.row_exists(TABLE, {"commit_id": int(commit_id), "chain": int(chain),
                                          "merge_commit_id": int(commit_id)}))
    except MissingTableError:
        return False


def covered_heads(db: Any, network_id: int, *, chain: int = 1) -> dict[str, int]:
    """`{commit hash (hex): commit_id}` of the `m_git_ref` commits of `network_id` that have their self row on
    `chain`: the history reachable from each of them is stored, so a new head's rev-list excludes them."""
    try:
        rows = db.select_rows(
            (TABLE, "cm"),
            ["c.commit_hash", "c.commit_id"],
            {"cm.chain": int(chain), "cm.merge_commit_id": Col("cm.commit_id"), "c.network_id": int(network_id)},
            joins=[
                Join(("m_git_ref", "r"), {"r.commit_id": "cm.commit_id"}),
                Join(("m_commit", "c"), {"c.commit_id": "cm.commit_id"}),
            ],
            distinct=True,
            as_dict=False,
        )
    except MissingTableError:
        return {}
    return {bytes(h).hex(): int(cid) for h, cid in rows}


def store_merge_line(
    db: Any,
    assignments: Mapping[int, int],
    *,
    chain: int = 1,
    chunk: int = STORE_CHUNK,
) -> int:
    """Store `{commit_id: merge_commit_id}` (in `first_parent_merges()` order: line oldest first, each merge's
    members before its self row, the head last) on `chain`. Idempotent (`INSERT IGNORE`); `chunk` rows per
    transaction, so an interrupted run leaves only complete merges marked as covered. Returns the rows offered."""
    rows = [(int(c), int(chain), int(m)) for c, m in assignments.items()]
    step = max(1, int(chunk))
    for start in range(0, len(rows), step):
        part = rows[start:start + step]
        with db.transaction():
            db.insert_rows(TABLE, COLUMNS, part, on_conflict="ignore")
    return len(rows)
