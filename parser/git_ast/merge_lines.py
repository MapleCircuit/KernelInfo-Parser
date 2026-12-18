"""parser/git_ast/merge_lines.py - Merge commits and the commits they merged, on a first-parent line (pure).

The first-parent line of a head is the chain head, head^1, head^1^1, ... A commit of that line is "direct" (it
was committed or fast-forwarded onto the line); any other commit reachable from the head was brought in by the
oldest merge of the line whose non-first parents (parents[1:], octopus merges included) reach it. Nested
sub-merges and their own members belong to that top-level line merge.

- `parse_rev_list_parents(text)`: `git rev-list --parents` output -> `{commit: [parents...]}`.
- `first_parent_merges(parents, head)`: `{member: merge}` for every commit of the parents map reachable from
  `head`, line commits mapped to themselves (self rows). Commits outside the map (an excluded range of the
  rev-list) end the walk: the result for every other commit is the one the whole history would give.
- `chain_for_ref(ref, default_branch)`: the line a ref belongs to (1 mainline, 2 stable, 3 linux-next).
- `rev_list_parents(repo_dir, head, exclude)`: runs `git rev-list --parents <head> --not <exclude...>`.

Used by the ingest step (`pipeline/git_ingest.py`, `m_commit_merge`, `core/commit_merges.py`) and by the
webapp's git fallbacks (`webapp/backend/services/removals_service.py`,
`webapp/backend/services/merge_links_service.py`). See `parser/git_ast/GIT_API.md` §9.
"""
from __future__ import annotations

import os
import re
import subprocess
from collections import deque
from collections.abc import Hashable, Iterable, Mapping, Sequence
from typing import TypeVar

from parser.git_ast.release_order import parse_tag

# m_commit_merge.chain / m_commit_release.chain numbering (parser/git_ast/release_stats.py CHAIN_*)
CHAIN_MAINLINE = 1
CHAIN_STABLE = 2
CHAIN_NEXT = 3

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

K = TypeVar("K", bound=Hashable)


def parse_rev_list_parents(text: str) -> dict[str, list[str]]:
    """`git rev-list --parents` output (one `<commit> <parent>...` line per commit) as `{commit: [parents]}`.

    Lines that do not start with a full 40-hex hash are skipped; parent order is kept (index 0 = first parent)."""
    parents: dict[str, list[str]] = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if parts and _FULL_SHA_RE.match(parts[0]):
            parents[parts[0]] = [p for p in parts[1:] if _FULL_SHA_RE.match(p)]
    return parents


def first_parent_line(parents: Mapping[K, Sequence[K]], head: K) -> list[K]:
    """The first-parent line of `head` inside `parents`, newest first (ends at the first commit outside the map)."""
    line: list[K] = []
    seen: set[K] = set()
    cur: K | None = head
    while cur is not None and cur in parents and cur not in seen:
        seen.add(cur)
        line.append(cur)
        plist = parents[cur]
        cur = plist[0] if plist else None
    return line


def first_parent_merges(parents: Mapping[K, Sequence[K]], head: K) -> dict[K, K]:
    """`{member: merge}` for the commits of `parents` reachable from `head`.

    Each commit of `head`'s first-parent line maps to itself. Every other commit maps to the oldest line merge
    whose non-first parents reach it (iterative BFS, line walked oldest to newest, the earliest merge wins).
    Insertion order of the result: line commits oldest first, each merge's members before the merge itself,
    `head` last (the order `core/commit_merges.py` stores rows in). Keys may be hashes or commit ids."""
    line = first_parent_line(parents, head)
    claimed: set[K] = set(line)
    out: dict[K, K] = {}
    for merge in reversed(line):
        plist = parents.get(merge) or ()
        if len(plist) >= 2:
            queue: deque[K] = deque(plist[1:])
            while queue:
                u = queue.popleft()
                if u in claimed or u not in parents:
                    continue
                claimed.add(u)
                out[u] = merge
                for p in parents[u]:
                    if p not in claimed and p in parents:
                        queue.append(p)
        out[merge] = merge
    return out


def _short_ref(ref: str) -> str:
    name = str(ref or "").strip()
    for prefix in ("refs/heads/", "refs/tags/"):
        if name.startswith(prefix):
            return name[len(prefix):]
    if name.startswith("refs/remotes/"):
        return name[len("refs/remotes/"):].split("/", 1)[-1]
    return name


def chain_for_ref(ref: str, default_branch: str | None = None) -> int | None:
    """The line `ref` belongs to: `CHAIN_MAINLINE` for a mainline release tag (`v3.1`, `v3.1-rc2`, a prefixed
    `X.Y` release) or the repository's default branch (also `origin/<default>`), `CHAIN_STABLE` for a stable
    update tag, `CHAIN_NEXT` for `next-YYYYMMDD`; None for any other ref (topic branches, bare commits)."""
    name = _short_ref(ref)
    if not name:
        return None
    parsed = parse_tag(name)
    if parsed is not None:
        return {"mainline": CHAIN_MAINLINE, "next": CHAIN_NEXT}.get(parsed["kind"], CHAIN_STABLE)
    branch = str(default_branch or "").strip()
    if branch and (name == branch or name.split("/", 1)[-1] == branch):
        return CHAIN_MAINLINE
    return None


def rev_list_parents(
    repo_dir: str,
    head: str,
    exclude: Iterable[str] = (),
    *,
    timeout: float | None = None,
    max_count: int | None = None,
) -> dict[str, list[str]]:
    """`{commit: [parents]}` of `git rev-list --parents <head> --not <exclude...>` in `repo_dir`.

    Revisions go through `--stdin`, so thousands of excluded heads fit. `max_count` bounds the output
    (`--max-count`): a result of `max_count` commits may be incomplete, so a caller that needs the whole range
    passes its cap + 1 and gives up past the cap. Raises `RuntimeError` when git fails and
    `subprocess.TimeoutExpired` past `timeout` seconds."""
    git_dir = os.path.join(repo_dir, ".git") if os.path.isdir(os.path.join(repo_dir, ".git")) else repo_dir
    revs = [str(head)] + [f"^{h}" for h in dict.fromkeys(exclude) if h and h != head]
    limit = [f"--max-count={int(max_count)}"] if max_count is not None and int(max_count) > 0 else []
    proc = subprocess.run(
        ["git", f"--git-dir={git_dir}", "rev-list", "--parents", *limit, "--stdin"],
        input="\n".join(revs) + "\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git rev-list --parents {head} failed: {proc.stderr.strip()[:300]}")
    return parse_rev_list_parents(proc.stdout)
