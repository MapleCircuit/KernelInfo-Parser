"""webapp/backend/services/merge_links_service.py - Merge <-> member commit links (webapp/API.md section 2.22).

Two questions, mainline (chain 1) only:
- `merged_by(sha)`: which merge of the mainline first-parent line brought a commit in ("merged"), or is the
  commit on the line itself ("direct"), not on it ("unmerged"), or could not be told ("unknown")?
- `merge_members(sha)`: the commits a merge brought in, paged `committer_date DESC, commit_hash ASC`.

The database answers first (`m_commit_merge`, core/API.md section 4 row 80, through the `merges_for_commits` /
`merge_members` / `merge_member_counts` intents, read-only, section 2.5). A commit or merge the table does not cover
is answered from git (`source: "git"`): members by `GitService.get_merged_commits()` (same order), merged-by by
`git rev-list --parents T ^C^@` and the pure first-parent attribution of `parser/git_ast/merge_lines.py`, where T is
the first mainline tag containing the commit (release index, else `git describe --contains`) or the mainline head.
That rev-list is bounded (`GIT_TIMEOUT_S`, `RANGE_CAP` commits: `skipped: "range_too_large"`). Git answers are
cached per repository and dropped when the refs or the parsed versions change.
"""
from __future__ import annotations

import logging
import subprocess
import time
from typing import Any

from fastapi import HTTPException

from db_engine.spec import Join
from parser.git_ast.merge_lines import (
    CHAIN_MAINLINE,
    chain_for_ref,
    first_parent_merges,
    rev_list_parents,
)
from webapp.backend.config import RepoScopedCache, get_repo_dir, is_feature_enabled
from webapp.backend.database.helpers import get_active_network_id, safe_decode
from webapp.backend.database.pool import get_reader
from webapp.backend.services.git_service import (
    COMMIT_BODY_MAX_BYTES,
    MERGED_COMMITS_BODY_MAX_TOTAL_BYTES,
    GitService,
    apply_body_caps,
    format_commit_hash,
)
from webapp.backend.services.sync_service import register_refs_changed

logger = logging.getLogger(__name__)

RANGE_CAP = 200_000
GIT_TIMEOUT_S = 10.0
# Members of the merge just computed whose answer is cached with it (the next commits a reader opens)
SIBLING_FILL = 2000
MAX_PAGE = 200
STATES = ("merged", "direct", "unmerged", "unknown")
_RELATIONS = {4: "pull", 5: "pr_tracker_bot"}

# full sha -> git merged-by answer (without pull_mail); unmerged / range answers change when refs move
_MERGED_BY_CACHE: dict[str, dict[str, Any]] = RepoScopedCache(maxsize=4096)
_git = GitService()


def clear_caches() -> None:
    """The refs or the parsed versions changed: git answers may be stale."""
    _MERGED_BY_CACHE.clear()


register_refs_changed(clear_caches)


def _hex(h: Any) -> str:
    return h.hex() if isinstance(h, (bytes, bytearray)) else safe_decode(h)


def _is_full_sha(value: str) -> bool:
    return len(value) == 40 and all(c in "0123456789abcdef" for c in value)


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(get_repo_dir()), *args], capture_output=True, text=True,
                          errors="replace", check=False, timeout=max(0.5, timeout))


def resolve(rev: str) -> str:
    """Full SHA of a commit hash or prefix (4-64 hex, validated by the router); 404 when Git does not know it."""
    clean = str(rev or "").strip().lower()
    if not clean or any(c not in "0123456789abcdef" for c in clean) or not 4 <= len(clean) <= 64:
        raise HTTPException(status_code=400, detail="Commit hash must be 4-64 hexadecimal characters.")
    from webapp.backend.services import release_service
    full = release_service.resolve_sha(clean)
    if not full:
        raise HTTPException(status_code=404, detail=f"Unknown commit: {rev}")
    return full


def _commit_ids(reader: Any, network_id: int | None, shas: list[str]) -> dict[str, int]:
    """`{sha: commit_id}` of the full SHAs ingested for the active network."""
    if network_id is None or not shas:
        return {}
    rows = reader.select_rows("m_commit", ["commit_id", "commit_hash"],
                              {"network_id": network_id, "commit_hash": [bytes.fromhex(s) for s in shas]}, as_dict=True)
    return {_hex(r["commit_hash"]): int(r["commit_id"]) for r in rows}


# ---------------------------------------------------------------------------------------------------- merged by
def _db_merged_by(shas: list[str]) -> dict[str, dict[str, Any]]:
    """Database answers (`m_commit_merge`) of the covered commits among `shas`."""
    out: dict[str, dict[str, Any]] = {}
    try:
        with get_reader() as reader:
            ids = _commit_ids(reader, get_active_network_id(reader), shas)
            if not ids:
                return {}
            hits = reader.merges_for_commits(list(ids.values()), chain=CHAIN_MAINLINE)
            merge_ids = sorted({h["merge_commit_id"] for h in hits.values() if not h["direct"]})
            counts = reader.merge_member_counts(merge_ids, chain=CHAIN_MAINLINE) if merge_ids else {}
    except Exception as exc:  # noqa: BLE001 - no database: git answers
        logger.debug("merged_by database read failed: %s", exc)
        return {}
    for sha, cid in ids.items():
        hit = hits.get(cid)
        if not hit:
            continue
        entry: dict[str, Any] = {"commit_hash": sha, "state": "direct" if hit["direct"] else "merged", "merge": None,
                                 "source": "db"}
        if not hit["direct"]:
            entry["merge"] = {"commit_hash": _hex(hit["merge_hash"]), "subject": hit["subject"],
                              "committer_date": hit["committer_date"],
                              "members_total": counts.get(hit["merge_commit_id"])}
        out[sha] = entry
    return out


def _first_mainline_tag(sha: str, budget: float) -> str | None:
    """First mainline tag (release or -rc) containing `sha`: the release answers (`m_commit_release`, else the
    release index when current, section 2.17), else `git describe --contains`."""
    from webapp.backend.services import release_service
    try:
        tag = (release_service.release_lookup([sha]).get(sha) or {}).get("mainline")
    except Exception as exc:  # noqa: BLE001 - release answers unavailable
        logger.debug("release_lookup(%s) failed: %s", sha[:12], exc)
        tag = None
    if tag and chain_for_ref(tag) == CHAIN_MAINLINE:
        return tag
    if budget <= 0.5:
        return None
    try:
        proc = _run(["describe", "--contains", "--match", "v[0-9]*", sha], timeout=min(budget, 5.0))
    except (OSError, subprocess.SubprocessError):
        return None
    tag = release_service.parse_describe(proc.stdout.strip()) if proc.returncode == 0 else None
    return tag if tag and chain_for_ref(tag) == CHAIN_MAINLINE else None


def _parents(sha: str) -> list[str] | None:
    proc = _run(["rev-list", "--parents", "-n1", sha], timeout=5)
    toks = proc.stdout.split() if proc.returncode == 0 else []
    return [t.lower() for t in toks[1:]] if toks else None


def _commit_meta(sha: str) -> dict[str, Any]:
    proc = _run(["log", "-1", "--format=%ct%x1f%s", sha], timeout=5)
    ct, _, subject = proc.stdout.strip().partition("\x1f") if proc.returncode == 0 else ("", "", "")
    return {"subject": subject, "committer_date": int(ct) if ct.isdigit() else 0}


def merge_members_total(sha: str, parents: list[str] | None = None) -> int | None:
    """Number of commits merge `sha` brought in (`git rev-list sha^1..sha`, the merge excluded), from Git; None
    for a non-merge or on a git failure."""
    parents = parents if parents is not None else _parents(sha)
    if not parents or len(parents) < 2:
        return None
    try:
        return len(_git.merge_member_order(sha, parents))
    except Exception as exc:  # noqa: BLE001
        logger.debug("merge member count of %s failed: %s", sha[:12], exc)
        return None


def _git_merged_by(sha: str) -> dict[str, Any]:
    """Git answer for one full SHA (cached; siblings of the merge found are cached with it)."""
    cached = _MERGED_BY_CACHE.get(sha)
    if cached is not None:
        return dict(cached)
    from webapp.backend.services import release_service
    start = time.monotonic()
    out: dict[str, Any] = {"commit_hash": sha, "state": "unknown", "merge": None, "source": "git", "tip": None}

    def remaining() -> float:
        return GIT_TIMEOUT_S - (time.monotonic() - start)

    branch = release_service.latest_branch()
    head = release_service.resolve_sha(branch) if branch else None
    if not head:
        out["skipped"] = "no_mainline_head"
        return out
    try:
        anc = _run(["merge-base", "--is-ancestor", sha, head], timeout=remaining())
    except (OSError, subprocess.SubprocessError):
        out["skipped"] = "timeout"
        return out
    if anc.returncode == 1:
        out.update(state="unmerged", tip=branch)
        _MERGED_BY_CACHE[sha] = dict(out)
        return out
    if anc.returncode != 0:
        out["skipped"] = "git_error"
        return out
    tag = _first_mainline_tag(sha, remaining() - 2.0)
    tip_sha = release_service.tag_commits().get(tag) if tag else None
    if not tip_sha:
        tag, tip_sha = None, head
    out["tip"] = tag or branch
    parents = _parents(sha)
    if parents is None:
        out["skipped"] = "git_error"
        return out
    try:
        pmap = rev_list_parents(str(get_repo_dir()), tip_sha, parents, timeout=max(0.5, remaining()),
                                max_count=RANGE_CAP + 1)
    except subprocess.TimeoutExpired:
        out["skipped"] = "timeout"
        return out
    except (RuntimeError, OSError) as exc:
        logger.debug("rev-list for merged_by(%s) failed: %s", sha[:12], exc)
        out["skipped"] = "git_error"
        return out
    out["range_commits"] = len(pmap)
    if len(pmap) > RANGE_CAP:
        out["skipped"] = "range_too_large"
        out["range_commits"] = RANGE_CAP
        _MERGED_BY_CACHE[sha] = dict(out)
        return out
    owner = first_parent_merges(pmap, tip_sha)
    merge = owner.get(sha)
    if merge is None:
        out["state"] = "unmerged"
    elif merge == sha:
        out["state"] = "direct"
    else:
        mparents = pmap.get(merge) or []
        out["state"] = "merged"
        out["merge"] = {"commit_hash": merge, **_commit_meta(merge), "members_total": merge_members_total(merge, mparents)}
    _MERGED_BY_CACHE[sha] = dict(out)
    if out["state"] == "merged":
        filled = 0
        for member, m in owner.items():
            if m != merge or member in (sha, merge):
                continue
            if filled >= SIBLING_FILL:
                break
            _MERGED_BY_CACHE[member] = {**out, "commit_hash": member, "range_commits": None}
            filled += 1
        _MERGED_BY_CACHE[merge] = {**out, "commit_hash": merge, "state": "direct", "merge": None, "range_commits": None}
    return out


def pull_mail(merge_hash: str) -> dict[str, Any] | None:
    """The [GIT PULL] / pr-tracker-bot mail of a merge: `m_commit_email` relations 4 / 5, else the archive lookup
    of `GitService.resolve_merge_commit_emails()`. None without the `mail` feature or when nothing matches."""
    if not merge_hash or not is_feature_enabled("mail"):
        return None
    from webapp.backend.services.mailing_list_service import LORE_BASE_URL
    try:
        with get_reader() as reader:
            ids = _commit_ids(reader, get_active_network_id(reader), [merge_hash])
            rows = reader.pull_mails_for_merges(list(ids.values())).get(ids.get(merge_hash, -1)) if ids else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("pull mail read failed: %s", exc)
        rows = None
    if rows:
        r = rows[0]
        return {"message_id": r["message_id"], "thread_id": r["thread_id"], "relation_type": r["relation_type"],
                "relation": _RELATIONS.get(r["relation_type"], "pull"), "match_tier": r["match_tier"],
                "lore_url": f"{LORE_BASE_URL}{r['message_id']}/", "source": "db"}
    try:
        found = _git.resolve_merge_commit_emails(merge_hash)
    except Exception as exc:  # noqa: BLE001 - archive unavailable
        logger.debug("resolve_merge_commit_emails(%s) failed: %s", merge_hash[:12], exc)
        return None
    if not found:
        return None
    e = found[0]
    return {"message_id": e.get("message_id", ""), "thread_id": e.get("thread_id") or 0,
            "relation_type": e.get("relation_type", 4), "relation": e.get("relation", "pull"),
            "match_tier": e.get("match_tier"), "lore_url": e.get("lore_url"), "source": "archive"}


def merged_by(rev: str, *, mail: bool = True) -> dict[str, Any]:
    """Line merge of a commit: `{commit_hash, state, merge: {commit_hash, subject, committer_date, members_total} |
    None, source, pull_mail?, tip?, range_commits?, skipped?}` (database first, else git)."""
    sha = rev if _is_full_sha(rev) else resolve(rev)
    out = _db_merged_by([sha]).get(sha)
    if out is None:
        cached = _MERGED_BY_CACHE.get(sha)
        if cached is not None:
            out = dict(cached)
        elif not _is_full_sha(rev) or _parents(sha) is not None:
            out = _git_merged_by(sha)
        else:
            raise HTTPException(status_code=404, detail=f"Unknown commit: {rev}")
    if mail and out["state"] == "merged" and out.get("merge"):
        out["pull_mail"] = pull_mail(out["merge"]["commit_hash"])
    return out


def merged_by_many(shas: list[str], *, max_git: int = 3) -> dict[str, dict[str, Any]]:
    """`merged_by()` (without pull mail) of many full SHAs: database answers, cached git answers, then at most
    `max_git` fresh git computations (each caches its merge's siblings); the rest `state: "unknown",
    skipped: "budget"` (ask `GET /webapi/commits/merged_by/{hash}` for them)."""
    wanted = [s for s in dict.fromkeys(str(x).lower() for x in shas) if _is_full_sha(s)]
    out = _db_merged_by(wanted)
    runs = 0
    for sha in wanted:
        if sha in out:
            continue
        cached = _MERGED_BY_CACHE.get(sha)
        if cached is not None:
            out[sha] = dict(cached)
        elif runs < max_git:
            runs += 1
            try:
                out[sha] = _git_merged_by(sha)
            except Exception as exc:  # noqa: BLE001
                logger.debug("merged_by(%s) failed: %s", sha[:12], exc)
                out[sha] = {"commit_hash": sha, "state": "unknown", "merge": None, "source": "git", "skipped": "git_error"}
        else:
            out[sha] = {"commit_hash": sha, "state": "unknown", "merge": None, "source": "git", "skipped": "budget"}
    return out


# ------------------------------------------------------------------------------------------------ merge members
def db_merge_members(sha: str, *, limit: int = 50, offset: int = 0, include_body: bool = False,
                     with_summary: bool = False) -> dict[str, Any] | None:
    """`merge_members()` from `m_commit_merge` when it covers `sha` (full SHA), else None. `with_summary` /
    `include_body` add the listing `summary` and bounded `body` of the page's commits from Git."""
    try:
        with get_reader() as reader:
            ids = _commit_ids(reader, get_active_network_id(reader), [sha])
            cid = ids.get(sha)
            if cid is None:
                return None
            res = reader.merge_members(cid, chain=CHAIN_MAINLINE, limit=limit, offset=offset)
            if not res.get("covered"):
                return None
            prows = reader.select_rows(
                ("m_commit_parent", "mp"), {"commit_hash": "p.commit_hash"}, {"mp.commit_id": cid},
                joins=[Join(("m_commit", "p"), {"p.commit_id": "mp.parent_commit_id"})], order_by=["mp.parent_idx"], as_dict=True,
            )
    except Exception as exc:  # noqa: BLE001 - no database: git answers
        logger.debug("merge_members database read failed: %s", exc)
        return None
    parents = [format_commit_hash(r["commit_hash"]) for r in prows if r.get("commit_hash")]
    commits = [{
        "commit_hash": _hex(r["commit_hash"]), "subject": r["subject"], "author_name": r["author_name"],
        "author_email": r["author_email"], "author_date": r["author_date"], "committer_date": r["committer_date"],
        "is_merge": bool(r["is_merge"]),
    } for r in res["rows"]]
    total = int(res["total"])
    payload: dict[str, Any] = {
        "commit_hash": sha, "is_merge": len(parents) >= 2, "total": total, "limit": limit, "offset": offset,
        "truncated": offset + len(commits) < total, "commits": commits, "source": "db",
    }
    if len(parents) >= 2:
        payload["base_parent"], payload["merged_parents"] = parents[0], parents[1:]
    if commits and (with_summary or include_body):
        try:
            details, bodies = _git.commit_page_details([c["commit_hash"] for c in commits])
        except HTTPException:
            details, bodies = [], []
        by_hash = {d["commit_hash"]: (d, b) for d, b in zip(details, bodies)}
        raw_bodies = []
        for c in commits:
            d, b = by_hash.get(c["commit_hash"], ({}, ""))
            c["summary"] = d.get("summary", "")
            raw_bodies.append(b)
        if include_body:
            used, cut = apply_body_caps(commits, raw_bodies)
            payload.update(body_max_bytes=COMMIT_BODY_MAX_BYTES, body_max_total_bytes=MERGED_COMMITS_BODY_MAX_TOTAL_BYTES,
                           body_total_bytes=used)
            if cut:
                payload["bodies_truncated"] = True
                payload["truncated"] = True
    return payload


def merge_members(rev: str, *, limit: int = 50, offset: int = 0, include_body: bool = False,
                  with_summary: bool = False) -> dict[str, Any]:
    """Commits merge `rev` brought in, paged `committer_date DESC, commit_hash ASC`: `{commit_hash, is_merge,
    base_parent?, merged_parents?, total, limit, offset, truncated, commits, source}`; `is_merge: false` with no
    commits for a non-merge. Database first, else `GitService.get_merged_commits()`."""
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))
    sha = rev if _is_full_sha(rev) else resolve(rev)
    db = db_merge_members(sha, limit=limit, offset=offset, include_body=include_body, with_summary=with_summary)
    if db is not None:
        return db
    res = _git.get_merged_commits(sha, limit=limit, offset=offset, include_body=include_body)
    return {**res, "source": "git"}
