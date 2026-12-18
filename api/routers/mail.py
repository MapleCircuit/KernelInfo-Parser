"""api/routers/mail.py - Mailing list / LKML search, message detail, thread, and merged commit endpoints."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from api.config import (
    DEFAULT_MAIL_MAX_BYTES,
    DEFAULT_MAIL_THREAD_MAX_TOTAL_BYTES,
    get_active_repo_name,
    get_api_server_config,
    paginate_items,
    require_feature,
)
from webapp.backend.services.mailing_list_service import (
    mailing_list_service,
    truncate_diff_value,
    truncate_utf8,
)
from webapp.backend.services.merged_service import merged_commits

router = APIRouter()


@router.get("/mail/search", dependencies=[Depends(require_feature("mail"))])
def search_mail(
    q: Annotated[str, Query(max_length=256)] = "",
    filter: Annotated[str, Query(pattern="^(all|patch|cover|pull)$")] = "all",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    page: Annotated[int | None, Query(ge=1)] = None,
) -> dict[str, Any]:
    """Search LKML archive messages across subjects, authors, and patch metadata."""
    eff_page = page if page is not None else ((offset // limit) + 1)
    eff_offset = (eff_page - 1) * limit if page is not None else offset
    # The offset is a position in one Message-ID-unique sequence: the store pages it, no re-slicing here
    res = mailing_list_service.search(query=q, page=eff_page, limit=limit, filter_type=filter, offset=eff_offset)
    raw_results = list(res.get("results") if "results" in res else (res.get("messages") or []))
    sliced = raw_results[:limit]
    total = int(res["total"]) if res.get("total") is not None else eff_offset + len(raw_results)
    if "has_more" in res:
        truncated = bool(res["has_more"])
    else:
        truncated = eff_offset + len(sliced) < total
    return {
        "repo": get_active_repo_name(),
        **res,
        "query": q,
        "filter": filter,
        "page": eff_page,
        "total": total,
        "limit": limit,
        "offset": eff_offset,
        "truncated": truncated,
        "results": sliced,
    }


def _default_mail_max_bytes() -> int:
    try:
        return int(get_api_server_config().get("mail_max_bytes", DEFAULT_MAIL_MAX_BYTES))
    except Exception:  # noqa: BLE001
        return DEFAULT_MAIL_MAX_BYTES


@router.get("/mail/message", dependencies=[Depends(require_feature("mail"))])
def get_mail_message(
    mid: Annotated[str, Query(max_length=512)] = "",
    mids: Annotated[list[str] | None, Query()] = None,
    nums: Annotated[list[int] | None, Query()] = None,
    max_bytes: Annotated[int | None, Query(ge=256, le=262144)] = None,
    include_merged: bool = False,
) -> dict[str, Any]:
    """Full LKML email headers, body, patch diffs, thread-shape hints, optional merged commits, and RFC822 payload."""
    batch_targets: list[str | int] = []
    if mids:
        batch_targets.extend(m.strip() for m in mids if str(m).strip())
    if nums:
        batch_targets.extend(int(n) for n in nums if int(n) > 0)
    if batch_targets:
        if len(batch_targets) > 50:
            raise HTTPException(status_code=400, detail="At most 50 messages per batch lookup.")
        res = mailing_list_service.get_messages_batch(batch_targets, max_bytes=max_bytes)
        return {"repo": get_active_repo_name(), "mode": "batch", **res}

    clean_mid = mid.strip()
    if not clean_mid:
        raise HTTPException(status_code=400, detail="Provide `mid`, `mids`, or `nums`.")
    res = mailing_list_service.get_message(clean_mid)
    out = {"repo": get_active_repo_name(), **res}
    if max_bytes is not None and max_bytes > 0 and out.get("available"):
        if isinstance(out.get("body"), str):
            body_txt, body_trunc, body_len = truncate_utf8(out["body"], max_bytes)
            out["body"] = body_txt
            if body_trunc:
                out["body_truncated"] = True
                out["body_bytes"] = body_len
        if out.get("diff") is not None:
            diff_val, diff_trunc, diff_len = truncate_diff_value(out["diff"], max_bytes)
            out["diff"] = diff_val
            if diff_trunc:
                out["diff_truncated"] = True
                out["diff_bytes"] = diff_len
    if include_merged and out.get("available", not out.get("error")):
        msg_mid = str(out.get("message_id") or clean_mid).strip("<> ")
        resolved_tid = int(out.get("tid") or 0)
        if msg_mid or resolved_tid:
            out["merged"] = merged_commits(msg_mid, resolved_tid, scope_to_mid=True)
    return out


def _build_subthread_hint(msgs: list[dict[str, Any]], clean_mid: str, total_cap: int) -> str:
    """Return a concise `subthread=true` hint when a non-root `mid` in a multi-subthread thread hits budget."""
    if not msgs or not clean_mid:
        return ""
    sids = {int(m.get("sid") or 0) for m in msgs if int(m.get("sid") or 0) > 0}
    if len(sids) <= 1:
        return ""
    mid_low = clean_mid.strip("<> ").lower()
    root_mid_low = str(msgs[0].get("message_id") or "").strip("<> ").lower()
    if root_mid_low and mid_low == root_mid_low:
        return ""
    target_msg = next(
        (
            m for m in msgs
            if (
                str(m.get("message_id") or "").strip("<> ").lower() == mid_low
                or any(str(x).strip("<> ").lower() == mid_low for x in (m.get("mids") or ()))
                or str(m.get("num") or "") == clean_mid
            )
        ),
        None,
    )
    if target_msg is None or target_msg is msgs[0]:
        return ""
    target_sid = int(target_msg.get("sid") or 0)
    if target_sid <= 0:
        return ""
    return f"Cumulative {total_cap}-byte cap reached; pass subthread=true (sid={target_sid}) to scope to this subthread."


@router.get("/mail/thread", dependencies=[Depends(require_feature("mail"))])
def get_mail_thread(
    tid: Annotated[int, Query(ge=0)] = 0,
    mid: Annotated[str, Query(max_length=512)] = "",
    sid: Annotated[int, Query(ge=0)] = 0,
    subthread: bool = False,
    include_versions: bool = False,
    versions_only: bool = False,
    include_body: bool = False,
    include_diff: bool = False,
    include_merged: bool = False,
    strip_quotes: bool = False,
    max_bytes: Annotated[int | None, Query(ge=256, le=262144)] = None,
    max_total_bytes: Annotated[int | None, Query(ge=256, le=4194304)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Messages of an LKML thread (or `sid`/`subthread` slice) chronologically, with optional versions, bodies, diffs, and merged commits."""
    clean_mid = mid.strip()
    if not tid and not clean_mid:
        raise HTTPException(status_code=400, detail="Provide `tid` or `mid`.")
    if subthread and not sid and not clean_mid:
        raise HTTPException(status_code=400, detail="`subthread=true` requires `mid` or `sid`.")
    if versions_only:
        res = mailing_list_service.get_thread_versions(tid, mid_hint=clean_mid)
        return {"repo": get_active_repo_name(), "mode": "versions", **res}

    if sid or subthread:
        res = mailing_list_service.get_thread(tid, mid_hint=clean_mid, sid=sid, subthread=subthread)
    else:
        res = mailing_list_service.get_thread(tid, mid_hint=clean_mid)
    msgs = list(res.get("messages") or [])
    page, total, truncated = paginate_items(msgs, limit, offset)
    budget_info: dict[str, Any] = {}
    eff_total_bytes = max_total_bytes if max_total_bytes is not None else DEFAULT_MAIL_THREAD_MAX_TOTAL_BYTES
    if (include_body or include_diff) and page and res.get("available", True):
        cap = max_bytes if max_bytes is not None else _default_mail_max_bytes()
        enrich_kwargs: dict[str, Any] = {
            "include_body": include_body,
            "include_diff": include_diff,
            "max_bytes": cap,
            "max_total_bytes": eff_total_bytes,
            "budget_info": budget_info,
        }
        if strip_quotes:
            enrich_kwargs["strip_quotes"] = True
        page = mailing_list_service.enrich_thread_messages(page, **enrich_kwargs)
        if budget_info.get("truncated"):
            truncated = True
    out: dict[str, Any] = {
        "repo": get_active_repo_name(),
        **res,
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        "messages": page,
    }
    if include_body or include_diff:
        out["max_bytes"] = max_bytes if max_bytes is not None else _default_mail_max_bytes()
        out["max_total_bytes"] = eff_total_bytes
        if budget_info.get("truncated"):
            out["budget_truncated"] = True
            out["truncated_count"] = int(budget_info.get("truncated_count") or 0)
            out["total_bytes"] = int(budget_info.get("total_bytes") or 0)
            if not subthread and not sid and clean_mid:
                hint = _build_subthread_hint(msgs, clean_mid, eff_total_bytes)
                if hint:
                    out["hint"] = hint
    resolved_tid = int(res.get("thread_id") or res.get("tid") or tid or 0)
    if include_versions:
        out["versions"] = mailing_list_service.get_thread_versions(resolved_tid, mid_hint=clean_mid)
    if include_merged and res.get("available", True) and (resolved_tid or clean_mid):
        if subthread and clean_mid:
            out["merged"] = merged_commits(clean_mid, resolved_tid, scope_to_mid=True)
        else:
            out["merged"] = merged_commits(clean_mid, resolved_tid)
    return out


@router.get("/mail/merged", dependencies=[Depends(require_feature("mail"))])
def get_mail_merged_commits(
    mid: Annotated[str, Query(max_length=512)] = "",
    tid: Annotated[int, Query(ge=0)] = 0,
    include_members: Annotated[bool, Query(description="List the commits each pull-request merge brought in.")] = False,
    limit: Annotated[int, Query(ge=1, le=200, description="Members per merge (include_members).")] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> dict[str, Any]:
    """Commits a patch (`mid`) or patch series (`tid`) became in mainline, with their first release, each commit's
    mainline `merged_by` and a pull request's `merges` (`members_total`, `pull_mid`; `include_members`: their commits)."""
    clean_mid = mid.strip()
    if not tid and not clean_mid:
        raise HTTPException(status_code=400, detail="Provide `mid` or `tid`.")
    resolved_mid = clean_mid
    if resolved_mid and resolved_mid.isdigit():
        msg_info = mailing_list_service.get_message(resolved_mid)
        if msg_info.get("available") and msg_info.get("message_id"):
            resolved_mid = str(msg_info["message_id"])
            if not tid and msg_info.get("tid"):
                tid = int(msg_info["tid"])
    if resolved_mid:
        res = merged_commits(resolved_mid, tid, scope_to_mid=True)
    else:
        res = merged_commits("", tid)
    if include_members:
        from webapp.backend.services import merge_links_service

        for merge in (res.get("merges") or [])[:3]:
            page = merge_links_service.merge_members(merge["hash"], limit=limit, offset=offset)
            merge["members"] = {k: page.get(k) for k in ("total", "limit", "offset", "truncated", "source", "commits")}
    return {"repo": get_active_repo_name(), **res}
