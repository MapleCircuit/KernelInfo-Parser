"""webapp/backend/services/merged_service.py - Mail thread -> merged commits (P2, webapp/API.md section 4.8).

Did a patch (series) land, as which commits, in which release?
1. `m_commit_email` (the parser's commit <-> mail links, core/API.md section 8.2) by message-id, or by
   thread for the whole series, relation Patch / CoverLetter / SiblingPatch, joined to `m_commit` of the
   active repository's network (read-only, section 2.5). Used when the table has its message-id and
   thread indexes (created by the parser at start); without them a lookup would scan the table.
2. Fallback: commits whose `Link:` / `Message-Id:` trailer names the message (`source: "trailers"`):
   `m_commit_link` (core/API.md section 4, row 64), else the commit relation index (section 2.16).
Each commit gets its first release (section 2.17).
"""
from __future__ import annotations

import logging
import re
import subprocess
from typing import Any

from fastapi import HTTPException

from db_engine.spec import Join, ge, hash_prefix as hash_prefix_cond, like
from webapp.backend.config import get_repo_dir
from webapp.backend.database.helpers import get_active_network_id, safe_decode
from webapp.backend.database.pool import get_reader

logger = logging.getLogger(__name__)

RELATIONS = {1: "patch", 2: "cover", 3: "sibling", 4: "pull", 5: "pr_tracker_bot"}
MATCH_TIER_NAMES = {
    0: "Link / Message-ID Trailer",
    1: "Authoritative Link / Message-ID",
    2: "Exact Patch-ID",
    3: "Blob Hash Match",
    4: "Maintainer / Bot Reference",
    5: "Metadata Match",
    6: "Pull Request Match",
    7: "PR Tracker Bot Match",
    8: "PR Head SHA Match",
    9: "PR Merge Tag Match",
}
_RELATION_RANK = {"patch": 0, "sibling": 1, "cover": 2, "pull": 3, "pr_tracker_bot": 4}
_REPLY_PREFIX_RE = re.compile(r"^\s*(?:re|aw|fw|fwd)\s*:\s*", re.IGNORECASE)
MAX_THREAD_MIDS = 300


def _commit_rank(c: dict[str, Any]) -> tuple[int, int, int, int]:
    """Rank candidate commit links so direct patch (patch_idx >= 1) beats cover (patch_idx == 0)."""
    rel = str(c.get("relation") or "")
    idx = int(c.get("patch_idx") or 0)
    tier = int(c.get("match_tier") or 0)
    rel_rank = _RELATION_RANK.get(rel, 9)
    no_idx = 1 if (rel == "patch" and idx <= 0) else 0
    # Prefer m_commit_email (tier >= 1) over trailer fallback (tier == 0) at equal specificity.
    tier_rank = 99 if tier == 0 else tier
    return (rel_rank, no_idx, tier_rank, idx)


def clean_mid(mid: str) -> str:
    """Unbracketed message-id, URL-decoded (the stored form keeps its case)."""
    from urllib.parse import unquote
    return unquote(str(mid or "")).strip().strip("<>").strip()[:255]


def indexes_present(reader: Any) -> bool:
    """True when m_commit_email has its message-id and thread indexes (the engine remembers the catalog answer)."""
    try:
        return {"commit_email_mid_idx", "commit_email_tid_idx"} <= set(reader.index_names("m_commit_email"))
    except Exception:  # noqa: BLE001
        return False


def _hex(h: Any) -> str:
    return h.hex() if isinstance(h, (bytes, bytearray)) else safe_decode(h)


def summarize(commits: list[dict[str, Any]]) -> dict[str, Any]:
    """Series aggregation: {total, merged, first_release} from the commits found."""
    patches = [c for c in commits if c.get("relation") in ("patch", "sibling")]
    total = max([c.get("patch_total") or 0 for c in commits] + [0])
    if patches:
        merged = len({c.get("patch_idx") for c in patches if c.get("patch_idx")}) or len({c["hash"] for c in patches})
    else:
        pulls = [c for c in commits if c.get("relation") == "pull"]
        if pulls:
            merged = len({c["hash"] for c in pulls})
            total = merged
        else:
            merged = len({c["hash"] for c in commits})
    releases = [c["released"] for c in commits if c.get("released") and c["released"].get("released")]
    from webapp.backend.services.release_service import release_key
    first = min((r.get("first_release") or r.get("first_tag") for r in releases if r.get("first_release") or r.get("first_tag")),
                key=release_key, default=None)
    if not total and merged:
        total = merged
    return {"total": total, "merged": merged, "first_release": first}


def _resolve_mid_tid(mid: str) -> int:
    """Resolve a Message-ID to its thread ID via the mailing list archive (best-effort)."""
    if not mid:
        return 0
    try:
        from webapp.backend.services.mailing_list_service import mailing_list_service
        return int(mailing_list_service.resolve_tid(mid) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("resolve_tid(%s) failed: %s", mid, exc)
        return 0


def _merge_commit_ids(reader: Any, commit_ids: list[int]) -> set[int]:
    """Subset of `commit_ids` that are merge commits (the `merge_commits_among` intent)."""
    if not commit_ids:
        return set()
    try:
        return set(reader.merge_commits_among(commit_ids))
    except Exception:  # noqa: BLE001 - databases without m_commit_parent
        return set()


def _resolve_sha_in_db_or_git(sha: str) -> tuple[str, str] | None:
    """Return `(full_sha, subject)` if `sha` (12..40 hex) resolves in `m_commit` or Git."""
    clean = (sha or "").strip().lower()
    if len(clean) < 12 or any(c not in "0123456789abcdef" for c in clean):
        return None
    try:
        with get_reader() as reader:
            net_id = get_active_network_id(reader)
            if net_id is not None:
                where: dict[str, Any] = {"network_id": net_id}
                if len(clean) == 40:
                    where["commit_hash"] = bytes.fromhex(clean)
                else:
                    where["commit_hash"] = hash_prefix_cond(clean)
                row = reader.select_one("m_commit", ["commit_hash", "subject"], where, as_dict=True)
                if row:
                    return _hex(row["commit_hash"]), safe_decode(row["subject"])
    except Exception:  # noqa: BLE001
        pass
    try:
        out = subprocess.run(
            ["git", "-C", str(get_repo_dir()), "log", "-1", "--format=%H%x00%s", clean],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            full_sha, _, subj = out.stdout.strip().partition("\x00")
            if len(full_sha) == 40:
                return full_sha.lower(), subj
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _find_merges_by_head_sha(head_sha: str) -> list[tuple[str, str]]:
    """Find mainline merge commits having `head_sha` as merged parent (parent 2+)."""
    clean = (head_sha or "").strip().lower()
    if len(clean) < 12 or any(c not in "0123456789abcdef" for c in clean):
        return []
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    try:
        with get_reader() as reader:
            net_id = get_active_network_id(reader)
            if net_id is not None:
                h_where: dict[str, Any] = {"network_id": net_id}
                h_where["commit_hash"] = bytes.fromhex(clean) if len(clean) == 40 else hash_prefix_cond(clean)
                head_cids = reader.select_values("m_commit", "commit_id", h_where)
                if head_cids:
                    rows = reader.select_rows(
                        ("m_commit_parent", "mp"),
                        ["c.commit_hash", "c.subject"],
                        {"mp.parent_commit_id": [int(x) for x in head_cids], "mp.parent_idx": ge(1), "c.network_id": net_id},
                        joins=[Join(("m_commit", "c"), {"c.commit_id": "mp.commit_id"})],
                        order_by=["-c.commit_id"],
                        limit=20,
                        as_dict=True,
                    )
                    for r in rows:
                        m_sha = _hex(r["commit_hash"])
                        if m_sha and m_sha not in seen:
                            seen.add(m_sha)
                            hits.append((m_sha, safe_decode(r["subject"])))
    except Exception:  # noqa: BLE001
        pass
    if hits:
        return hits

    try:
        proc = subprocess.run(
            ["git", "-C", str(get_repo_dir()), "rev-list", "--merges", "--ancestry-path", "--parents", "-n", "20", f"{clean}..HEAD"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
        if proc.returncode == 0:
            candidate_shas: list[str] = []
            for line in proc.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 3 and any(p.startswith(clean) for p in parts[2:]):
                    candidate_shas.append(parts[0].lower())
            if candidate_shas:
                s_proc = subprocess.run(
                    ["git", "-C", str(get_repo_dir()), "log", "--no-walk=unsorted", "--format=%H%x00%s", *candidate_shas[:10]],
                    check=False,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=5,
                )
                if s_proc.returncode == 0:
                    for line in s_proc.stdout.splitlines():
                        m_sha, _, subj = line.partition("\x00")
                        m_sha = m_sha.strip().lower()
                        if len(m_sha) == 40 and m_sha not in seen:
                            seen.add(m_sha)
                            hits.append((m_sha, subj))
    except (OSError, subprocess.SubprocessError):
        pass
    return hits


def _find_merges_by_tag(tag: str) -> list[tuple[str, str]]:
    """Find merge commits matching `Merge tag '<tag>' ...`, returning matches only when unambiguous."""
    clean_tag = (tag or "").strip()
    if not clean_tag:
        return []
    prefix = f"Merge tag '{clean_tag}'"
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    try:
        with get_reader() as reader:
            net_id = get_active_network_id(reader)
            if net_id is not None:
                rows = reader.select_rows(
                    ("m_commit", "c"),
                    ["c.commit_id", "c.commit_hash", "c.subject"],
                    {"c.network_id": net_id, "c.subject": like(prefix, "prefix")},
                    limit=10,
                    as_dict=True,
                )
                cids = [int(r["commit_id"]) for r in rows]
                merge_cids = _merge_commit_ids(reader, cids)
                for r in rows:
                    subj = safe_decode(r["subject"])
                    if not (subj == prefix or subj.startswith(prefix + " ")):
                        continue
                    if merge_cids and int(r["commit_id"]) not in merge_cids:
                        continue
                    m_sha = _hex(r["commit_hash"])
                    if m_sha and m_sha not in seen:
                        seen.add(m_sha)
                        hits.append((m_sha, subj))
    except Exception:  # noqa: BLE001
        pass
    if hits:
        return hits if len(hits) == 1 else []

    try:
        proc = subprocess.run(
            ["git", "-C", str(get_repo_dir()), "log", "--merges", "--fixed-strings", f"--grep={prefix}", "--format=%H%x00%P%x00%s", "-n", "10"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split("\x00", 2)
                if len(parts) < 3:
                    continue
                m_sha, parents_str, subj = parts[0].strip().lower(), parts[1], parts[2]
                if len(parents_str.split()) < 2:
                    continue
                if not (subj == prefix or subj.startswith(prefix + " ")):
                    continue
                if len(m_sha) == 40 and m_sha not in seen:
                    seen.add(m_sha)
                    hits.append((m_sha, subj))
    except (OSError, subprocess.SubprocessError):
        pass
    return hits if len(hits) == 1 else []


def _from_pull_request(mid: str, tid: int) -> list[dict[str, Any]]:
    """Deterministic PR-to-merge resolution tiers: pr-tracker-bot, PR head_commit, unambiguous merge tag."""
    if not mid and not tid:
        return []
    try:
        from parser.mailing_list.ml_patch_parser import (
            classify_mail_subject,
            extract_pr_tracker_bot_merge,
            extract_pull_request_metadata,
        )
        from webapp.backend.services.mailing_list_service import mailing_list_service
    except Exception:  # noqa: BLE001
        return []

    msg: dict[str, Any] | None = None
    target_mid = mid
    if target_mid:
        try:
            cand = mailing_list_service.get_message(target_mid)
            if cand.get("available"):
                msg = cand
                if not tid and cand.get("tid"):
                    tid = int(cand["tid"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_message(%s) failed in PR merge fallback: %s", target_mid, exc)

    # Fetch subthread when targeting a PR message, else full thread if only tid given.
    thread_msgs: list[dict[str, Any]] = []
    if tid > 0 or target_mid:
        try:
            th = mailing_list_service.get_thread(tid, mid_hint=target_mid, subthread=bool(target_mid))
            if th.get("available"):
                thread_msgs = list(th.get("messages") or [])
                if not tid and th.get("tid"):
                    tid = int(th["tid"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_thread(%s, %s) failed in PR merge fallback: %s", tid, target_mid, exc)

    # If caller passed only `tid` for a single-PR thread, resolve the root [GIT PULL] message.
    if msg is None and thread_msgs:
        sids = {int(m.get("sid") or 0) for m in thread_msgs if int(m.get("sid") or 0) > 0}
        if len(sids) <= 1:
            for m in thread_msgs:
                if m.get("is_pull") or classify_mail_subject(str(m.get("subject") or ""))["is_pull"]:
                    target_mid = clean_mid(str(m.get("message_id") or ""))
                    if target_mid:
                        cand = mailing_list_service.get_message(target_mid)
                        if cand.get("available"):
                            msg = cand
                    break

    # Tier 1: pr-tracker-bot confirmation reply in this subthread
    bot_cands = [
        m for m in thread_msgs
        if "pr-tracker-bot" in str(m.get("author") or "").lower()
        or "pr-tracker-bot" in str(m.get("message_id") or "").lower()
    ]
    for bm in bot_cands:
        b_mid = clean_mid(str(bm.get("message_id") or ""))
        if not b_mid:
            continue
        try:
            b_detail = mailing_list_service.get_message(b_mid)
        except Exception:  # noqa: BLE001
            continue
        if not b_detail.get("available"):
            continue
        parsed_bot = extract_pr_tracker_bot_merge(
            str(b_detail.get("body") or b_detail.get("raw") or ""),
            str(b_detail.get("author") or ""),
        )
        if not parsed_bot:
            continue
        resolved = _resolve_sha_in_db_or_git(parsed_bot["merge_commit"])
        if resolved:
            m_sha, m_subj = resolved
            pr_mid = target_mid
            if not pr_mid:
                for tm in thread_msgs:
                    if tm.get("is_pull") and not str(tm.get("subject") or "").lower().startswith("re:"):
                        pr_mid = clean_mid(str(tm.get("message_id") or ""))
                        break
            return [{
                "hash": m_sha,
                "subject": m_subj,
                "relation": "pull",
                "match_tier": 7,
                "match_tier_name": MATCH_TIER_NAMES[7],
                "match_source": "pr_tracker_bot",
                "patch_version": 1,
                "patch_idx": 0,
                "patch_total": 0,
                "message_id": pr_mid or b_mid,
                "bot_message_id": b_mid,
                "thread_id": tid,
            }]

    if not msg:
        return []
    is_pull = bool(msg.get("is_pull") or classify_mail_subject(str(msg.get("subject") or ""))["is_pull"])
    pr_meta = msg.get("pull_request") or extract_pull_request_metadata(str(msg.get("body") or ""))
    if not is_pull and not pr_meta:
        return []

    pr_mid = clean_mid(str(msg.get("message_id") or target_mid))
    # Tier 2: Exact PR head_commit SHA matching parent 2+ of an indexed/mainline merge commit
    head_sha = (pr_meta or {}).get("head_commit", "")
    if head_sha:
        head_hits = _find_merges_by_head_sha(head_sha)
        if head_hits:
            return [{
                "hash": m_sha,
                "subject": m_subj,
                "relation": "pull",
                "match_tier": 8,
                "match_tier_name": MATCH_TIER_NAMES[8],
                "match_source": "pr_head_commit",
                "patch_version": 1,
                "patch_idx": 0,
                "patch_total": 0,
                "message_id": pr_mid,
                "thread_id": tid,
            } for m_sha, m_subj in head_hits]

    # Tier 3: Unambiguous merge tag fallback (`Merge tag '<tag>' ...`)
    pr_tag = (pr_meta or {}).get("tag", "")
    if pr_tag:
        tag_hits = _find_merges_by_tag(pr_tag)
        if len(tag_hits) == 1:
            m_sha, m_subj = tag_hits[0]
            return [{
                "hash": m_sha,
                "subject": m_subj,
                "relation": "pull",
                "match_tier": 9,
                "match_tier_name": MATCH_TIER_NAMES[9],
                "match_source": "pr_merge_tag",
                "patch_version": 1,
                "patch_idx": 0,
                "patch_total": 0,
                "message_id": pr_mid,
                "thread_id": tid,
            }]
    return []


def merged_commits(mid: str = "", tid: int = 0, *, scope_to_mid: bool = False) -> dict[str, Any]:
    mid = clean_mid(mid)
    explicit_tid = int(tid or 0)
    tid = explicit_tid
    if not mid and not tid:
        raise HTTPException(status_code=400, detail="mid or tid is required.")
    commits: list[dict[str, Any]] = []
    source = "db"
    use_db = False
    merge_ids: dict[str, int] = {}  # pull-request merge commits found in the database: hash -> commit_id

    def _mid_is_cover(target_mid: str) -> bool:
        if not target_mid:
            return False
        try:
            from webapp.backend.services.mailing_list_service import mailing_list_service
            detail = mailing_list_service.get_message(target_mid)
            return bool(isinstance(detail, dict) and detail.get("available") and detail.get("is_cover"))
        except Exception:  # noqa: BLE001
            return False

    def _db_links(reader: Any, network_id: int, *, message_id: str = "", thread_id: int = 0) -> list[dict[str, Any]]:
        # Separate message / thread probes (each served by its index) inside the `mail_commit_links` intent
        rows_out: list[dict[str, Any]] = []
        for r in reader.mail_commit_links(network_id, message_id=message_id or None, thread_id=thread_id or None,
                                          relation_types=tuple(RELATIONS)):
            tier = int(r["match_tier"])
            rows_out.append({
                "_cid": int(r["commit_id"]),
                "hash": _hex(r["commit_hash"]), "subject": safe_decode(r["subject"]),
                "relation": RELATIONS.get(int(r["relation_type"]), "patch"), "match_tier": tier,
                "match_tier_name": MATCH_TIER_NAMES.get(tier, "Matched"),
                "patch_version": int(r["patch_version"]), "patch_idx": int(r["patch_idx"]),
                "patch_total": int(r["patch_total"]), "message_id": safe_decode(r["message_id"]),
                "thread_id": int(r["thread_id"]),
            })
        return rows_out

    with get_reader() as reader:
        network_id = get_active_network_id(reader)
        use_db = network_id is not None and indexes_present(reader)
        if use_db:
            if mid and scope_to_mid:
                raw_db_rows = _db_links(reader, network_id, message_id=mid)
            else:
                raw_db_rows = _db_links(reader, network_id, message_id=mid, thread_id=tid)
            # If mid-only lookup landed on cover-letter (patch_idx=0) rows, also probe the discovered thread_id
            # so each commit gets its per-patch (patch_idx >= 1) attribution rather than collapsing onto cover.
            if (
                (tid == 0 or scope_to_mid)
                and mid
                and raw_db_rows
                and not any(r["relation"] in ("pull", "pr_tracker_bot") for r in raw_db_rows)
                and (
                    any(r["relation"] == "cover" for r in raw_db_rows)
                    or all((r.get("patch_idx") or 0) == 0 for r in raw_db_rows)
                )
            ):
                discovered_tid = tid or next((int(r["thread_id"]) for r in raw_db_rows if r.get("thread_id")), 0)
                if discovered_tid > 0:
                    tid = discovered_tid
                    raw_db_rows.extend(_db_links(reader, network_id, thread_id=discovered_tid))
            elif mid and not raw_db_rows and (tid == 0 or scope_to_mid):
                if not scope_to_mid or _mid_is_cover(mid):
                    resolved_tid = tid or _resolve_mid_tid(mid)
                    if resolved_tid > 0:
                        tid = resolved_tid
                        raw_db_rows = _db_links(reader, network_id, thread_id=resolved_tid)

            if raw_db_rows:
                # When PR rows (relation 4) exist for a mid query, identify merge commits so we prefer the merge
                # commit over propagated child commits; preserve all patch/cover/sibling rows for series views.
                pull_cids = list({r["_cid"] for r in raw_db_rows if r["relation"] in ("pull", "pr_tracker_bot")})
                merge_cids = _merge_commit_ids(reader, pull_cids) if pull_cids else set()
                merge_ids.update({r["hash"]: r["_cid"] for r in raw_db_rows if r["_cid"] in merge_cids})
                has_non_pull = any(r["relation"] in ("patch", "cover", "sibling") for r in raw_db_rows)
                if merge_cids and mid and not has_non_pull:
                    filtered = [r for r in raw_db_rows if r["relation"] != "pull" or r["_cid"] in merge_cids]
                    if filtered:
                        raw_db_rows = filtered
                for r in raw_db_rows:
                    r.pop("_cid", None)
                commits = raw_db_rows
                if tid == 0:
                    tid = next((int(c["thread_id"]) for c in commits if c.get("thread_id")), 0)

    if not commits:
        source = "trailers"
        commits = _from_trailers(mid, tid, scope_to_mid=True) if (scope_to_mid and mid) else _from_trailers(mid, tid)
    else:
        best_db: dict[str, dict[str, Any]] = {}
        for c in sorted(commits, key=_commit_rank):
            best_db.setdefault(c["hash"], c)
        if any(
            c.get("relation") == "cover" or (c.get("relation") == "patch" and not c.get("patch_idx"))
            for c in best_db.values()
        ):
            trailer_commits = _from_trailers(mid, tid, scope_to_mid=True) if (scope_to_mid and mid) else _from_trailers(mid, tid)
            if trailer_commits:
                commits = [*commits, *trailer_commits]

    if not commits:
        if tid == 0 and mid:
            tid = _resolve_mid_tid(mid)
        pr_commits = _from_pull_request(mid, tid)
        if pr_commits:
            commits = pr_commits
            merge_ids.update({c["hash"]: 0 for c in pr_commits})
            source = str(pr_commits[0].get("match_source") or "pull_request")
    if tid == 0 and commits:
        tid = next((int(c["thread_id"]) for c in commits if c.get("thread_id")), 0)

    if not commits:
        # Short-circuit immediately when no commit link exists (skip sorting and release_badges lookups).
        return {
            "mid": mid,
            "tid": tid,
            "source": "db" if use_db else source,
            "commits": [],
            "series": {"total": 0, "merged": 0, "first_release": None},
            "merges": [],
        }
    # One entry per commit (Patch with patch_idx >= 1 beats Sibling/Cover/PullRequest/PRTrackerBot for the same SHA)
    seen: dict[str, dict[str, Any]] = {}
    for c in sorted(commits, key=_commit_rank):
        seen.setdefault(c["hash"], c)
    commits = sorted(seen.values(), key=lambda c: (c.get("patch_idx") or 0, c["hash"]))
    from webapp.backend.services.commit_facts import release_badges
    badges = release_badges([c["hash"] for c in commits][:200])
    for c in commits:
        c["released"] = badges.get(c["hash"])
    merges = _merge_links(commits, merge_ids)
    return {"mid": mid, "tid": tid, "source": source, "commits": commits, "series": summarize(commits), "merges": merges}


def _merge_links(commits: list[dict[str, Any]], merge_ids: dict[str, int]) -> list[dict[str, Any]]:
    """Mainline merge links of a mail's commits (webapp/API.md section 2.22): `merges` (the pull request's merge
    commits with `members_total` and `pull_mid`) and, on every other commit, `merged_by` (the line merge that brought
    it in: `{state, merge: {commit_hash, subject} | None, source, skipped?}`)."""
    from webapp.backend.services import merge_links_service as mls
    merges: list[dict[str, Any]] = []
    in_mail = [c for c in commits if c["hash"] in merge_ids]
    counts: dict[int, int] = {}
    db_ids = [cid for cid in merge_ids.values() if cid]
    if db_ids:
        try:
            with get_reader() as reader:
                counts = reader.merge_member_counts(db_ids)
        except Exception as exc:  # noqa: BLE001
            logger.debug("merge_member_counts failed: %s", exc)
    for c in in_mail:
        cid = merge_ids.get(c["hash"]) or 0
        total, members_source = (counts[cid], "db") if cid in counts else (mls.merge_members_total(c["hash"]), "git")
        merges.append({
            "hash": c["hash"], "subject": c.get("subject", ""), "members_total": total, "members_source": members_source,
            "pull_mid": c.get("message_id", ""), "relation": c.get("relation", "pull"),
        })
    others = [c["hash"] for c in commits if c["hash"] not in merge_ids]
    try:
        found = mls.merged_by_many(others) if others else {}
    except Exception as exc:  # noqa: BLE001 - merge links are optional
        logger.debug("merged_by_many failed: %s", exc)
        found = {}
    for c in commits:
        mb = found.get(c["hash"])
        if not mb:
            continue
        merge = mb.get("merge")
        c["merged_by"] = {
            "state": mb.get("state", "unknown"), "source": mb.get("source"),
            "merge": {"commit_hash": merge["commit_hash"], "subject": merge.get("subject", "")} if merge else None,
            **({"skipped": mb["skipped"]} if mb.get("skipped") else {}),
        }
    return merges


def merged_members(mid: str = "", tid: int = 0, *, merge: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """`mode=members` of `/webapi/mail/merged`: the commits the merge of a pull-request mail brought in (`merge`, or
    the first of `merged_commits(mid, tid)["merges"]`), paged as `merge_links_service.merge_members()`."""
    from webapp.backend.services import merge_links_service as mls
    target = str(merge or "").strip().lower()
    if not target:
        found = merged_commits(mid, tid).get("merges") or []
        target = found[0]["hash"] if found else ""
    out: dict[str, Any] = {"mode": "members", "mid": clean_mid(mid), "tid": int(tid or 0), "merge": target or None}
    if not target:
        return {**out, "total": 0, "limit": limit, "offset": offset, "truncated": False, "commits": [], "source": None}
    return {**out, **mls.merge_members(target, limit=limit, offset=offset)}


def _classify_trailer_message(msg: dict[str, Any] | None) -> tuple[str, int, int, int, bool]:
    """Derive `(relation, patch_version, patch_idx, patch_total, is_reply)` for a message matched via `Link:`."""
    if not msg:
        return ("patch", 0, 0, 0, False)
    subj = str(msg.get("subject") or "")
    is_reply = bool(_REPLY_PREFIX_RE.match(subj))
    is_cover = bool(msg.get("is_cover")) and not is_reply
    is_pull = bool(msg.get("is_pull")) and not is_reply
    patch_version = int(msg.get("patch_version") or 0)
    patch_idx = int(msg.get("patch_idx") or 0)
    patch_total = int(msg.get("patch_total") or 0)
    if patch_idx == 0 and patch_total == 0 and subj:
        try:
            from parser.mailing_list.ml_patch_parser import COVER_LETTER_RE, PATCH_SUBJECT_RE
            from parser.mailing_list.ml_resolver import KernelCommitEmailResolver

            if COVER_LETTER_RE.search(subj) or KernelCommitEmailResolver.PATCH_NUM_RE.search(subj) or PATCH_SUBJECT_RE.search(subj):
                pv, pi, pt = KernelCommitEmailResolver.extract_patch_metadata(subj)
                patch_version = patch_version or pv
                patch_idx = pi
                patch_total = pt
                if COVER_LETTER_RE.search(subj) and not is_reply:
                    is_cover = True
        except Exception:  # noqa: BLE001
            pass
    if is_cover or (patch_idx == 0 and patch_total > 0 and not is_reply):
        return ("cover", patch_version, 0, patch_total, is_reply)
    if is_pull:
        return ("pull", patch_version, patch_idx, patch_total, is_reply)
    return ("patch", patch_version, patch_idx, patch_total, is_reply)


def _from_trailers(mid: str, tid: int, *, scope_to_mid: bool = False) -> list[dict[str, Any]]:
    from webapp.backend.services import commit_relations

    eff_tid = int(tid or 0)
    if eff_tid <= 0 and mid:
        eff_tid = _resolve_mid_tid(mid)
    mids = [mid] if mid else []
    msg_meta: dict[str, dict[str, Any]] = {}
    expand_thread = not (scope_to_mid and mid)
    if scope_to_mid and mid:
        try:
            from webapp.backend.services.mailing_list_service import mailing_list_service

            detail = mailing_list_service.get_message(mid)
            if isinstance(detail, dict) and detail.get("available"):
                for alias in detail.get("mids") or ():
                    c_alias = clean_mid(str(alias or ""))
                    if c_alias:
                        mids.append(c_alias)
                        msg_meta.setdefault(commit_relations.normalize_mid(c_alias), detail)
                msg_meta.setdefault(commit_relations.normalize_mid(mid), detail)
                if detail.get("tid") and eff_tid <= 0:
                    eff_tid = int(detail["tid"])
                if detail.get("is_cover"):
                    expand_thread = True
        except Exception:  # noqa: BLE001
            pass
    if eff_tid and expand_thread:
        try:
            from webapp.backend.services.mailing_list_service import (
                mailing_list_service,
            )
            thread = mailing_list_service.get_thread(eff_tid, mid_hint=mid)
            for m in (thread.get("messages") or [])[:MAX_THREAD_MIDS]:
                raw_mid = clean_mid(str(m.get("message_id") or ""))
                if raw_mid:
                    mids.append(raw_mid)
                    msg_meta.setdefault(commit_relations.normalize_mid(raw_mid), m)
                for alias in m.get("mids") or ():
                    c_alias = clean_mid(str(alias or ""))
                    if c_alias:
                        msg_meta.setdefault(commit_relations.normalize_mid(c_alias), m)
        except Exception as exc:  # noqa: BLE001 - the thread service may be unavailable
            logger.debug("thread %s unavailable for the trailer fallback: %s", eff_tid, exc)
    unique_mids = [m for m in dict.fromkeys(mids) if m]
    if not unique_mids:
        return []
    # m_commit_link first (ingested commits); the relation index only when the database does not answer
    stored = commit_relations.db_commits_for_mids(unique_mids)
    if stored is None:
        state = commit_relations.ensure_index()
        if state.get("state") != "done":
            return []

    candidates_by_hash: dict[str, list[str]] = {}
    for m in unique_mids:
        found = stored.get(commit_relations.normalize_mid(m), []) if stored is not None else \
            commit_relations.relation_index.commits_for_mid(m)
        for h in found:
            candidates_by_hash.setdefault(h, []).append(m)
    if not candidates_by_hash:
        return []

    # Best-effort metadata lookup when tid was unavailable so single-patch/cover links still classify accurately.
    if eff_tid <= 0 and mid and commit_relations.normalize_mid(mid) not in msg_meta:
        try:
            from webapp.backend.services.mailing_list_service import mailing_list_service

            detail = mailing_list_service.get_message(mid)
            if isinstance(detail, dict) and detail.get("available"):
                msg_meta[commit_relations.normalize_mid(mid)] = detail
                if detail.get("tid"):
                    eff_tid = int(detail["tid"])
        except Exception:  # noqa: BLE001
            pass

    chosen: dict[str, tuple[tuple[int, int, int], str, str, int, int, int]] = {}
    for h, matched_mids in candidates_by_hash.items():
        for m in matched_mids:
            meta = msg_meta.get(commit_relations.normalize_mid(m))
            rel, pv, pi, pt, is_reply = _classify_trailer_message(meta)
            rank = (
                0 if (rel == "patch" and pi >= 1) else 1 if rel == "patch" else 2 if rel == "cover" else 3,
                0 if not is_reply else 1,
                -(pi or 0),
            )
            prev = chosen.get(h)
            if prev is None or rank < prev[0]:
                chosen[h] = (rank, m, rel, pv, pi, pt)

    from webapp.backend.services.commit_facts import git_facts
    facts = git_facts(list(chosen)[:200])
    out = []
    for h, (_rank, m, rel, pv, pi, pt) in chosen.items():
        out.append({
            "hash": h,
            "subject": (facts.get(h) or {}).get("subject", ""),
            "relation": rel,
            "match_tier": 0,
            "match_tier_name": MATCH_TIER_NAMES[0],
            "patch_version": pv,
            "patch_idx": pi,
            "patch_total": pt,
            "message_id": m,
            "thread_id": eff_tid,
        })
    return out
