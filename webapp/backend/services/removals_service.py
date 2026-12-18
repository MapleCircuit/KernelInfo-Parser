"""webapp/backend/services/removals_service.py - Unified release & merge-window removals insight.

Combines tree deletions, directory collapses, semantic MAINTAINERS section/pattern deltas,
Kconfig symbol removals/transitional markers, and batched non-merge commit attribution into a
cached on-demand report (`get_release_insights(kind='removals')`, `GET /api/v1/insights/removals`).
"""
from __future__ import annotations

import datetime as _dt
import logging
import posixpath
import re
import subprocess
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException

from core.config import remaining_request_budget
from parser.git_ast.release_order import cycle_base_of, parse_tag, previous_in
from parser.maintainer_ast.maintainer_diff import diff_maintainers
from parser.maintainer_ast.maintainer_matcher import (
    CompiledSectionRules,
    MaintainerMatcher,
)
from parser.maintainer_ast.maintainer_types import (
    MaintainerSection,
    PatternRule,
    PatternType,
)
from webapp.backend.config import (
    get_active_insights_config,
    get_active_repo_name,
    get_repo_dir,
)
from webapp.backend.security.git import safe_rev
from webapp.backend.services import release_service as rs
from webapp.backend.services.diff_service import DiffService, compute_removed_dirs
from webapp.backend.services.tree_resolver import git_tree_resolver

logger = logging.getLogger(__name__)

REMOVALS_FORMAT = 1
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAINT_PAT_LINE_RE = re.compile(r"^([FXNK]):\s*(.+?)\s*$")
_KCONFIG_DEF_RE = re.compile(r"^-\s*(?:menu)?config\s+([A-Za-z0-9_]+)\b")
_GIT_TIMEOUT = 90.0


def _git(args: list[str], *, timeout: float | None = None) -> str:
    eff = remaining_request_budget(timeout or _GIT_TIMEOUT, reserve=1.0, minimum=2.0)
    try:
        out = subprocess.run(
            ["git", "-C", str(get_repo_dir()), "-c", "core.quotePath=false", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=eff,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Removals Git query timed out.") from None
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"git unavailable: {exc}") from exc
    if out.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {out.stderr.strip()[:200]}")
    return out.stdout


def _iso_date(ts_str: str) -> str:
    if not ts_str or not ts_str.isdigit():
        return ""
    return _dt.datetime.fromtimestamp(int(ts_str), tz=_dt.UTC).strftime("%Y-%m-%d")


def resolve_removals_range(
    version: str | None = None,
    version_a: str | None = None,
    version_b: str | None = None,
    *,
    cycle: bool = False,
) -> tuple[str, str, str, str]:
    """Resolve `(label_a, label_b, sha_a, sha_b)` from either explicit bounds or a release/RC tag."""
    if version_a or version_b:
        if not (version_a and version_b):
            raise HTTPException(status_code=400, detail="Provide both `version_a` and `version_b` (or `from` and `to`).")
        va = safe_rev(version_a, "version_a")
        vb = safe_rev(version_b, "version_b")
        sha_a = git_tree_resolver.resolve_commit_sha(va)
        sha_b = git_tree_resolver.resolve_commit_sha(vb)
        if sha_a is None or sha_b is None:
            missing = va if sha_a is None else vb
            raise HTTPException(status_code=404, detail=f"Unknown revision: {missing}")
        return va, vb, sha_a, sha_b

    target = safe_rev(version or rs.LATEST_RELEASE, "version")
    if target == rs.LATEST_RELEASE:
        info = rs.latest_info()
        if not info.get("prev_sha") or not info.get("sha"):
            raise HTTPException(status_code=400, detail="No predecessor release available for `latest`.")
        return str(info["prev"]), str(info["branch"]), str(info["prev_sha"]), str(info["sha"])

    tags = rs.tag_commits()
    tag_set = set(tags)
    if target in tag_set:
        parsed = parse_tag(target)
        if cycle and parsed and parsed.get("pre"):
            prev_tag = cycle_base_of(target, tag_set)
        else:
            prev_tag = previous_in(target, tag_set)
        if prev_tag and prev_tag in tags:
            return prev_tag, target, tags[prev_tag], tags[target]

    sha_b = git_tree_resolver.resolve_commit_sha(target)
    if sha_b is None:
        raise HTTPException(status_code=404, detail=f"Unknown revision: {target}")

    prev_tag = rs.nearest_ancestor_tag(sha_b)
    if prev_tag and prev_tag in tags and tags[prev_tag] != sha_b:
        return prev_tag, target, tags[prev_tag], sha_b

    parent_sha = git_tree_resolver.resolve_commit_sha(f"{sha_b}^")
    if parent_sha is not None:
        return f"{target}~1", target, parent_sha, sha_b
    raise HTTPException(status_code=400, detail=f"Cannot determine base revision for `{target}`.")


def _parse_commit_header(header_part: str) -> dict[str, Any] | None:
    parts = header_part.strip("\n").split("\x1f")
    if len(parts) < 5 or not _FULL_SHA_RE.match(parts[0]):
        return None
    ts = int(parts[3]) if parts[3].isdigit() else 0
    return {
        "commit_hash": parts[0],
        "author": parts[1],
        "author_email": parts[2],
        "timestamp": ts,
        "date": _iso_date(parts[3]),
        "subject": parts[4],
    }


def _git_deleted_file_commits(
    sha_a: str, sha_b: str,
) -> tuple[dict[str, str], dict[str, int], dict[str, dict[str, Any]], dict[str, dict[str, int]]]:
    """Single-pass `--no-merges --diff-filter=D` attribution across `sha_a..sha_b`."""
    out = _git([
        "log", "--no-merges", "--diff-filter=D", "--raw", "--numstat", "--no-renames",
        "--format=%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%s%x1d",
        sha_b, f"^{sha_a}",
    ])
    file_commit: dict[str, str] = {}
    file_lines: dict[str, int] = {}
    commits: dict[str, dict[str, Any]] = {}
    commit_file_lines: dict[str, dict[str, int]] = defaultdict(dict)

    for rec in out.split("\x1e"):
        header_part, sep, stat_part = rec.partition("\x1d")
        if not sep:
            continue
        meta = _parse_commit_header(header_part)
        if meta is None:
            continue
        sha = meta["commit_hash"]
        commits[sha] = meta
        commit_deleted: list[str] = []
        numstat_removed: dict[str, int] = {}

        for line in stat_part.splitlines():
            if not line:
                continue
            if line.startswith(":"):
                raw_meta, _, path = line.partition("\t")
                raw_parts = raw_meta.split()
                status = raw_parts[-1] if raw_parts else ""
                if status.startswith("D") and path:
                    commit_deleted.append(path)
                continue
            num_parts = line.split("\t", 2)
            if len(num_parts) == 3:
                _add_s, rem_s, path = num_parts
                numstat_removed[path] = int(rem_s) if rem_s.isdigit() else 0

        for path in commit_deleted:
            rem = numstat_removed.get(path, 0)
            commit_file_lines[sha][path] = rem
            if path not in file_commit:
                file_commit[path] = sha
                file_lines[path] = rem

    return file_commit, file_lines, commits, commit_file_lines


def _git_maintainers_removal_commits(
    sha_a: str,
    sha_b: str,
    maint_file: str,
    target_sections: set[str],
    target_patterns: set[str],
) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    """Single-pass patch scan of `MAINTAINERS` in `sha_a..sha_b` for removed sections and patterns."""
    if not maint_file or (not target_sections and not target_patterns):
        return {}, {}, {}
    try:
        out = _git([
            "log", "--no-merges", "-p", "-U0",
            "--format=%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%s%x1d",
            sha_b, f"^{sha_a}", "--", f":(literal){maint_file}",
        ])
    except RuntimeError:
        return {}, {}, {}

    section_commit: dict[str, str] = {}
    pattern_commit: dict[str, str] = {}
    commits: dict[str, dict[str, Any]] = {}

    for rec in out.split("\x1e"):
        header_part, sep, patch_part = rec.partition("\x1d")
        if not sep:
            continue
        meta = _parse_commit_header(header_part)
        if meta is None:
            continue
        sha = meta["commit_hash"]
        for line in patch_part.splitlines():
            if not line.startswith("-") or line.startswith("---"):
                continue
            content = line[1:].strip()
            if not content:
                continue
            if content in target_sections and content not in section_commit:
                section_commit[content] = sha
                commits[sha] = meta
            m = _MAINT_PAT_LINE_RE.match(content)
            if m:
                pat = m.group(2)
                if pat in target_patterns and pat not in pattern_commit:
                    pattern_commit[pat] = sha
                    commits[sha] = meta

    return section_commit, pattern_commit, commits


def _git_kconfig_removal_commits(
    sha_a: str,
    sha_b: str,
    kconfig_files: list[str],
    target_symbols: set[str],
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Batched patch scan over surviving Kconfig files to attribute removed `config`/`menuconfig` symbols."""
    if not kconfig_files or not target_symbols:
        return {}, {}
    symbol_commit: dict[str, str] = {}
    commits: dict[str, dict[str, Any]] = {}

    chunk_size = 150
    for i in range(0, len(kconfig_files), chunk_size):
        chunk = kconfig_files[i : i + chunk_size]
        remaining_syms = target_symbols - set(symbol_commit)
        if not remaining_syms:
            break
        try:
            out = _git([
                "log", "--no-merges", "-p", "-U0",
                "--format=%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%s%x1d",
                sha_b, f"^{sha_a}", "--", *(f":(literal){p}" for p in chunk),
            ])
        except RuntimeError:
            continue
        for rec in out.split("\x1e"):
            header_part, sep, patch_part = rec.partition("\x1d")
            if not sep:
                continue
            meta = _parse_commit_header(header_part)
            if meta is None:
                continue
            sha = meta["commit_hash"]
            for line in patch_part.splitlines():
                if not line.startswith("-") or line.startswith("---"):
                    continue
                m = _KCONFIG_DEF_RE.match(line)
                if m:
                    sym = m.group(1)
                    if sym in target_symbols and sym not in symbol_commit:
                        symbol_commit[sym] = sha
                        commits[sha] = meta

    return symbol_commit, commits


def _git_introducing_merges(sha_a: str, sha_b: str, target_shas: set[str]) -> dict[str, dict[str, str]]:
    """Map non-merge commits in `sha_a..sha_b` to the first mainline merge commit that introduced them."""
    if not target_shas:
        return {}
    try:
        rev_out = _git(["rev-list", "--parents", sha_b, f"^{sha_a}"])
    except RuntimeError:
        return {}

    parents_map: dict[str, list[str]] = {}
    for line in rev_out.splitlines():
        parts = line.split()
        if parts and _FULL_SHA_RE.match(parts[0]):
            parents_map[parts[0]] = parts[1:]

    if not parents_map:
        return {}

    # Walk first-parent spine from sha_b back to sha_a.
    spine: list[str] = []
    cur: str | None = sha_b
    seen_spine: set[str] = set()
    while cur and cur in parents_map and cur not in seen_spine:
        seen_spine.add(cur)
        spine.append(cur)
        plist = parents_map[cur]
        cur = plist[0] if plist else None

    claimed: set[str] = set(spine)
    intro_merge_sha: dict[str, str] = {}

    # Traverse oldest-to-newest so the earliest merge introducing a commit owns it.
    for m_sha in reversed(spine):
        plist = parents_map.get(m_sha, [])
        if len(plist) < 2:
            continue
        queue: deque[str] = deque(plist[1:])
        while queue:
            u = queue.popleft()
            if u in claimed or u not in parents_map:
                continue
            claimed.add(u)
            intro_merge_sha[u] = m_sha
            for p in parents_map[u]:
                if p not in claimed and p in parents_map:
                    queue.append(p)

    needed_merges = sorted({intro_merge_sha[s] for s in target_shas if s in intro_merge_sha})
    if not needed_merges:
        return {}

    merge_subjects: dict[str, str] = {}
    for i in range(0, len(needed_merges), 200):
        chunk = needed_merges[i : i + 200]
        try:
            m_out = _git(["log", "--no-walk", "--format=%H%x1f%s", *chunk])
        except RuntimeError:
            continue
        for line in m_out.splitlines():
            m_sha, sep, subj = line.partition("\x1f")
            if sep and _FULL_SHA_RE.match(m_sha):
                merge_subjects[m_sha] = subj

    return {
        s: {"commit_hash": intro_merge_sha[s], "subject": merge_subjects.get(intro_merge_sha[s], "")}
        for s in target_shas
        if s in intro_merge_sha
    }


def _format_commit_ref(
    sha: str | None,
    commits: dict[str, dict[str, Any]],
    intro_merges: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    if not sha or sha not in commits:
        return None
    c = commits[sha]
    out: dict[str, Any] = {
        "commit_hash": sha,
        "subject": c["subject"],
        "author": c["author"],
        "date": c["date"],
    }
    if sha in intro_merges:
        out["merge_commit"] = intro_merges[sha]
    return out


def _subsystem_for_file(
    path: str,
    matcher: MaintainerMatcher,
    catchall_section: str,
) -> list[str]:
    secs = [s.name for s in matcher.match_file(path)]
    specific = [name for name in secs if name != catchall_section]
    if specific:
        return specific
    if catchall_section in secs:
        return [catchall_section]
    return ["UNMAPPED"]


def _commit_summary_list(
    commit_shas: set[str],
    scoped_files: set[str],
    commits: dict[str, dict[str, Any]],
    commit_file_lines: dict[str, dict[str, int]],
    intro_merges: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for sha in commit_shas:
        meta = commits.get(sha)
        if not meta:
            continue
        f_map = commit_file_lines.get(sha, {})
        if scoped_files:
            hit_files = [f for f in f_map if f in scoped_files]
            files_deleted = len(hit_files)
            lines_removed = sum(f_map[f] for f in hit_files)
        else:
            files_deleted = 0
            lines_removed = 0
        entry = _format_commit_ref(sha, commits, intro_merges)
        if entry is None:
            continue
        entry["files_deleted"] = files_deleted
        entry["lines_removed"] = lines_removed
        rows.append(entry)
    rows.sort(key=lambda r: (-r["lines_removed"], -r["files_deleted"], r["commit_hash"]))
    return rows


def _top_deleting_commit(
    paths: set[str] | list[str],
    file_commit: dict[str, str],
    file_lines: dict[str, int],
) -> str | None:
    if not paths:
        return None
    score: dict[str, tuple[int, int]] = defaultdict(lambda: (0, 0))
    for p in paths:
        sha = file_commit.get(p)
        if sha:
            prev_l, prev_c = score[sha]
            score[sha] = (prev_l + file_lines.get(p, 0), prev_c + 1)
    if not score:
        return None
    return max(score.items(), key=lambda item: (item[1][0], item[1][1], item[0]))[0]


def compute_release_removals(
    version_a: str,
    version_b: str,
    sha_a: str,
    sha_b: str,
    progress: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Compute unified subsystems, parts, Kconfig, directory, and commit removals for `sha_a..sha_b`."""
    from webapp.backend.services.insights_service import _load_maintainers

    cfg = get_active_insights_config()
    maint_file = str(cfg.get("maintainers_file", "MAINTAINERS") or "MAINTAINERS").strip()
    catchall = str(cfg.get("catchall_section", "THE REST") or "THE REST")

    if progress:
        progress(1, 5, "loading MAINTAINERS and file trees")

    sections_a, matcher_a = _load_maintainers(version_a, sha_a)
    sections_b, matcher_b = _load_maintainers(version_b, sha_b)
    sec_a_by_name = {s.name: s for s in sections_a}

    files_a = git_tree_resolver.list_tree(sha_a) or {}
    files_b = git_tree_resolver.list_tree(sha_b) or {}

    added_paths = [p for p in files_b if p not in files_a]
    deleted_paths_all = [p for p in files_a if p not in files_b]
    diff_svc = DiffService()
    renamed_pairs, _ = diff_svc._pair_renames(
        sha_a, sha_b, files_a, files_b, added_paths, deleted_paths_all, use_git=True,
    )
    renamed_map = {o: n for o, n, _ in renamed_pairs}
    deleted_files = sorted(set(deleted_paths_all) - set(renamed_map))
    deleted_set = set(deleted_files)

    if progress:
        progress(2, 5, "diffing MAINTAINERS and Kconfig")

    maint_diff = diff_maintainers(
        sections_a,
        sections_b,
        renamed_files=renamed_map,
        deleted_files=deleted_set,
        files_a=files_a,
        files_b=files_b,
        catchall_section=catchall,
    )
    kconfig_diff = diff_svc.get_kconfig_diff(sha_a, sha_b)

    # Identify surviving sections' dropped F: patterns that actually lost deleted files vs moved files.
    surviving_pattern_files: dict[tuple[str, str], list[str]] = {}
    surviving_pattern_moved: list[dict[str, Any]] = []
    target_dropped_patterns: set[str] = set()
    for ch in maint_diff["changed"]:
        sec_obj = sec_a_by_name.get(ch["name"])
        if not sec_obj or not ch.get("files_removed"):
            continue
        for pat in ch["files_removed"]:
            pat_sec = MaintainerSection(
                name=ch["name"],
                patterns=[PatternRule(PatternType.FILE, pat)],
            )
            pat_rules = CompiledSectionRules(pat_sec)
            matched_a = [p for p in files_a if pat_rules.matches(p)]
            deleted_hit = [p for p in matched_a if p in deleted_set]
            surviving_or_renamed = [
                renamed_map.get(p, p)
                for p in matched_a
                if p in renamed_map or p in files_b
            ]
            if deleted_hit:
                surviving_pattern_files[(ch["name"], pat)] = deleted_hit
                target_dropped_patterns.add(pat)
            elif surviving_or_renamed:
                new_owners: set[str] = set()
                for target_p in surviving_or_renamed[:25]:
                    for owner in _subsystem_for_file(target_p, matcher_b, catchall):
                        if owner not in (catchall, "UNMAPPED"):
                            new_owners.add(owner)
                surviving_pattern_moved.append({
                    "kind": "pattern_moved",
                    "section": ch["name"],
                    "pattern": pat,
                    "surviving_files": len(surviving_or_renamed),
                    "moved_to_sections": sorted(new_owners),
                })

    # Partition Kconfig symbols into renamed/transitional vs true removals.
    kconfig_renamed: list[dict[str, Any]] = []
    kconfig_transitional: list[dict[str, Any]] = []
    true_removed_kconfig: list[dict[str, Any]] = []
    renamed_or_transitional_syms: set[str] = set()

    for sym_entry in kconfig_diff.get("symbols") or []:
        change = sym_entry.get("change")
        if change == "removed" and sym_entry.get("likely_renamed_to"):
            renamed_or_transitional_syms.add(sym_entry["name"])
            d0 = (sym_entry.get("before") or [{}])[0]
            kconfig_renamed.append({
                "kind": "kconfig_renamed",
                "symbol": sym_entry["name"],
                "replaced_by": sym_entry["likely_renamed_to"],
                "file": d0.get("file", ""),
                "prompt": d0.get("prompt", ""),
            })
        elif change == "changed" and sym_entry.get("marked_transitional"):
            renamed_or_transitional_syms.add(sym_entry["name"])
            d0 = (sym_entry.get("after") or sym_entry.get("before") or [{}])[0]
            kconfig_transitional.append({
                "kind": "kconfig_transitional",
                "symbol": sym_entry["name"],
                "replaced_by": sym_entry.get("transitional_selects", []),
                "file": d0.get("file", ""),
                "prompt": d0.get("prompt", ""),
            })
        elif change == "removed":
            d0 = (sym_entry.get("before") or [{}])[0]
            true_removed_kconfig.append({
                "symbol": sym_entry["name"],
                "file": d0.get("file", ""),
                "prompt": d0.get("prompt", ""),
                "was_transitional": bool(sym_entry.get("was_transitional")),
            })

    if progress:
        progress(3, 5, "attributing deleting commits")

    # Pass 1: single `git log --no-merges --diff-filter=D` for all deleted files.
    file_commit, file_lines, del_commits, commit_file_lines = _git_deleted_file_commits(sha_a, sha_b)

    # Pass 2: single `git log --no-merges -p -U0 -- MAINTAINERS` for removed sections and dropped patterns.
    removed_sec_names = {r["name"] for r in maint_diff["removed"]}
    sec_commit, pat_commit, maint_commits = _git_maintainers_removal_commits(
        sha_a, sha_b, maint_file, removed_sec_names, target_dropped_patterns,
    )

    # Pass 3: batched Kconfig patch scan only for surviving Kconfig files with removed symbols.
    surviving_kconfig_files = sorted({
        item["file"]
        for item in true_removed_kconfig
        if item["file"] and item["file"] not in deleted_set
    })
    surviving_kconfig_syms = {
        item["symbol"]
        for item in true_removed_kconfig
        if item["file"] and item["file"] not in deleted_set
    }
    kconfig_commit, kc_commits = _git_kconfig_removal_commits(
        sha_a, sha_b, surviving_kconfig_files, surviving_kconfig_syms,
    )

    all_commits: dict[str, dict[str, Any]] = {**kc_commits, **maint_commits, **del_commits}

    # Pass 4: batched introducing merge lookup for all attributed non-merge commits.
    if progress:
        progress(4, 5, "resolving introducing merge commits")
    intro_merges = _git_introducing_merges(sha_a, sha_b, set(all_commits))

    if progress:
        progress(5, 5, "grouping subsystem removals")

    # Map every deleted file to its version_a subsystem(s).
    file_to_subsystems: dict[str, list[str]] = {
        p: _subsystem_for_file(p, matcher_a, catchall) for p in deleted_files
    }
    subsystem_deleted_files: dict[str, list[str]] = defaultdict(list)
    for p, subs in file_to_subsystems.items():
        for s in subs:
            subsystem_deleted_files[s].append(p)

    # Map removed Kconfig symbols to version_a subsystem(s).
    kconfig_by_sub: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in true_removed_kconfig:
        kpath = item["file"]
        if kpath:
            owners = _subsystem_for_file(kpath, matcher_a, catchall)
        else:
            owners = ["UNMAPPED"]
        kc_sha = kconfig_commit.get(item["symbol"]) or file_commit.get(kpath)
        kc_rec = {
            **item,
            "removing_commit": _format_commit_ref(kc_sha, all_commits, intro_merges),
        }
        for owner in owners:
            kconfig_by_sub[owner].append(kc_rec)

    # Build removed_subsystems and track files/Kconfig already claimed by whole removed subsystems.
    owned_by_removed_files: set[str] = set()
    owned_by_removed_kconfig: set[str] = set()
    removed_subsystems: list[dict[str, Any]] = []

    for rsec in maint_diff["removed"]:
        name = rsec["name"]
        sec_obj = sec_a_by_name.get(name)
        sec_files = sorted(subsystem_deleted_files.get(name, ()))
        if not sec_files and sec_obj is not None:
            # Also evaluate files_a survival count.
            sec_rules = CompiledSectionRules(sec_obj)
            all_sec_a = [p for p in files_a if sec_rules.matches(p)]
        else:
            all_sec_a = (
                [p for p in files_a if CompiledSectionRules(sec_obj).matches(p)]
                if sec_obj is not None
                else sec_files
            )
        surviving_cnt = sum(1 for p in all_sec_a if p in files_b or p in renamed_map)
        lines_rem = sum(file_lines.get(p, 0) for p in sec_files)
        sec_dirs = compute_removed_dirs(files_b, sec_files)

        owned_by_removed_files.update(sec_files)
        sec_kc = kconfig_by_sub.get(name, [])
        for kc in sec_kc:
            owned_by_removed_kconfig.add(kc["symbol"])

        primary_sha = sec_commit.get(name) or _top_deleting_commit(sec_files, file_commit, file_lines)
        sub_commit_shas = {file_commit[p] for p in sec_files if p in file_commit}
        if sec_commit.get(name):
            sub_commit_shas.add(sec_commit[name])
        for kc in sec_kc:
            if kc.get("removing_commit"):
                sub_commit_shas.add(kc["removing_commit"]["commit_hash"])

        removed_subsystems.append({
            "name": name,
            "status": rsec.get("status", ""),
            "patterns": rsec.get("files", []),
            "maintainers": rsec.get("maintainers", []),
            "deleted_files_count": len(sec_files),
            "surviving_files_count": surviving_cnt,
            "lines_removed": lines_rem,
            "removed_dirs": sec_dirs,
            "removed_kconfig": sec_kc,
            "removing_commit": _format_commit_ref(primary_sha, all_commits, intro_merges),
            "commits": _commit_summary_list(
                sub_commit_shas, set(sec_files), all_commits, commit_file_lines, intro_merges,
            ),
            "deleted_files": sec_files,
        })

    removed_subsystems.sort(key=lambda s: (-s["lines_removed"], -s["deleted_files_count"], s["name"]))

    # Build removed_parts for surviving subsystems (plus catchall/UNMAPPED).
    surviving_deleted_by_sub: dict[str, list[str]] = defaultdict(list)
    for p in deleted_files:
        if p in owned_by_removed_files:
            continue
        for s in file_to_subsystems[p]:
            if s not in removed_sec_names:
                surviving_deleted_by_sub[s].append(p)

    patterns_by_sub: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (sec_name, pat), hit_files in sorted(surviving_pattern_files.items()):
        pat_sha = pat_commit.get(pat) or _top_deleting_commit(hit_files, file_commit, file_lines)
        patterns_by_sub[sec_name].append({
            "pattern": pat,
            "deleted_files_count": len(hit_files),
            "lines_removed": sum(file_lines.get(p, 0) for p in hit_files),
            "removing_commit": _format_commit_ref(pat_sha, all_commits, intro_merges),
        })

    surviving_sub_names = (
        set(surviving_deleted_by_sub)
        | set(patterns_by_sub)
        | {s for s, kcs in kconfig_by_sub.items() if s not in removed_sec_names and any(k["symbol"] not in owned_by_removed_kconfig for k in kcs)}
    )

    removed_parts: list[dict[str, Any]] = []
    for sub in sorted(surviving_sub_names):
        sec_files = sorted(surviving_deleted_by_sub.get(sub, ()))
        sec_pats = patterns_by_sub.get(sub, [])
        sec_kc = [k for k in kconfig_by_sub.get(sub, ()) if k["symbol"] not in owned_by_removed_kconfig]
        if not sec_files and not sec_pats and not sec_kc:
            continue

        raw_dirs = compute_removed_dirs(files_b, sec_files)
        sec_dirs = []
        for d_entry in raw_dirs:
            d_prefix = d_entry["dir"] + "/"
            d_files = [p for p in sec_files if p.startswith(d_prefix)]
            d_sha = _top_deleting_commit(d_files, file_commit, file_lines)
            sec_dirs.append({
                "dir": d_entry["dir"],
                "deleted_files_count": d_entry["removed_files"],
                "lines_removed": sum(file_lines.get(p, 0) for p in d_files),
                "removing_commit": _format_commit_ref(d_sha, all_commits, intro_merges),
            })

        part_commit_shas = {file_commit[p] for p in sec_files if p in file_commit}
        for pat_row in sec_pats:
            if pat_row.get("removing_commit"):
                part_commit_shas.add(pat_row["removing_commit"]["commit_hash"])
        for kc_row in sec_kc:
            if kc_row.get("removing_commit"):
                part_commit_shas.add(kc_row["removing_commit"]["commit_hash"])

        sec_obj = sec_a_by_name.get(sub)
        removed_parts.append({
            "subsystem": sub,
            "status": sec_obj.status if sec_obj else "",
            "deleted_files_count": len(sec_files),
            "lines_removed": sum(file_lines.get(p, 0) for p in sec_files),
            "removed_patterns": sec_pats,
            "removed_kconfig": sec_kc,
            "removed_dirs": sec_dirs,
            "commits": _commit_summary_list(
                part_commit_shas, set(sec_files), all_commits, commit_file_lines, intro_merges,
            ),
            "deleted_files": sec_files,
        })

    removed_parts.sort(key=lambda item: (-item["lines_removed"], -item["deleted_files_count"], item["subsystem"]))

    # Directories that vanished purely due to renames (0 true deletions, >= 1 renamed file).
    dir_moved: list[dict[str, Any]] = []
    if renamed_map:
        surviving_dirs: set[str] = set()
        for p in files_b:
            d = posixpath.dirname(p)
            while d and d not in surviving_dirs:
                surviving_dirs.add(d)
                d = posixpath.dirname(d)
        deleted_dir_set = {d["dir"] for d in compute_removed_dirs(files_b, deleted_files)}
        moved_counts: dict[str, int] = defaultdict(int)
        for old_p in renamed_map:
            parts = old_p.split("/")[:-1]
            prefix = ""
            for part in parts:
                prefix = f"{prefix}/{part}" if prefix else part
                if prefix not in surviving_dirs:
                    if prefix not in deleted_dir_set:
                        moved_counts[prefix] += 1
                    break
        for d, cnt in sorted(moved_counts.items(), key=lambda x: (-x[1], x[0])):
            dir_moved.append({"kind": "dir_moved", "dir": d, "renamed_files": cnt})

    renamed_or_moved: list[dict[str, Any]] = [
        *maint_diff["renamed"],
        *surviving_pattern_moved,
        *kconfig_renamed,
        *kconfig_transitional,
        *dir_moved,
    ]

    all_used_commits: set[str] = set()
    for sub in removed_subsystems:
        for c in sub["commits"]:
            all_used_commits.add(c["commit_hash"])
    for part in removed_parts:
        for c in part["commits"]:
            all_used_commits.add(c["commit_hash"])

    return {
        "version_a": version_a,
        "version_b": version_b,
        "commit_a": sha_a,
        "commit_b": sha_b,
        "summary": {
            "removed_subsystems": len(removed_subsystems),
            "removed_parts_subsystems": len(removed_parts),
            "removed_dirs": sum(len(s["removed_dirs"]) for s in removed_subsystems)
            + sum(len(p["removed_dirs"]) for p in removed_parts),
            "removed_patterns": sum(len(p["removed_patterns"]) for p in removed_parts),
            "removed_kconfig": len(true_removed_kconfig),
            "deleted_files": len(deleted_files),
            "lines_removed": sum(file_lines.values()),
            "renamed_or_moved": len(renamed_or_moved),
            "removing_commits": len(all_used_commits),
        },
        "removed_subsystems": removed_subsystems,
        "removed_parts": removed_parts,
        "renamed_or_moved": renamed_or_moved,
    }


def release_removals(
    version: str | None = None,
    *,
    version_a: str | None = None,
    version_b: str | None = None,
    cycle: bool = False,
    wait: float = 0.0,
) -> dict[str, Any]:
    """Cached, background-job-backed removals insight for a release/RC or explicit revision pair."""
    from webapp.backend.services.insights_service import _job

    va, vb, sha_a, sha_b = resolve_removals_range(
        version=version, version_a=version_a, version_b=version_b, cycle=cycle,
    )
    ck = f"{get_active_repo_name()}|removals|{REMOVALS_FORMAT}|{sha_a}|{sha_b}"
    return _job(
        f"insights:{ck}",
        lambda p: compute_release_removals(va, vb, sha_a, sha_b, progress=p),
        ck,
        wait,
    )
