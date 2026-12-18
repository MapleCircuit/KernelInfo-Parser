"""api/routers/diffs.py - Revision, blob, Kconfig, Kernel API, and man-pages diff endpoints."""
from __future__ import annotations

import posixpath
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from api.config import (
    get_active_repo_name,
    paginate_items,
    require_feature,
)
from api.routers.common import (
    DEFAULT_ARCH,
    _diff_service,
    _validate_man_rel_path,
    _validate_rel_path,
    _with_repo,
    man_service,
)
from webapp.backend.routers.insights import job_answer
from webapp.backend.security.git import safe_rev
from webapp.backend.services import kapi_diff_service

router = APIRouter()


def _resolve_pair(
    version_a: str | None,
    version_b: str | None,
    a: str | None,
    b: str | None,
) -> tuple[str, str]:
    raw_a = (version_a or a or "").strip()
    raw_b = (version_b or b or "").strip()
    if not raw_a or not raw_b:
        raise HTTPException(status_code=400, detail="Provide `version_a` and `version_b` (or `a` and `b`).")
    return safe_rev(raw_a, "version_a"), safe_rev(raw_b, "version_b")


def _parse_csv_filter(
    values: list[str] | None,
    *,
    allowed: set[str],
    aliases: dict[str, str] | None = None,
    label: str,
) -> set[str]:
    out: set[str] = set()
    for item in values or []:
        for part in str(item).split(","):
            tok = part.strip().lower()
            if not tok:
                continue
            if aliases:
                tok = aliases.get(tok, tok)
            if tok not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid {label} `{tok}`: expected one of {', '.join(sorted(allowed))}.",
                )
            out.add(tok)
    return out


def _matches_path_prefix(path: str, prefix: str) -> bool:
    return bool(path) and (path == prefix or path.startswith(prefix + "/"))


@router.get("/diff", dependencies=[Depends(require_feature("compare"))])
def get_revision_diff(
    version_a: Annotated[str, Query(min_length=1, max_length=256)],
    version_b: Annotated[str, Query(min_length=1, max_length=256)],
    path: Annotated[str, Query(max_length=512)] = "",
    change_type: Annotated[
        list[str] | None,
        Query(description="Filter tree changes by type (`added`, `removed`, `modified`, `renamed`; comma-separated or repeated)."),
    ] = None,
    group_by: Annotated[
        str,
        Query(pattern="^(|dir)$", description="Optional tree aggregation (`dir` for per-directory counts)."),
    ] = "",
    mode: Annotated[
        str,
        Query(pattern="^(auto|tree|file)$", description="Diff mode: `auto` (default), `tree`, or `file`."),
    ] = "auto",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Bounded diff between `version_a` and `version_b` (single file or filtered/grouped tree diff)."""
    va = safe_rev(version_a, "version_a")
    vb = safe_rev(version_b, "version_b")
    clean_path = _validate_rel_path(path, allow_empty=True)
    wanted_types = _parse_csv_filter(
        change_type,
        allowed={"added", "removed", "modified", "renamed"},
        aliases={"deleted": "removed"},
        label="change_type",
    )

    if mode == "file":
        if not clean_path:
            raise HTTPException(status_code=400, detail="`mode='file'` requires a non-empty `path`.")
        res = _diff_service.get_file_diff(va, vb, clean_path)
        return {"repo": get_active_repo_name(), **res}
    if mode == "auto" and clean_path and not wanted_types and not group_by and not path.strip().endswith("/"):
        res = _diff_service.get_file_diff(va, vb, clean_path)
        return {"repo": get_active_repo_name(), **res}

    res = _diff_service.get_versions_diff(va, vb)
    raw_changes = res.get("files") or res.get("changes") or []
    if isinstance(raw_changes, dict):
        items: list[dict[str, Any]] = [
            {"status": status, **(item if isinstance(item, dict) else {"path": item})}
            for status, sub in raw_changes.items()
            if isinstance(sub, list)
            for item in sub
        ]
    else:
        items = [c if isinstance(c, dict) else {"path": c} for c in raw_changes]

    def _ctype(c: dict[str, Any]) -> str:
        t = str(c.get("type") or c.get("status") or "").strip().lower()
        return "removed" if t == "deleted" else t

    filtered: list[dict[str, Any]] = []
    for c in items:
        p = str(c.get("file_path") or c.get("path") or "")
        old_p = str(c.get("old_file") or "")
        if clean_path and not (_matches_path_prefix(p, clean_path) or _matches_path_prefix(old_p, clean_path)):
            continue
        if wanted_types and _ctype(c) not in wanted_types:
            continue
        filtered.append(c)

    removed_dirs = list(res.get("removed_dirs") or [])
    if clean_path and removed_dirs:
        removed_dirs = [d for d in removed_dirs if _matches_path_prefix(str(d.get("dir") or ""), clean_path)]

    if group_by == "dir":
        buckets: dict[str, dict[str, int]] = {}
        for c in filtered:
            p = str(c.get("file_path") or c.get("path") or "")
            d = posixpath.dirname(p) or "."
            bucket = buckets.setdefault(d, {"total": 0, "added": 0, "removed": 0, "modified": 0, "renamed": 0})
            bucket["total"] += 1
            ct = _ctype(c)
            if ct in bucket:
                bucket[ct] += 1
        dirs_list = [
            {"dir": d, **counts}
            for d, counts in sorted(buckets.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
        ]
        page, total, truncated = paginate_items(dirs_list, limit, offset)
        out: dict[str, Any] = {
            "repo": get_active_repo_name(),
            "version_a": va,
            "version_b": vb,
            "summary": res.get("summary"),
            "group_by": "dir",
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "dirs": page,
        }
        if clean_path:
            out["path"] = clean_path
        if wanted_types:
            out["change_type"] = sorted(wanted_types)
        if removed_dirs and (not wanted_types or "removed" in wanted_types):
            out["removed_dirs"] = removed_dirs[:100]
        return out

    page, total, truncated = paginate_items(filtered, limit, offset)
    out = {
        "repo": get_active_repo_name(),
        "version_a": va,
        "version_b": vb,
        "summary": res.get("summary"),
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        "changes": page,
    }
    if clean_path:
        out["path"] = clean_path
    if wanted_types:
        out["change_type"] = sorted(wanted_types)
    if removed_dirs and (not wanted_types or "removed" in wanted_types):
        out["removed_dirs"] = removed_dirs[:50]
    return out


@router.get("/diff/blobs", dependencies=[Depends(require_feature("compare"))])
def get_blob_diff(
    version_a: Annotated[str, Query(min_length=1, max_length=256)],
    path_a: Annotated[str, Query(min_length=1, max_length=512)],
    version_b: Annotated[str, Query(min_length=1, max_length=256)],
    path_b: Annotated[str, Query(min_length=1, max_length=512)],
) -> dict[str, Any]:
    """Bounded line diff between any two repository file paths at any two revisions."""
    va = safe_rev(version_a, "version_a")
    vb = safe_rev(version_b, "version_b")
    clean_a = _validate_rel_path(path_a, allow_empty=False)
    clean_b = _validate_rel_path(path_b, allow_empty=False)
    res = _diff_service.get_blob_diff(va, clean_a, vb, clean_b)
    return {"repo": get_active_repo_name(), **res}


@router.get("/diff/maintainers", dependencies=[Depends(require_feature("compare", "maintainers"))])
def get_maintainers_diff(
    version_a: Annotated[str | None, Query(max_length=256)] = None,
    version_b: Annotated[str | None, Query(max_length=256)] = None,
    a: Annotated[str | None, Query(max_length=256)] = None,
    b: Annotated[str | None, Query(max_length=256)] = None,
    change: Annotated[
        list[str] | None,
        Query(description="Filter by delta kind (`added`, `removed`, `renamed`, `changed`, `files_removed`)."),
    ] = None,
    q: Annotated[str, Query(max_length=256, description="Filter sections by name, file pattern, or maintainer.")] = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Semantic MAINTAINERS section diff between two revisions."""
    va, vb = _resolve_pair(version_a, version_b, a, b)
    wanted = _parse_csv_filter(
        change,
        allowed={"added", "removed", "renamed", "changed", "files_removed"},
        label="change",
    )
    needle = q.strip().lower()
    res = _diff_service.get_maintainers_diff(va, vb)

    def _matches_q(item: dict[str, Any]) -> bool:
        if not needle:
            return True
        fields = [
            item.get("name"),
            item.get("old_name"),
            item.get("new_name"),
            *(item.get("files") or ()),
            *(item.get("files_before") or ()),
            *(item.get("files_after") or ()),
            *(item.get("files_removed") or ()),
            *(item.get("files_added") or ()),
            *(item.get("maintainers") or ()),
        ]
        return any(needle in str(f or "").lower() for f in fields)

    ordered: list[tuple[str, dict[str, Any]]] = []
    if not wanted or "removed" in wanted:
        for item in res.get("removed") or []:
            if _matches_q(item):
                ordered.append(("removed", item))
    if not wanted or "renamed" in wanted:
        for item in res.get("renamed") or []:
            if _matches_q(item):
                ordered.append(("renamed", item))
    if not wanted or "changed" in wanted or "files_removed" in wanted:
        for item in res.get("changed") or []:
            if "files_removed" in wanted and "changed" not in wanted and not (
                item.get("files_removed") or item.get("patterns_removed")
            ):
                continue
            if _matches_q(item):
                ordered.append(("changed", item))
    if not wanted or "added" in wanted:
        for item in res.get("added") or []:
            if _matches_q(item):
                ordered.append(("added", item))

    page, total, truncated = paginate_items(ordered, limit, offset)
    buckets: dict[str, list[dict[str, Any]]] = {"removed": [], "renamed": [], "changed": [], "added": []}
    for kind, item in page:
        buckets[kind].append(item)

    return {
        "repo": get_active_repo_name(),
        "version_a": res.get("v1", va),
        "version_b": res.get("v2", vb),
        "commit_a": res.get("commit_a"),
        "commit_b": res.get("commit_b"),
        "summary": res.get("summary"),
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        **buckets,
    }


@router.get("/diff/kconfig", dependencies=[Depends(require_feature("compare", "kconfig"))])
def get_kconfig_diff(
    version_a: Annotated[str | None, Query(max_length=256)] = None,
    version_b: Annotated[str | None, Query(max_length=256)] = None,
    a: Annotated[str | None, Query(max_length=256)] = None,
    b: Annotated[str | None, Query(max_length=256)] = None,
    change: Annotated[
        list[str] | None,
        Query(description="Filter symbols by change (`added`, `removed`, `changed`, `transitional`)."),
    ] = None,
    q: Annotated[str, Query(max_length=256, description="Filter symbols by name, Kconfig path, or prompt.")] = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Kconfig symbol definitions added, removed, and changed between two revisions (paginated)."""
    va, vb = _resolve_pair(version_a, version_b, a, b)
    wanted = _parse_csv_filter(
        change,
        allowed={"added", "removed", "changed", "transitional"},
        label="change",
    )
    needle = q.strip().lower()
    res = _diff_service.get_kconfig_diff(va, vb)

    if "symbols" not in res:
        return {
            "repo": get_active_repo_name(),
            **res,
            "limit": limit,
            "offset": offset,
            "truncated": False,
        }

    symbols = list(res.get("symbols") or [])
    if wanted:
        symbols = [
            s
            for s in symbols
            if s.get("change") in wanted
            or ("transitional" in wanted and (s.get("marked_transitional") or s.get("was_transitional")))
        ]
    if needle:
        def _sym_matches(s: dict[str, Any]) -> bool:
            if needle in str(s.get("name") or "").lower():
                return True
            if needle in str(s.get("likely_renamed_to") or "").lower():
                return True
            if needle in str(s.get("likely_renamed_from") or "").lower():
                return True
            for side in ("before", "after"):
                for d in s.get(side) or ():
                    if needle in str(d.get("file") or "").lower() or needle in str(d.get("prompt") or "").lower():
                        return True
            return False

        symbols = [s for s in symbols if _sym_matches(s)]

    page, total, truncated = paginate_items(symbols, limit, offset)
    return {
        "repo": get_active_repo_name(),
        "v1": res.get("v1", va),
        "v2": res.get("v2", vb),
        "summary": res.get("summary"),
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        "added": [s["name"] for s in page if s.get("change") == "added"],
        "removed": [s["name"] for s in page if s.get("change") == "removed"],
        "changed": [s["name"] for s in page if s.get("change") == "changed"],
        "symbols": page,
        "files": res.get("files", []),
        "unindexed_files": res.get("unindexed_files", []),
    }


@router.get("/diff/kapi", dependencies=[Depends(require_feature("kapi", "compare"))])
def get_kapi_diff(
    version_a: Annotated[str | None, Query(max_length=256)] = None,
    version_b: Annotated[str | None, Query(max_length=256)] = None,
    a: Annotated[str | None, Query(max_length=256)] = None,
    b: Annotated[str | None, Query(max_length=256)] = None,
    arch: Annotated[str, Query(max_length=64)] = DEFAULT_ARCH,
    kinds: Annotated[str, Query(max_length=256)] = "",
) -> Any:
    """Kernel API changelog (`syscalls`, `exports`, `params`, `tracepoints`, `modules`) between two revisions."""
    va, vb = _resolve_pair(version_a, version_b, a, b)
    kind_list = [x.strip() for x in kinds.split(",") if x.strip()]
    return _with_repo(job_answer(kapi_diff_service.diff(va, vb, arch, kind_list)))


@router.get("/diff/man", dependencies=[Depends(require_feature("man", "compare"))])
def get_man_diff(
    version_a: Annotated[str | None, Query(max_length=256)] = None,
    version_b: Annotated[str | None, Query(max_length=256)] = None,
    a: Annotated[str | None, Query(max_length=256)] = None,
    b: Annotated[str | None, Query(max_length=256)] = None,
    path: Annotated[str | None, Query(max_length=256, description="Man-pages repository-relative path.")] = None,
    path_a: Annotated[str | None, Query(max_length=256)] = None,
    path_b: Annotated[str | None, Query(max_length=256)] = None,
    q: Annotated[str, Query(max_length=256)] = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Linux man-pages entries added, modified, or deleted between two revisions."""
    va, vb = _resolve_pair(version_a, version_b, a, b)
    clean_p = _validate_man_rel_path(path) if path else None
    clean_pa = _validate_man_rel_path(path_a) if path_a else None
    clean_pb = _validate_man_rel_path(path_b) if path_b else None
    if (clean_pa and not clean_pb) or (clean_pb and not clean_pa):
        raise HTTPException(status_code=400, detail="Provide both `path_a` and `path_b` when comparing two man page blobs.")
    if clean_pa and clean_pb:
        entry = man_service._man_repo_or_404()
        with man_service.using_repo(entry["name"]):
            blob_res = _diff_service.get_blob_diff(va, clean_pa, vb, clean_pb)
        return {"repo": get_active_repo_name(), "man_repo": entry["name"], **blob_res}

    res = man_service.diff(va, vb)
    entries = list(res.get("entries") or [])
    if clean_p:
        entries = [
            e
            for e in entries
            if e.get("path") == clean_p or e.get("path_a") == clean_p or e.get("path_b") == clean_p
        ]
    needle = q.strip().lower()
    if needle:
        entries = [
            e
            for e in entries
            if needle in str(e.get("name") or "").lower()
            or needle in str(e.get("path") or "").lower()
            or needle in str(e.get("summary") or "").lower()
        ]
    page, total, truncated = paginate_items(entries, limit, offset)
    return {
        "repo": get_active_repo_name(),
        "man_repo": res.get("repo"),
        "version_a": va,
        "version_b": vb,
        "a": res.get("a", va),
        "b": res.get("b", vb),
        "commit_a": res.get("commit_a"),
        "commit_b": res.get("commit_b"),
        "source": res.get("source"),
        "summary": res.get("summary"),
        **({"path": clean_p} if clean_p else {}),
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        "entries": page,
    }
