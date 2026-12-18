"""webapp/backend/routers/versions.py - Release Versions, Projects, Branches & Catalog."""
from __future__ import annotations

import copy
import difflib
import json
import logging
import re
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from functools import cached_property
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response

from core.config import (
    DEFAULT_TAG_VIEWS,
    LINUX_PROJECT,
    MANPAGES_TAG_VIEWS,
    detect_default_branch,
    matches_branch_filter,
    resolve_repo_features,
    resolve_repo_insights,
)
from db_engine.spec import Join, finished_ref, gt
from parser.git_ast.release_order import (
    KERNEL_FAMILY,
    PREFIXED_SERIES,
    PREFIXED_TAG_RE,
    parse_tag,
    release_key,
)
from webapp.backend.config import (
    get_active_repo_name,
    get_active_repository,
    get_repo_dir,
    list_repositories,
    repository_project_slug,
    reset_active_repository,
    resolve_repo_path,
    set_active_repository,
)
from webapp.backend.database.helpers import (
    get_active_repo_id,
    hash_hex,
    safe_decode,
)
from webapp.backend.database.pool import get_reader
from webapp.backend.security.git import safe_rev
from webapp.backend.services.catalog_cache import (
    JsonBody,
    TokenCache,
    client_etags,
    digest,
    dumps,
    respond,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webapi", tags=["versions"])

PRERELEASE_MARKERS = ("-rc", "-pre", "-alpha", "-beta")
# core/ingest_state.py INGEST_DONE: completed full source/AST ingestion for a version commit
INGEST_DONE = 2

# Compact version catalog (GET /webapi/versions?compact=1, webapp/API.md section 4.1). The layout version
# is part of its ETag, so a client never applies a delta to a base of another layout.
COMPACT_FORMAT = "c1"
# Commit of a ref without a known commit in the fixed-width hash column (Git's null object id)
NULL_SHA12 = "0" * 12
# Generations of the compact catalog a delta can start from, per repository and include_rc: about two
# hours while the parser finishes a version every ~2 minutes; an older base gets the full catalog
_HISTORY_MAX = 64

# Tags reachable from a branch, keyed by (repository, branch head): what the header's Branch selector
# scopes the Tag/RC lists with (webapp/API.md section 5.13). Git computes it by walking the branch's
# whole history (~18 s for master of linux with its 1.5 M commits, a fraction of that for a stable
# branch or with a Git commit-graph written), so the answer is kept per head and only recomputed when
# the branch moves.
_BRANCH_TAGS_CACHE: OrderedDict[tuple[str, str], list[str]] = OrderedDict()
_BRANCH_TAGS_CACHE_MAX = 32
# Guards the cache and the in-flight table. A walk being computed is entered in _BRANCH_TAGS_INFLIGHT,
# so a request arriving meanwhile (e.g. while the startup warm-up walks master) waits for that walk
# instead of starting a second one.
_BRANCH_TAGS_LOCK = threading.Lock()
_BRANCH_TAGS_INFLIGHT: dict[tuple[str, str], threading.Lock] = {}
# `git for-each-ref --merged` processes still running, terminated on shutdown (cancel_branch_walks)
_RUNNING_WALKS: set[subprocess.Popen] = set()
_BRANCH_WALK_TIMEOUT_S = 180


def _stamp(commit_hash: str, parsed_at: Any) -> str:
    """Client cache generation of a version: its commit and when its ingestion finished ("git" if never).
    Cached data of a version is dropped when its stamp changes (a branch moved, a tag got parsed)."""
    return f"{(commit_hash or '')[:12]}.{parsed_at if parsed_at is not None else 'git'}"


def _hex(val: Any) -> str:
    return hash_hex(val) if val else ""


def default_branch_of(repo: dict[str, Any]) -> str:
    """The repository's default branch: configured, else what its clone has checked out (as core.config
    detects it for auto-detected repositories), else "master"."""
    configured = (repo.get("default_branch") or "").strip()
    if configured:
        return configured
    try:
        detected = detect_default_branch(resolve_repo_path(repo))
    except Exception:  # noqa: BLE001 - a missing clone still lists its configured branches
        detected = ""
    return detected if detected and detected != "HEAD" else "master"


def _git_lines(args: list[str], timeout: float = 10.0) -> list[str]:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=str(get_repo_dir()),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


@router.get("/projects")
def get_projects() -> dict[str, Any]:
    """List the configured repositories, the request's repository marked `active`."""
    active = get_active_repo_name()
    projects = [{**p, "active": p["repo"] == active} for p in projects_catalog()]
    return {"total": len(projects), "active": active, "projects": projects}


def projects_catalog() -> list[dict[str, Any]]:
    """The configured repositories (config "repositories", auto-detected under workspace.repos_dir), the same for
    every request (`active` False): what GET /webapi/projects lists and the `projects` sync token digests.

    `indexed` tells whether the parser has ingested the repository into the database; unindexed
    repositories are still browsable through their Git object store.
    """
    indexed: dict[str, dict[str, Any]] = {}
    try:
        with get_reader() as reader:
            for row in reader.select_rows(
                ("m_repository", "r"),
                {
                    "repo_id": "r.repo_id", "name": "r.name", "git_url": "r.git_url", "project_id": "p.project_id",
                    "project_name": "p.name", "slug": "p.slug",
                },
                {"r.repo_id": gt(0)},
                joins=[
                    Join(("m_git_network", "n"), {"n.network_id": "r.network_id"}, "left"),
                    Join(("m_project", "p"), {"p.project_id": "n.project_id"}, "left"),
                ],
            ):
                indexed[safe_decode(row["name"])] = row
    except Exception as e:  # noqa: BLE001 - catalog still lists configured repositories without the DB
        logger.warning("Could not read m_repository: %s", e)

    projects = []
    for idx, repo in enumerate(list_repositories()):
        name = repo.get("name") or f"repo{idx}"
        project = repository_project_slug(repo)
        default_views = MANPAGES_TAG_VIEWS if project == "man-pages" else DEFAULT_TAG_VIEWS
        db_row = indexed.get(name) or next((r for r in indexed.values() if repo.get("git_url") and safe_decode(r["git_url"]) == repo.get("git_url")), None)
        projects.append({
            "project_id": db_row["project_id"] if db_row and db_row.get("project_id") else idx + 1,
            "repo_id": db_row["repo_id"] if db_row else None,
            "name": safe_decode(db_row["project_name"]) if db_row and db_row.get("project_name") else name,
            "repo": name,
            "slug": repo.get("project") or name,
            "project": project,
            "path": repo.get("path", ""),
            "default_branch": default_branch_of(repo),
            "git_url": repo.get("git_url", ""),
            "indexed": db_row is not None,
            "available": resolve_repo_path(repo).exists(),
            "active": False,
            "tag_views": repo.get("tag_views") or copy.deepcopy(default_views),
            "features": resolve_repo_features(repo),
            "insights": resolve_repo_insights(repo),
        })
    return projects


def pick_latest_parsed_version(refs: list[tuple[str, int | None]]) -> str | None:
    """Pick the highest fully parsed version ref using kernel release ordering (`release_order.py`).

    Precedence among deduplicated `(ref_name, ref_type)` pairs:
    1. Mainline final tagged releases (`ref_type == 1`, `kind == "mainline"`, `final == True`).
    2. Stable tagged releases (`ref_type == 1`, `kind == "stable"`).
    3. Prerelease (`-rc`/`-pre`) tagged releases (`ref_type == 1`, `kind == "mainline"`, `pre > 0`).
    4. Other tagged releases (`ref_type == 1`, preferring `next-YYYYMMDD` tags over unparsed names).
    5. Other parsed refs (`ref_type != 1`, preferring `master`/`main`).

    When any tag uses the kernel scheme (`KERNEL_FAMILY`), prefixed tags are excluded from tag ranking
    (matching `release_order.release_tag_names()`).
    """
    seen: set[str] = set()
    tags: list[str] = []
    other_refs: list[str] = []
    for raw_name, ref_type in refs:
        name = str(raw_name or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        if ref_type in (None, 1):
            tags.append(name)
        else:
            other_refs.append(name)

    if tags:
        parsed_tags = [(name, parse_tag(name)) for name in tags]
        has_kernel = any(p is not None and p["family"] == KERNEL_FAMILY for _, p in parsed_tags)
        if has_kernel:
            ranked_tags = [(name, p) for name, p in parsed_tags if p is None or p["family"] == KERNEL_FAMILY]
        else:
            ranked_tags = parsed_tags

        finals = [name for name, p in ranked_tags if p is not None and p["kind"] == "mainline" and p["final"]]
        if finals:
            return max(finals, key=release_key)
        stables = [name for name, p in ranked_tags if p is not None and p["kind"] == "stable"]
        if stables:
            return max(stables, key=release_key)
        prereleases = [name for name, p in ranked_tags if p is not None and p["kind"] == "mainline" and p["pre"] > 0]
        if prereleases:
            return max(prereleases, key=release_key)
        next_tags = [name for name, p in ranked_tags if p is not None and p["kind"] == "next"]
        if next_tags:
            return max(next_tags, key=release_key)
        return max((name for name, _ in ranked_tags), key=lambda n: (release_tag_key(n), n))

    if other_refs:
        for preferred in ("master", "main"):
            if preferred in other_refs:
                return preferred
        return max(other_refs, key=lambda n: (release_tag_key(n), n))
    return None


def _repo_db_identity(reader: Any, repo_entry: dict[str, Any]) -> tuple[int, int | None] | None:
    """Return `(repo_id, network_id)` from `m_repository` for `repo_entry`, or None if unindexed."""
    row = None
    name = repo_entry.get("name")
    if name:
        row = reader.select_one(
            "m_repository", ["repo_id", "network_id"], {"name": name, "repo_id": gt(0)}
        )
    if not row and repo_entry.get("git_url"):
        row = reader.select_one(
            "m_repository", ["repo_id", "network_id"], {"git_url": repo_entry["git_url"], "repo_id": gt(0)}
        )
    if not row:
        return None
    repo_id = int(row["repo_id"])
    raw_net = row.get("network_id")
    network_id = int(raw_net) if raw_net is not None else None
    return repo_id, network_id


def latest_parsed_version_for_repo(reader: Any, repo_entry: dict[str, Any]) -> str | None:
    """Highest fully parsed version for `repo_entry` (`m_ingest_state.status == INGEST_DONE`).

    Refs present only in `m_git_ref` (index-only) or still marked `INGEST_PARSING` are ignored.
    """
    ident = _repo_db_identity(reader, repo_entry)
    if ident is None:
        return None
    repo_id, network_id = ident
    where: dict[str, Any] = {
        "r.repo_id": repo_id,
        "r.commit_id": gt(0),
        "s.status": INGEST_DONE,
    }
    if network_id is not None:
        where["s.network_id"] = network_id
    rows = reader.select_rows(
        ("m_git_ref", "r"),
        {"ref_name": "r.ref_name", "ref_type": "r.ref_type"},
        where,
        joins=[Join(("m_ingest_state", "s"), {"s.commit_id": "r.commit_id"})],
    )
    refs = [(safe_decode(r["ref_name"]) or "", r.get("ref_type")) for r in rows]
    return pick_latest_parsed_version(refs)


def _is_linux_repo(repo_entry: dict[str, Any]) -> bool:
    return repo_entry.get("name") == LINUX_PROJECT or repository_project_slug(repo_entry) == LINUX_PROJECT


def resolve_startup_target() -> dict[str, Any]:
    """Resolve the webapp's default startup landing target (always root `/`).

    Fallback order:
    1. `linux` repository at its highest fully parsed version (`INGEST_DONE`).
    2. First other configured repository with a fully parsed version.
    3. First configured repository without a parsed version (using its default branch).
    4. Empty state (`repo: ""`, `version: ""`, `path: ""`).

    Available work trees are preferred within each tier before unavailable configured entries.
    """
    repos = [r for r in list_repositories() if isinstance(r, dict) and str(r.get("name") or "").strip()]
    if not repos:
        return {"repo": "", "version": "", "path": "", "parsed": False, "source": "empty"}

    linux_repos = sorted(
        (r for r in repos if _is_linux_repo(r)),
        key=lambda r: (0 if r.get("name") == LINUX_PROJECT else 1,),
    )
    other_repos = [r for r in repos if r not in linux_repos]
    ordered = [*linux_repos, *other_repos]

    available_ordered = [r for r in ordered if resolve_repo_path(r).exists()]
    unavailable_ordered = [r for r in ordered if r not in available_ordered]

    parsed_by_name: dict[str, str | None] = {}
    try:
        with get_reader() as reader:
            for repo in [*available_ordered, *unavailable_ordered]:
                rname = str(repo.get("name") or "")
                try:
                    parsed_by_name[rname] = latest_parsed_version_for_repo(reader, repo)
                except Exception as exc:  # noqa: BLE001 - fall back to next repo/tier cleanly
                    logger.debug("Could not resolve latest parsed version for '%s': %s", rname, exc)
                    parsed_by_name[rname] = None
    except Exception as exc:  # noqa: BLE001 - DB unavailable falls through to unparsed repo fallback
        logger.debug("Startup target DB lookup skipped: %s", exc)

    for candidate_pool in (available_ordered, unavailable_ordered):
        for repo in candidate_pool:
            rname = str(repo.get("name") or "")
            ver = parsed_by_name.get(rname)
            if ver:
                return {
                    "repo": rname,
                    "version": ver,
                    "path": "/",
                    "parsed": True,
                    "source": "linux_parsed" if _is_linux_repo(repo) else "fallback_parsed",
                }

    fallback_pool = available_ordered or unavailable_ordered
    if fallback_pool:
        repo = fallback_pool[0]
        return {
            "repo": str(repo.get("name") or ""),
            "version": default_branch_of(repo) or "",
            "path": "/",
            "parsed": False,
            "source": "fallback_unparsed",
        }
    return {"repo": "", "version": "", "path": "", "parsed": False, "source": "empty"}


@router.get("/startup")
def get_startup_target() -> dict[str, Any]:
    """Default landing repository, latest fully parsed version, and root path `/` for fresh webapp loads."""
    return resolve_startup_target()


_BRANCHES: TokenCache[JsonBody] = TokenCache()


def _branches_body() -> JsonBody:
    """The branch catalog of the active repository, built once per repository state (section 2.13)."""
    return _BRANCHES.get(get_active_repo_name(), lambda _previous: JsonBody(_build_branches()))


def get_branches() -> dict[str, Any]:
    """Branch catalog of the active repository (a copy of the cached one)."""
    return json.loads(_branches_body().raw)


@router.get("/branches")
def branches_endpoint(request: Request) -> Response:
    """List git branches of the active repository (indexed refs first, then Git branches); ETag / 304."""
    return respond(request, _branches_body())


def _build_branches() -> dict[str, Any]:
    """List git branches of the active repository (indexed refs first, then Git branches)."""
    branches = []
    seen = set()

    repo = get_active_repository()
    branch_filter = repo.get("branch_filter")
    default_branch = default_branch_of(repo)

    local_branches: set[str] = set()
    ref_entries: list[tuple[str, str, str]] = []  # (refname, short_name, obj)

    for line in _git_lines(
        ["for-each-ref", "--format=%(refname) %(refname:short) %(symref) %(objectname)", "refs/heads/", "refs/remotes/"],
        timeout=5,
    ):
        parts = line.strip().split()
        if not parts:
            continue
        refname = parts[0]
        short_name = parts[1] if len(parts) > 1 else refname
        symref = parts[2] if len(parts) > 2 and parts[2] != parts[-1] else ""
        obj = parts[-1] if len(parts) >= 2 else ""

        if symref or refname.endswith("/HEAD"):
            continue

        if refname.startswith("refs/heads/"):
            local_branches.add(refname[len("refs/heads/"):])
            local_branches.add(short_name)

        ref_entries.append((refname, short_name, obj))

    git_heads = {}
    for refname, short_name, obj in ref_entries:
        if refname.startswith("refs/remotes/"):
            rel = refname[len("refs/remotes/"):]
            remote_name, _, remote_branch = rel.partition("/")
            if remote_name == "origin" and remote_branch in local_branches:
                continue

        if short_name and matches_branch_filter(short_name, branch_filter):
            git_heads[short_name] = obj

    with get_reader() as reader:
        for row in reader.select_rows(
            ("m_git_ref", "r"),
            {"ref_name": "r.ref_name", "commit_id": "r.commit_id", "commit_hash": "c.commit_hash", "parsed_at": "s.updated_at"},
            [{"r.ref_type": 2, "r.repo_id": get_active_repo_id(reader)}, finished_ref("r")],
            joins=[
                Join(("m_commit", "c"), {"c.commit_id": "r.commit_id"}, "left"),
                Join(("m_ingest_state", "s"), {"s.commit_id": "r.commit_id"}, "left"),
            ],
            order_by=["r.ref_name"],
        ):
            bname = safe_decode(row["ref_name"])
            if bname and bname.startswith("origin/") and bname[7:] in local_branches:
                continue
            if bname and bname not in seen and matches_branch_filter(bname, branch_filter):
                seen.add(bname)
                commit_hash = _hex(row.get("commit_hash"))
                branches.append({
                    "name": bname,
                    "commit_id": row["commit_id"],
                    "commit_hash": commit_hash,
                    "is_default": bname == default_branch,
                    # The branch may have moved in Git since it was parsed
                    "stamp": _stamp(git_heads.get(bname) or commit_hash, row.get("parsed_at") or 0),
                })

    for bname, head in git_heads.items():
        if bname not in seen:
            seen.add(bname)
            branches.append({
                "name": bname,
                "commit_id": 0,
                "commit_hash": head,
                "is_default": bname == default_branch,
                "stamp": _stamp(head, None),
            })

    if not branches:
        branches.append({"name": default_branch, "commit_id": 0, "commit_hash": "", "is_default": True, "stamp": ""})

    def branch_sort_key(b: dict[str, Any]) -> tuple[int, str]:
        if b.get("is_default"):
            return (0, b["name"])
        if b["name"] in ("main", "master"):
            return (1, b["name"])
        return (2, b["name"])

    branches.sort(key=branch_sort_key)
    tag_views = repo.get("tag_views") or copy.deepcopy(DEFAULT_TAG_VIEWS)
    return {"total": len(branches), "branches": branches, "tag_views": tag_views}


def branch_source_of(name: str) -> str:
    """Group prefix for a branch name (`stable/linux-6.6.y` -> `stable`, unprefixed -> `local`)."""
    slash = name.find("/")
    return name[:slash] if slash > 0 else "local"


def _run_git_walk(args: list[str], stdin_text: str | None = None) -> list[str] | None:
    """Run a cancellable Git traversal command; return stripped non-empty lines or None on failure/timeout."""
    try:
        proc = subprocess.Popen(
            ["git", *args],
            cwd=str(get_repo_dir()),
            stdin=subprocess.PIPE if stdin_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
        )
    except OSError:
        return None
    with _BRANCH_TAGS_LOCK:
        _RUNNING_WALKS.add(proc)
    try:
        out, _ = proc.communicate(input=stdin_text, timeout=_BRANCH_WALK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return None
    finally:
        with _BRANCH_TAGS_LOCK:
            _RUNNING_WALKS.discard(proc)
    if proc.returncode != 0:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _merged_tags(head: str) -> list[str] | None:
    """Tags reachable from `head` (one walk of its history); None when Git failed, timed out or was cancelled."""
    return _run_git_walk(["for-each-ref", f"--merged={head}", "--format=%(refname:short)", "refs/tags"])


def _merged_tags_many(heads: list[str]) -> list[str] | None:
    """Tags reachable from at least one commit in `heads` (chunked to stay within argv limits)."""
    unique = sorted({h for h in heads if h})
    if not unique:
        return []
    if len(unique) == 1:
        return _merged_tags(unique[0])
    tags: set[str] = set()
    chunk_size = 200
    for i in range(0, len(unique), chunk_size):
        chunk = unique[i : i + chunk_size]
        lines = _run_git_walk(["for-each-ref", *(f"--merged={h}" for h in chunk), "--format=%(refname:short)", "refs/tags"])
        if lines is None:
            return None
        tags.update(lines)
    return sorted(tags)


def _tags_in_exclusive_roots(exclusive_roots: set[str], other_heads: list[str]) -> set[str] | None:
    """Tags descending exclusively from `exclusive_roots` (reaching none of `other_heads` or foreign roots).

    Captures historical tag-only release chains (e.g. Linux 0.11..2.4.0-prerelease in `history`) whose
    tips are not referenced by any branch head yet belong to a source's disconnected DAG component.
    """
    tag_lines = _run_git_walk([
        "for-each-ref",
        "--format=%(refname:short) %(if)%(*objectname)%(then)%(*objecttype) %(*objectname)%(else)%(objecttype) %(objectname)%(end)",
        "refs/tags",
    ])
    if tag_lines is None:
        return None
    oid_to_tags: dict[str, list[str]] = {}
    for line in tag_lines:
        parts = line.split()
        if len(parts) == 3 and parts[1] == "commit":
            oid_to_tags.setdefault(parts[2], []).append(parts[0])
    if not oid_to_tags:
        return set()

    stdin_data = "\n".join([*oid_to_tags.keys(), *(f"^{h}" for h in other_heads if h)]) + "\n"
    dag_lines = _run_git_walk(
        ["rev-list", "--stdin", "--boundary", "--parents", "--simplify-by-decoration"],
        stdin_text=stdin_data,
    )
    if dag_lines is None:
        return None

    parents_of: dict[str, list[str] | None] = {}
    for line in dag_lines:
        parts = line.split()
        if not parts:
            continue
        cid = parts[0]
        if cid.startswith("-"):
            parents_of[cid[1:]] = None  # crossed into `other_heads`: outside source's exclusive component
        else:
            parents_of[cid] = parts[1:]

    in_component: dict[str, bool] = {}

    def _belongs(start: str) -> bool:
        if start in in_component:
            return in_component[start]
        stack: list[tuple[str, bool]] = [(start, False)]
        visiting: set[str] = set()
        while stack:
            cid, expanded = stack.pop()
            if cid in in_component:
                continue
            ps = parents_of.get(cid)
            if ps is None:
                in_component[cid] = False
                continue
            if not ps:
                in_component[cid] = cid in exclusive_roots
                continue
            if expanded:
                visiting.discard(cid)
                in_component[cid] = all(in_component.get(p, False) for p in ps)
                continue
            if cid in visiting:
                in_component[cid] = False
                continue
            visiting.add(cid)
            stack.append((cid, True))
            for p in ps:
                if p not in in_component:
                    stack.append((p, False))
        return in_component.get(start, False)

    matched: set[str] = set()
    for oid, names in oid_to_tags.items():
        if oid in parents_of and _belongs(oid):
            matched.update(names)
    return matched


def _compute_source_tags(source_heads: list[str], other_heads: list[str]) -> list[str] | None:
    """Tags belonging to a branch source: union of its branches plus any exclusive-root tag chains."""
    merged = _merged_tags_many(source_heads)
    if merged is None:
        return None
    tags = set(merged)
    if other_heads and source_heads:
        src_roots = _run_git_walk(["rev-list", "--max-parents=0", "--stdin"], stdin_text="\n".join(source_heads) + "\n")
        if src_roots is None:
            return None
        other_roots = _run_git_walk(["rev-list", "--max-parents=0", "--stdin"], stdin_text="\n".join(other_heads) + "\n")
        if other_roots is None:
            return None
        exclusive = set(src_roots) - set(other_roots)
        if exclusive:
            extra = _tags_in_exclusive_roots(exclusive, other_heads)
            if extra is None:
                return None
            tags |= extra
    return sorted(tags)


def _cached_tag_walk(cache_token: str, compute: Callable[[], list[str] | None]) -> list[str] | None:
    """Shared LRU + in-flight coalescing cache for branch and source tag walks."""
    key = (str(get_repo_dir()), cache_token)
    with _BRANCH_TAGS_LOCK:
        tags = _BRANCH_TAGS_CACHE.get(key)
        if tags is not None:
            _BRANCH_TAGS_CACHE.move_to_end(key)
            return tags
        walk = _BRANCH_TAGS_INFLIGHT.setdefault(key, threading.Lock())
    with walk:
        with _BRANCH_TAGS_LOCK:
            tags = _BRANCH_TAGS_CACHE.get(key)
        if tags is not None:
            return tags  # computed by the walk this caller waited for
        try:
            tags = compute()
        finally:
            with _BRANCH_TAGS_LOCK:
                if tags is not None:
                    _BRANCH_TAGS_CACHE[key] = tags
                    while len(_BRANCH_TAGS_CACHE) > _BRANCH_TAGS_CACHE_MAX:
                        _BRANCH_TAGS_CACHE.popitem(last=False)
                _BRANCH_TAGS_INFLIGHT.pop(key, None)
    return tags


def branch_tags(head: str) -> list[str] | None:
    """Tags reachable from commit `head` of the active repository, cached per (repository, head).

    Concurrent callers for the same head share one walk. A failed walk is not cached (None)."""
    return _cached_tag_walk(head, lambda: _merged_tags(head))


def source_tags(source: str, source_heads: list[str], other_heads: list[str], heads_digest: str) -> list[str] | None:
    """Tags belonging to all branches of `source` (and any exclusive disconnected history roots)."""
    return _cached_tag_walk(f"source:{source}:{heads_digest}", lambda: _compute_source_tags(source_heads, other_heads))


def cancel_branch_walks() -> None:
    """Terminate running branch walks (server shutdown: a --reload restart must not leave them behind)."""
    with _BRANCH_TAGS_LOCK:
        procs = list(_RUNNING_WALKS)
    for proc in procs:
        try:
            proc.terminate()
        except OSError:
            pass


def _branch_head(branch: str) -> str | None:
    head_lines = _git_lines(["rev-parse", "--verify", f"{branch}^{{commit}}"], timeout=5)
    return head_lines[0] if head_lines else None


@router.get("/branch/tags")
def get_branch_tags(
    branch: Annotated[str | None, Query(min_length=1)] = None,
    source: Annotated[str | None, Query(min_length=1)] = None,
) -> dict[str, Any]:
    """Tag names reachable from `branch` or across a branch `source` (e.g. `history`, `stable`).

    This is what makes the header's **Branch** selector scope the Tag and RC dropdowns (§5.13 of
    `webapp/API.md`): a single branch lists tags reachable from its tip, while a source combines all
    branches under that prefix (plus any tag chains rooted exclusively in that source's DAG).
    """
    if branch and branch.startswith("source:") and source is None:
        source = branch[7:]
        branch = None

    if source is not None:
        src = safe_rev(source, "source")
        all_branches = get_branches().get("branches") or []
        src_branches = [b for b in all_branches if branch_source_of(b["name"]) == src]
        if not src_branches:
            raise HTTPException(status_code=404, detail=f"Unknown branch source: {src}")
        other_branches = [b for b in all_branches if branch_source_of(b["name"]) != src]
        src_heads = sorted({h for b in src_branches if (h := b.get("commit_hash") or _branch_head(b["name"]))})
        if not src_heads:
            raise HTTPException(status_code=404, detail=f"Unknown branch source: {src}")
        other_heads = sorted({h for b in other_branches if (h := b.get("commit_hash") or "")})
        heads_digest = digest(dumps([src_heads, other_heads]))
        tags = source_tags(src, src_heads, other_heads, heads_digest)
        if tags is None:
            raise HTTPException(status_code=503, detail=f"Could not list the tags of source {src}")
        return {
            "branch": f"source:{src}",
            "source": src,
            "head": heads_digest,
            "branches": len(src_branches),
            "total": len(tags),
            "tags": tags,
        }

    if not branch:
        raise HTTPException(status_code=400, detail="Provide branch or source")

    safe_rev(branch, "branch")
    head = _branch_head(branch)
    if not head:
        raise HTTPException(status_code=404, detail=f"Unknown branch: {branch}")
    tags = branch_tags(head)
    if tags is None:
        raise HTTPException(status_code=503, detail=f"Could not list the tags of {branch}")
    return {"branch": branch, "head": head, "total": len(tags), "tags": tags}


# Progress of the startup warm-up, reported by GET /webapi/system/ingest (webapp/API.md section 4.1)
PREWARM_STATE: dict[str, Any] = {"state": "idle", "started_at": None, "finished_at": None}
_PREWARM_STOP = threading.Event()


def prewarm_catalog() -> None:
    """Startup warm-up (webapp/API.md section 2.12): for every available repository, read the version and
    branch catalogs and walk the default branch's tags, so the first page load after a restart does not
    pay for them. Runs in a background thread; errors are logged and never stop the server."""
    PREWARM_STATE.update(state="running", started_at=time.time(), finished_at=None)
    try:
        _prewarm_repositories()
    finally:
        PREWARM_STATE.update(state="done", finished_at=time.time())


def _prewarm_repositories() -> None:
    for repo in list_repositories():
        if _PREWARM_STOP.is_set():
            break
        name = repo.get("name")
        if not name or not resolve_repo_path(repo).exists():
            continue
        token = set_active_repository(name)
        if token is None:
            continue
        started = time.monotonic()
        try:
            get_versions(True)
            default = next((b for b in get_branches()["branches"] if b.get("is_default")), None)
            head = _branch_head(default["name"]) if default else None
            tags = branch_tags(head) if head else None
            logger.info(
                "Pre-warmed %s in %.1f s (default branch %s: %s tags)",
                name, time.monotonic() - started,
                default["name"] if default else "-", len(tags) if tags is not None else "no",
            )
        except Exception as exc:  # noqa: BLE001 - warm-up is best effort
            logger.warning("Pre-warm of %s failed: %s", name, exc)
        finally:
            reset_active_repository(token)


def cancel_prewarm() -> None:
    """Signal the startup warm-up loop to stop before the next repository (server shutdown)."""
    _PREWARM_STOP.set()


def start_prewarm() -> threading.Thread:
    """Run prewarm_catalog() in a daemon thread (does not delay startup)."""
    _PREWARM_STOP.clear()
    thread = threading.Thread(target=prewarm_catalog, name="kip-prewarm", daemon=True)
    thread.start()
    return thread


def _is_prerelease(name: str) -> bool:
    return any(m in name for m in PRERELEASE_MARKERS)


# `<prefix>X.Y` followed by a suffix release_order does not parse (`man-pages-6.05-a1`, `foo-1.2-beta1`)
_PREFIXED_HEAD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_+-]*?)(\d+)\.(\d+)(?=[^\d.]|$)")


def release_tag_key(name: str) -> tuple:
    """Release order of tags (`release_key`, any `<prefix>X.Y[.Z][-rcN]` scheme); a name it does not parse that
    starts with a prefixed release (`man-pages-6.05-a1`) sorts before that release, other names first."""
    if parse_tag(name) is not None:
        return release_key(name)
    m = _PREFIXED_HEAD_RE.match(name)
    if m and m.group(1) not in ("v", "V") and not PREFIXED_TAG_RE.match(name):
        return (1, (PREFIXED_SERIES, m.group(1), int(m.group(2)), int(m.group(3))), 0, 0, 0, name)
    return release_key(name)


def _version_rows(include_rc: bool) -> list[tuple[int, str, str, int, int | None]]:
    """Versions of the active repository as (vid, vname, commit_hash, ref_type, parsed), in catalog order.

    Indexed refs from m_git_ref (`parsed`: when their ingestion finished, 0 when it predates
    m_ingest_state) plus every Git tag that was not ingested (vid 0, `parsed` None); those remain
    browsable because file trees, files and diffs are resolved from Git. Pre-release tags only Git has
    are included only when `include_rc`; indexed refs are always included.
    """
    rows: list[tuple[int, str, str, int, int | None]] = []
    seen_vnames: set[str] = set()

    with get_reader() as reader:
        for r in reader.select_rows(
            ("m_git_ref", "r"),
            {
                "vid": "r.commit_id", "vname": "r.ref_name", "ref_type": "r.ref_type", "commit_hash": "c.commit_hash",
                "author_date": "c.author_date", "parsed_at": "s.updated_at",
            },
            [{"r.commit_id": gt(0), "r.repo_id": get_active_repo_id(reader)}, finished_ref("r")],
            joins=[
                Join(("m_commit", "c"), {"c.commit_id": "r.commit_id"}, "left"),
                Join(("m_ingest_state", "s"), {"s.commit_id": "r.commit_id"}, "left"),
            ],
            order_by=["c.author_date", "r.commit_id"],
        ):
            vname = safe_decode(r["vname"]) or ""
            if vname and vname not in seen_vnames:
                seen_vnames.add(vname)
                rows.append((r["vid"], vname, _hex(r.get("commit_hash")), r.get("ref_type"), r.get("parsed_at") or 0))

    # Git tags of the active repository that were not ingested, in version order
    tag_lines = _git_lines([
        "-c", "versionsort.suffix=-rc", "-c", "versionsort.suffix=-pre",
        "for-each-ref", "--sort=v:refname", "--format=%(refname:short) %(*objecttype)%(objecttype) %(*objectname) %(objectname)", "refs/tags",
    ])
    for line in tag_lines:
        parts = line.split()
        tname = parts[0]
        # The first type is the peeled one for annotated tags; only commit-pointing tags are versions
        if tname in seen_vnames or len(parts) < 3 or not parts[1].startswith("commit"):
            continue
        if not include_rc and _is_prerelease(tname):
            continue
        seen_vnames.add(tname)
        # Annotated tags list the peeled commit (%(*objectname)) first; lightweight tags only have %(objectname)
        rows.append((0, tname, parts[2], 1, None))

    # Version order for tags: git versionsort for the Linux kernel, release order (release_tag_key) for every
    # other project, whose `-rc` tags and zero-padded minors (man-pages-6.05) versionsort misplaces; other
    # indexed refs (branches, commits) keep DB order at the end
    names = [line.split()[0] for line in tag_lines]
    if repository_project_slug(get_active_repository()) != LINUX_PROJECT:
        names.sort(key=release_tag_key)
    order = {name: i for i, name in enumerate(names)}
    rows.sort(key=lambda row: order.get(row[1], len(order)))
    return rows


# Compact rows of recent catalog generations per (repository, include_rc): the bases deltas start from
_HISTORY: dict[tuple[str, bool], OrderedDict[str, list[tuple]]] = {}
_HISTORY_LOCK = threading.Lock()


def _remember_generation(key: tuple[str, bool], gen: str, compact: list[tuple]) -> None:
    with _HISTORY_LOCK:
        generations = _HISTORY.setdefault(key, OrderedDict())
        generations[gen] = compact
        generations.move_to_end(gen)
        while len(generations) > _HISTORY_MAX:
            generations.popitem(last=False)


def _generation(key: tuple[str, bool], gen: str) -> list[tuple] | None:
    with _HISTORY_LOCK:
        generations = _HISTORY.get(key)
        return generations.get(gen) if generations else None


def _wire_row(row: tuple[str, str, int | None, int]) -> list[Any]:
    """A compact row as sent: [vname, sha12, parsed, ref_type] without trailing defaults (parsed None, ref_type 1)."""
    vname, sha, parsed, ref_type = row
    if ref_type != 1:
        return [vname, sha, parsed, ref_type]
    if parsed is not None:
        return [vname, sha, parsed]
    return [vname, sha]


def _delta_ops(base: list[tuple], cur: list[tuple]) -> list[list[Any]]:
    """Operations rebuilding `cur` from `base`, in order: [start, count] copies `count` rows of `base` from
    `start`; any other entry (a list starting with a name) is a row of `cur`.

    Names are matched first (tags are added or removed rarely), then the rows of matching names compared:
    a version that finished parsing is one row between two copies."""
    ops: list[list[Any]] = []

    def copy(start: int, count: int) -> None:
        last = ops[-1] if ops else None
        if last is not None and isinstance(last[0], int) and last[0] + last[1] == start:
            last[1] += count
        else:
            ops.append([start, count])

    matcher = difflib.SequenceMatcher(None, [row[0] for row in base], [row[0] for row in cur], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            ops.extend(_wire_row(row) for row in cur[j1:j2])
            continue
        run = i1  # first row of the current run of unchanged rows
        for k in range(i2 - i1):
            if base[i1 + k] != cur[j1 + k]:
                if run < i1 + k:
                    copy(run, i1 + k - run)
                ops.append(_wire_row(cur[j1 + k]))
                run = i1 + k + 1
        if run < i2:
            copy(run, i2 - run)
    return ops


def _wire_size(body: JsonBody) -> int:
    return len(body.gz) if body.gz is not None else len(body.raw)


class VersionCatalog:
    """The version list of one repository state and its encodings (webapp/API.md sections 2.13 and 4.1).

    `rows` are (vid, vname, commit_hash, ref_type, parsed) in catalog order; `compact` the positional rows
    (vname, sha12, parsed, ref_type) the frontend reads, deriving `indexed` (parsed is not None),
    `is_prerelease` (from the name) and the stamp from them. `gen` is a digest of the whole content.
    """

    def __init__(self, key: tuple[str, bool], rows: list[tuple], gen: str, previous: VersionCatalog | None = None) -> None:
        self.key = key
        self.rows = rows
        self.gen = gen
        compact = [(vname, sha[:12] if len(sha) >= 12 else "", parsed, ref_type or 1) for _vid, vname, sha, ref_type, parsed in rows]
        if previous is not None:
            # Rows unchanged since the previous generation share its tuples: the history holds one copy of them
            same = {row: row for row in previous.compact}
            compact = [same.get(row, row) for row in compact]
        self.compact = compact
        self._deltas: dict[str, JsonBody | None] = {}

    @classmethod
    def build(cls, key: tuple[str, bool], previous: VersionCatalog | None = None) -> VersionCatalog:
        rows = _version_rows(key[1])
        gen = digest(dumps(rows))
        if previous is not None and previous.gen == gen:
            return previous  # same content (e.g. only a remote branch moved): keep its encodings
        catalog = cls(key, rows, gen, previous)
        _remember_generation(key, gen, catalog.compact)
        return catalog

    def legacy(self) -> dict[str, Any]:
        """The documented layout: {total, versions: [{vid, vname, commit_hash, is_prerelease, ref_type, indexed, stamp}]}."""
        versions = [
            {
                "vid": vid,
                "vname": vname,
                "commit_hash": sha,
                "is_prerelease": _is_prerelease(vname),
                "ref_type": ref_type,
                "indexed": parsed is not None,
                "stamp": _stamp(sha, parsed),
            }
            for vid, vname, sha, ref_type, parsed in self.rows
        ]
        return {"total": len(versions), "versions": versions}

    @cached_property
    def legacy_body(self) -> JsonBody:
        return JsonBody(self.legacy())

    @cached_property
    def compact_body(self) -> JsonBody:
        """Columns: names, commits as one string of 12-hex chunks, parse times (null: Git only) and the
        ref types other than 1 as [index, type] pairs."""
        return JsonBody({
            "g": self.gen,
            "n": [row[0] for row in self.compact],
            "h": "".join(row[1] or NULL_SHA12 for row in self.compact),
            "p": [row[2] for row in self.compact],
            "t": [[i, row[3]] for i, row in enumerate(self.compact) if row[3] != 1],
        }, etag=f"{COMPACT_FORMAT}-{self.gen}")

    def delta_from(self, base_gen: str) -> JsonBody | None:
        """The rows changed since generation `base_gen`; None when this process does not know that
        generation or the delta would not be smaller than the full catalog."""
        if base_gen in self._deltas:
            return self._deltas[base_gen]
        base = _generation(self.key, base_gen)
        if base is None:
            return None
        body: JsonBody | None = JsonBody({"g": self.gen, "b": base_gen, "d": _delta_ops(base, self.compact)})
        if _wire_size(body) >= _wire_size(self.compact_body):
            body = None
        self._deltas[base_gen] = body  # bounded: only generations of the history get here
        return body


_CATALOGS: TokenCache[VersionCatalog] = TokenCache()


def version_catalog(include_rc: bool = True) -> VersionCatalog:
    """The version catalog of the active repository, built once per repository state (section 2.13)."""
    key = (get_active_repo_name(), bool(include_rc))
    return _CATALOGS.get(key, lambda previous: VersionCatalog.build(key, previous))


def get_versions(include_rc: bool = True) -> dict[str, Any]:
    """Versions of the active repository in the documented entry layout (a fresh copy)."""
    return version_catalog(include_rc).legacy()


@router.get("/versions")
def versions_endpoint(request: Request, include_rc: bool = Query(True), compact: bool = Query(False)) -> Response:
    """List versions of the active repository: indexed refs from m_git_ref plus the repository's Git tags.

    `compact` selects the positional form the frontend reads. Its ETag names the catalog generation: a
    client sending the generation it has (If-None-Match) gets 304, or only the rows changed since then.
    """
    catalog = version_catalog(include_rc)
    if not compact:
        return respond(request, catalog.legacy_body)
    prefix = f"{COMPACT_FORMAT}-"
    for tag in client_etags(request):
        if tag.startswith(prefix) and tag[len(prefix):] != catalog.gen:
            delta = catalog.delta_from(tag[len(prefix):])
            if delta is not None:
                return respond(request, delta, cache_control="no-store", etag=False)
    return respond(request, catalog.compact_body)


def clear_caches() -> None:
    """Clear in-memory version/branch catalogs, history deltas, and branch-tag walks."""
    _BRANCHES.clear()
    _CATALOGS.clear()
    with _BRANCH_TAGS_LOCK:
        _BRANCH_TAGS_CACHE.clear()
    with _HISTORY_LOCK:
        _HISTORY.clear()
