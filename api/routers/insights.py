"""api/routers/insights.py - Stable backport gaps, merge windows, subsystem health, release CVE reports, and watch change checks."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from api.config import (
    get_active_repo_name,
    paginate_items,
    require_feature,
    resolve_version,
)
from api.routers.common import _with_repo, cve_service
from parser.git_ast.release_metrics import DEFAULT_METRIC, ReleaseMetric, normalize_metric
from webapp.backend.routers.insights import job_answer
from webapp.backend.security.git import safe_rev
from webapp.backend.services import insights_service, stable_service, watch_service

router = APIRouter()


class WatchChangesRequest(BaseModel):
    """Stateless read-only watch-list change check between two revisions (`from` and `to`)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_rev: str = Field(..., alias="from", min_length=1, max_length=256, description="Base revision (tag, branch, or commit SHA).")
    to_rev: str = Field(..., alias="to", min_length=1, max_length=256, description="Target revision (tag, branch, or commit SHA).")
    items: list[dict[str, Any]] = Field(..., max_length=200, description="Watched items (`file`, `dir`, `symbol`, `kconfig`, `section`).")


@router.get("/insights/stable", dependencies=[Depends(require_feature("insights", "stable"))])
def get_stable_backport_gaps(
    series: Annotated[str, Query(max_length=256)] = "",
    mode: Annotated[str, Query(pattern="^(auto|series|summary|missing)$")] = "auto",
    from_ref: Annotated[str | None, Query(max_length=256)] = None,
    to_ref: Annotated[str | None, Query(max_length=256)] = None,
    version: Annotated[str | None, Query(max_length=256)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """Stable series list (`mode='series'`), stable series summary metrics (`mode='summary'`), or missing backport candidates (`mode='missing'`)."""
    clean_series = series.strip()
    eff_mode = mode
    if eff_mode == "auto":
        if not clean_series and not from_ref and not to_ref:
            eff_mode = "series"
        elif from_ref or to_ref:
            eff_mode = "summary"
        else:
            eff_mode = "missing"

    if eff_mode == "series":
        rows = stable_service.stable_series()
        page, total, truncated = paginate_items(rows, limit, offset)
        return {
            "repo": get_active_repo_name(),
            "mode": "series",
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "series": page,
        }

    target = safe_rev(clean_series or resolve_version(version), "series")
    if eff_mode == "summary":
        if from_ref is not None:
            safe_rev(from_ref, "from_ref")
        if to_ref is not None:
            safe_rev(to_ref, "to_ref")
        res = stable_service.stable_summary(target, from_ref=from_ref, to_ref=to_ref)
        return {"repo": get_active_repo_name(), "mode": "summary", **res}

    def _shape_missing(r: dict[str, Any]) -> dict[str, Any]:
        cands = list(r.get("candidates") or [])
        page, total, truncated = paginate_items(cands, limit, offset)
        return {
            "repo": get_active_repo_name(),
            "mode": "missing",
            **{k: v for k, v in r.items() if k != "candidates"},
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "candidates": page,
        }

    return _with_repo(job_answer(stable_service.missing_report(target, wait=2.0), _shape_missing))


@router.get("/insights/release-stats", dependencies=[Depends(require_feature("insights", "commits"))])
def get_release_stats(
    version: Annotated[
        str | None,
        Query(max_length=256, description="Release tag (`vX.Y`, `vX.Y-rcN`, `vX.Y.Z`) or `latest` (default: latest indexed mainline release)."),
    ] = None,
    cycle: Annotated[
        bool,
        Query(description="On `-rc` or `latest`, report the whole release cycle instead of the candidate delta."),
    ] = False,
    metric: Annotated[
        ReleaseMetric,
        Query(description="Ranking metric: `commits` (default), `lines_changed`, `lines_added`, `lines_removed`, or `kconfig_added`."),
    ] = DEFAULT_METRIC,  # type: ignore[assignment]
    compute_on_the_fly: Annotated[
        bool,
        Query(description="Recompute dynamically from Git instead of reading precomputed DB rows."),
    ] = False,
    limit: Annotated[
        int,
        Query(ge=1, le=200, description="Max ranked authors and employers (1..200)."),
    ] = 25,
) -> Any:
    """Release statistics, ranked developers, and employers across extensible metrics (`commits`, `lines_changed`, `lines_added`, `lines_removed`, `kconfig_added`)."""
    ver = resolve_version(version)
    try:
        norm_metric = normalize_metric(metric)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _shape(r: dict[str, Any]) -> dict[str, Any]:
        top = {k: list(v[:limit]) if isinstance(v, list) else v for k, v in (r.get("top") or {}).items()}
        employers = list((r.get("employers") or [])[:limit])
        return {
            "repo": get_active_repo_name(),
            **{k: v for k, v in r.items() if k not in ("top", "employers")},
            "limit": limit,
            "top": top,
            "employers": employers,
        }

    return _with_repo(
        job_answer(
            insights_service.release_stats(
                ver,
                wait=2.0,
                cycle=cycle,
                metric=norm_metric,
                compute_on_the_fly=compute_on_the_fly,
            ),
            _shape,
        )
    )


@router.get("/insights/merge-window", dependencies=[Depends(require_feature("insights", "commits"))])
def get_merge_window(
    version: Annotated[
        str | None,
        Query(
            max_length=256,
            description="Final release tag (`vX.Y`, `<prefix>X.Y`), any `-rc` tag of an unreleased cycle, or `latest` (defaults to latest indexed mainline release).",
        ),
    ] = None,
    q: Annotated[
        str,
        Query(max_length=256, description="Filter pulls by subject, sender, ref, source URL, or subsystem name."),
    ] = "",
    section: Annotated[
        str,
        Query(max_length=256, description="Filter pulls to matching MAINTAINERS subsystem names."),
    ] = "",
    after_rc1: Annotated[
        bool | None,
        Query(description="Filter pulls by timing relative to `-rc1` (`true` = after rc1, `false` = before rc1)."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """Merge-window pull requests for a release cycle (`vX.Y`, any `-rc` of an unreleased cycle, or `latest`)."""
    ver = resolve_version(version)
    needle = q.strip().lower()
    sec_needle = section.strip().lower()

    def _shape(r: dict[str, Any]) -> dict[str, Any]:
        pulls = list(r.get("pulls") or [])
        if needle:
            pulls = [
                p
                for p in pulls
                if needle
                in " ".join(
                    (
                        str(p.get("subject") or ""),
                        str(p.get("sender") or ""),
                        str(p.get("ref") or ""),
                        str(p.get("source_url") or ""),
                        str((p.get("section") or {}).get("name") or ""),
                    )
                ).lower()
            ]
        if sec_needle:
            pulls = [
                p
                for p in pulls
                if sec_needle in str((p.get("section") or {}).get("name") or "").lower()
            ]
        if after_rc1 is not None:
            pulls = [p for p in pulls if bool(p.get("after_rc1")) is after_rc1]
        page, total, truncated = paginate_items(pulls, limit, offset)
        return {
            "repo": get_active_repo_name(),
            **{k: v for k, v in r.items() if k != "pulls"},
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "pulls": page,
        }

    return _with_repo(job_answer(insights_service.merge_window(ver, wait=2.0), _shape))


@router.get("/insights/subsystems", dependencies=[Depends(require_feature("insights", "maintainers"))])
def get_subsystem_health(
    version: Annotated[str | None, Query(max_length=256)] = None,
    window: Annotated[int, Query(ge=1, le=12)] = 4,
    sec_id: Annotated[int | None, Query(ge=1)] = None,
    q: Annotated[str, Query(max_length=256)] = "",
    flag: Annotated[str, Query(max_length=64)] = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """MAINTAINERS subsystem health over the last `window` releases: commits, authors, review coverage, bus factor, and risk flags."""
    ver = resolve_version(version)
    needle = q.strip().lower()
    flag_clean = flag.strip()

    def _shape(r: dict[str, Any]) -> dict[str, Any]:
        sections = list(r.get("sections") or [])
        if sec_id is not None:
            sec = next((s for s in sections if s.get("sec_id") == sec_id), None)
            if sec is None:
                raise HTTPException(status_code=404, detail=f"Section {sec_id} is not in the MAINTAINERS of {ver}")
            return {
                "repo": get_active_repo_name(),
                "mode": "section",
                "release": r.get("release", ver),
                "window": r.get("window"),
                "section": sec,
            }
        if needle:
            sections = [s for s in sections if needle in str(s.get("name") or "").lower()]
        if flag_clean:
            sections = [s for s in sections if flag_clean in (s.get("flags") or [])]
        page, total, truncated = paginate_items(sections, limit, offset)
        return {
            "repo": get_active_repo_name(),
            "mode": "list",
            **{k: v for k, v in r.items() if k != "sections"},
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "sections": page,
        }

    return _with_repo(job_answer(insights_service.subsystem_health(ver, window, wait=2.0), _shape))


@router.get("/insights/removals", dependencies=[Depends(require_feature("insights", "commits"))])
def get_release_removals(
    version: Annotated[str | None, Query(max_length=256)] = None,
    version_a: Annotated[str | None, Query(max_length=256)] = None,
    version_b: Annotated[str | None, Query(max_length=256)] = None,
    from_rev: Annotated[str | None, Query(alias="from", max_length=256)] = None,
    to_rev: Annotated[str | None, Query(alias="to", max_length=256)] = None,
    cycle: Annotated[bool, Query(description="On an `-rc` tag, span from the previous final release instead of prior `-rc`.")] = False,
    q: Annotated[str, Query(max_length=256, description="Filter by subsystem, symbol, directory, pattern, or commit subject.")] = "",
    section: Annotated[str, Query(max_length=256, description="Filter to matching MAINTAINERS subsystem names.")] = "",
    include_renamed: Annotated[bool, Query(description="Include renamed, moved, consolidated, and transitional items.")] = True,
    include_files: Annotated[bool, Query(description="Include raw deleted file path lists per subsystem/part.")] = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """Unified release/merge-window removals: removed subsystems, removed subsystem parts, Kconfig removals, deleted dirs, and removing commits."""
    eff_a = (version_a or from_rev or "").strip() or None
    eff_b = (version_b or to_rev or "").strip() or None
    if eff_a or eff_b:
        if not (eff_a and eff_b):
            raise HTTPException(status_code=400, detail="Provide both `version_a` and `version_b` (or `from` and `to`).")
        safe_rev(eff_a, "version_a")
        safe_rev(eff_b, "version_b")
        ver: str | None = None
    else:
        ver = resolve_version(version)

    needle = q.strip().lower()
    sec_needle = section.strip().lower()

    def _strip_files(item: dict[str, Any]) -> dict[str, Any]:
        if include_files:
            return dict(item)
        return {k: v for k, v in item.items() if k != "deleted_files"}

    def _matches_sec_q(name: str, item: dict[str, Any]) -> bool:
        if sec_needle and sec_needle not in name.lower():
            return False
        if not needle:
            return True
        if needle in name.lower():
            return True
        for k in ("patterns", "deleted_files"):
            if any(needle in str(v).lower() for v in item.get(k) or ()):
                return True
        for d in item.get("removed_dirs") or ():
            if needle in str(d.get("dir") or "").lower():
                return True
        for p in item.get("removed_patterns") or ():
            if needle in str(p.get("pattern") or "").lower():
                return True
        for kc in item.get("removed_kconfig") or ():
            if needle in str(kc.get("symbol") or "").lower() or needle in str(kc.get("file") or "").lower():
                return True
        for c in item.get("commits") or ():
            if needle in str(c.get("subject") or "").lower() or needle in str(c.get("commit_hash") or "").lower():
                return True
        return False

    def _matches_renamed(item: dict[str, Any]) -> bool:
        hay = " ".join(
            str(item.get(k) or "")
            for k in ("old_name", "new_name", "section", "pattern", "symbol", "replaced_by", "dir", "file")
        ).lower()
        if sec_needle and sec_needle not in hay:
            return False
        return not (needle and needle not in hay)

    def _shape(r: dict[str, Any]) -> dict[str, Any]:
        subs = [
            _strip_files(s)
            for s in r.get("removed_subsystems") or ()
            if _matches_sec_q(str(s.get("name") or ""), s)
        ]
        parts = [
            _strip_files(p)
            for p in r.get("removed_parts") or ()
            if _matches_sec_q(str(p.get("subsystem") or ""), p)
        ]
        combined = [("subsystem", s) for s in subs] + [("part", p) for p in parts]
        page, total, truncated = paginate_items(combined, limit, offset)
        page_subs = [item for kind, item in page if kind == "subsystem"]
        page_parts = [item for kind, item in page if kind == "part"]

        out: dict[str, Any] = {
            "repo": get_active_repo_name(),
            "version_a": r.get("version_a"),
            "version_b": r.get("version_b"),
            "commit_a": r.get("commit_a"),
            "commit_b": r.get("commit_b"),
            "summary": r.get("summary"),
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "removed_subsystems": page_subs,
            "removed_parts": page_parts,
        }
        if include_renamed:
            ren_all = [item for item in r.get("renamed_or_moved") or () if _matches_renamed(item)]
            ren_page = ren_all[:limit] if offset == 0 else []
            out["renamed_or_moved_total"] = len(ren_all)
            out["renamed_or_moved_truncated"] = offset == 0 and len(ren_all) > limit
            out["renamed_or_moved"] = ren_page
        return out

    return _with_repo(
        job_answer(
            insights_service.release_removals(
                ver, version_a=eff_a, version_b=eff_b, cycle=cycle, wait=2.0,
            ),
            _shape,
        )
    )


@router.get("/insights/cves", dependencies=[Depends(require_feature("insights", "cve"))])
def get_release_cve_report(
    version: Annotated[str | None, Query(max_length=256)] = None,
    state: Annotated[str, Query(pattern="^(|affected|possibly|fixed|unaffected)$")] = "",
    cvss_op: Annotated[str, Query(max_length=16)] = "",
    cvss_score: Annotated[float | None, Query(ge=0.0, le=10.0)] = None,
    include_unaffected: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """CVEs affecting, possibly affecting, fixed in, or unaffected by `version`, with optional `state`, `include_unaffected`, and CVSS filter."""
    ver = resolve_version(version)
    norm_op = cve_service.normalize_cvss_op(cvss_op)
    norm_score = cve_service.clamp_cvss_score(cvss_score)
    eff_include = include_unaffected or (state == "unaffected")

    def _shape(r: dict[str, Any]) -> dict[str, Any]:
        if r.get("ingested") is False:
            return {
                "repo": get_active_repo_name(),
                **{k: v for k, v in r.items() if k != "cves"},
                "configured": r.get("configured", True),
                "total": 0,
                "limit": limit,
                "offset": offset,
                "truncated": False,
                "cves": [],
            }
        raw_unaffected = (r.get("counts") or {}).get("unaffected")
        cvss_rows, counts, cvss_filter = cve_service.filter_report_by_cvss(
            r.get("cves", []),
            norm_op,
            norm_score,
            unaffected_count=raw_unaffected,
        )
        rows = [
            c for c in cvss_rows
            if (eff_include or c.get("state") != "unaffected") and (not state or c.get("state") == state)
        ]
        page, total, truncated = paginate_items(rows, limit, offset)
        out: dict[str, Any] = {
            "repo": get_active_repo_name(),
            **{k: v for k, v in r.items() if k != "cves"},
            "counts": counts,
            "configured": r.get("configured", True),
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "cves": page,
        }
        if cvss_filter is not None:
            out["cvss_filter"] = cvss_filter
        return out

    return _with_repo(job_answer(cve_service.report(ver, wait=2.0, include_unaffected=eff_include), _shape))


@router.post("/watch/changes")
def check_watched_changes(payload: WatchChangesRequest) -> dict[str, Any]:
    """Stateless read-only differential check between `from` and `to` revisions for watched files, dirs, symbols, Kconfig, or sections."""
    safe_rev(payload.from_rev, "from")
    safe_rev(payload.to_rev, "to")
    if len(payload.items) > 200:
        raise HTTPException(status_code=400, detail="items must be a list of at most 200 watches")
    res = watch_service.check_changes(
        {"from": payload.from_rev, "to": payload.to_rev, "items": payload.items}
    )
    return {"repo": get_active_repo_name(), **res}
