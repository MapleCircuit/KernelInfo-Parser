"""webapp/backend/services/commit_query.py - Structured commit queries over Git (H8, webapp/API.md section 4.6).

`path:fs/ext4 reviewer:tytso since:2011-01-01 in:v3.0 merges:none journal` becomes one `git log` whose
every argument is built here from validated values:
- paths: the pathspec validator of the text search (section 2.1.3), glob magic added on the server;
- names (author, committer, trailer roles, free text): length-capped and escaped for POSIX ERE, so they
  match as text; the patterns all follow `--author=` / `--committer=` / `--grep=` (never positional);
- dates: ISO `YYYY-MM-DD` only;
- revisions: `safe_rev` names resolved to commit SHAs; ranges are joined on the server (`<sha> ^<sha>`).
"""
from __future__ import annotations

import datetime as _dt
import re
import subprocess
from typing import Any

from fastapi import HTTPException

from core.config import remaining_request_budget
from webapp.backend.config import get_repo_dir
from webapp.backend.security.git import (
    git_pathspecs,
    is_safe_rev,
    safe_rev,
    validate_pathspecs,
)

MAX_TEXT = 100
MAX_QUERY_TEXT = 256
MAX_OFFSET = 1_000_000
QUERY_TIMEOUT = 60.0
# Default lookback window (days relative to target revision tip) applied when `path` is queried
# without explicit `since`, `until`, `range`, or `release`, preventing full 20-year history scans.
DEFAULT_PATH_WINDOW_DAYS = 730
ROLE_TRAILERS = {
    "reviewer": "Reviewed-by", "acked": "Acked-by", "tested": "Tested-by", "reported": "Reported-by",
    "suggested": "Suggested-by", "signed": "Signed-off-by", "codev": "Co-developed-by", "cc": "Cc",
    "fixes": "Fixes", "link": "Link",
}
_ERE_SPECIAL = re.compile(r"([.\[\]()*+?{}|^$\\])")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def ere_escape(text: str) -> str:
    """`a.b(c)` -> `a\\.b\\(c\\)`: the text matched literally by an extended regular expression."""
    return _ERE_SPECIAL.sub(r"\\\1", text)


def split_query_terms(text: str) -> list[str]:
    """Split search text into AND-matched terms, preserving a fully quoted phrase as a single term."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        inner = cleaned[1:-1].strip()
        return [inner] if inner else []
    return cleaned.split()[:8]


def _single_term_rank(term: str, subject: str, author_name: str = "") -> int:
    """Token-boundary relevance tier for one query term (0 = strict, 1 = alnum boundary, 2 = substring/body)."""
    esc = re.escape(term)
    strict_re = re.compile(rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])", re.IGNORECASE)
    subj = subject or ""
    auth = author_name or ""
    if strict_re.search(subj) or strict_re.search(auth):
        return 0
    alnum_re = re.compile(rf"(?<![A-Za-z0-9]){esc}(?![A-Za-z0-9])", re.IGNORECASE)
    if alnum_re.search(subj) or alnum_re.search(auth):
        return 1
    return 2


def commit_text_match_rank(query: str, subject: str, author_name: str = "") -> int:
    """Token-boundary relevance tier for commit text search (`0` = strict whole token, `1` = underscore-delimited
    alphanumeric token such as `CONFIG_EXT3_FS`, `2` = internal substring collision or body-only match)."""
    terms = split_query_terms(query)
    if not terms:
        return 0
    return max(_single_term_rank(term, subject, author_name) for term in terms)


def clean_text(value: Any, what: str, *, max_len: int = MAX_TEXT) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > max_len or any(c in text for c in "\0\r\n"):
        raise HTTPException(status_code=400, detail=f"Invalid {what}: at most {max_len} characters on one line.")
    return text


def clean_date(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if not _DATE.match(text):
        raise HTTPException(status_code=400, detail=f"Invalid {what}: expected YYYY-MM-DD.")
    try:
        _dt.date.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {what}: {exc}") from exc
    return text


def _resolve(rev: str, what: str) -> str:
    safe_rev(rev, what)
    try:
        out = subprocess.run(["git", "-C", str(get_repo_dir()), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
                             check=False, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    if not _FULL_SHA.match(out):
        raise HTTPException(status_code=404, detail=f"Unknown {what}: {rev}")
    return out


def _commit_timestamp(sha: str) -> int | None:
    """Committer Unix timestamp of one commit SHA (used to compute a relative lookback window)."""
    if not _FULL_SHA.match(sha):
        return None
    try:
        out = subprocess.run(
            ["git", "-C", str(get_repo_dir()), "show", "-s", "--format=%ct", sha],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        return int(out) if out.isdigit() else None
    except (OSError, subprocess.SubprocessError):
        return None


def parse_roles(roles: list[str] | None) -> list[tuple[str, str]]:
    """["reviewer:tytso", ...] -> [("Reviewed-by", "tytso")]; unknown roles are a 400."""
    out = []
    for item in roles or []:
        key, sep, value = str(item).partition(":")
        key = key.strip().lower()
        if not sep or key not in ROLE_TRAILERS:
            raise HTTPException(status_code=400, detail=f"Unknown trailer role: {key or item!r}")
        value = clean_text(value, f"{key} value")
        if value:
            out.append((ROLE_TRAILERS[key], value))
    return out[:8]


def _default_start_revs() -> list[str]:
    """Freshest reachable commit SHA(s) for versionless/`latest` queries without full release-tag ancestry scans."""
    from webapp.backend.services import release_service as rs

    branch = rs.latest_branch()
    branch_sha = rs.resolve_sha(branch) if branch else None
    if not branch_sha:
        branch_sha = _resolve("HEAD", "revision")

    tags = rs.tag_commits()
    mainline = rs.releases("mainline")
    newest_sha = tags.get(mainline[-1]) if mainline else None
    if newest_sha and newest_sha != branch_sha:
        if rs._is_ancestor(newest_sha, branch_sha):
            return [branch_sha]
        if rs._is_ancestor(branch_sha, newest_sha):
            return [newest_sha]
        return [branch_sha, newest_sha]
    return [branch_sha]


def section_pathspecs(version_name: str, section: str) -> list[str]:
    """F: (include) and X: (exclude) patterns of a MAINTAINERS section as validated path filters."""
    from parser.maintainer_ast.maintainer_types import PatternType
    from webapp.backend.services import release_service as rs
    from webapp.backend.services.insights_service import _load_maintainers

    if not version_name or version_name == rs.LATEST_RELEASE:
        rev = _default_start_revs()[0]
        sha = rev
    else:
        rev = version_name
        sha = rs.tag_commits().get(version_name)
    sections, _matcher = _load_maintainers(rev, sha)
    sec = str(section).strip()
    match = next((s for s in sections if (s.sec_id is not None and str(s.sec_id) == sec) or s.name == sec), None)
    if match is None:
        raise HTTPException(status_code=404, detail=f"Unknown MAINTAINERS section: {section}")
    specs = []
    for p in match.patterns:
        pat = p.pattern.strip()
        if not pat or pat.startswith("/") or ".." in pat.split("/"):
            continue
        if p.pat_type == PatternType.FILE:
            specs.append(pat)
        elif p.pat_type == PatternType.EXCLUDE:
            specs.append(f"!{pat}")
    includes = [s for s in specs if not s.startswith("!")]
    if not includes:
        raise HTTPException(status_code=400, detail=f"Section {match.name} has no F: pattern to filter by.")
    return specs[:64]


def build_log_args(*, start: list[str], paths: list[str], author: str = "", committer: str = "",
                   roles: list[tuple[str, str]] = (), since: str = "", until: str = "", merges: str = "",
                   text: str = "", skip: int = 0, limit: int = 50, include_body: bool = False) -> list[str]:
    """Arguments of the `git log` running a query (values already validated): pure, unit tested."""
    fmt = "%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%s%x1f%P%x1f%b" if include_body else "%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%s%x1f%P"
    args = ["log", "--no-color", "-E", "-i", f"--format={fmt}"]
    if merges == "only":
        args.append("--merges")
    elif merges == "none":
        args.append("--no-merges")
    if author:
        args.append(f"--author={ere_escape(author)}")
    if committer:
        args.append(f"--committer={ere_escape(committer)}")
    greps = [f"--grep=^{ere_escape(trailer)}:.*{ere_escape(value)}" for trailer, value in roles]
    for term in split_query_terms(text):
        greps.append(f"--grep={ere_escape(term)}")
    args.extend(greps)
    if len(greps) > 1:
        args.append("--all-match")
    if since:
        args.append(f"--since={since}")
    if until:
        args.append(f"--until={until} 23:59:59")
    args += [f"--skip={max(0, min(int(skip), MAX_OFFSET))}", f"-n{int(limit) + 1}"]
    args += start
    args.append("--")
    args += git_pathspecs(paths) if paths else []
    return args


def _run_log(
    *,
    start: list[str],
    specs: list[str],
    author: str,
    committer: str,
    role_list: list[tuple[str, str]],
    since: str,
    until: str,
    merges: str,
    text: str,
    skip: int,
    limit: int,
    include_body: bool,
) -> list[dict[str, Any]]:
    """Execute one validated `git log` query and parse commit records."""
    args = build_log_args(
        start=start,
        paths=specs,
        author=author,
        committer=committer,
        roles=role_list,
        since=since,
        until=until,
        merges="" if merges == "all" else merges,
        text=text,
        skip=skip,
        limit=limit,
        include_body=include_body,
    )
    eff_timeout = remaining_request_budget(QUERY_TIMEOUT, reserve=1.0, minimum=1.0)
    try:
        proc = subprocess.run(
            ["git", "-C", str(get_repo_dir()), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=eff_timeout,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="The commit query took too long: narrow it with a path or a release.") from None
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"git unavailable: {exc}") from exc
    if proc.returncode != 0:
        raise HTTPException(status_code=400, detail=(proc.stderr.strip().splitlines() or ["git log failed"])[-1][:300])
    from webapp.backend.services.git_service import format_commit_body

    rows: list[dict[str, Any]] = []
    for rec in proc.stdout.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 6 or not _FULL_SHA.match(parts[0]):
            continue
        item: dict[str, Any] = {
            "commit_hash": parts[0],
            "author_name": parts[1],
            "author_email": parts[2],
            "author_date": int(parts[3]) if parts[3].isdigit() else 0,
            "subject": parts[4],
            "is_merge": len(parts[5].split()) > 1,
        }
        if include_body:
            raw_b = parts[6] if len(parts) > 6 else ""
            b_txt, b_trunc, b_len = format_commit_body(raw_b, subject=parts[4])
            item["body"] = b_txt
            if b_trunc:
                item["body_truncated"] = True
                item["body_bytes"] = b_len
        rows.append(item)
    return rows


def query_commits(version_name: str, *, paths: list[str] | None = None, author: str = "", committer: str = "",
                  roles: list[str] | None = None, since: str = "", until: str = "", range_: str = "",
                  release: str = "", merges: str = "", section: str = "", text: str = "",
                  page: int = 1, limit: int = 50, offset: int | None = None,
                  include_body: bool = False) -> dict[str, Any]:
    """Commits matching a structured query, newest first: the shape of GET /commits/{v}/list plus has_more."""
    limit = max(1, min(int(limit), 200))
    page = max(1, int(page))
    skip_rows = max(0, int(offset)) if offset is not None else (page - 1) * limit
    specs = validate_pathspecs(paths or [])
    if section:
        specs = specs + section_pathspecs(version_name, section)
    author = clean_text(author, "author")
    committer = clean_text(committer, "committer")
    text = clean_text(text, "text", max_len=MAX_QUERY_TEXT)
    role_list = parse_roles(roles)
    since = clean_date(since, "since")
    until = clean_date(until, "until")
    if merges not in ("", "only", "none", "all"):
        raise HTTPException(status_code=400, detail="merges must be only, none or all.")
    range_desc = ""
    if range_:
        a, sep, b = str(range_).partition("..")
        if not sep or not a or not b or not is_safe_rev(a) or not is_safe_rev(b.lstrip(".")):
            raise HTTPException(status_code=400, detail="range must be <rev>..<rev>.")
        start = [_resolve(b.lstrip("."), "range end"), f"^{_resolve(a, 'range start')}"]
        range_desc = f"{a}..{b.lstrip('.')}"
    elif release:
        from webapp.backend.services.release_service import (
            LATEST_RELEASE,
            latest_info,
            range_of,
        )
        safe_rev(release, "release")
        prev, sha = range_of(release)
        start = [sha] + ([f"^{prev}"] if prev else [])
        if release == LATEST_RELEASE:
            info = latest_info()
            range_desc = f"{info['prev'] or 'start'}..{info['branch']} (unreleased)"
        else:
            range_desc = f"{release} cycle"
    else:
        from webapp.backend.services.release_service import LATEST_RELEASE
        if not version_name or version_name == LATEST_RELEASE:
            start = _default_start_revs()
        else:
            start = [_resolve(version_name, "revision")]

    effective_since = since
    window_applied: str | None = None
    has_filter = bool(specs or author or committer or role_list or text)
    if has_filter and not since and not until and not range_ and not release and DEFAULT_PATH_WINDOW_DAYS > 0:
        tip_timestamps = [ts for ts in (_commit_timestamp(s) for s in start if not s.startswith("^")) if ts is not None]
        tip_ts = max(tip_timestamps) if tip_timestamps else None
        if tip_ts is not None and tip_ts > DEFAULT_PATH_WINDOW_DAYS * 86400:
            effective_since = _dt.datetime.fromtimestamp(
                tip_ts - DEFAULT_PATH_WINDOW_DAYS * 86400, tz=_dt.UTC
            ).strftime("%Y-%m-%d")
            window_applied = f"since:{effective_since}"
            if not range_desc:
                range_desc = f"last {DEFAULT_PATH_WINDOW_DAYS}d (since {effective_since})"

    rows = _run_log(
        start=start,
        specs=specs,
        author=author,
        committer=committer,
        role_list=role_list,
        since=effective_since,
        until=until,
        merges=merges,
        text=text,
        skip=skip_rows,
        limit=limit,
        include_body=include_body,
    )
    if not rows and not specs and window_applied and skip_rows == 0 and remaining_request_budget(QUERY_TIMEOUT, reserve=2.0, minimum=0.0) >= 5.0:
        rows = _run_log(
            start=start,
            specs=specs,
            author=author,
            committer=committer,
            role_list=role_list,
            since="",
            until=until,
            merges=merges,
            text=text,
            skip=skip_rows,
            limit=limit,
            include_body=include_body,
        )
        window_applied = None
        range_desc = ""
    if text and rows:
        rows.sort(key=lambda r: commit_text_match_rank(text, r.get("subject", ""), r.get("author_name", "")))
    has_more = len(rows) > limit
    rows = rows[:limit]
    from webapp.backend.services.commit_facts import commit_ids
    ids = commit_ids(r["commit_hash"] for r in rows)
    for r in rows:
        if r["commit_hash"] in ids:
            r["commit_id"] = ids[r["commit_hash"]]
    out: dict[str, Any] = {
        "version": version_name, "page": page, "limit": limit, "total": None, "has_more": has_more,
        "range": range_desc, "commits": rows,
    }
    if window_applied:
        out["window_applied"] = window_applied
    return out
