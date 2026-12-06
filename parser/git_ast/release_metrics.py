"""parser/git_ast/release_metrics.py - Extensible release-stats metric registry and shared aggregation.

Single source of truth for release-statistics metrics across the parser pipeline, database reader,
webapp backend/frontend, AI REST API, and MCP server:
- Metric specifications (`RELEASE_METRICS`, `METRIC_SPECS`, `ReleaseMetric`)
- Employer resolution (`resolve_employer`) over `webapp/backend/data/email_domains.json`
- Shared pure aggregation and deterministic ranking (`aggregate_release_metrics`, `rank_release_metrics`)
  used identically by both precomputed DB reads and on-the-fly Git computation.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from parser.git_ast.git_types import CommitRole

DEFAULT_METRIC = "commits"
ReleaseMetric = Literal["commits", "lines_changed", "lines_added", "lines_removed", "kconfig_added"]

_ROLE_NAMES: dict[int, str] = {
    int(CommitRole.REVIEWED_BY): "reviewed_by",
    int(CommitRole.TESTED_BY): "tested_by",
    int(CommitRole.REPORTED_BY): "reported_by",
    int(CommitRole.SIGNED_OFF_BY): "signed_off_by",
    int(CommitRole.ACKED_BY): "acked_by",
}

DEFAULT_DOMAINS_FILE = Path(__file__).resolve().parents[2] / "webapp" / "backend" / "data" / "email_domains.json"
_DOMAINS_CACHE: dict[Path, dict[str, Any]] = {}


@dataclass(frozen=True, slots=True)
class ReleaseMetricSpec:
    """Declarative specification for one release-statistics ranking metric."""

    key: str
    label: str
    short_label: str
    unit: str
    unit_plural: str
    description: str
    has_line_breakdown: bool
    value_fn: Callable[[Mapping[str, Any]], int]


def _val_commits(row: Mapping[str, Any]) -> int:
    return int(row.get("commits", 0) or 0)


def _val_lines_changed(row: Mapping[str, Any]) -> int:
    return int(row.get("lines_added", 0) or 0) + int(row.get("lines_removed", 0) or 0)


def _val_lines_added(row: Mapping[str, Any]) -> int:
    return int(row.get("lines_added", 0) or 0)


def _val_lines_removed(row: Mapping[str, Any]) -> int:
    return int(row.get("lines_removed", 0) or 0)


def _val_kconfig_added(row: Mapping[str, Any]) -> int:
    return int(row.get("kconfig_added", 0) or 0)


RELEASE_METRICS: tuple[ReleaseMetricSpec, ...] = (
    ReleaseMetricSpec(
        key="commits",
        label="Commits",
        short_label="commits",
        unit="commit",
        unit_plural="commits",
        description="Non-merge commits authored in the release.",
        has_line_breakdown=False,
        value_fn=_val_commits,
    ),
    ReleaseMetricSpec(
        key="lines_changed",
        label="Lines Changed",
        short_label="lines changed",
        unit="line",
        unit_plural="lines",
        description="Total line churn (insertions + deletions) across authored non-merge commits.",
        has_line_breakdown=True,
        value_fn=_val_lines_changed,
    ),
    ReleaseMetricSpec(
        key="lines_added",
        label="Lines Added",
        short_label="lines added",
        unit="line added",
        unit_plural="lines added",
        description="Lines inserted (+) across authored non-merge commits.",
        has_line_breakdown=True,
        value_fn=_val_lines_added,
    ),
    ReleaseMetricSpec(
        key="lines_removed",
        label="Lines Removed",
        short_label="lines removed",
        unit="line removed",
        unit_plural="lines removed",
        description="Lines deleted (-) across authored non-merge commits.",
        has_line_breakdown=True,
        value_fn=_val_lines_removed,
    ),
    ReleaseMetricSpec(
        key="kconfig_added",
        label="Kconfig Added",
        short_label="Kconfig symbols",
        unit="symbol",
        unit_plural="symbols",
        description="Newly added config/menuconfig Kconfig symbols, deduplicated per author and per employer.",
        has_line_breakdown=False,
        value_fn=_val_kconfig_added,
    ),
)

METRIC_SPECS: dict[str, ReleaseMetricSpec] = {spec.key: spec for spec in RELEASE_METRICS}
METRIC_KEYS: tuple[str, ...] = tuple(spec.key for spec in RELEASE_METRICS)
METRIC_PATTERN: str = "^(" + "|".join(re.escape(k) for k in METRIC_KEYS) + ")$"


def normalize_metric(metric: str | None) -> str:
    """Validate and normalize a metric key, defaulting None/empty to DEFAULT_METRIC."""
    if metric is None:
        return DEFAULT_METRIC
    clean = str(metric).strip().lower()
    if not clean:
        return DEFAULT_METRIC
    if clean not in METRIC_SPECS:
        allowed = ", ".join(METRIC_KEYS)
        raise ValueError(f"Unsupported release-stats metric {metric!r}; expected one of: {allowed}")
    return clean


def get_metric_spec(metric: str | None) -> ReleaseMetricSpec:
    """Return the ReleaseMetricSpec for `metric` (validating via normalize_metric)."""
    return METRIC_SPECS[normalize_metric(metric)]


def metrics_metadata() -> list[dict[str, Any]]:
    """Serializable metric catalog for Webapp, AI REST API, and frontend dropdowns."""
    return [
        {
            "key": spec.key,
            "label": spec.label,
            "short_label": spec.short_label,
            "unit": spec.unit,
            "unit_plural": spec.unit_plural,
            "description": spec.description,
            "has_line_breakdown": spec.has_line_breakdown,
        }
        for spec in RELEASE_METRICS
    ]


def clear_employer_cache() -> None:
    """Clear cached domain mappings so updated `email_domains.json` files are reloaded."""
    _DOMAINS_CACHE.clear()


def _load_domains(domains_file: Path | None = None) -> dict[str, Any]:
    path = domains_file or DEFAULT_DOMAINS_FILE
    cached = _DOMAINS_CACHE.get(path)
    if cached is not None:
        return cached
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {"domains": {}, "personal": []}
    except (OSError, ValueError):
        data = {"domains": {}, "personal": []}
    _DOMAINS_CACHE[path] = data
    return data


def resolve_employer(email: str | None, *, domains_file: Path | None = None) -> str:
    """Resolve an email address to its organization using `email_domains.json` (subdomains included)."""
    raw = email or ""
    domain = raw.rsplit("@", 1)[-1].strip().lower().strip(">")
    if not domain or "@" not in raw:
        return "(Individual / unknown)"
    mapping = _load_domains(domains_file)
    if domain in set(mapping.get("personal", [])):
        return "(Individual / unknown)"
    domains = mapping.get("domains", {})
    parts = domain.split(".")
    for i in range(len(parts) - 1):
        org = domains.get(".".join(parts[i:]))
        if org:
            return str(org)
    return f"({domain})"


def aggregate_release_metrics(
    role_entries: Iterable[tuple[str, str, str, int, int, int, int]],
    kconfig_entries: Iterable[tuple[str, str, str]] = (),
    *,
    employer_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Aggregate per-identity, per-role, and per-employer release metrics from unified entries.

    `role_entries`: iterable of `(identity_key, name, email, role_type, commits, lines_added, lines_removed)`.
    `kconfig_entries`: iterable of `(identity_key, email, symbol)` for newly added Kconfig symbols.
    """
    emp_fn = employer_fn or resolve_employer
    author_stats: dict[str, dict[str, Any]] = {}
    role_counts: dict[str, Counter[str]] = {name: Counter() for name in _ROLE_NAMES.values()}
    employer_stats: dict[str, dict[str, Any]] = {}
    all_kconfig_syms: set[str] = set()
    alias_weights: dict[str, Counter[tuple[str, str]]] = {}

    def _ensure_author(ident: str) -> dict[str, Any]:
        entry = author_stats.get(ident)
        if entry is None:
            entry = {"commits": 0, "lines_added": 0, "lines_removed": 0, "kconfig_syms": set()}
            author_stats[ident] = entry
        return entry

    def _ensure_employer(org: str) -> dict[str, Any]:
        entry = employer_stats.get(org)
        if entry is None:
            entry = {"commits": 0, "authors": set(), "lines_added": 0, "lines_removed": 0, "kconfig_syms": set()}
            employer_stats[org] = entry
        return entry

    for ident, name, email, role_type, commits, added, removed in role_entries:
        c = int(commits or 0)
        la = int(added or 0)
        lr = int(removed or 0)
        alias_weights.setdefault(ident, Counter())[(name, email)] += c
        if int(role_type) == int(CommitRole.AUTHOR):
            ast = _ensure_author(ident)
            ast["commits"] += c
            ast["lines_added"] += la
            ast["lines_removed"] += lr
            if c > 0 or la > 0 or lr > 0:
                org = emp_fn(email)
                est = _ensure_employer(org)
                est["commits"] += c
                est["lines_added"] += la
                est["lines_removed"] += lr
                est["authors"].add(ident)
        elif (role_name := _ROLE_NAMES.get(int(role_type))) is not None:
            role_counts[role_name][ident] += c

    for ident, email, sym in kconfig_entries:
        clean_sym = (sym or "").strip()
        if not clean_sym:
            continue
        _ensure_author(ident)["kconfig_syms"].add(clean_sym)
        all_kconfig_syms.add(clean_sym)
        org = emp_fn(email)
        est = _ensure_employer(org)
        est["kconfig_syms"].add(clean_sym)
        est["authors"].add(ident)

    names: dict[str, tuple[str, str]] = {}
    for ident, weights in alias_weights.items():
        best_pair, _ = min(weights.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
        names[ident] = best_pair

    return {
        "author_stats": author_stats,
        "role_counts": role_counts,
        "employer_stats": employer_stats,
        "all_kconfig_syms": all_kconfig_syms,
        "names": names,
    }


def _top_role(counter: Counter[str], names: Mapping[str, tuple[str, str]], total_commits: int, limit: int) -> list[dict[str, Any]]:
    top = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [
        {
            "person": names.get(k, (k, ""))[0],
            "email": names.get(k, ("", ""))[1],
            "count": n,
            "share": round(n / total_commits, 4) if total_commits else 0,
        }
        for k, n in top
    ]


def rank_release_metrics(
    aggregated: Mapping[str, Any],
    *,
    metric: str | None = DEFAULT_METRIC,
    total_commits: int | None = None,
    top_authors_limit: int = 25,
    top_roles_limit: int = 25,
    top_employers_limit: int = 40,
) -> dict[str, Any]:
    """Produce ranked Developers, role lists, and By Employer entries for the active metric."""
    spec = get_metric_spec(metric)
    author_stats: Mapping[str, Mapping[str, Any]] = aggregated["author_stats"]
    role_counts: Mapping[str, Counter[str]] = aggregated["role_counts"]
    employer_stats: Mapping[str, Mapping[str, Any]] = aggregated["employer_stats"]
    all_kconfig_syms: set[str] = aggregated["all_kconfig_syms"]
    names: Mapping[str, tuple[str, str]] = aggregated["names"]

    author_commits_total = sum(int(st["commits"]) for st in author_stats.values())
    commits_denom = author_commits_total if total_commits is None else int(total_commits)

    if spec.key == "kconfig_added":
        metric_total = len(all_kconfig_syms)
    else:
        metric_total = sum(
            spec.value_fn(
                {
                    "commits": st["commits"],
                    "lines_added": st["lines_added"],
                    "lines_removed": st["lines_removed"],
                    "kconfig_added": len(st["kconfig_syms"]),
                }
            )
            for st in author_stats.values()
        )

    author_rows: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for ident, st in author_stats.items():
        c = int(st["commits"])
        la = int(st["lines_added"])
        lr = int(st["lines_removed"])
        ka = len(st["kconfig_syms"])
        val = spec.value_fn({"commits": c, "lines_added": la, "lines_removed": lr, "kconfig_added": ka})
        if val <= 0:
            continue
        pname, pemail = names.get(ident, (ident, ""))
        row = {
            "person": pname,
            "email": pemail,
            "count": val,
            "value": val,
            "share": round(val / metric_total, 4) if metric_total else 0,
            "commits": c,
            "lines_added": la,
            "lines_removed": lr,
            "lines_changed": la + lr,
            "kconfig_added": ka,
        }
        author_rows.append(((-val, -c, ident), row))
    author_rows.sort(key=lambda item: item[0])
    top_authors = [row for _, row in author_rows[:top_authors_limit]]

    employer_rows: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for org, est in employer_stats.items():
        c = int(est["commits"])
        la = int(est["lines_added"])
        lr = int(est["lines_removed"])
        ka = len(est["kconfig_syms"])
        val = spec.value_fn({"commits": c, "lines_added": la, "lines_removed": lr, "kconfig_added": ka})
        if val <= 0:
            continue
        row = {
            "org": org,
            "commits": c,
            "authors": len(est["authors"]),
            "value": val,
            "share": round(val / metric_total, 4) if metric_total else 0,
            "lines_added": la,
            "lines_removed": lr,
            "lines_changed": la + lr,
            "kconfig_added": ka,
        }
        employer_rows.append(((-val, -c, org), row))
    employer_rows.sort(key=lambda item: item[0])
    top_employers = [row for _, row in employer_rows[:top_employers_limit]]

    top = {
        "authors": top_authors,
        "reviewers": _top_role(role_counts["reviewed_by"], names, commits_denom, top_roles_limit),
        "testers": _top_role(role_counts["tested_by"], names, commits_denom, top_roles_limit),
        "reporters": _top_role(role_counts["reported_by"], names, commits_denom, top_roles_limit),
        "ackers": _top_role(role_counts["acked_by"], names, commits_denom, top_roles_limit),
        "signers": _top_role(role_counts["signed_off_by"], names, commits_denom, top_roles_limit),
    }

    return {
        "metric": spec.key,
        "metric_label": spec.label,
        "metric_short_label": spec.short_label,
        "metric_total": metric_total,
        "kconfig_added": len(all_kconfig_syms),
        "available_metrics": metrics_metadata(),
        "top": top,
        "employers": top_employers,
        "authors_count": sum(1 for st in author_stats.values() if int(st["commits"]) > 0),
        "author_commits": {ident: int(st["commits"]) for ident, st in author_stats.items() if int(st["commits"]) > 0},
        "names": names,
    }
