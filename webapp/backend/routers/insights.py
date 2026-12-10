"""webapp/backend/routers/insights.py - Insights reports (webapp/API.md section 4.10): stable backports,
release statistics, merge windows, subsystem health and security (CVE)."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from parser.git_ast.release_metrics import DEFAULT_METRIC, METRIC_KEYS, normalize_metric
from webapp.backend.config import require_feature
from webapp.backend.security.git import safe_rev
from webapp.backend.services.jobs import retry_after_ms

router = APIRouter(prefix="/webapi/insights", tags=["insights"], dependencies=[Depends(require_feature("insights"))])
NO_STORE = {"Cache-Control": "no-store"}


def job_answer(state: dict[str, Any], shape=None) -> Any:
    """200 with the result, 202 while building (section 2.15), 500 when the job failed."""
    if state.get("state") == "done":
        result = state.get("result")
        return shape(result) if shape else result
    if state.get("state") == "failed":
        raise HTTPException(status_code=500, detail=f"background job failed: {state.get('error') or 'unknown error'}")
    body = {"state": "building", "progress": state.get("progress") or {}, "retry_after_ms": retry_after_ms(state)}
    return JSONResponse(body, status_code=202, headers=NO_STORE)


@router.get("/resolve")
def resolve_insights_tag(
    rev: Annotated[str, Query(description="Release tag, 'latest', branch, or commit SHA")],
) -> JSONResponse:
    """Resolve a revision (tag, branch, or commit SHA) to the current release tag for Insights."""
    from webapp.backend.services.release_service import resolve_release_tag
    safe_rev(rev, "rev")
    return JSONResponse(resolve_release_tag(rev), headers=NO_STORE)


@router.get("/{version_name}/stable/series", dependencies=[Depends(require_feature("stable"))])
def get_stable_series(version_name: str) -> dict[str, Any]:
    """Releases that have stable tags (H2): [{series, stable_tags, last}], newest first."""
    from webapp.backend.services.stable_service import stable_series
    return {"series": stable_series()}


@router.get("/{version_name}/stable/missing", dependencies=[Depends(require_feature("stable"))])
def get_stable_missing(
    version_name: str,
    series: Annotated[str, Query(description="A release with stable tags, e.g. v3.0")],
    limit: Annotated[int, Query(ge=1, le=20000)] = 5000,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """Mainline commits marked for stable (Cc: stable covering the series) or fixing a commit the series
    contains, that no stable tag of the series carries (H2). A background job (202 while building)."""
    from webapp.backend.services.stable_service import missing_report
    safe_rev(series, "series")

    def shape(r: dict[str, Any]) -> dict[str, Any]:
        cands = r.get("candidates", [])
        return {**{k: v for k, v in r.items() if k != "candidates"}, "total": len(cands), "offset": offset,
                "candidates": cands[offset:offset + limit]}

    return job_answer(missing_report(series, wait=2.0), shape)


@router.get("/{version_name}/stable/summary", dependencies=[Depends(require_feature("stable"))])
def get_stable_summary(
    version_name: str,
    series: Annotated[str | None, Query(description="A release with stable tags, e.g. v3.0")] = None,
    from_ref: Annotated[str | None, Query(description="Exclusive lower release/stable tag bound")] = None,
    to_ref: Annotated[str | None, Query(description="Inclusive upper stable tag bound")] = None,
) -> dict[str, Any]:
    """Aggregated stable-series delta metrics (commits, backports, Fixes, Cc: stable, CVEs, lines, fix latency)."""
    from webapp.backend.services.stable_service import stable_summary

    target = series or version_name
    safe_rev(target, "series")
    if from_ref is not None:
        safe_rev(from_ref, "from_ref")
    if to_ref is not None:
        safe_rev(to_ref, "to_ref")
    return stable_summary(target, from_ref=from_ref, to_ref=to_ref)


@router.get("/{version_name}/release-stats", dependencies=[Depends(require_feature("commits"))])
def get_release_stats(
    version_name: str,
    cycle: Annotated[bool, Query(description="On a release candidate (or 'latest' past its first -rc): the stats of "
                                             "the release it belongs to, prospective while that release is untagged")] = False,
    metric: Annotated[str, Query(description=f"Ranking metric ({', '.join(METRIC_KEYS)})")] = DEFAULT_METRIC,
    compute_on_the_fly: Annotated[bool, Query(description="Bypass precomputed database rows and compute metrics dynamically from Git")] = False,
) -> Any:
    """Statistics of a release (H6): commits, merges, authors, first-timers, lines, Kconfig additions, days,
    -rc count, top authors / reviewers / testers / reporters / ackers / sign-offs, employers."""
    from webapp.backend.services.insights_service import release_stats
    safe_rev(version_name)
    try:
        norm_metric = normalize_metric(metric)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job_answer(release_stats(version_name, wait=2.0, cycle=cycle, metric=norm_metric, compute_on_the_fly=compute_on_the_fly))


@router.get("/release-stats/series", dependencies=[Depends(require_feature("commits"))])
def get_release_stats_series(
    tags: Annotated[list[str] | None, Query(alias="tag", description="Releases (repeatable, at most 40)")] = None,
) -> dict[str, Any]:
    """Trend data of several releases from cached statistics only; missing ones are queued (pending)."""
    from webapp.backend.services.insights_service import release_stats_series
    for t in tags or []:
        safe_rev(t)
    return {"series": release_stats_series(tags or [])}


@router.get("/{version_name}/merge-window", dependencies=[Depends(require_feature("commits"))])
def get_merge_window(version_name: str) -> Any:
    """The pulls merged for a release cycle (H5: final release, unreleased `-rc` cycle through latest `-rc`,
    or `latest`): per first-parent merge its source tree, ref, sender, commit count, top directories,
    MAINTAINERS section, [GIT PULL] thread and merge-window day; commits per day."""
    from webapp.backend.services.insights_service import merge_window
    safe_rev(version_name)
    return job_answer(merge_window(version_name, wait=2.0))


@router.get("/{version_name}/subsystems", dependencies=[Depends(require_feature("maintainers"))])
def get_subsystem_health(
    version_name: str,
    window: Annotated[int, Query(ge=1, le=12, description="Releases up to this one")] = 4,
) -> Any:
    """Health of every MAINTAINERS section over the last releases (H7): commits, authors, review coverage,
    bus factor, maintainer activity, flags."""
    from webapp.backend.services.insights_service import subsystem_health
    safe_rev(version_name)
    return job_answer(subsystem_health(version_name, window, wait=2.0))


@router.get("/{version_name}/subsystems/{sec_id}", dependencies=[Depends(require_feature("maintainers"))])
def get_subsystem_health_one(version_name: str, sec_id: int, window: Annotated[int, Query(ge=1, le=12)] = 4) -> Any:
    """One section of the health report (the Maintainers view's Health panel)."""
    from webapp.backend.services.insights_service import subsystem_health
    safe_rev(version_name)

    def pick(r: dict[str, Any]) -> dict[str, Any]:
        sec = next((s for s in r["sections"] if s["sec_id"] == sec_id), None)
        if sec is None:
            raise HTTPException(status_code=404, detail=f"Section {sec_id} is not in the MAINTAINERS of {version_name}")
        return {"release": r["release"], "window": r["window"], "section": sec}

    return job_answer(subsystem_health(version_name, window, wait=2.0), pick)


@router.get("/{version_name}/cves", dependencies=[Depends(require_feature("cve"))])
def get_release_cves(
    version_name: str,
    state: Annotated[str, Query(pattern="^(|affected|possibly|fixed|unaffected)$")] = "",
    cvss_op: Annotated[str, Query(description="CVSS comparison operator: lt, gt, eq, ge (<, >, =, >=, ≥)")] = "",
    cvss_score: Annotated[float | None, Query(description="CVSS threshold (0.0-10.0, clamped)")] = None,
    include_unaffected: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=50000)] = 50000,
) -> Any:
    """CVEs affecting a release, possibly affecting it, fixed in it, or unaffected by it (H4). {configured: false} without a CVE clone."""
    from webapp.backend.services.cve_service import (
        clamp_cvss_score,
        filter_report_by_cvss,
        normalize_cvss_op,
        report,
    )
    safe_rev(version_name)
    norm_op = normalize_cvss_op(cvss_op)
    norm_score = clamp_cvss_score(cvss_score)
    eff_include = include_unaffected or (state == "unaffected")

    def shape(r: dict[str, Any]) -> dict[str, Any]:
        if r.get("ingested") is False:
            return {**{k: v for k, v in r.items() if k != "cves"}, "configured": r.get("configured", True),
                    "total": 0, "cves": []}
        raw_unaffected = (r.get("counts") or {}).get("unaffected")
        cvss_rows, counts, cvss_filter = filter_report_by_cvss(
            r.get("cves", []),
            norm_op,
            norm_score,
            unaffected_count=raw_unaffected,
        )
        rows = [
            c for c in cvss_rows
            if (eff_include or c.get("state") != "unaffected") and (not state or c["state"] == state)
        ]
        out: dict[str, Any] = {
            **{k: v for k, v in r.items() if k != "cves"},
            "counts": counts,
            "configured": r.get("configured", True),
            "total": len(rows),
            "cves": rows[offset:offset + limit],
        }
        if cvss_filter is not None:
            out["cvss_filter"] = cvss_filter
        return out

    return job_answer(report(version_name, wait=2.0, include_unaffected=eff_include), shape)
