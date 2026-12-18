"""webapp/backend/services/git_service.py - Git Blame, Commits, Timelines & Format-Patch."""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
import urllib.parse
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from fastapi import HTTPException

from core.config import DEFAULT_COMMIT_DIFF_MAX_KB, DEFAULT_COMMIT_DIFF_MAX_LINES
from db_engine.spec import Join, NotExists, ge, gt, hash_prefix, le, lt
from webapp.backend.config import RepoScopedCache, get_backend_diff_config, get_repo_dir
from webapp.backend.database.helpers import (
    get_active_network_id,
    get_version_info,
    hash_hex,
    safe_decode,
)
from webapp.backend.database.pool import get_reader
from webapp.backend.security.git import is_safe_rev, safe_rev
from webapp.backend.security.jail import is_safe_rel_path, resolve_and_verify_repo_path
from webapp.backend.services.mailing_list_service import LORE_BASE_URL, truncate_utf8

logger = logging.getLogger(__name__)

_HEX_REF = re.compile(r"[0-9a-f]{4,40}")
# (path, blob_id) -> the only ingested commit that wrote this content at this path (dict), or False when
# m_commit_file holds zero or several such commits; never stale (commit rows are immutable)
_LAST_WRITER_CACHE: dict[tuple[str, int], Any] = RepoScopedCache(maxsize=4096)
# commit_ids of finished version ingestions
_FINISHED_CACHE: dict[int, bool] = RepoScopedCache(maxsize=4096)
# sha -> first-parent modified file count for non-merge commits (0 for merges)
_GIT_FILES_COUNT_CACHE: dict[str, int] = RepoScopedCache(maxsize=8192)
# merge sha -> resolved [GIT PULL] / pr-tracker-bot email links
_MERGE_EMAIL_CACHE: dict[str, list[dict[str, Any]]] = RepoScopedCache(maxsize=512)
# merge sha -> its members (`parents[1:] ^parents[0]`), full SHAs ordered committer_date DESC, hash ASC
# (never stale: a merge's parents never change)
_MERGE_MEMBER_ORDER_CACHE: dict[str, list[str]] = RepoScopedCache(maxsize=64)


def clear_cache() -> None:
    """Clear all in-memory Git service caches."""
    _LAST_WRITER_CACHE.clear()
    _FINISHED_CACHE.clear()
    _GIT_FILES_COUNT_CACHE.clear()
    _MERGE_EMAIL_CACHE.clear()
    _MERGE_MEMBER_ORDER_CACHE.clear()
    _cached_git_file_history.cache_clear()
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
MAX_COMMIT_PAGE = 500
# A deeper page than this is a scan, not navigation: MySQL still walks every skipped row
MAX_COMMIT_OFFSET = 1_000_000
MAX_COMMIT_DIFF_BYTES = DEFAULT_COMMIT_DIFF_MAX_KB * 1024
MAX_COMMIT_DIFF_LINES = DEFAULT_COMMIT_DIFF_MAX_LINES
MAX_DIFF_LINE_CHARS = 400
# Cap on a commit file list resolved live from Git (a merge of a long branch touches thousands)
MAX_COMMIT_FILE_ROWS = 5000
COMMIT_BODY_MAX_BYTES = 2048
MERGED_COMMITS_BODY_MAX_TOTAL_BYTES = 49152
_TRAILER_LINE_RE = re.compile(
    r"^(?:Signed-off-by|Reviewed-by|Acked-by|Tested-by|Reported-by|Suggested-by|"
    r"Co-developed-by|Cc|Fixes|Link|Message-Id|Closes|Lore|Change-Id):",
    re.IGNORECASE,
)


def format_commit_body(
    raw_body: str,
    subject: str = "",
    max_bytes: int = COMMIT_BODY_MAX_BYTES,
) -> tuple[str, bool, int]:
    """Normalize and UTF-8-bound a commit body (stripping redundant leading subject line when present)."""
    text = (raw_body or "").replace("\r\n", "\n")
    subj = (subject or "").strip()
    if subj:
        lines = text.lstrip("\n").splitlines()
        if lines and lines[0].strip() == subj:
            text = "\n".join(lines[1:])
    text = text.strip()
    if not text:
        return "", False, 0
    return truncate_utf8(text, max_bytes)


def _compact_commit_summary(raw_body: str, subject: str = "", max_bytes: int = 280) -> str:
    """First non-trailer prose paragraph of a commit message, bounded for merged_commits listings."""
    body_txt, _, _ = format_commit_body(raw_body, subject=subject, max_bytes=4096)
    if not body_txt:
        return ""
    para: list[str] = []
    for line in body_txt.splitlines():
        s = line.strip()
        if not s:
            if para:
                break
            continue
        if s == "---" or _TRAILER_LINE_RE.match(s):
            if para:
                break
            continue
        para.append(s)
    if not para:
        return ""
    summary, trunc, _ = truncate_utf8(" ".join(para), max_bytes)
    return summary + ("…" if trunc else "")


def _strip_diff_prefix(path: str, prefix: str) -> str:
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path.removeprefix(prefix)


def parse_unified_diff(text: str, max_lines: int | None = MAX_COMMIT_DIFF_LINES,
                       max_chars: int | None = MAX_DIFF_LINE_CHARS) -> list[dict[str, Any]]:
    """Parse `git diff` output into files -> hunks -> [kind, old_no, new_no, text] rows.

    kind is "+", "-" or " ". Once `max_lines` rows have been stored (when positive), later rows are only
    counted (additions/deletions stay exact) and the affected files are flagged `truncated`. Row text is
    clipped to `max_chars` characters (None keeps whole lines).
    """
    files: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    hunk: dict[str, Any] | None = None
    stored = 0
    old_no = new_no = 0
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            rest = line[len("diff --git "):]
            # Non-rename headers are "a/P b/P", so P is recoverable even when it contains spaces.
            guess = rest[2: 2 + (len(rest) - 5) // 2] if len(rest) >= 5 else rest
            cur = {"path": guess, "old_path": guess, "status": "M", "additions": 0, "deletions": 0,
                   "binary": False, "truncated": False, "hunks": []}
            files.append(cur)
            hunk = None
            continue
        if cur is None:
            continue
        if hunk is None:
            if line.startswith("new file mode"):
                cur["status"] = "A"
            elif line.startswith("deleted file mode"):
                cur["status"] = "D"
            elif line.startswith("rename from "):
                cur["old_path"], cur["status"] = line[len("rename from "):], "R"
            elif line.startswith("rename to "):
                cur["path"] = line[len("rename to "):]
            elif line.startswith("--- ") and line != "--- /dev/null":
                cur["old_path"] = _strip_diff_prefix(line[4:], "a/")
            elif line.startswith("+++ ") and line != "+++ /dev/null":
                cur["path"] = _strip_diff_prefix(line[4:], "b/")
            elif line.startswith("Binary files ") or line == "GIT binary patch":
                cur["binary"] = True
        m = _HUNK_RE.match(line) if line.startswith("@@") else None
        if m:
            old_no, new_no = int(m.group(1)), int(m.group(3))
            hunk = {"old_start": old_no, "old_count": int(m.group(2) or 1), "new_start": new_no,
                    "new_count": int(m.group(4) or 1), "heading": m.group(5), "lines": []}
            cur["hunks"].append(hunk)
            continue
        if hunk is None or not line or line[0] not in "+- ":
            continue
        kind = line[0]
        row = [kind, old_no if kind != "+" else None, new_no if kind != "-" else None, line[1:] if max_chars is None else line[1:1 + max_chars]]
        if kind == "+":
            cur["additions"] += 1
            new_no += 1
        elif kind == "-":
            cur["deletions"] += 1
            old_no += 1
        else:
            old_no += 1
            new_no += 1
        if max_lines is None or max_lines <= 0 or stored < max_lines:
            hunk["lines"].append(row)
            stored += 1
        else:
            cur["truncated"] = True
    for f in files:
        f["hunks"] = [h for h in f["hunks"] if h["lines"]] if f["truncated"] else f["hunks"]
    return files


def format_commit_hash(val: Any) -> str:
    """Format 20-byte binary commit hash into 40-character hex string."""
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray, memoryview)):
        b = bytes(val)
        if len(b) == 20:
            return b.hex()
        return safe_decode(b)
    return hash_hex(val) if isinstance(val, str) else str(val)


@lru_cache(maxsize=1024)
def _cached_git_file_history(
    rev: str, rel_path: str, limit: int, repo_dir: str = ""
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Execute git log to fetch commits for rel_path up to rev, cached in memory."""
    # rev reaches the command line before "--", where git would read "--output=..." as an option
    if not is_safe_rev(rev):
        return None, []
    args = [
        "log",
        f"-n{max(1, min(limit, 2000))}",
        "--format=%H%x00%an%x00%ae%x00%at%x00%s",
        rev,
        "--",
        rel_path,
    ]
    proc = subprocess.run(
        ["git"] + args,
        cwd=repo_dir or str(get_repo_dir()),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout=8.0,
    )
    if proc.returncode != 0:
        return None, []

    commits: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line_str = line.strip()
        if not line_str:
            continue
        parts = line_str.split("\x00")
        if len(parts) >= 5:
            chash, aname, aemail, adate_str, subj = parts[0], parts[1], parts[2], parts[3], parts[4]
            try:
                adate = int(adate_str)
                dt = datetime.fromtimestamp(adate, tz=UTC)
                adate_iso = dt.strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, OverflowError, OSError):
                adate = 0
                adate_iso = ""

            commits.append({
                "commit_hash": chash,
                "commit_hash_short": chash[:10],
                "author_name": aname,
                "author_email": aemail,
                "author_date": adate,
                "author_date_iso": adate_iso,
                "subject": subj,
            })

    last_changed = commits[0] if commits else None
    return last_changed, commits


def _commit_entry(r: dict[str, Any], *, include_body: bool = False) -> dict[str, Any]:
    """Response entry of a commit row (`list_network_commits` reads)."""
    subj = safe_decode(r["subject"])
    entry: dict[str, Any] = {
        "commit_id": r["commit_id"],
        "commit_hash": format_commit_hash(r["commit_hash"]),
        "author_date": r["author_date"],
        "subject": subj,
        "author": {
            "person_id": r["author_id"],
            "name": safe_decode(r["author_name"]),
            "email": safe_decode(r["author_email"]),
        },
        "author_name": safe_decode(r["author_name"]),
        "author_email": safe_decode(r["author_email"]),
        "files_count": int(r.get("files_count", 0)),
        **{k: r[k] for k in ("backport_count", "backport_hashes") if k in r},
    }
    if include_body:
        raw_msg = safe_decode(r.get("message") or "")
        body_txt, body_trunc, body_len = format_commit_body(raw_msg, subject=subj)
        entry["body"] = body_txt
        if body_trunc:
            entry["body_truncated"] = True
            entry["body_bytes"] = body_len
    return entry


def _is_finished_version(reader: Any, commit_id: int) -> bool:
    """True when commit_id is the head of a finished version ingestion (m_ingest_state status 2)."""
    hit = _FINISHED_CACHE.get(commit_id)
    if hit:
        return True
    ok = reader.row_exists("m_ingest_state", {"commit_id": commit_id, "status": 2})
    if ok:  # a finished version stays finished; an unfinished one is asked again
        _FINISHED_CACHE[commit_id] = True
    return ok


# Names of m_bridge_commit_person.role_type (parser/git_ast/git_types.CommitRole)
ROLE_NAMES = {
    1: "Author",
    2: "Committer",
    3: "Co-developed-by",
    4: "Signed-off-by",
    5: "Reviewed-by",
    6: "Acked-by",
    7: "Tested-by",
    8: "Reported-by",
    9: "Suggested-by",
    10: "Merged-by",
    11: "Requested-by",
    12: "Other",
}


def message_trailers(message: str) -> list[dict[str, Any]]:
    """Contributor trailers of a commit message as the database path reports them: every trailer
    `iter_trailers()` reads (all roles, name-less and bare addresses), the person normalized like the
    parser's (`identity.person_key`), one entry per (person, role) in message order."""
    from parser.git_ast.git_commit_parser import iter_trailers
    from parser.git_ast.git_types import CommitRole
    from parser.git_ast.identity import person_key
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for prefix, t_name, t_email in iter_trailers(message):
        role = int(CommitRole.from_trailer_prefix(prefix))
        name, email = person_key(t_name or t_email, t_email)
        key = (name.lower(), email.lower(), role)
        if key in seen:
            continue
        seen.add(key)
        out.append({"person_id": 0, "name": name[:128], "email": email[:128], "role_type": role, "role_name": ROLE_NAMES.get(role, "Contributor")})
    return out


def merge_contributors(trailers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One contributor per person (name, email), with all their roles in trailer order."""
    contributors_map: dict[tuple[str, str], dict[str, Any]] = {}
    for t in trailers:
        key = ((t["name"] or "").strip().lower(), (t["email"] or "").strip().lower())
        if key not in contributors_map:
            contributors_map[key] = {
                "name": t["name"],
                "email": t["email"],
                "roles": [t["role_name"]],
                "role_types": [t["role_type"]],
            }
        elif t["role_name"] not in contributors_map[key]["roles"]:
            contributors_map[key]["roles"].append(t["role_name"])
            contributors_map[key]["role_types"].append(t["role_type"])
    return list(contributors_map.values())


_EMAIL_TIER_NAMES = {
    1: "Authoritative Link / Message-ID",
    2: "Exact Patch-ID",
    3: "Blob Hash Match",
    4: "Maintainer / Bot Reference",
    5: "Metadata Match",
    6: "Pull Request Match",
    7: "PR Tracker Bot Match",
    8: "PR Head SHA Match",
    9: "PR Merge Tag Match",
}

_RELATION_TYPE_NAMES = {
    1: "patch",
    2: "cover",
    3: "sibling",
    4: "pull",
    5: "pr_tracker_bot",
}


def apply_body_caps(items: list[dict[str, Any]], raw_bodies: list[str]) -> tuple[int, bool]:
    """Attach bounded `body` text to merged-commit listing entries (`COMMIT_BODY_MAX_BYTES` each,
    `MERGED_COMMITS_BODY_MAX_TOTAL_BYTES` in all): `(bytes used, bodies truncated)`."""
    bodies_truncated = False
    used_body_bytes = 0
    for item, raw_b in zip(items, raw_bodies):
        body_txt, body_trunc, body_len = format_commit_body(raw_b, subject=item["subject"], max_bytes=COMMIT_BODY_MAX_BYTES)
        remaining = MERGED_COMMITS_BODY_MAX_TOTAL_BYTES - used_body_bytes
        if remaining <= 0:
            if body_len > 0:
                item["body_truncated"] = True
                item["body_bytes"] = body_len
                bodies_truncated = True
            else:
                item["body"] = ""
            continue
        if len(body_txt.encode("utf-8")) > remaining:
            body_txt, _, _ = truncate_utf8(body_txt, remaining)
            body_trunc = True
            bodies_truncated = True
        item["body"] = body_txt
        used_body_bytes += len(body_txt.encode("utf-8"))
        if body_trunc:
            item["body_truncated"] = True
            item["body_bytes"] = body_len
    return used_body_bytes, bodies_truncated


def commit_linked_emails(reader: Any, cid: int) -> list[dict[str, Any]]:
    """Mailing-list messages matched to an ingested commit (`m_commit_email`, every match tier)."""
    linked_emails: list[dict[str, Any]] = []
    try:
        for erow in reader.select_rows(
            "m_commit_email",
            ["message_id", "thread_id", "relation_type", "match_tier", "patch_version", "patch_idx", "patch_total"],
            {"commit_id": cid},
            order_by=["relation_type", "patch_idx"],
            as_dict=True,
        ):
            tier = int(erow["match_tier"])
            rt = int(erow["relation_type"])
            mid = safe_decode(erow["message_id"]).strip("<> ")
            linked_emails.append({
                "message_id": mid,
                "thread_id": erow["thread_id"],
                "relation_type": rt,
                "relation": _RELATION_TYPE_NAMES.get(rt, "patch"),
                "match_tier": tier,
                "match_tier_name": _EMAIL_TIER_NAMES.get(tier, "Matched"),
                "patch_version": erow["patch_version"],
                "patch_idx": erow["patch_idx"],
                "patch_total": erow["patch_total"],
                "lore_url": f"{LORE_BASE_URL}{mid}/",
            })
    except Exception as exc:  # noqa: BLE001 - optional mailing-list metadata
        logger.debug("Failed to query m_commit_email for commit %d: %s", cid, exc)
    return linked_emails


class GitService:
    """Service handling git blame, paginated commit history, and patch formatting."""

    @staticmethod
    def run_git(args: list[str], timeout: float = 12.0) -> tuple[str, str, int]:
        """Execute git CLI command synchronously with timeout guard."""
        proc = subprocess.run(
            ["git"] + args,
            cwd=str(get_repo_dir()),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=timeout,
        )
        return proc.stdout, proc.stderr, proc.returncode

    # Blame options (webapp/API.md section 4.6): follow moved lines (-M), copied lines (-C, one level),
    # ignore whitespace (-w). Following copies compares against every file of the commit: slower.
    BLAME_TIMEOUT = 12.0
    BLAME_COPY_TIMEOUT = 30.0
    BLAME_SLOW_S = 10.0

    @staticmethod
    def blame_flags(move: bool = False, copy: bool = False, ignore_ws: bool = False) -> list[str]:
        flags = []
        if move:
            flags.append("-M")
        if copy:
            flags.append("-C")
        if ignore_ws:
            flags.append("-w")
        return flags

    @staticmethod
    def parse_blame_porcelain(stdout: str) -> list[dict[str, Any]]:
        """Lines of `git blame --porcelain`: commit, author, date, subject, plus the line number in the
        blamed commit's version (`orig_line`), the path there (`source_path`, differs after -M/-C followed
        a move or copy) and the commit before it (`previous_sha`, `previous_path`; absent for root commits)."""
        commits: dict[str, dict[str, Any]] = {}
        entries: list[dict[str, Any]] = []
        info: dict[str, Any] | None = None
        sha = ""
        final_line = 1
        orig_line = 1
        for raw_line in stdout.split("\n"):
            line = raw_line.rstrip("\r")
            if not line:
                continue
            if line.startswith("\t"):
                entry = {
                    "line": final_line,
                    "orig_line": orig_line,
                    "commit_hash": sha,
                    "author_name": info.get("author", "Unknown") if info else "Unknown",
                    "author_email": info.get("author_mail", "") if info else "",
                    "date": info.get("author_time", 0) if info else 0,
                    "subject": info.get("summary", "") if info else "",
                    "source_path": info.get("filename", "") if info else "",
                }
                if info and info.get("previous_sha"):
                    entry["previous_sha"] = info["previous_sha"]
                    entry["previous_path"] = info.get("previous_path", "")
                entries.append(entry)
                info = None
                continue
            if info is None:
                # Line header: "<sha> <orig_line> <final_line> [<lines in group>]"
                parts = line.split(" ")
                if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
                    sha = parts[0]
                    orig_line = int(parts[1])
                    final_line = int(parts[2])
                    info = commits.setdefault(sha, {})
            elif line.startswith("author "):
                info["author"] = line[7:]
            elif line.startswith("author-mail "):
                info["author_mail"] = line[12:].strip("<>")
            elif line.startswith("author-time "):
                info["author_time"] = int(line[12:]) if line[12:].isdigit() else 0
            elif line.startswith("summary "):
                info["summary"] = line[8:]
            elif line.startswith("filename "):
                # Per line group, not per commit: a commit can reach the file from several paths
                info["filename"] = line[9:]
            elif line.startswith("previous "):
                prev = line[9:].split(" ", 1)
                if len(prev) == 2 and len(prev[0]) >= 7:
                    info["previous_sha"], info["previous_path"] = prev[0], prev[1]
        return entries

    def get_blame(self, version_name: str, file_path: str, *, move: bool = False, copy: bool = False,
                  ignore_ws: bool = False) -> dict[str, Any]:
        """Line-by-line `git blame` of a file at a revision: the commit, author, date and subject of each
        line, where the line was in that commit and the commit before it (\"blame before this change\")."""
        clean_file_path = urllib.parse.unquote(str(file_path).strip()).strip("/")
        target_path = resolve_and_verify_repo_path(clean_file_path)
        rel_path = str(target_path.relative_to(get_repo_dir().resolve()))

        with get_reader() as reader:
            vid, vname = get_version_info(reader, version_name)
        # An unresolved version falls back to the raw name, which git would read as an option
        rev = safe_rev(vname or str(version_name).strip(), "version")
        flags = self.blame_flags(move, copy, ignore_ws)
        timeout = self.BLAME_COPY_TIMEOUT if copy else self.BLAME_TIMEOUT
        started = time.monotonic()
        try:
            # --porcelain names each commit's author and summary once, on its first line only
            stdout, stderr, code = self.run_git(["blame", "--porcelain", *flags, rev, "--", rel_path], timeout=timeout)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="Git blame operation timed out.") from None
        if code != 0:
            raise HTTPException(status_code=404, detail=f"Git blame failed: {stderr.strip() or 'Unknown error'}")
        elapsed = time.monotonic() - started
        return {
            "version": vname or version_name,
            "vid": vid,
            "path": rel_path,
            "options": {"move": bool(move), "copy": bool(copy), "ignore_ws": bool(ignore_ws)},
            "slow": elapsed > self.BLAME_SLOW_S,
            "elapsed_ms": int(elapsed * 1000),
            "lines": self.parse_blame_porcelain(stdout),
        }

    def get_file_last_changed(self, version_name: str, file_path: str, blob_id: int | None = None) -> dict[str, Any] | None:
        """Retrieve the most recent git commit modifying file_path up to version_name.

        With the indexed blob of the file (`blob_id`), the database answers when exactly one ingested
        commit wrote this content at this path (`m_commit_file`) and that commit is an ancestor of the
        revision: content at the revision equals that write, so no later commit can have touched the path
        without another write of the same content. Rows of version head commits are ignored: databases
        ingested before 2026-11-07 hold version-diff rows there (core/API.md section 4, row 23). Otherwise
        `git log -n1`."""
        if blob_id:
            try:
                hit = self._db_last_changed(version_name, file_path, int(blob_id))
            except Exception:  # noqa: BLE001 - Git answers
                hit = None
            if hit is not None:
                return hit
        try:
            history = self.get_file_history(version_name, file_path, limit=1)
            return history.get("last_changed")
        except Exception as exc:  # noqa: BLE001 - optional metadata
            logger.debug("get_file_last_changed fallback failed for %s: %s", file_path, exc)
            return None

    @staticmethod
    def _db_last_changed(version_name: str, file_path: str, blob_id: int) -> dict[str, Any] | None:
        """The database form of get_file_last_changed() (None: ask Git)."""
        path = str(file_path).strip().strip("/")
        key = (path, blob_id)
        writer = _LAST_WRITER_CACHE.get(key)
        if writer is None:
            writer = False
            with get_reader() as reader:
                rows = reader.select_rows(
                    ("m_file_name", "fn"),
                    {"commit_id": "cf.commit_id"},
                    [
                        {"fn.fname": path, "cf.blob_id": blob_id},
                        NotExists(("m_ingest_state", "s"), {"s.commit_id": "cf.commit_id"}),
                    ],
                    joins=[Join(("m_commit_file", "cf"), {"cf.fnid": "fn.fnid"})],
                    limit=2,
                    as_dict=True,
                )
                if len(rows) == 1:
                    c = reader.select_one(
                        ("m_commit", "c"),
                        {
                            "commit_hash": "c.commit_hash",
                            "author_date": "c.author_date",
                            "subject": "c.subject",
                            "author_name": "p.name",
                            "author_email": "p.email",
                        },
                        {"c.commit_id": rows[0]["commit_id"]},
                        joins=[Join(("m_maintainer_person", "p"), {"p.person_id": "c.author_id"}, "left")],
                        as_dict=True,
                    )
                    if c:
                        chash = format_commit_hash(c["commit_hash"])
                        adate = int(c["author_date"] or 0)
                        writer = {
                            "commit_id": int(rows[0]["commit_id"]),
                            "commit_hash": chash,
                            "commit_hash_short": chash[:10],
                            "author_name": safe_decode(c["author_name"]) or "",
                            "author_email": safe_decode(c["author_email"]) or "",
                            "author_date": adate,
                            "author_date_iso": datetime.fromtimestamp(adate, tz=UTC).strftime("%Y-%m-%d %H:%M:%S") if adate else "",
                            "subject": safe_decode(c["subject"]) or "",
                            "source": "db",
                        }
            _LAST_WRITER_CACHE[key] = writer
        if not writer:
            return None
        # The writer must be in the revision's history. A finished version's commits were ingested with it or
        # before it (every non-merge commit of its range has m_commit_file rows), so a writer with a higher
        # commit_id is not its ancestor; other revisions ask Git (merge-base costs as much as git log).
        with get_reader() as reader:
            vid, _vname = get_version_info(reader, version_name)
            if not vid or vid <= 0 or writer["commit_id"] > vid or not _is_finished_version(reader, int(vid)):
                return None
        out = {k: v for k, v in writer.items() if k != "commit_id"}
        return out

    def get_file_history(
        self, version_name: str, file_path: str, limit: int = 50
    ) -> dict[str, Any]:
        """Retrieve chronological git commit history and last changed metadata for a specific file."""
        clean_file_path = urllib.parse.unquote(str(file_path).strip()).strip("/")
        target_path = resolve_and_verify_repo_path(clean_file_path)
        rel_path = str(target_path.relative_to(get_repo_dir().resolve()))

        with get_reader() as reader:
            _vid, vname = get_version_info(reader, version_name)
        rev = safe_rev(vname or str(version_name).strip(), "version")

        try:
            last_changed, commits = _cached_git_file_history(rev, rel_path, max(1, min(limit, 2000)), str(get_repo_dir()))
        except subprocess.TimeoutExpired:
            raise HTTPException(
                status_code=504,
                detail="Git history operation timed out.",
            )

        return {
            "version": str(version_name).strip(),
            "path": rel_path,
            "last_changed": last_changed,
            "commits": commits,
        }



    def format_patch(self, version_name: str, req: Any) -> dict[str, Any]:
        """Generate an RFC-2822 compliant patch string."""
        import difflib

        from webapp.backend.models import FormatPatchRequest

        if isinstance(req, dict):
            req = FormatPatchRequest(**req)

        orig_lines = req.original_content.splitlines()
        mod_lines = req.modified_content.splitlines()
        file_path = req.file_path.strip().lstrip("/")

        hunks = list(difflib.unified_diff(
            orig_lines,
            mod_lines,
            fromfile=f"a/{file_path}",
            tofile=f"b/{file_path}",
            lineterm="",
        ))
        insertions = sum(1 for ln in hunks[2:] if ln.startswith("+"))
        deletions = sum(1 for ln in hunks[2:] if ln.startswith("-"))
        diff_text = "\n".join([f"diff --git a/{file_path} b/{file_path}", *hunks]) if hunks else ""

        subj = req.commit_subject.strip()
        if not subj.startswith("[PATCH]"):
            subj = f"[PATCH] {subj}"

        timestamp = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S +0000")
        author_name = getattr(req, "author_name", "Kernel Developer")
        author_email = getattr(req, "author_email", "dev@kernel.org")
        body = (getattr(req, "commit_body", "") or "").strip() or f"Update {file_path}."
        changes = insertions + deletions
        bar = "+" * insertions + "-" * deletions
        if changes > 60:
            bar = "+" * round(60 * insertions / changes) + "-" * round(60 * deletions / changes)
        summary = ", ".join(
            part for part in (
                "1 file changed",
                f"{insertions} insertion{'s' if insertions != 1 else ''}(+)" if insertions else "",
                f"{deletions} deletion{'s' if deletions != 1 else ''}(-)" if deletions else "",
            ) if part
        )

        formatted = (
            f"From: {author_name} <{author_email}>\n"
            f"Date: {timestamp}\n"
            f"Subject: {subj}\n\n"
            f"{body}\n\n"
            f"Signed-off-by: {author_name} <{author_email}>\n"
            f"---\n"
            f" {file_path} | {changes} {bar}\n"
            f" {summary}\n\n"
            f"{diff_text}\n"
            f"--\n"
            f"2.34.1\n"
        )
        return {
            "version": version_name,
            "file_path": file_path,
            "diff": diff_text,
            "formatted_patch": formatted,
        }

    def get_commits(
        self,
        version_name: str = "",
        page: int = 1,
        limit: int = 50,
        query: str = "",
        *,
        offset: int | None = None,
        collapse_backports: bool = False,
        include_body: bool = False,
    ) -> dict[str, Any]:
        """Search the indexed commits of the request's repository (its Git network), newest first.

        `offset` (else `(page - 1) * limit`) is bound straight into SQL. `collapse_backports` folds same-subject
        stable backports of a text search into their mainline row in SQL (`list_network_commits`): the page is
        a slice of the folded list at any offset, and a folded row carries `backport_count` / `backport_hashes`."""
        # limit and the page's offset are bound straight into SQL LIMIT/OFFSET
        limit = max(1, min(int(limit), MAX_COMMIT_PAGE))
        start = (max(1, int(page)) - 1) * limit if offset is None else int(offset)
        off = max(0, min(start, MAX_COMMIT_OFFSET))
        now_ts = int(time.time())
        v_clean = (version_name or "").strip()
        with get_reader() as reader:
            if v_clean:
                vid, vname = get_version_info(reader, v_clean)
                if vid is None:
                    if is_safe_rev(v_clean) or _HEX_REF.fullmatch(v_clean.lower()):
                        _, _, rc = self.run_git(["rev-parse", "--verify", "--quiet", f"{v_clean}^{{commit}}"], timeout=5)
                        if rc == 0:
                            vname = v_clean
                        else:
                            raise HTTPException(status_code=404, detail=f"Version '{version_name}' not found.")
                    else:
                        raise HTTPException(status_code=404, detail=f"Version '{version_name}' not found.")
            else:
                vname = ""
            network_id = get_active_network_id(reader)
            if network_id is None:
                return {"version": vname, "page": page, "limit": limit, "offset": off, "total": 0, "commits": []}

            commits: list[dict[str, Any]] = []
            q_clean = query.strip()

            # Case 1: Query is a commit hash or prefix (4-40 hex characters) -> indexed binary lookup
            if q_clean and _HEX_REF.fullmatch(q_clean.lower()):
                list_kw: dict[str, Any] = {"hash_prefix": q_clean.lower(), "limit": limit, "offset": off}
                if include_body:
                    list_kw["include_body"] = True
                commits = [
                    _commit_entry(r, include_body=include_body)
                    for r in reader.list_network_commits(network_id, **list_kw)
                ]

                # If query is specified and we haven't reached the limit, search Git CLI for unparsed commits
                if len(commits) < limit:
                    known_hashes = {c["commit_hash"] for c in commits}
                    try:
                        out, _, rc = self.run_git(["rev-parse", "--verify", "--quiet", f"{q_clean}^{{commit}}"], timeout=5)
                        if rc == 0 and out.strip():
                            full_sha = out.strip()
                            if full_sha not in known_hashes:
                                fmt = "%H%x1f%an%x1f%ae%x1f%at%x1f%s%x1f%b" if include_body else "%H%x00%an%x00%ae%x00%at%x00%s"
                                sep = "\x1f" if include_body else "\x00"
                                g_out, _, g_rc = self.run_git(["log", "-1", f"--format={fmt}", full_sha], timeout=5)
                                if g_rc == 0 and g_out.strip():
                                    parts = g_out.strip().split(sep)
                                    if len(parts) >= 5:
                                        adate = int(parts[3]) if parts[3].isdigit() else 0
                                        c_item: dict[str, Any] = {
                                            "commit_id": parts[0],
                                            "commit_hash": parts[0],
                                            "author_date": adate,
                                            "subject": parts[4],
                                            "author": {"person_id": 0, "name": parts[1], "email": parts[2]},
                                            "author_name": parts[1],
                                            "author_email": parts[2],
                                            "files_count": 0,
                                        }
                                        if include_body:
                                            b_txt, b_trunc, b_len = format_commit_body(parts[5] if len(parts) > 5 else "", subject=parts[4])
                                            c_item["body"] = b_txt
                                            if b_trunc:
                                                c_item["body_truncated"] = True
                                                c_item["body_bytes"] = b_len
                                        commits.append(c_item)
                    except Exception as exc:  # noqa: BLE001 - best-effort git fallback
                        logger.debug("Git search fallback for hash %s failed: %s", q_clean, exc)

            elif q_clean:
                # Case 2: Text search by commit subject or author name
                list_kw = {"text": q_clean, "limit": limit, "offset": off, "collapse_backports": collapse_backports}
                if include_body:
                    list_kw["include_body"] = True
                commits = [
                    _commit_entry(r, include_body=include_body)
                    for r in reader.list_network_commits(network_id, **list_kw)
                ]
            else:
                # Case 3: Empty query -> latest indexed commits (primary key walk, excluding future commits)
                list_kw = {"authored_before": now_ts + 1, "limit": limit, "offset": off}
                if include_body:
                    list_kw["include_body"] = True
                commits = [
                    _commit_entry(r, include_body=include_body)
                    for r in reader.list_network_commits(network_id, **list_kw)
                ]

        self.fill_missing_files_counts(commits)
        return {
            "version": vname,
            "page": page,
            "limit": limit,
            "offset": off,
            "total": len(commits),
            "commits": commits,
        }

    @classmethod
    def fill_missing_files_counts(cls, commits: list[dict[str, Any]]) -> None:
        """Populate `files_count` from Git for non-merge commits in `commits` that have no `m_commit_file` rows yet."""
        if not commits:
            return
        to_fetch: list[str] = []
        for c in commits:
            if int(c.get("files_count") or 0) > 0 or c.get("is_merge") is True:
                continue
            sha = str(c.get("commit_hash") or "").lower()
            if not _FULL_SHA_RE.match(sha):
                continue
            cached = _GIT_FILES_COUNT_CACHE.get(sha)
            if cached is not None:
                c["files_count"] = cached
            elif sha not in to_fetch:
                to_fetch.append(sha)
        if not to_fetch:
            return
        try:
            out, _, rc = cls.run_git(
                ["-c", "core.quotePath=false", "log", "--no-walk=unsorted", "--no-merges",
                 "--format=%x1e%H", "--name-only", *to_fetch],
                timeout=8.0,
            )
            if rc != 0:
                return
        except Exception as exc:  # noqa: BLE001 - best-effort git fallback
            logger.debug("fill_missing_files_counts git fallback failed: %s", exc)
            return

        resolved: dict[str, int] = {sha: 0 for sha in to_fetch}
        for rec in out.split("\x1e"):
            lines = [ln.strip() for ln in rec.splitlines() if ln.strip()]
            if not lines:
                continue
            sha = lines[0].lower()
            if _FULL_SHA_RE.match(sha):
                resolved[sha] = len(lines) - 1
        for sha, cnt in resolved.items():
            _GIT_FILES_COUNT_CACHE[sha] = cnt
        for c in commits:
            if int(c.get("files_count") or 0) == 0:
                sha = str(c.get("commit_hash") or "").lower()
                if sha in resolved:
                    c["files_count"] = resolved[sha]

    def get_commit_linked_emails(self, commit_hash: str) -> list[dict[str, Any]]:
        """`linked_emails` of `get_commit_detail()` alone (full SHA of an ingested commit; else `[]`)."""
        clean = str(commit_hash or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", clean):
            return []
        with get_reader() as reader:
            cond: dict[str, Any] = {"commit_hash": hash_prefix(clean)}
            network_id = get_active_network_id(reader)
            if network_id is not None:
                cond["network_id"] = network_id
            row = reader.select_one("m_commit", ["commit_id"], cond, as_dict=True)
            if not row:
                return []
            return commit_linked_emails(reader, row["commit_id"])

    def get_commit_subject(self, commit_id: int | str) -> str | None:
        """Lightweight lookup of a commit's subject line without fetching parents, files, or trailers."""
        cid_str = str(commit_id or "").strip()
        if not cid_str:
            return None
        is_digits = cid_str.isascii() and cid_str.isdigit()
        if not is_digits and not _HEX_REF.fullmatch(cid_str.lower()):
            return None
        with get_reader() as reader:
            network_id = get_active_network_id(reader)
            if is_digits:
                conds: list[dict[str, Any]] = [{"commit_id": int(cid_str)}, {"commit_id": gt(0)}]
                if network_id is not None:
                    conds.append({"network_id": network_id})
                row = reader.select_one("m_commit", ["subject"], conds, as_dict=True)
            else:
                hash_cond: dict[str, Any] = {"commit_hash": hash_prefix(cid_str)}
                if network_id is not None:
                    hash_cond["network_id"] = network_id
                rows = reader.select_rows("m_commit", ["subject"], hash_cond, limit=2, as_dict=True)
                row = rows[0] if len(rows) == 1 else None
            if row and row.get("subject") is not None:
                return safe_decode(row["subject"])
        if not is_digits and (is_safe_rev(cid_str) or _HEX_REF.fullmatch(cid_str.lower())):
            out, _, rc = self.run_git(["log", "-1", "--format=%s", cid_str], timeout=5)
            if rc == 0 and out.strip():
                return out.strip()
        return None

    def get_commit_detail(self, commit_id: int | str) -> dict[str, Any]:
        """Retrieve full commit metadata, modified files, and trailers."""
        with get_reader() as reader:
            commit_cols = ["commit_id", "commit_hash", "author_id", "subject", "message", "author_date",
                           "committer_id", "committer_date"]
            _cid_str = str(commit_id).strip()
            is_digits = bool(_cid_str) and _cid_str.isascii() and _cid_str.isdigit()
            network_id = get_active_network_id(reader)
            if is_digits:
                conds: list[dict[str, Any]] = [{"commit_id": int(_cid_str)}, {"commit_id": gt(0)}]
                if network_id is not None:
                    conds.append({"network_id": network_id})
                c_row = reader.select_one(
                    "m_commit", commit_cols, conds, as_dict=True
                )
            else:
                # commit_hash is BINARY(20); anything that is not hex cannot name a commit, and
                # encoding it to latin-1 would raise on a non-latin-1 character
                if not _HEX_REF.fullmatch(_cid_str.lower()):
                    raise HTTPException(status_code=400, detail="A commit id or hash (4-40 hex digits) must be specified.")
                # Prefix (full hash included): a range over the binary hash; two matches are ambiguous
                hash_cond: dict[str, Any] = {"commit_hash": hash_prefix(_cid_str)}
                if network_id is not None:
                    hash_cond["network_id"] = network_id
                rows = reader.select_rows("m_commit", commit_cols, hash_cond, limit=2, as_dict=True)
                if len(rows) > 1:
                    raise HTTPException(status_code=400, detail=f"Commit prefix '{_cid_str}' is ambiguous; give more digits.")
                c_row = rows[0] if rows else None
            if not c_row:
                if not is_digits:
                    return self._get_git_commit_detail(_cid_str)
                raise HTTPException(status_code=404, detail=f"Commit '{commit_id}' not found.")

            cid = c_row["commit_id"]

            # Parents from the ingested DAG (a merge has several; a commit without rows is a root, or
            # its parents were not ingested: _fill_missing_commit_files then asks Git if it must)
            parents = [
                format_commit_hash(r["commit_hash"])
                for r in reader.select_rows(
                    ("m_commit_parent", "p"),
                    {"commit_hash": "c.commit_hash"},
                    {"p.commit_id": cid},
                    joins=[Join(("m_commit", "c"), {"c.commit_id": "p.parent_commit_id"})],
                    order_by=["p.parent_idx"],
                    as_dict=True,
                )
            ]

            # Author info
            p_row = reader.select_one(
                "m_maintainer_person", ["person_id", "name", "email"], {"person_id": c_row["author_id"]}, as_dict=True
            )
            author_dict = {
                "person_id": c_row["author_id"],
                "name": safe_decode(p_row["name"]) if p_row else "Unknown",
                "email": safe_decode(p_row["email"]) if p_row else "",
            }
            committer_id = c_row.get("committer_id")
            if committer_id == c_row["author_id"]:
                committer_dict = dict(author_dict)
            else:
                cp_row = reader.select_one(
                    "m_maintainer_person", ["person_id", "name", "email"], {"person_id": committer_id}, as_dict=True
                ) if committer_id else None
                committer_dict = {
                    "person_id": committer_id or 0,
                    "name": safe_decode(cp_row["name"]) if cp_row else "",
                    "email": safe_decode(cp_row["email"]) if cp_row else "",
                }

            # Modified files
            files = [
                {"change_type": safe_decode(r["change_type"]), "file": safe_decode(r["fname"])}
                for r in reader.select_rows(
                    ("m_commit_file", "cf"),
                    {"change_type": "cf.change_type", "fname": "fn.fname"},
                    {"cf.commit_id": cid},
                    joins=[Join(("m_file_name", "fn"), {"fn.fnid": "cf.fnid"})],
                    as_dict=True,
                )
            ]

            # Contributor trailers (trailers have role_type >= 3, excluding author=1 and committer=2)
            role_names = ROLE_NAMES
            raw_trailers = reader.select_rows(
                ("m_bridge_commit_person", "bp"),
                {"person_id": "p.person_id", "name": "p.name", "email": "p.email", "role_type": "bp.role_type"},
                {"bp.commit_id": cid, "bp.role_type": ge(3)},
                joins=[Join(("m_maintainer_person", "p"), {"p.person_id": "bp.person_id"})],
                order_by=["bp.priority"],
                as_dict=True,
            )
            trailers = [
                {
                    "person_id": r["person_id"],
                    "name": safe_decode(r["name"]),
                    "email": safe_decode(r["email"]),
                    "role_type": r["role_type"],
                    "role_name": role_names.get(r["role_type"], "Contributor"),
                }
                for r in raw_trailers
            ]

            contributors = merge_contributors(trailers)

            # Linked mailing list emails from m_commit_email
            linked_emails = commit_linked_emails(reader, cid)

            # LKML thread URL on the self-hosted public-inbox mirror
            subj = safe_decode(c_row["subject"])
            lore_url = linked_emails[0]["lore_url"] if linked_emails else f"{LORE_BASE_URL}?q={urllib.parse.quote_plus(subj or '')}"

            detail = {
                "commit_id": cid,
                "commit_hash": format_commit_hash(c_row["commit_hash"]),
                "subject": subj,
                "message": safe_decode(c_row["message"]),
                "author": author_dict,
                "author_name": author_dict["name"],
                "author_email": author_dict["email"],
                "author_date": c_row["author_date"],
                "committer": committer_dict,
                "committer_date": c_row.get("committer_date") or 0,
                "parents": parents,
                "files": files,
                "files_source": "db" if files else "none",
                "files_truncated": False,
                "is_merge": len(parents) > 1,
                "trailers": trailers,
                "contributors": contributors,
                "lore_url": lore_url,
                "linked_emails": linked_emails,
            }

        # `git log -p` suppresses merge diffs, so the parser stages no m_commit_file rows for a
        # merge: its first-parent delta is resolved from Git on demand, which keeps "Modified
        # Files" in agreement with the "Show changes" panel (which diffs against the first parent).
        self._fill_missing_commit_files(detail, parents)
        return detail

    def _get_git_commit_detail(self, commit_ref: str) -> dict[str, Any]:
        """Fallback to inspect an unparsed commit directly from Git repository."""
        ref = commit_ref.strip()
        if not is_safe_rev(ref) and not _HEX_REF.fullmatch(ref.lower()):
            raise HTTPException(status_code=400, detail="Invalid commit reference.")
        try:
            out, _, rc = self.run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=10)
            if rc != 0 or not out.strip():
                raise HTTPException(status_code=404, detail=f"Commit '{commit_ref}' not found.")
            sha = out.strip()
            out, _, _ = self.run_git(["rev-list", "--parents", "-n1", sha], timeout=10)
            parents = out.split()[1:]

            # author name, email, timestamp, committer name, email, timestamp, subject, body (\x00-separated)
            out, _, rc = self.run_git(
                ["log", "-1", "--format=%an%x00%ae%x00%at%x00%cn%x00%ce%x00%ct%x00%s%x00%B", sha], timeout=10
            )
            if rc != 0:
                raise HTTPException(status_code=404, detail=f"Commit '{commit_ref}' not found.")
            parts = out.split("\x00", 7)
            if len(parts) < 8:
                raise HTTPException(status_code=500, detail="Failed to parse commit details from Git.")
            author_name, author_email, author_date_str, c_name, c_email, c_date_str, subj, message = parts
            author_date = int(author_date_str) if author_date_str.strip().isdigit() else 0
            committer_date = int(c_date_str) if c_date_str.strip().isdigit() else 0
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Git inspection for commit %s failed: %s", ref, exc)
            raise HTTPException(status_code=500, detail="Failed to inspect commit in Git.") from exc

        # Contributor trailers, read as version ingestion stores them (m_bridge_commit_person)
        trailers = message_trailers(message)
        contributors = merge_contributors(trailers)

        detail = {
            "commit_id": sha,
            "commit_hash": sha,
            "subject": subj,
            "message": message,
            "author": {"person_id": 0, "name": author_name, "email": author_email},
            "author_name": author_name,
            "author_email": author_email,
            "author_date": author_date,
            "committer": {"person_id": 0, "name": c_name, "email": c_email},
            "committer_date": committer_date,
            "parents": parents,
            "files": [],
            "files_source": "none",
            "files_truncated": False,
            "is_merge": len(parents) > 1,
            "trailers": trailers,
            "contributors": contributors,
            "lore_url": f"{LORE_BASE_URL}?q={urllib.parse.quote_plus(subj or '')}",
            "linked_emails": [],
        }
        self._fill_missing_commit_files(detail, parents)
        return detail

    def _fill_missing_commit_files(self, detail: dict[str, Any], parents: list[str]) -> None:
        """Resolve a commit's first-parent file list from Git when no rows were staged for it.
        `parents` are the commit's parents from m_commit_parent (Git is asked only when there are none)."""
        if detail["files"]:
            return
        sha = detail.get("commit_hash") or ""
        if not _HEX_REF.fullmatch(sha.lower()):
            return
        try:
            if not parents:
                out, _, rc = self.run_git(["rev-list", "--parents", "-n1", sha], timeout=10)
                if rc != 0:
                    return
                parents = out.split()[1:]
                detail["is_merge"] = len(parents) > 1
            base = parents[0] if parents else _EMPTY_TREE
            out, _, rc = self.run_git(
                ["-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff",
                 "-M", "--name-status", base, sha],
                timeout=60,
            )
            if rc != 0:
                return
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("Resolving the file list of commit %s from Git failed: %s", sha, exc)
            return

        files: list[dict[str, Any]] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2 or not parts[0]:
                continue
            # Renames and copies carry a similarity score ("R100") and both paths; the new path wins
            files.append({"change_type": parts[0][0].upper(), "file": parts[-1].strip()})
            if len(files) >= MAX_COMMIT_FILE_ROWS:
                detail["files_truncated"] = True
                break
        if files:
            detail["files"] = files
            detail["files_source"] = "git"

    def resolve_merge_commit_emails(self, commit_hash: str) -> list[dict[str, Any]]:
        """Read-only deterministic lookup linking a merge commit SHA to `[GIT PULL]` / `pr-tracker-bot` emails."""
        sha = (commit_hash or "").strip().lower()
        if not _FULL_SHA_RE.fullmatch(sha):
            return []
        cached = _MERGE_EMAIL_CACHE.get(sha)
        if cached is not None:
            return [dict(item) for item in cached]

        parents: list[str] = []
        subject = ""
        try:
            with get_reader() as reader:
                net_id = get_active_network_id(reader)
                if net_id is not None:
                    row = reader.select_one(
                        "m_commit",
                        ["commit_id", "subject"],
                        {"network_id": net_id, "commit_hash": bytes.fromhex(sha)},
                        as_dict=True,
                    )
                    if row:
                        subject = safe_decode(row.get("subject"))
                        prows = reader.select_rows(
                            ("m_commit_parent", "mp"),
                            ["p.commit_hash"],
                            {"mp.commit_id": int(row["commit_id"])},
                            joins=[Join(("m_commit", "p"), {"p.commit_id": "mp.parent_commit_id"})],
                            order_by=["mp.parent_idx"],
                            as_dict=True,
                        )
                        parents = [format_commit_hash(pr["commit_hash"]) for pr in prows if pr.get("commit_hash")]
        except Exception:  # noqa: BLE001
            pass

        if len(parents) < 2 or not subject:
            try:
                out, _, rc = self.run_git(["log", "-1", "--format=%P%x00%s", sha], timeout=5)
                if rc == 0 and out.strip():
                    p_str, _, subj_git = out.strip().partition("\x00")
                    if len(parents) < 2:
                        parents = [p.strip().lower() for p in p_str.split() if p.strip()]
                    if not subject:
                        subject = subj_git
            except Exception:  # noqa: BLE001
                pass

        if len(parents) < 2:
            _MERGE_EMAIL_CACHE[sha] = []
            return []

        try:
            from parser.mailing_list.ml_patch_parser import (
                classify_mail_subject,
                extract_pr_tracker_bot_merge,
                extract_pull_request_metadata,
            )
            from webapp.backend.services.mailing_list_service import (
                mailing_list_service,
            )
            if not mailing_list_service.is_enabled():
                return []
        except Exception:  # noqa: BLE001
            return []

        def _entry(msg: dict[str, Any], *, relation_type: int, tier: int) -> dict[str, Any]:
            mid = str(msg.get("message_id") or "").strip("<> ")
            return {
                "message_id": mid,
                "thread_id": int(msg.get("tid") or 0),
                "relation_type": relation_type,
                "relation": _RELATION_TYPE_NAMES.get(relation_type, "pull"),
                "match_tier": tier,
                "match_tier_name": _EMAIL_TIER_NAMES.get(tier, "Pull Request Match"),
                "patch_version": 1,
                "patch_idx": 0,
                "patch_total": 0,
                "lore_url": f"{LORE_BASE_URL}{mid}/",
            }

        def _is_pr_root_msg(m: dict[str, Any] | None) -> bool:
            if not m or not m.get("available"):
                return False
            subj = str(m.get("subject") or "")
            if re.match(r"^\s*(?:re|aw|fwd?)\s*:", subj, re.IGNORECASE):
                return False
            return bool(m.get("is_pull") or classify_mail_subject(subj)["is_pull"])

        found: list[dict[str, Any]] = []
        archive_ok = True

        # Tier 1: pr-tracker-bot reply referencing this merge SHA
        try:
            s_res = mailing_list_service.search(query=f'f:"pr-tracker-bot@kernel.org" "{sha}"', limit=5)
            if s_res.get("available") is False:
                archive_ok = False
            for hit in (s_res.get("results") or []) if s_res.get("available") else []:
                b_mid = str(hit.get("message_id") or "").strip("<> ")
                if not b_mid:
                    continue
                b_detail = mailing_list_service.get_message(b_mid)
                if not b_detail.get("available"):
                    continue
                parsed_bot = extract_pr_tracker_bot_merge(
                    str(b_detail.get("body") or b_detail.get("raw") or ""),
                    str(b_detail.get("author") or ""),
                )
                if not parsed_bot:
                    continue
                m_sha = parsed_bot["merge_commit"].lower()
                if not (m_sha == sha or sha.startswith(m_sha) or m_sha.startswith(sha)):
                    continue
                pr_detail: dict[str, Any] | None = None
                headers = b_detail.get("headers") or {}
                cand_mids: list[str] = []
                irt = str(headers.get("in-reply-to") or "").strip("<> \t\r\n")
                if irt:
                    cand_mids.append(irt)
                for rm in reversed(b_detail.get("references") or []):
                    cm = str(rm or "").strip("<> \t\r\n")
                    if cm and cm not in cand_mids:
                        cand_mids.append(cm)
                for cm in cand_mids:
                    cand = mailing_list_service.get_message(cm)
                    if _is_pr_root_msg(cand):
                        pr_detail = cand
                        break
                if pr_detail is None and b_detail.get("tid"):
                    th = mailing_list_service.get_thread(int(b_detail["tid"]), mid_hint=b_mid, subthread=True)
                    for tm in (th.get("messages") or []):
                        if tm.get("is_pull") and not re.match(r"^\s*(?:re|aw|fwd?)\s*:", str(tm.get("subject") or ""), re.IGNORECASE):
                            cand = mailing_list_service.get_message(str(tm.get("message_id") or ""))
                            if _is_pr_root_msg(cand):
                                pr_detail = cand
                                break
                if pr_detail:
                    found.append(_entry(pr_detail, relation_type=4, tier=7))
                found.append(_entry(b_detail, relation_type=5, tier=7))
                break
        except Exception as exc:  # noqa: BLE001
            archive_ok = False
            logger.debug("Merge PR tracker bot lookup failed for %s: %s", sha[:12], exc)

        # Tier 2: Exact PR head_commit SHA matching parent 2+
        if not found and archive_ok:
            try:
                for p2 in parents[1:]:
                    s_res = mailing_list_service.search(query=f's:PULL "{p2}"', limit=10)
                    if s_res.get("available") is False:
                        archive_ok = False
                        break
                    for hit in (s_res.get("results") or []):
                        h_mid = str(hit.get("message_id") or "").strip("<> ")
                        if not h_mid:
                            continue
                        detail = mailing_list_service.get_message(h_mid)
                        if not _is_pr_root_msg(detail):
                            continue
                        pr_meta = detail.get("pull_request") or extract_pull_request_metadata(str(detail.get("body") or ""))
                        head = ((pr_meta or {}).get("head_commit") or "").lower()
                        if head and (head == p2 or p2.startswith(head) or head.startswith(p2)):
                            found.append(_entry(detail, relation_type=4, tier=8))
                            break
                    if found:
                        break
            except Exception as exc:  # noqa: BLE001
                archive_ok = False
                logger.debug("Merge PR head SHA lookup failed for %s: %s", sha[:12], exc)

        # Tier 3: Unambiguous merge tag fallback (`Merge tag '<tag>' ...`)
        if not found and archive_ok:
            m_tag = re.search(r"Merge\s+tag\s+'([^']+)'", subject or "", re.IGNORECASE)
            if m_tag:
                tag = m_tag.group(1).strip()
                try:
                    s_res = mailing_list_service.search(query=f's:PULL "{tag}"', limit=15)
                    if s_res.get("available") is False:
                        archive_ok = False
                    else:
                        tag_matches: dict[str, dict[str, Any]] = {}
                        for hit in (s_res.get("results") or []):
                            h_mid = str(hit.get("message_id") or "").strip("<> ")
                            if not h_mid or h_mid.lower() in tag_matches:
                                continue
                            detail = mailing_list_service.get_message(h_mid)
                            if not _is_pr_root_msg(detail):
                                continue
                            pr_meta = detail.get("pull_request") or extract_pull_request_metadata(str(detail.get("body") or ""))
                            pr_tag = ((pr_meta or {}).get("tag") or "").strip()
                            if pr_tag and pr_tag.lower() == tag.lower():
                                tag_matches[h_mid.lower()] = detail
                        if len(tag_matches) == 1:
                            found.append(_entry(next(iter(tag_matches.values())), relation_type=4, tier=9))
                except Exception as exc:  # noqa: BLE001
                    archive_ok = False
                    logger.debug("Merge PR tag lookup failed for %s: %s", sha[:12], exc)

        if found or archive_ok:
            _MERGE_EMAIL_CACHE[sha] = [dict(item) for item in found]
        return found

    def resolve_commit_mail(self, commit_id_or_hash: str) -> dict[str, Any]:
        """On-demand resolution of a commit against the mailing list archive."""
        detail = self.get_commit_detail(commit_id_or_hash)
        if detail.get("linked_emails"):
            return {"resolved": True, "linked_emails": detail["linked_emails"], "cached": True}

        from parser.mailing_list.ml_client import MailingListClient
        from parser.mailing_list.ml_types import (
            CommitFeatures,
            MLMatchTier,
            MLRelationType,
        )

        repo_dir = str(get_repo_dir())
        c_hash = detail["commit_hash"]
        raw_cid = detail.get("commit_id", 0)
        try:
            cid = int(raw_cid)
        except (ValueError, TypeError):
            cid = 0

        patch_id = None
        try:
            # Bounded like get_commit_diff(): a tree-import commit diffs to hundreds of MB. A truncated
            # patch would give another patch id, so none is computed for it.
            show_cmd = ["git", "-C", repo_dir, "show", "--format=", c_hash]
            with subprocess.Popen(show_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as show:
                timed_out = threading.Event()
                timer = threading.Timer(30.0, lambda: (timed_out.set(), show.kill()))
                timer.start()
                try:
                    assert show.stdout is not None
                    patch = show.stdout.read(MAX_COMMIT_DIFF_BYTES + 1)
                    if timed_out.is_set():
                        raise subprocess.TimeoutExpired(show_cmd, 30.0)
                    if len(patch) > MAX_COMMIT_DIFF_BYTES:
                        show.kill()
                        patch = b""
                    show_rc = show.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    show.kill()
                    show.wait()
                    raise
                finally:
                    timer.cancel()
                    if show.poll() is None:
                        show.kill()
            if show_rc == 0 and patch:
                p_patchid = subprocess.run(["git", "patch-id", "--stable"], input=patch, capture_output=True, check=False, timeout=30)
                if p_patchid.returncode == 0 and p_patchid.stdout:
                    parts = p_patchid.stdout.decode("ascii", errors="replace").split()
                    if parts:
                        patch_id = parts[0]
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("patch-id of %s not computed: %s", c_hash, exc)

        blob_hashes: list[str] = []
        try:
            diff_res = subprocess.run(["git", "-C", repo_dir, "diff-tree", "-r", "--no-commit-id", c_hash],
                                      capture_output=True, text=True, errors="replace", check=False, timeout=30)
            if diff_res.returncode == 0:
                for line in diff_res.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 5:
                        post_sha = parts[3]
                        if len(post_sha) == 40 and post_sha != "0" * 40:
                            blob_hashes.append(post_sha)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("diff-tree of %s not computed: %s", c_hash, exc)

        features = CommitFeatures(
            commit_id=cid,
            commit_hash=c_hash,
            subject=detail.get("subject", ""),
            author_name=detail.get("author_name", ""),
            author_email=detail.get("author_email", ""),
            author_date=int(detail.get("author_date", 0) or 0),
            commit_message=detail.get("message", ""),
            patch_id=patch_id,
            blob_hashes=blob_hashes[:10],
            parents=list(detail.get("parents") or []),
            is_merge=bool(detail.get("is_merge")),
        )

        try:
            client = MailingListClient()
            results = client.resolve_commits([features])
            ctx = results.get(c_hash)
            if not ctx:
                return {"resolved": False, "linked_emails": [], "reason": "No matching mailing list email found"}

            linked: list[dict[str, Any]] = []
            if ctx.patch_email and ctx.patch_email.mids:
                mid = ctx.patch_email.mids[0].strip("<> ")
                linked.append({
                    "message_id": mid,
                    "thread_id": ctx.patch_email.tid,
                    "relation_type": int(MLRelationType.Patch),
                    "match_tier": int(ctx.matched_tier),
                    "match_tier_name": "Live Resolved",
                    "patch_version": int(ctx.patch_version),
                    "patch_idx": int(ctx.patch_idx),
                    "patch_total": int(ctx.patch_total),
                    "lore_url": f"{LORE_BASE_URL}{mid}/",
                })
            if ctx.cover_letter and ctx.cover_letter.mids:
                c_mid = ctx.cover_letter.mids[0].strip("<> ")
                linked.append({
                    "message_id": c_mid,
                    "thread_id": ctx.cover_letter.tid,
                    "relation_type": int(MLRelationType.CoverLetter),
                    "match_tier": int(ctx.matched_tier),
                    "match_tier_name": "Live Resolved",
                    "patch_version": int(ctx.patch_version),
                    "patch_idx": 0,
                    "patch_total": int(ctx.patch_total),
                    "lore_url": f"{LORE_BASE_URL}{c_mid}/",
                })
            if ctx.pull_request and ctx.pull_request.mids:
                pr_mid = ctx.pull_request.mids[0].strip("<> ")
                pr_tier = int(ctx.matched_tier or MLMatchTier.PullRequest)
                linked.append({
                    "message_id": pr_mid,
                    "thread_id": ctx.pull_request.tid,
                    "relation_type": int(MLRelationType.PullRequest),
                    "relation": _RELATION_TYPE_NAMES[int(MLRelationType.PullRequest)],
                    "match_tier": pr_tier,
                    "match_tier_name": _EMAIL_TIER_NAMES.get(pr_tier, "Pull Request Match"),
                    "patch_version": 1,
                    "patch_idx": 0,
                    "patch_total": 0,
                    "lore_url": f"{LORE_BASE_URL}{pr_mid}/",
                })
            if getattr(ctx, "bot_reply", None) and ctx.bot_reply.mids:
                bot_mid = ctx.bot_reply.mids[0].strip("<> ")
                linked.append({
                    "message_id": bot_mid,
                    "thread_id": ctx.bot_reply.tid,
                    "relation_type": int(MLRelationType.PRTrackerBot),
                    "relation": _RELATION_TYPE_NAMES[int(MLRelationType.PRTrackerBot)],
                    "match_tier": int(MLMatchTier.PRTrackerBot),
                    "match_tier_name": _EMAIL_TIER_NAMES[int(MLMatchTier.PRTrackerBot)],
                    "patch_version": 1,
                    "patch_idx": 0,
                    "patch_total": 0,
                    "lore_url": f"{LORE_BASE_URL}{bot_mid}/",
                })
            return {"resolved": bool(linked), "linked_emails": linked, "cached": False}
        except Exception as exc:  # noqa: BLE001 - live resolve returns error dict
            logger.warning("Live resolve error for commit %s: %s", c_hash, exc)
            return {"resolved": False, "linked_emails": [], "error": str(exc)}

    def get_merged_commits(
        self,
        commit: str,
        *,
        limit: int = 50,
        offset: int = 0,
        include_body: bool = False,
    ) -> dict[str, Any]:
        """Return commits introduced by a merge commit (`^parent1 parent2...`), or an empty list for non-merges.

        Paged in `merge_member_order()` (`committer_date DESC, commit_hash ASC`); `total` counts every member."""
        ref = (commit or "").strip()
        if not is_safe_rev(ref) and not _HEX_REF.fullmatch(ref.lower()):
            raise HTTPException(status_code=400, detail="Invalid commit reference.")
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))

        sha = ref.lower() if _FULL_SHA_RE.fullmatch(ref.lower()) else ""
        parents: list[str] = []
        if sha:
            try:
                with get_reader() as reader:
                    net_id = get_active_network_id(reader)
                    if net_id is not None:
                        cid = reader.select_value(
                            "m_commit",
                            "commit_id",
                            {"network_id": net_id, "commit_hash": bytes.fromhex(sha)},
                        )
                        if cid:
                            prows = reader.select_rows(
                                ("m_commit_parent", "mp"),
                                ["p.commit_hash"],
                                {"mp.commit_id": int(cid)},
                                joins=[Join(("m_commit", "p"), {"p.commit_id": "mp.parent_commit_id"})],
                                order_by=["mp.parent_idx"],
                                as_dict=True,
                            )
                            parents = [format_commit_hash(pr["commit_hash"]) for pr in prows if pr.get("commit_hash")]
            except Exception:  # noqa: BLE001
                pass

        if not sha or len(parents) < 2:
            out, _, rc = self.run_git(["rev-list", "--parents", "-n1", ref], timeout=10)
            if rc != 0 or not out.strip():
                raise HTTPException(status_code=404, detail=f"Commit '{commit}' not found.")
            toks = [t.strip().lower() for t in out.split() if t.strip()]
            sha = toks[0]
            parents = toks[1:]

        if len(parents) < 2:
            return {
                "commit_hash": sha,
                "is_merge": False,
                "total": 0,
                "limit": limit,
                "offset": offset,
                "truncated": False,
                "commits": [],
            }

        order = self.merge_member_order(sha, parents)
        total = len(order)
        page = order[offset:offset + limit]
        items, raw_bodies = self.commit_page_details(page)
        truncated = offset + len(page) < total
        bodies_truncated = False
        used_body_bytes = 0
        if include_body:
            used_body_bytes, bodies_truncated = apply_body_caps(items, raw_bodies)
            if bodies_truncated:
                truncated = True

        payload: dict[str, Any] = {
            "commit_hash": sha,
            "is_merge": True,
            "base_parent": parents[0],
            "merged_parents": parents[1:],
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
            "commits": items,
        }
        if include_body:
            payload["body_max_bytes"] = COMMIT_BODY_MAX_BYTES
            payload["body_max_total_bytes"] = MERGED_COMMITS_BODY_MAX_TOTAL_BYTES
            payload["body_total_bytes"] = used_body_bytes
            if bodies_truncated:
                payload["bodies_truncated"] = True
        return payload

    def merge_member_order(self, sha: str, parents: list[str]) -> list[str]:
        """Members of merge `sha` (`parents[1:] ^parents[0]`, the merge itself excluded) as full SHAs ordered
        `committer_date DESC, commit_hash ASC`: the order of `ReadIntents.merge_members()`, so a page means the
        same commits whichever source answers it. Cached per merge."""
        cached = _MERGE_MEMBER_ORDER_CACHE.get(sha)
        if cached is not None:
            return cached
        if len(parents) < 2:
            return []
        out, err, rc = self.run_git(["log", "--no-color", "--format=%H %ct", *parents[1:], f"^{parents[0]}"], timeout=15)
        if rc != 0:
            raise HTTPException(status_code=400, detail=(err.strip().splitlines() or ["git log failed"])[-1][:300])
        pairs: list[tuple[int, str]] = []
        for line in out.splitlines():
            h, _, ct = line.strip().partition(" ")
            if _FULL_SHA_RE.fullmatch(h):
                pairs.append((-int(ct) if ct.strip().isdigit() else 0, h))
        pairs.sort()
        order = [h for _, h in pairs]
        _MERGE_MEMBER_ORDER_CACHE[sha] = order
        return order

    def commit_page_details(self, hashes: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
        """Merged-commit listing entries of `hashes` (full SHAs, at most a page) in the given order, and their raw
        bodies: `commit_hash, subject, author_name, author_email, author_date, committer_date, is_merge, summary`."""
        if not hashes:
            return [], []
        out, err, rc = self.run_git(
            ["log", "--no-color", "--no-walk=unsorted", "--format=%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%ct%x1f%P%x1f%s%x1f%b", *hashes],
            timeout=15,
        )
        if rc != 0:
            raise HTTPException(status_code=400, detail=(err.strip().splitlines() or ["git log failed"])[-1][:300])
        items: list[dict[str, Any]] = []
        raw_bodies: list[str] = []
        for rec in out.split("\x1e"):
            parts = rec.strip("\n").split("\x1f", 7)
            if len(parts) < 7 or not _FULL_SHA_RE.fullmatch(parts[0]):
                continue
            raw_b = parts[7] if len(parts) > 7 else ""
            raw_bodies.append(raw_b)
            items.append({
                "commit_hash": parts[0],
                "subject": parts[6],
                "author_name": parts[1],
                "author_email": parts[2],
                "author_date": int(parts[3]) if parts[3].isdigit() else 0,
                "committer_date": int(parts[4]) if parts[4].isdigit() else 0,
                "is_merge": len(parts[5].split()) > 1,
                "summary": _compact_commit_summary(raw_b, subject=parts[6]),
            })
        return items, raw_bodies

    def get_commit_diff(self, commit: str, context: int = 3, path: str | None = None) -> dict[str, Any]:
        """Structured unified diff of one commit against its first parent (root commits diff against the empty tree).

        When `path` is provided, scopes `git diff` to that validated repository-relative path.
        """
        ref = (commit or "").strip().lower()
        if not _HEX_REF.fullmatch(ref):
            raise HTTPException(status_code=400, detail="A commit hash (4-40 hex digits) must be specified.")
        norm_path: str | None = None
        if path is not None and path.strip():
            candidate = path.strip().strip("/")
            if not candidate or not is_safe_rel_path(candidate):
                raise HTTPException(status_code=400, detail="A valid relative file path must be specified.")
            norm_path = candidate
        context = max(0, min(int(context), 20))
        diff_cfg = get_backend_diff_config()
        max_bytes = diff_cfg["commit_diff_max_bytes"]
        max_lines = diff_cfg["commit_diff_max_lines"]
        try:
            out, _, rc = self.run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=10)
            if rc != 0:
                raise HTTPException(status_code=404, detail=f"Commit '{commit}' not found in Git.")
            sha = out.strip()
            out, _, _ = self.run_git(["rev-list", "--parents", "-n1", sha], timeout=10)
            parents = out.split()[1:]
            base = parents[0] if parents else _EMPTY_TREE
            # Stream stdout and stop reading at the byte cap (when > 0): a tree-import commit can diff to hundreds of MB.
            diff_cmd = ["git", "-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff", "-M", f"-U{context}", base, sha]
            if norm_path:
                diff_cmd.extend(["--", f":(literal){norm_path}"])
            with subprocess.Popen(
                diff_cmd,
                cwd=str(get_repo_dir()),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as proc:
                timed_out = threading.Event()
                timer = threading.Timer(30.0, lambda: (timed_out.set(), proc.kill()))
                timer.start()
                try:
                    assert proc.stdout is not None
                    if max_bytes > 0:
                        raw = proc.stdout.read(max_bytes + 1)
                        if timed_out.is_set():
                            raise subprocess.TimeoutExpired(diff_cmd, 30.0)
                        truncated = len(raw) > max_bytes
                        if truncated:
                            proc.kill()
                            raw = raw[: raw.rfind(b"\n", 0, max_bytes) + 1]
                    else:
                        raw = proc.stdout.read()
                        if timed_out.is_set():
                            raise subprocess.TimeoutExpired(diff_cmd, 30.0)
                        truncated = False
                    rc = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise
                finally:
                    timer.cancel()
                    if proc.poll() is None:
                        proc.kill()
        except subprocess.TimeoutExpired as e:
            raise HTTPException(status_code=504, detail="git diff timed out.") from e
        except OSError as e:
            logger.warning("git diff for commit %s failed: %s", ref, e)
            raise HTTPException(status_code=500, detail="git diff failed") from e
        if rc != 0 and not truncated:
            raise HTTPException(status_code=500, detail="git diff failed")

        files = parse_unified_diff(raw.decode("utf-8", errors="replace"), max_lines)
        return {
            "commit_hash": sha,
            "parent_hash": parents[0] if parents else None,
            "is_merge": len(parents) > 1,
            "context": context,
            "files": files,
            "additions": sum(f["additions"] for f in files),
            "deletions": sum(f["deletions"] for f in files),
            "truncated": truncated or any(f["truncated"] for f in files),
        }

    def _git_timeline_fallback(
        self, rev: str, version_label: str, limit: int, direction: str, now_ts: int, fmt_date: Any,
    ) -> dict[str, Any] | None:
        """Build a commit timeline directly from Git when the anchor revision is unparsed."""
        if not (is_safe_rev(rev) or _HEX_REF.fullmatch(rev.lower())):
            return None
        try:
            out, _, rc = self.run_git(["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], timeout=5)
            if rc != 0 or not out.strip():
                return None
            git_sha = out.strip()
            g_out, _, g_rc = self.run_git(
                ["log", f"-n{limit}", "--format=%H%x00%an%x00%ae%x00%at%x00%s", git_sha],
                timeout=10,
            )
            if g_rc != 0 or not g_out.strip():
                return None
            git_commits = []
            for line in g_out.strip().splitlines():
                parts = line.split("\x00")
                if len(parts) < 5:
                    continue
                adate = int(parts[3]) if parts[3].isdigit() else 0
                if adate > now_ts:
                    continue
                name = parts[1] or "Unknown"
                email = parts[2] or ""
                git_commits.append({
                    "commit_id": parts[0],
                    "commit_hash": parts[0],
                    "author_date": adate,
                    "author_date_iso": fmt_date(adate),
                    "subject": parts[4],
                    "author": {"person_id": 0, "name": name, "email": email},
                    "author_name": name,
                    "author_email": email,
                    "files_count": 0,
                })
            if not git_commits:
                return None
            return {
                "version": version_label,
                "direction": (direction or "past").lower().strip(),
                "has_past": len(git_commits) >= limit,
                "has_future": False,
                "next_past_cursor": None,
                "next_future_cursor": None,
                "timeline": git_commits,
            }
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            logger.debug("Failed to resolve unparsed git timeline for %s: %s", rev, e)
            return None

    def get_commit_timeline(
        self,
        version_name: str = "",
        limit: int = 100,
        direction: str = "past",
        cursor_id: int | None = None,
        granularity: str = "month",
    ) -> dict[str, Any]:
        """Retrieve commit-level chronological timeline starting from the version tag anchor (or HEAD/latest when empty), supporting past, future, and around exploration.

        `granularity` (`"year"`, `"month"`, `"week"`, `"day"`) is accepted and validated for backward compatibility;
        responses are always commit-level (`timeline: [...]`).
        """
        if str(granularity or "month").lower().strip() not in {"year", "month", "week", "day"}:
            raise HTTPException(status_code=400, detail="granularity must be one of: year, month, week, day.")
        limit = max(1, min(int(limit or 100), 250))

        def _format_date(ts: int) -> str:
            try:
                return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OverflowError, OSError):
                return ""

        now_ts = int(time.time())
        v_clean = (version_name or "").strip()

        with get_reader() as reader:
            if v_clean:
                vid, vname = get_version_info(reader, v_clean)
                if vid is None:
                    git_res = self._git_timeline_fallback(v_clean, v_clean, limit, direction, now_ts, _format_date)
                    if git_res is not None:
                        return git_res
                    vid, vname = get_version_info(reader, "v3.0")
            else:
                vid, vname = None, ""
            # Commit ids are global: every query below stays inside the repository's Git network
            network_id = get_active_network_id(reader)
            if network_id is None:
                network_id = -1

            anchor_row = None
            if vid and vid > 0:
                anchor_row = reader.select_one(
                    "m_commit",
                    ["commit_id"],
                    {"commit_id": vid, "network_id": network_id, "author_date": le(now_ts)},
                    as_dict=True,
                )

            if not anchor_row:
                if v_clean:
                    git_res = self._git_timeline_fallback(v_clean, v_clean, limit, direction, now_ts, _format_date)
                    if git_res is not None:
                        return git_res

                # Find closest commit or latest tag commit (strictly not beyond current date)
                anchor_row = reader.select_one(
                    "m_commit",
                    ["commit_id"],
                    {"commit_id": gt(0), "network_id": network_id, "author_date": le(now_ts)},
                    order_by=["-commit_id"],
                    as_dict=True,
                )

                if not anchor_row and not v_clean:
                    git_res = self._git_timeline_fallback("HEAD", "", limit, direction, now_ts, _format_date)
                    if git_res is not None:
                        return git_res

            if not anchor_row:
                return {
                    "version": vname,
                    "direction": direction,
                    "timeline": [],
                }

            anchor_id = anchor_row["commit_id"]

            raw_rows: list[dict[str, Any]] = []
            dir_mode = (direction or "past").lower().strip()

            if dir_mode == "future":
                start_id = cursor_id if cursor_id is not None else anchor_id
                raw_rows = reader.list_network_commits(
                    network_id, authored_before=now_ts + 1, id_min=start_id, newest_first=False, limit=limit
                )
            elif dir_mode == "around":
                future_limit = max(5, limit // 4)
                past_limit = max(1, limit - future_limit)
                future_rows = list(reversed(reader.list_network_commits(
                    network_id, authored_before=now_ts + 1, id_min=anchor_id, id_min_exclusive=True, newest_first=False,
                    limit=future_limit,
                )))
                past_rows = reader.list_network_commits(
                    network_id, authored_before=now_ts + 1, id_max=anchor_id, limit=past_limit
                )
                raw_rows = future_rows + past_rows
            else:  # default 'past'
                start_id = cursor_id if cursor_id is not None else anchor_id
                raw_rows = reader.list_network_commits(
                    network_id, authored_before=now_ts + 1, id_max=start_id, limit=limit
                )

            commits = []
            for r in raw_rows:
                name = safe_decode(r["author_name"]) or "Unknown"
                email = safe_decode(r["author_email"]) or ""
                commits.append({
                    "commit_id": r["commit_id"],
                    "commit_hash": format_commit_hash(r["commit_hash"]),
                    "author_date": r["author_date"],
                    "author_date_iso": _format_date(r["author_date"]),
                    "subject": safe_decode(r["subject"]),
                    "author": {
                        "person_id": r["author_id"],
                        "name": name,
                        "email": email,
                    },
                    "author_name": name,
                    "author_email": email,
                    "files_count": int(r.get("files_count", 0)),
                })

            min_id = min((c["commit_id"] for c in commits), default=anchor_id)
            max_id = max((c["commit_id"] for c in commits), default=anchor_id)

            has_past = reader.row_exists(
                "m_commit", [{"commit_id": lt(min_id)}, {"commit_id": gt(0)}, {"network_id": network_id}]
            )
            has_future = reader.row_exists(
                "m_commit", {"commit_id": gt(max_id), "network_id": network_id, "author_date": le(now_ts)}
            )

            return {
                "version": vname,
                "direction": dir_mode,
                "has_past": has_past,
                "has_future": has_future,
                "next_past_cursor": max(1, min_id - 1),
                "next_future_cursor": max_id + 1,
                "timeline": commits,
            }



def _compute_structured_diff(code_v1: str, code_v2: str) -> list[dict[str, Any]]:
    """Compute structured line-by-line diff with add/del/ctx classifications."""
    import difflib
    lines1 = code_v1.splitlines()
    lines2 = code_v2.splitlines()
    matcher = difflib.SequenceMatcher(None, lines1, lines2)
    diffs = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for line in lines1[i1:i2]:
                diffs.append({"type": "ctx", "text": line})
        elif tag == "delete":
            for line in lines1[i1:i2]:
                diffs.append({"type": "del", "text": line})
        elif tag == "insert":
            for line in lines2[j1:j2]:
                diffs.append({"type": "add", "text": line})
        elif tag == "replace":
            for line in lines1[i1:i2]:
                diffs.append({"type": "del", "text": line})
            for line in lines2[j1:j2]:
                diffs.append({"type": "add", "text": line})
    return diffs

