"""parser/mailing_list/ml_patch_parser.py - Git patch & unified diff email parser.

Parses RFC822 email text bodies into structured commit messages, diffstat,
and file hunks compatible with KernelInfo's diff rendering format.
"""
from __future__ import annotations

import re
from typing import Any

HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$")
DIFF_GIT_RE = re.compile(r"^diff --git\s+a/(.+?)\s+b/(.+)$")
TRIPLE_MINUS_RE = re.compile(r"^---\s+(?:a/(.+)|\S+)")
TRIPLE_PLUS_RE = re.compile(r"^\+\+\+\s+(?:b/(.+)|\S+)")

GIT_PULL_SUBJECT_RE = re.compile(r"\[(?:[^\]]*\bGIT\s+PULL\b|\s*PULL(?:\s|\]))", re.IGNORECASE)
PATCH_SUBJECT_RE = re.compile(r"\[[^\]]*\bpatch\b", re.IGNORECASE)
COVER_LETTER_RE = re.compile(r"\[[^\]]*\b0+/\d+[^\]]*\]")
REPLY_SUBJECT_RE = re.compile(r"^\s*(?:re|aw|fwd?)\s*:", re.IGNORECASE)

_PR_BASE_RE = re.compile(r"The following changes since commit\s+([0-9a-fA-F]{12,40})\b", re.IGNORECASE)
_PR_HEAD_RE = re.compile(r"for you to fetch changes up to\s+([0-9a-fA-F]{12,40})\b", re.IGNORECASE)
_PR_REPO_HDR_RE = re.compile(r"are available in the Git repository at:\s*\n+", re.IGNORECASE)
_PR_URL_LINE_RE = re.compile(
    r"^[ \t]*((?:git|https?|ssh)://\S+|[^@\s]+@[^:\s]+:\S+)(?:[ \t]+(\S+))?",
    re.MULTILINE,
)
_PR_BOT_URL_RE = re.compile(
    r"(https?://git\.kernel\.org/(?:[^\s/]+/c/([0-9a-fA-F]{12,40})|[^\s]+/commit/\?id=([0-9a-fA-F]{12,40})))\b",
    re.IGNORECASE,
)
_PR_BOT_TREE_RE = re.compile(r"has been merged into\s+([^\s:]+)\s*:", re.IGNORECASE)
_PR_BOT_REF_RE = re.compile(r"^>\s*\S+\s+(\S+)", re.MULTILINE)

_REVIEW_TRAILER_RE = re.compile(
    r"^[ \t]*(Reviewed-by|Acked-by|Tested-by|Reported-by|Suggested-by|Signed-off-by):\s*(?:([^<\n\r]+?)\s*)??(?:<([^>\n\r]+)>|([^\s<>@]+@[^\s<>@]+))",
    re.IGNORECASE | re.MULTILINE,
)


def extract_review_trailers(body: str) -> list[dict[str, str]]:
    """Extract review trailers (Reviewed-by, Acked-by, Tested-by, etc.) from email body."""
    mapping = {
        "reviewed-by": "Reviewed-by",
        "acked-by": "Acked-by",
        "tested-by": "Tested-by",
        "reported-by": "Reported-by",
        "suggested-by": "Suggested-by",
        "signed-off-by": "Signed-off-by",
        "co-developed-by": "Co-developed-by",
    }
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for m in _REVIEW_TRAILER_RE.finditer(body or ""):
        tag, name, angle_email, bare_email = m.groups()
        email = (angle_email or bare_email or "").strip()
        clean_name = (name or "").strip() or email
        canonical_tag = mapping.get(tag.lower(), tag.capitalize())
        key = (canonical_tag, email.lower() or clean_name.lower())
        if key not in seen:
            seen.add(key)
            out.append({
                "type": canonical_tag,
                "name": clean_name,
                "email": email,
            })
    return out


def is_reply_subject(subject: str) -> bool:
    """True when `subject` starts with a reply or forward prefix (`Re:`, `Aw:`, `Fw:`, `Fwd:`)."""
    return bool(REPLY_SUBJECT_RE.match(subject or ""))


def classify_mail_subject(subject: str) -> dict[str, bool]:
    """Classify an LKML subject consistently into is_pull, is_cover, and is_patch."""
    subj = subject or ""
    if is_reply_subject(subj):
        return {"is_pull": False, "is_cover": False, "is_patch": False}
    is_pull = bool(GIT_PULL_SUBJECT_RE.search(subj))
    is_cover = bool(COVER_LETTER_RE.search(subj))
    is_patch = (not is_pull) and bool(PATCH_SUBJECT_RE.search(subj))
    return {"is_pull": is_pull, "is_cover": is_cover, "is_patch": is_patch}


def extract_pull_request_metadata(body: str) -> dict[str, str] | None:
    """Extract structured git request-pull metadata (`url`, `tag`/`branch`, `base_commit`, `head_commit`)."""
    if not body:
        return None
    meta: dict[str, str] = {}
    m_base = _PR_BASE_RE.search(body)
    if m_base:
        meta["base_commit"] = m_base.group(1).lower()
    m_head = _PR_HEAD_RE.search(body)
    if m_head:
        meta["head_commit"] = m_head.group(1).lower()

    m_hdr = _PR_REPO_HDR_RE.search(body)
    if m_hdr:
        tail = body[m_hdr.end() : m_hdr.end() + 512]
        m_url = _PR_URL_LINE_RE.search(tail)
        if m_url:
            meta["url"] = m_url.group(1).strip()
            ref = (m_url.group(2) or "").strip()
            if ref:
                if ref.startswith("refs/tags/"):
                    meta["tag"] = ref[len("refs/tags/") :]
                elif ref.startswith("tags/"):
                    meta["tag"] = ref[len("tags/") :]
                elif ref.startswith("refs/heads/"):
                    meta["branch"] = ref[len("refs/heads/") :]
                elif ref.startswith("heads/"):
                    meta["branch"] = ref[len("heads/") :]
                else:
                    # Infer tag vs branch from signed-tag prose when explicit prefix omitted.
                    if re.search(rf"\b(?:signed\s+{re.escape(ref)}\s+tag|tag\s+['\"]?{re.escape(ref)}['\"]?)", body, re.IGNORECASE):
                        meta["tag"] = ref
                    else:
                        meta["branch"] = ref

    if not meta or ("url" not in meta and "head_commit" not in meta):
        return None
    return meta


def extract_pr_tracker_bot_merge(body: str, author: str = "") -> dict[str, str] | None:
    """Extract merge commit SHA and metadata from a pr-tracker-bot confirmation reply."""
    if not body:
        return None
    is_bot_author = "pr-tracker-bot@kernel.org" in (author or "").lower()
    is_bot_body = ("has been merged into" in body.lower()) and (
        "prtracker.html" in body.lower() or "git.kernel.org/" in body.lower()
    )
    if not (is_bot_author or is_bot_body):
        return None
    m_url = _PR_BOT_URL_RE.search(body)
    if not m_url:
        return None
    merge_sha = (m_url.group(2) or m_url.group(3) or "").lower()
    if not merge_sha:
        return None
    out: dict[str, str] = {
        "merge_commit": merge_sha,
        "merge_url": m_url.group(1),
    }
    m_tree = _PR_BOT_TREE_RE.search(body)
    if m_tree:
        out["tree"] = m_tree.group(1).strip()
    m_ref = _PR_BOT_REF_RE.search(body)
    if m_ref:
        ref = m_ref.group(1).strip()
        if ref.startswith("refs/tags/"):
            out["tag"] = ref[len("refs/tags/") :]
        elif ref.startswith("tags/"):
            out["tag"] = ref[len("tags/") :]
        elif ref.startswith("refs/heads/"):
            out["branch"] = ref[len("refs/heads/") :]
        elif ref.startswith("heads/"):
            out["branch"] = ref[len("heads/") :]
        else:
            out["ref"] = ref
    return out


def _is_combined_diff_block(lines: list[str], minus_idx: int) -> bool:
    """True when `--- a/...` at `minus_idx` belongs to a `diff --cc` / `diff --combined` conflict block."""
    for back in range(1, 5):
        j = minus_idx - back
        if j < 0:
            break
        prev = lines[j]
        if prev.startswith("diff --cc ") or prev.startswith("diff --combined "):
            return True
        if not prev.strip() or prev.startswith("diff --git "):
            break
    if minus_idx + 2 < len(lines) and lines[minus_idx + 2].startswith("@@@ "):
        return True
    return False


def parse_patch_from_body(
    body_text: str,
    *,
    is_pull: bool = False,
    is_reply: bool = False,
) -> dict[str, Any]:
    """Parse email body into text commentary and structured file diffs.

    Pull requests (`is_pull=True` or `git request-pull` blocks) never split or truncate
    on inline conflict diffs (`diff --cc`, `diff --combined`, or prose illustrations) and
    return `is_patch=False`, `is_pull=True`, and optional `pull_request` metadata.
    Reply messages (`is_reply=True`) never get classified as patch or pull-request
    submissions even when quoting diff snippets or pull-request blocks.
    """
    if not body_text:
        return {
            "is_patch": False,
            "is_pull": bool(is_pull and not is_reply),
            "body": "",
            "diff": None,
            "pull_request": None,
            "review_trailers": [],
        }

    if is_reply:
        return {
            "is_patch": False,
            "is_pull": False,
            "body": body_text,
            "commit_message": body_text,
            "commentary": "",
            "diffstat": "",
            "base_commit": None,
            "diff": None,
            "pull_request": None,
            "review_trailers": extract_review_trailers(body_text),
        }

    pull_request = extract_pull_request_metadata(body_text)
    pull_detected = bool(
        is_pull
        or (pull_request and pull_request.get("url") and (pull_request.get("head_commit") or pull_request.get("base_commit")))
    )
    if pull_detected:
        return {
            "is_patch": False,
            "is_pull": True,
            "body": body_text,
            "commit_message": body_text,
            "commentary": "",
            "diffstat": "",
            "base_commit": pull_request.get("base_commit") if pull_request else None,
            "diff": None,
            "pull_request": pull_request,
            "review_trailers": extract_review_trailers(body_text),
        }

    lines = body_text.splitlines()

    # Find the start of the first real unified diff section (ignore combined diff --cc conflict illustrations)
    diff_start_idx = -1
    for i, line in enumerate(lines):
        if line.startswith("diff --git a/"):
            diff_start_idx = i
            break
        if (
            line.startswith("--- a/")
            and i + 1 < len(lines)
            and lines[i + 1].startswith("+++ b/")
            and not _is_combined_diff_block(lines, i)
        ):
            diff_start_idx = i
            break

    if diff_start_idx == -1:
        return {
            "is_patch": False,
            "is_pull": False,
            "body": body_text,
            "commit_message": body_text,
            "commentary": "",
            "diffstat": "",
            "base_commit": None,
            "diff": None,
            "pull_request": pull_request,
            "review_trailers": extract_review_trailers(body_text),
        }

    raw_intro_lines = lines[:diff_start_idx]

    # Find the tearline '---' dividing commit message from below-tearline commentary/diffstat
    tearline_idx = -1
    for i, line in enumerate(raw_intro_lines):
        if line.strip() == "---":
            tearline_idx = i
            break

    if tearline_idx != -1:
        commit_message = "\n".join(raw_intro_lines[:tearline_idx]).strip()
        sub_lines = raw_intro_lines[tearline_idx + 1:]
        commentary_lines = []
        diffstat_lines = []
        for l in sub_lines:
            if re.search(r"\|\s*\d+\s*[+-]*$", l) or re.search(r"\d+\s+files?\s+changed", l):
                diffstat_lines.append(l)
            else:
                commentary_lines.append(l)
        commentary = "\n".join(commentary_lines).strip()
        diffstat = "\n".join(diffstat_lines).strip()
    else:
        commit_message = "\n".join(raw_intro_lines).strip()
        commentary = ""
        diffstat = ""

    # Base commit detection
    m_base = re.search(r"^base-commit:\s*([0-9a-fA-F]{12,40})", body_text, re.MULTILINE)
    base_commit = m_base.group(1).lower() if m_base else None

    intro_lines = list(raw_intro_lines)
    # Strip any trailing '---' separator line before diff
    while intro_lines and (intro_lines[-1].strip() == "---" or not intro_lines[-1].strip()):
        intro_lines.pop()
    intro_body = "\n".join(intro_lines)

    diff_lines = lines[diff_start_idx:]
    files: list[dict[str, Any]] = []
    current_file: dict[str, Any] | None = None
    current_hunk: dict[str, Any] | None = None

    old_no = 0
    new_no = 0
    total_adds = 0
    total_dels = 0

    idx = 0
    while idx < len(diff_lines):
        line = diff_lines[idx]

        # 1. New file diff header: diff --git a/path b/path
        m_git = DIFF_GIT_RE.match(line)
        if m_git:
            if current_file:
                if current_hunk:
                    current_file["hunks"].append(current_hunk)
                    current_hunk = None
                files.append(current_file)

            old_p = m_git.group(1).strip()
            new_p = m_git.group(2).strip()
            current_file = {
                "path": new_p,
                "old_path": old_p,
                "status": "M",
                "additions": 0,
                "deletions": 0,
                "binary": False,
                "hunks": [],
            }
            current_hunk = None
            idx += 1
            continue

        # Check for status indicators: new file mode, deleted file mode, rename
        if current_file:
            if line.startswith("new file mode"):
                current_file["status"] = "A"
            elif line.startswith("deleted file mode"):
                current_file["status"] = "D"
            elif line.startswith("similarity index"):
                current_file["status"] = "R"
            elif line.startswith("Binary files "):
                current_file["binary"] = True

        # Fallback file header without diff --git: --- a/path \n +++ b/path
        if line.startswith("--- a/") and idx + 1 < len(diff_lines) and diff_lines[idx + 1].startswith("+++ b/"):
            if not current_file or current_hunk is not None:
                if current_file:
                    if current_hunk:
                        current_file["hunks"].append(current_hunk)
                        current_hunk = None
                    files.append(current_file)
                old_p = line[6:].strip()
                new_p = diff_lines[idx + 1][6:].strip()
                current_file = {
                    "path": new_p,
                    "old_path": old_p,
                    "status": "M",
                    "additions": 0,
                    "deletions": 0,
                    "binary": False,
                    "hunks": [],
                }
                current_hunk = None
                idx += 2
                continue

        # 2. Hunk header: @@ -old_start,old_count +new_start,new_count @@ heading
        m_hunk = HUNK_HEADER_RE.match(line)
        if m_hunk:
            if current_file is None:
                # Synthetic file container if diff had no preceding diff --git
                current_file = {
                    "path": "patch",
                    "old_path": "patch",
                    "status": "M",
                    "additions": 0,
                    "deletions": 0,
                    "binary": False,
                    "hunks": [],
                }
            if current_hunk:
                current_file["hunks"].append(current_hunk)

            old_s = int(m_hunk.group(1))
            old_c = int(m_hunk.group(2)) if m_hunk.group(2) else 1
            new_s = int(m_hunk.group(3))
            new_c = int(m_hunk.group(4)) if m_hunk.group(4) else 1
            heading = m_hunk.group(5).strip()

            current_hunk = {
                "old_start": old_s,
                "old_count": old_c,
                "new_start": new_s,
                "new_count": new_c,
                "heading": heading,
                "lines": [],
            }
            old_no = old_s
            new_no = new_s
            old_left = old_c
            new_left = new_c
            idx += 1
            while idx < len(diff_lines) and (old_left > 0 or new_left > 0):
                h_line = diff_lines[idx]
                if h_line == "\\ No newline at end of file":
                    idx += 1
                    continue
                if h_line.startswith("+"):
                    if new_left > 0:
                        current_file["additions"] += 1
                        total_adds += 1
                        current_hunk["lines"].append(["+", None, new_no, h_line[1:]])
                        new_no += 1
                        new_left -= 1
                    else:
                        break
                elif h_line.startswith("-"):
                    if old_left > 0:
                        current_file["deletions"] += 1
                        total_dels += 1
                        current_hunk["lines"].append(["-", old_no, None, h_line[1:]])
                        old_no += 1
                        old_left -= 1
                    else:
                        break
                elif h_line.startswith(" "):
                    current_hunk["lines"].append([" ", old_no, new_no, h_line[1:]])
                    old_no += 1
                    new_no += 1
                    if old_left > 0:
                        old_left -= 1
                    if new_left > 0:
                        new_left -= 1
                elif h_line == "":
                    current_hunk["lines"].append([" ", old_no, new_no, ""])
                    old_no += 1
                    new_no += 1
                    if old_left > 0:
                        old_left -= 1
                    if new_left > 0:
                        new_left -= 1
                else:
                    break
                idx += 1

            current_file["hunks"].append(current_hunk)
            current_hunk = None
            continue

        # 3. Trailing non-hunk lines or signature
        if line == "-- " or line == "--":
            break

        idx += 1

    if current_file:
        if current_hunk:
            current_file["hunks"].append(current_hunk)
        files.append(current_file)

    if not files or all(not f.get("hunks") and not f.get("binary") and f.get("status") == "M" for f in files):
        return {
            "is_patch": False,
            "is_pull": False,
            "body": body_text,
            "commit_message": body_text,
            "commentary": "",
            "diffstat": "",
            "base_commit": base_commit,
            "diff": None,
            "pull_request": pull_request,
            "review_trailers": extract_review_trailers(body_text),
        }

    return {
        "is_patch": True,
        "is_pull": False,
        "body": intro_body,
        "commit_message": commit_message,
        "commentary": commentary,
        "diffstat": diffstat,
        "base_commit": base_commit,
        "pull_request": pull_request,
        "review_trailers": extract_review_trailers(body_text),
        "diff": {
            "files": files,
            "additions": total_adds,
            "deletions": total_dels,
        },
    }
