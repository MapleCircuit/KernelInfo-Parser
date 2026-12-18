"""parser/maintainer_ast/maintainer_diff.py - Semantic MAINTAINERS section diff (pure).

Compares parsed MAINTAINERS section lists between two revisions (`version_a` and `version_b`)
without database or Git state: detects surviving section edits (separated into `files_removed`,
`files_added`, `status_changed`, `maintainers_changed`, and `scm_tree_changed`), 1-to-1 section
renames/moves, section consolidations into surviving subsystems, and true section removals/additions.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from parser.maintainer_ast.maintainer_matcher import (
    CompiledSectionRules,
    MaintainerMatcher,
)
from parser.maintainer_ast.maintainer_types import (
    MaintainerPerson,
    MaintainerRole,
    MaintainerSection,
    PatternType,
)

_NAME_STOPWORDS = frozenset({
    "driver", "drivers", "subsystem", "support", "linux", "kernel",
    "module", "modules", "interface", "core", "the", "and", "for", "of",
})
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def _section_patterns(sec: MaintainerSection) -> dict[str, list[str]]:
    buckets: dict[str, set[str]] = {"F": set(), "X": set(), "N": set(), "K": set()}
    for rule in sec.patterns:
        pat = rule.pattern.strip()
        if not pat:
            continue
        if rule.pat_type == PatternType.FILE:
            buckets["F"].add(pat)
        elif rule.pat_type == PatternType.EXCLUDE:
            buckets["X"].add(pat)
        elif rule.pat_type == PatternType.REGEX:
            buckets["N"].add(pat)
        elif rule.pat_type == PatternType.KEYWORD:
            buckets["K"].add(pat)
    return {k: sorted(v) for k, v in buckets.items()}


def _all_match_patterns(pats: dict[str, list[str]]) -> set[str]:
    return set(pats["F"]) | set(pats["N"]) | set(pats["K"])


def _format_member(m: MaintainerPerson) -> str:
    if m.name and m.email:
        return f"{m.name} <{m.email}>"
    return m.email or m.name


def _member_key(m: MaintainerPerson) -> tuple[int, str]:
    return (int(m.role), (m.email or m.name).strip().lower())


def _member_identities(sec: MaintainerSection) -> set[str]:
    out: set[str] = set()
    for m in sec.members:
        ident = (m.email or m.name).strip().lower()
        if ident:
            out.add(ident)
    return out


def _norm_trees(scm_tree: str) -> set[str]:
    out: set[str] = set()
    for raw in re.split(r"[\n;]", scm_tree or ""):
        line = re.sub(r"^git\s+", "", raw.strip(), flags=re.IGNORECASE)
        url = (line.split()[0] if line else "").rstrip(",.;/")
        if not url:
            continue
        url = _SCHEME_RE.sub("", url.lower()).removesuffix(".git").rstrip("/")
        if url:
            out.add(url)
    return out


def _name_tokens(name: str) -> set[str]:
    return {
        tok
        for tok in re.split(r"[^a-z0-9]+", (name or "").lower())
        if len(tok) >= 2 and tok not in _NAME_STOPWORDS
    }


def _dedupe_sections(sections: list[MaintainerSection]) -> dict[str, MaintainerSection]:
    """Index sections by name, merging duplicate headers deterministically."""
    by_name: dict[str, MaintainerSection] = {}
    for sec in sections:
        if sec.name not in by_name:
            by_name[sec.name] = sec
        else:
            prev = by_name[sec.name]
            prev.patterns.extend(sec.patterns)
            prev.members.extend(sec.members)
    return by_name


def _serialize_section_entry(sec: MaintainerSection, pats: dict[str, list[str]]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": sec.name,
        "status": sec.status,
        "files": pats["F"],
        "maintainers": [
            _format_member(m)
            for m in sec.members
            if m.role in (MaintainerRole.MAINTAINER, MaintainerRole.REVIEWER)
        ],
    }
    if pats["X"]:
        entry["exclude"] = pats["X"]
    if pats["N"]:
        entry["regex"] = pats["N"]
    if pats["K"]:
        entry["keyword"] = pats["K"]
    if sec.scm_tree.strip():
        entry["scm_tree"] = sec.scm_tree.strip()
    if sec.mailing_list.strip():
        entry["mailing_list"] = sec.mailing_list.strip()
    return entry


def _diff_surviving_section(
    sa: MaintainerSection,
    sb: MaintainerSection,
    pats_a: dict[str, list[str]],
    pats_b: dict[str, list[str]],
) -> dict[str, Any] | None:
    files_removed = sorted(set(pats_a["F"]) - set(pats_b["F"]))
    files_added = sorted(set(pats_b["F"]) - set(pats_a["F"]))
    patterns_removed = [
        {"type": t, "pattern": p}
        for t in ("X", "N", "K")
        for p in sorted(set(pats_a[t]) - set(pats_b[t]))
    ]
    patterns_added = [
        {"type": t, "pattern": p}
        for t in ("X", "N", "K")
        for p in sorted(set(pats_b[t]) - set(pats_a[t]))
    ]

    status_changed = {"before": sa.status, "after": sb.status} if sa.status != sb.status else None

    roles = (MaintainerRole.MAINTAINER, MaintainerRole.REVIEWER)
    map_a = {_member_key(m): _format_member(m) for m in sa.members if m.role in roles}
    map_b = {_member_key(m): _format_member(m) for m in sb.members if m.role in roles}
    m_added = sorted(v for k, v in map_b.items() if k not in map_a)
    m_removed = sorted(v for k, v in map_a.items() if k not in map_b)
    maintainers_changed = (
        {"added": m_added, "removed": m_removed} if (m_added or m_removed) else None
    )

    tree_a = sa.scm_tree.strip()
    tree_b = sb.scm_tree.strip()
    scm_tree_changed = {"before": tree_a, "after": tree_b} if tree_a != tree_b else None

    if not any((files_removed, files_added, patterns_removed, patterns_added,
                status_changed, maintainers_changed, scm_tree_changed)):
        return None

    out: dict[str, Any] = {
        "name": sa.name,
        "files_removed": files_removed,
        "files_added": files_added,
    }
    if patterns_removed:
        out["patterns_removed"] = patterns_removed
    if patterns_added:
        out["patterns_added"] = patterns_added
    if status_changed is not None:
        out["status_changed"] = status_changed
    if maintainers_changed is not None:
        out["maintainers_changed"] = maintainers_changed
    if scm_tree_changed is not None:
        out["scm_tree_changed"] = scm_tree_changed
    return out


def diff_maintainers(
    sections_a: list[MaintainerSection],
    sections_b: list[MaintainerSection],
    *,
    renamed_files: dict[str, str] | None = None,
    deleted_files: set[str] | None = None,
    files_a: set[str] | dict[str, Any] | None = None,
    files_b: set[str] | dict[str, Any] | None = None,
    catchall_section: str = "THE REST",
) -> dict[str, Any]:
    """Compute a structured semantic diff between `sections_a` and `sections_b`."""
    by_name_a = _dedupe_sections(sections_a)
    by_name_b = _dedupe_sections(sections_b)
    pats_a_map = {name: _section_patterns(sec) for name, sec in by_name_a.items()}
    pats_b_map = {name: _section_patterns(sec) for name, sec in by_name_b.items()}

    surviving_names = sorted(set(by_name_a) & set(by_name_b))
    unmatched_a = [
        by_name_a[n] for n in sorted(set(by_name_a) - set(by_name_b)) if n != catchall_section
    ]
    unmatched_b = [
        by_name_b[n] for n in sorted(set(by_name_b) - set(by_name_a)) if n != catchall_section
    ]

    renamed_map = renamed_files or {}
    deleted_set = deleted_files or set()
    files_b_set = set(files_b) if files_b is not None else None

    # Precompute file ownership for unmatched_a across files_a -> mapped version_b paths -> matcher_b.
    sa_files: dict[str, list[str]] = {s.name: [] for s in unmatched_a}
    sa_mapped_b: dict[str, list[str]] = {s.name: [] for s in unmatched_a}
    mapped_hits: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    non_catchall_b = [s for s in by_name_b.values() if s.name != catchall_section]
    matcher_b = MaintainerMatcher(non_catchall_b) if (unmatched_a and (files_a is not None or renamed_map)) else None

    if unmatched_a and files_a is not None and matcher_b is not None:
        matcher_unmatched_a = MaintainerMatcher(unmatched_a)
        for path in files_a:
            for sec in matcher_unmatched_a.match_file(path):
                sa_files[sec.name].append(path)
        for sa in unmatched_a:
            for p in sa_files[sa.name]:
                if p in renamed_map:
                    target = renamed_map[p]
                elif (files_b_set is not None and p in files_b_set) or (files_b_set is None and p not in deleted_set):
                    target = p
                else:
                    continue
                sa_mapped_b[sa.name].append(target)
                for sb in matcher_b.match_file(target):
                    mapped_hits[sa.name][sb.name] += 1
    elif unmatched_a and renamed_map and matcher_b is not None:
        rules_a_map = {sa.name: CompiledSectionRules(sa) for sa in unmatched_a}
        for old_p, new_p in renamed_map.items():
            matched_b = matcher_b.match_file(new_p)
            if not matched_b:
                continue
            for sa in unmatched_a:
                if rules_a_map[sa.name].matches(old_p):
                    sa_files[sa.name].append(old_p)
                    sa_mapped_b[sa.name].append(new_p)
                    for sb in matched_b:
                        mapped_hits[sa.name][sb.name] += 1

    # 1. Detect 1-to-1 renames/moves between unmatched_a and unmatched_b.
    candidates: list[tuple[float, str, str, list[str]]] = []
    for sa in unmatched_a:
        pat_a = _all_match_patterns(pats_a_map[sa.name])
        maint_a = _member_identities(sa)
        tree_a = _norm_trees(sa.scm_tree)
        tok_a = _name_tokens(sa.name)
        n_sa_files = len(sa_files[sa.name])

        for sb in unmatched_b:
            pat_b = _all_match_patterns(pats_b_map[sb.name])
            shared_pats = pat_a & pat_b
            pat_ov = (len(shared_pats) / max(1, min(len(pat_a), len(pat_b)))) if (pat_a and pat_b) else 0.0

            hits = mapped_hits[sa.name].get(sb.name, 0)
            file_ov = (hits / n_sa_files) if n_sa_files else 0.0

            maint_b = _member_identities(sb)
            maint_union = maint_a | maint_b
            maint_ov = (len(maint_a & maint_b) / len(maint_union)) if (maint_a and maint_b) else 0.0

            tree_b = _norm_trees(sb.scm_tree)
            tree_ov = 1.0 if (tree_a and tree_b and (tree_a & tree_b)) else 0.0

            tok_b = _name_tokens(sb.name)
            tok_union = tok_a | tok_b
            name_ov = (len(tok_a & tok_b) / len(tok_union)) if (tok_a and tok_b) else 0.0

            qualifies = (
                (pat_ov >= 0.34)
                or (len(shared_pats) >= 1 and (pat_ov >= 0.25 or maint_ov > 0 or tree_ov > 0 or name_ov >= 0.25))
                or (hits >= 1 and file_ov >= 0.4)
                or (maint_ov >= 0.5 and (tree_ov > 0 or name_ov >= 0.34))
            )
            if not qualifies:
                continue

            score = 0.50 * max(pat_ov, file_ov) + 0.25 * maint_ov + 0.20 * tree_ov + 0.15 * name_ov
            reasons: list[str] = []
            if shared_pats:
                reasons.append("shared_patterns")
            if hits >= 1 and file_ov > 0:
                reasons.append("renamed_files" if any(p in renamed_map for p in sa_files[sa.name]) else "shared_files")
            if maint_ov > 0:
                reasons.append("shared_maintainers")
            if tree_ov > 0:
                reasons.append("shared_tree")
            if name_ov >= 0.25:
                reasons.append("name_similarity")
            candidates.append((score, sa.name, sb.name, reasons))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    matched_a_names: set[str] = set()
    matched_b_names: set[str] = set()
    renamed: list[dict[str, Any]] = []

    for score, name_a, name_b, reasons in candidates:
        if name_a in matched_a_names or name_b in matched_b_names:
            continue
        matched_a_names.add(name_a)
        matched_b_names.add(name_b)
        renamed.append({
            "kind": "renamed",
            "old_name": name_a,
            "new_name": name_b,
            "score": round(score, 3),
            "reasons": reasons,
            "files_before": pats_a_map[name_a]["F"],
            "files_after": pats_b_map[name_b]["F"],
        })

    # 2. Detect consolidations: remaining unmatched_a absorbed into surviving non-catchall sections.
    surviving_non_catchall = [n for n in surviving_names if n != catchall_section]
    surviving_set = set(surviving_non_catchall)
    surviving_added_pats: dict[str, set[str]] = {
        n: _all_match_patterns(pats_b_map[n]) - _all_match_patterns(pats_a_map[n])
        for n in surviving_non_catchall
    }
    for sa in unmatched_a:
        if sa.name in matched_a_names:
            continue
        pat_a = _all_match_patterns(pats_a_map[sa.name])
        n_sa_files = len(sa_files[sa.name])
        mapped_targets = sa_mapped_b[sa.name]
        chosen_name: str | None = None
        reasons = []

        if n_sa_files > 0 and len(mapped_targets) >= max(1, (n_sa_files + 1) // 2):
            surv_counts = [
                (cnt, name_b)
                for name_b, cnt in mapped_hits[sa.name].items()
                if name_b in surviving_set and cnt >= max(1, (len(mapped_targets) + 1) // 2)
            ]
            if surv_counts:
                surv_counts.sort(key=lambda item: (-item[0], item[1]))
                chosen_name = surv_counts[0][1]
                reasons.append("surviving_files_absorbed")
                if pat_a & surviving_added_pats.get(chosen_name, set()):
                    reasons.append("patterns_absorbed")

        if chosen_name is None and pat_a:
            pat_matches = [
                (len(pat_a & added_pats) / len(pat_a), name_b)
                for name_b, added_pats in surviving_added_pats.items()
                if added_pats and (pat_a & added_pats) and (len(pat_a & added_pats) / len(pat_a)) >= 0.5
            ]
            if pat_matches:
                pat_matches.sort(key=lambda item: (-item[0], item[1]))
                chosen_name = pat_matches[0][1]
                reasons.append("patterns_absorbed")

        if chosen_name is not None:
            matched_a_names.add(sa.name)
            renamed.append({
                "kind": "consolidated",
                "old_name": sa.name,
                "new_name": chosen_name,
                "reasons": reasons,
                "files_before": pats_a_map[sa.name]["F"],
                "files_after": pats_b_map[chosen_name]["F"],
            })

    renamed.sort(key=lambda item: (item["kind"], item["old_name"]))

    # 3. Surviving section edits.
    changed: list[dict[str, Any]] = []
    for name in surviving_names:
        delta = _diff_surviving_section(
            by_name_a[name], by_name_b[name], pats_a_map[name], pats_b_map[name]
        )
        if delta is not None:
            changed.append(delta)

    # 4. Truly removed and newly added sections.
    removed = [
        _serialize_section_entry(sa, pats_a_map[sa.name])
        for sa in unmatched_a
        if sa.name not in matched_a_names
    ]
    added = [
        _serialize_section_entry(sb, pats_b_map[sb.name])
        for sb in unmatched_b
        if sb.name not in matched_b_names
    ]

    return {
        "summary": {
            "removed": len(removed),
            "added": len(added),
            "renamed": len(renamed),
            "changed": len(changed),
            "files_removed_sections": sum(
                1 for c in changed if c.get("files_removed") or c.get("patterns_removed")
            ),
            "total_sections_a": len(by_name_a),
            "total_sections_b": len(by_name_b),
        },
        "removed": removed,
        "added": added,
        "renamed": renamed,
        "changed": changed,
    }
