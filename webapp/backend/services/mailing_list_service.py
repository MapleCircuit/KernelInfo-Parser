"""webapp/backend/services/mailing_list_service.py - WebApp Mailing List & LKML Service.

Connects the web application to the public-inbox / LKML archive (via in-process
store or remote micro-daemon over SSH tunnel). Provides bounded caching, thread
hierarchies, email beautification, search querying, and graceful offline fallback.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

from core.config import get_mailing_list_config
from parser.mailing_list.ml_client import MailingListClient
from parser.mailing_list.ml_store import FUTURE_DATE_SKEW_SECONDS

logger = logging.getLogger(__name__)

LORE_BASE_URL = "https://lore.kernelinfo.org/all/"

# Subject decorations stripped when deriving the base subject shared by every
# revision of a patch series: reply prefixes and leading "[PATCH v3 2/5]" tags.
_REPLY_PREFIX_RE = re.compile(r"^\s*(?:re|aw|fw|fwd)\s*:\s*", re.IGNORECASE)
_BRACKET_TAG_RE = re.compile(r"^\s*\[[^\]]*\]\s*")

# Safety bound on how many sibling threads a version lookup will expand.
MAX_VERSION_THREADS = 8
# Threads, series and searches grow while the archive is fetched; a cached answer is reused this long.
# Messages never change and stay cached until evicted.
LIVE_CACHE_TTL = 60.0
DEFAULT_MAIL_MAX_BYTES = 32768
MAX_BATCH_MESSAGES = 50


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Truncate `text` to at most `max_bytes` UTF-8 bytes without splitting multi-byte characters."""
    raw = text.encode("utf-8")
    orig_len = len(raw)
    if max_bytes <= 0 or orig_len <= max_bytes:
        return text, False, orig_len
    cut = raw[:max_bytes].decode("utf-8", errors="ignore")
    return cut, True, orig_len


def strip_quoted_reply(text: str) -> str:
    """Strip `>`-prefixed quote blocks and leading reply attribution headers from a non-patch reply."""
    if not text:
        return ""
    lines = text.splitlines()
    n = len(lines)
    is_quote = [bool(re.match(r"^\s*>", ln)) for ln in lines]

    def _has_following_quote(start_idx: int) -> bool:
        for j in range(start_idx, min(n, start_idx + 3)):
            if is_quote[j]:
                return True
            if lines[j].strip():
                return False
        return False

    drop = list(is_quote)
    i = 0
    while i < n:
        if drop[i]:
            i += 1
            continue
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue
        # Single-line attribution header: "On <date>, <author> wrote:" / "<author> writes:" / "-----Original Message-----"
        if re.match(r"^On\b.+\b(?:wrote|writes):\s*$", stripped, re.IGNORECASE):
            drop[i] = True
            i += 1
            continue
        if re.match(r"^-{3,}\s*Original Message\s*-{3,}$", stripped, re.IGNORECASE) and _has_following_quote(i + 1):
            drop[i] = True
            i += 1
            continue
        if re.search(r"\b(?:wrote|writes):\s*$", stripped, re.IGNORECASE) and _has_following_quote(i + 1):
            drop[i] = True
            i += 1
            continue
        # Two-line wrapped attribution header: "On <date>, <author>\n<email> wrote:"
        if (
            i + 1 < n
            and re.match(r"^On\b", stripped, re.IGNORECASE)
            and re.search(r"\b(?:wrote|writes):\s*$", lines[i + 1].strip(), re.IGNORECASE)
            and (_has_following_quote(i + 2) or "<" in lines[i + 1] or "@" in lines[i + 1])
        ):
            drop[i] = True
            drop[i + 1] = True
            i += 2
            continue
        i += 1

    kept: list[str] = []
    prev_blank = True
    for idx, ln in enumerate(lines):
        if drop[idx]:
            continue
        if not ln.strip():
            if not prev_blank:
                kept.append("")
            prev_blank = True
        else:
            kept.append(ln)
            prev_blank = False
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def truncate_diff_value(diff_val: Any, max_bytes: int) -> tuple[Any, bool, int]:
    """Cap a diff string or structured diff dict to at most `max_bytes` UTF-8 bytes."""
    if diff_val is None:
        return None, False, 0
    if isinstance(diff_val, str):
        return truncate_utf8(diff_val, max_bytes)
    if isinstance(diff_val, dict):
        encoded = json.dumps(diff_val, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        orig_len = len(encoded)
        if max_bytes <= 0 or orig_len <= max_bytes:
            return diff_val, False, orig_len
        files = diff_val.get("files")
        if isinstance(files, list):
            kept_files: list[Any] = []
            used = 128
            for f in files:
                f_bytes = len(json.dumps(f, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
                if used + f_bytes <= max_bytes:
                    kept_files.append(f)
                    used += f_bytes
                else:
                    if isinstance(f, dict) and isinstance(f.get("hunks"), list):
                        slim_f = {k: v for k, v in f.items() if k != "hunks"}
                        slim_f["hunks"] = []
                        slim_f["truncated"] = True
                        kept_files.append(slim_f)
                    break
            return {**diff_val, "files": kept_files, "truncated": True}, True, orig_len
        return {"truncated": True, "diff_bytes": orig_len}, True, orig_len
    return diff_val, False, 0


def _lore_search_url(query: str) -> str:
    return f"{LORE_BASE_URL}?q={urllib.parse.quote_plus(query)}" if query else LORE_BASE_URL


def normalize_series_subject(subject: str) -> str:
    """Base subject of a series: reply prefixes and bracketed patch tags removed."""
    text = str(subject or "")
    while True:
        stripped = _BRACKET_TAG_RE.sub("", _REPLY_PREFIX_RE.sub("", text, count=1), count=1)
        if stripped == text:
            break
        text = stripped
    return re.sub(r"\s+", " ", text).strip()


def _dedupe_search_results(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep the first hit of each article (`num`, else `message_id`) in a search page."""
    results = payload.get("results")
    if not isinstance(results, list):
        return payload
    seen: set[Any] = set()
    unique: list[Any] = []
    for row in results:
        if isinstance(row, dict):
            keys = [k for k in (("num", row.get("num")), ("mid", row.get("message_id"))) if k[1]]
            if any(k in seen for k in keys):
                continue
            seen.update(keys)
        unique.append(row)
    if len(unique) == len(results):
        return payload
    return {**payload, "results": unique}


def _drop_future_dated(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove results whose Date: header lies in the future from a browse listing.

    The archive store already excludes them from the empty-query listing; this guards
    the same invariant when the page comes from a micro-daemon that predates it, so
    `total` is lowered by what the page dropped rather than recomputed.
    """
    rows = list(payload.get("results") or [])
    horizon = int(time.time()) + FUTURE_DATE_SKEW_SECONDS
    kept = [r for r in rows if int(r.get("timestamp") or 0) <= horizon]
    dropped = len(rows) - len(kept)
    if not dropped:
        return payload
    payload["results"] = kept
    payload["total"] = max(len(kept), int(payload.get("total") or 0) - dropped)
    return payload


def _is_series_message(msg: dict[str, Any]) -> bool:
    """True when the message is itself a patch, cover letter or pull request (never a `Re:` reply)."""
    if _REPLY_PREFIX_RE.match(str(msg.get("subject") or "")):
        return False
    return bool(msg.get("is_patch") or msg.get("is_cover") or msg.get("is_pull"))


def _subject_matches_series(subject: str, base_subject: str) -> bool:
    """True when a subject belongs to the series identified by base_subject.

    A revision's cover letter (or its single patch) normalizes straight to the base
    subject; the individual patches of a series instead extend it ("<base>: part a"),
    which is only accepted for a base subject long enough to be distinctive.
    """
    if not base_subject:
        return False
    candidate = normalize_series_subject(subject)
    if candidate == base_subject:
        return True
    return len(base_subject) >= 16 and candidate.startswith(base_subject)


class MailingListService:
    """Service providing LKML email and thread access for the WebApp."""

    def __init__(
        self,
        max_email_cache: int = 512,
        max_thread_cache: int = 128,
        max_search_cache: int = 64,
    ) -> None:
        self._client: MailingListClient | None = None
        self._client_init_error = ""
        self._lock = threading.Lock()

        self._max_email_cache = max_email_cache
        self._max_thread_cache = max_thread_cache
        self._max_search_cache = max_search_cache

        self._email_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._mid_tid_cache: OrderedDict[str, int] = OrderedDict()
        # (stored at, answer): see LIVE_CACHE_TTL
        self._thread_cache: OrderedDict[int, tuple[float, dict[str, Any]]] = OrderedDict()
        self._search_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._version_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def is_enabled(self) -> bool:
        """True when the mailing list subsystem is enabled in configuration."""
        return bool(get_mailing_list_config().get("enabled", True))

    def _get_client(self) -> MailingListClient | None:
        """Lazily initialize client connection to in-process store or daemon."""
        with self._lock:
            if self._client is not None:
                return self._client

            cfg = get_mailing_list_config()
            if not cfg.get("enabled", True):
                self._client_init_error = "Mailing list subsystem is disabled in configuration."
                return None

            try:
                self._client = MailingListClient()
                self._client_init_error = ""
                return self._client
            except Exception as exc:  # noqa: BLE001
                self._client_init_error = str(exc)
                logger.warning("Could not initialize MailingListClient: %s", exc)
                return None

    def get_status(self) -> dict[str, Any]:
        """Check status and reachability of the mailing list daemon/archive."""
        cfg = get_mailing_list_config()
        enabled = bool(cfg.get("enabled", True))
        if not enabled:
            return {
                "enabled": False,
                "available": False,
                "reason": "Disabled in configuration",
                "lore_url": LORE_BASE_URL,
            }

        client = self._get_client()
        if client is None:
            return {
                "enabled": True,
                "available": False,
                "reason": self._client_init_error or "Mailing list archive unavailable",
                "lore_url": LORE_BASE_URL,
            }

        is_healthy = False
        integrity: dict[str, Any] | None = None
        reason: str | None = None
        try:
            if client._in_process_resolver is not None:
                store = getattr(client._in_process_resolver, "store", None)
                if store is not None and hasattr(store, "check_integrity"):
                    integrity = store.check_integrity(full=False)
                    is_healthy = bool(integrity.get("ok", True))
                    if not is_healthy:
                        reason = "Mailing list archive integrity check failed"
                else:
                    is_healthy = True
            else:
                is_healthy = bool(client._check_health(timeout=1.5))
                if is_healthy and hasattr(client, "_probe_health"):
                    probe = client._probe_health(timeout=1.5)
                    if isinstance(probe, dict) and isinstance(probe.get("integrity"), dict):
                        integrity = probe["integrity"]
                        if not integrity.get("ok", True):
                            is_healthy = False
                            reason = "Mailing list archive integrity check failed"
                elif not is_healthy:
                    reason = "Mailing list daemon not responding on port"
        except Exception as exc:  # noqa: BLE001
            logger.debug("MailingListClient health check failed: %s", exc)
            is_healthy = False
            reason = str(exc)

        status_payload: dict[str, Any] = {
            "enabled": True,
            "available": is_healthy,
            "port": client._effective_port,
            "lore_url": LORE_BASE_URL,
            "reason": None if is_healthy else (reason or "Mailing list daemon not responding on port"),
        }
        if integrity is not None:
            status_payload["integrity"] = integrity
            if not integrity.get("ok", True):
                status_payload["degraded"] = True
        return status_payload

    def get_message(self, mid_or_num: str | int) -> dict[str, Any]:
        """Fetch full email detail by message-ID or sequential article number."""
        key = urllib.parse.unquote(str(mid_or_num)).strip("<> ")
        if not key:
            return {
                "available": False,
                "error": "Missing message identifier",
                "lore_url": LORE_BASE_URL,
            }

        with self._lock:
            if key in self._email_cache:
                cached = self._email_cache[key]
                if cached.get("available") and not cached.get("error"):
                    self._email_cache.move_to_end(key)
                    return cached

        client = self._get_client()
        if client is None:
            return {
                "available": False,
                "message_id": key,
                "error": self._client_init_error or "Mailing list archive unavailable",
                "lore_url": f"{LORE_BASE_URL}{key}/",
            }

        try:
            detail = client.get_email_detail(key)
            if not detail and " " in key:
                alt_key = key.replace(" ", "+")
                detail = client.get_email_detail(alt_key)
                if detail:
                    key = alt_key

            if not detail:
                return {
                    "available": False,
                    "message_id": key,
                    "error": f"Email '{key}' not found in public-inbox archive",
                    "lore_url": f"{LORE_BASE_URL}{key}/",
                }

            result: dict[str, Any] = {
                "available": True,
                "lore_url": f"{LORE_BASE_URL}{key}/",
                **detail,
            }

            with self._lock:
                self._email_cache[key] = result
                if len(self._email_cache) > self._max_email_cache:
                    self._email_cache.popitem(last=False)
                if result.get("tid"):
                    self._mid_tid_cache[key] = int(result["tid"])
                    while len(self._mid_tid_cache) > self._max_email_cache * 2:
                        self._mid_tid_cache.popitem(last=False)

            return result
        except Exception as exc:  # noqa: BLE001
            logger.debug("Error retrieving email %s: %s", key, exc)
            return {
                "available": False,
                "message_id": key,
                "error": str(exc),
                "lore_url": f"{LORE_BASE_URL}{key}/",
            }

    def get_messages_batch(
        self,
        targets: Sequence[str | int],
        *,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Fetch multiple emails by Message-ID or article number in one batched lookup."""
        clean_keys: list[str] = []
        seen: set[str] = set()
        for item in targets:
            key = urllib.parse.unquote(str(item)).strip("<> ")
            if key and key not in seen:
                seen.add(key)
                clean_keys.append(key)
                if len(clean_keys) >= MAX_BATCH_MESSAGES:
                    break
        if not clean_keys:
            return {
                "available": False,
                "error": "Provide at least one message identifier",
                "lore_url": LORE_BASE_URL,
                "total": 0,
                "requested": 0,
                "missing": [],
                "messages": [],
            }

        cached_hits: dict[str, dict[str, Any]] = {}
        misses: list[str] = []
        with self._lock:
            for key in clean_keys:
                cached = self._email_cache.get(key)
                if cached is not None and cached.get("available") and not cached.get("error"):
                    self._email_cache.move_to_end(key)
                    cached_hits[key] = cached
                else:
                    misses.append(key)

        fetched: dict[str, dict[str, Any]] = {}
        if misses:
            client = self._get_client()
            if client is None:
                return {
                    "available": False,
                    "error": self._client_init_error or "Mailing list archive unavailable",
                    "lore_url": LORE_BASE_URL,
                    "total": 0,
                    "requested": len(clean_keys),
                    "missing": clean_keys,
                    "messages": [],
                }
            batch_fn = getattr(client, "get_email_details_batch", None)
            batch_res: Any = None
            if callable(batch_fn):
                try:
                    batch_res = batch_fn(misses)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Batch mail fetch failed: %s", exc)
                    return {
                        "available": False,
                        "error": str(exc),
                        "lore_url": LORE_BASE_URL,
                        "total": 0,
                        "requested": len(clean_keys),
                        "missing": clean_keys,
                        "messages": [],
                    }
            if isinstance(batch_res, dict):
                for key in misses:
                    detail = batch_res.get(key)
                    if not detail and " " in key:
                        alt = key.replace(" ", "+")
                        detail = batch_res.get(alt) or client.get_email_detail(alt)
                    if isinstance(detail, dict):
                        rec = {"available": True, "lore_url": f"{LORE_BASE_URL}{key}/", **detail}
                        fetched[key] = rec
            else:
                for key in misses:
                    rec = self.get_message(key)
                    if rec.get("available"):
                        fetched[key] = rec

            if fetched:
                with self._lock:
                    for key, rec in fetched.items():
                        self._email_cache[key] = rec
                        if len(self._email_cache) > self._max_email_cache:
                            self._email_cache.popitem(last=False)
                        if rec.get("tid"):
                            self._mid_tid_cache[key] = int(rec["tid"])

        messages: list[dict[str, Any]] = []
        missing: list[str] = []
        for key in clean_keys:
            rec = cached_hits.get(key) or fetched.get(key)
            if rec is None:
                missing.append(key)
                continue
            item_out = dict(rec)
            if max_bytes is not None and max_bytes > 0:
                if isinstance(item_out.get("body"), str):
                    body_txt, body_trunc, body_len = truncate_utf8(item_out["body"], max_bytes)
                    item_out["body"] = body_txt
                    if body_trunc:
                        item_out["body_truncated"] = True
                        item_out["body_bytes"] = body_len
                if item_out.get("diff") is not None:
                    diff_val, diff_trunc, diff_len = truncate_diff_value(item_out["diff"], max_bytes)
                    item_out["diff"] = diff_val
                    if diff_trunc:
                        item_out["diff_truncated"] = True
                        item_out["diff_bytes"] = diff_len
            messages.append(item_out)

        return {
            "available": True,
            "lore_url": LORE_BASE_URL,
            "requested": len(clean_keys),
            "total": len(messages),
            "missing": missing,
            "messages": messages,
        }

    def enrich_thread_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        include_body: bool = False,
        include_diff: bool = False,
        max_bytes: int = DEFAULT_MAIL_MAX_BYTES,
        strip_quotes: bool = False,
        max_total_bytes: int | None = None,
        budget_info: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Attach batched `body` and/or `diff` fields (capped to `max_bytes` per message and optional `max_total_bytes`)."""
        if (not include_body and not include_diff) or not messages:
            if budget_info is not None:
                budget_info["truncated"] = False
                budget_info["truncated_count"] = 0
                budget_info["total_bytes"] = 0
            return messages
        targets: list[str] = []
        msg_keys: list[str] = []
        for m in messages:
            key = str(m.get("message_id") or m.get("mid") or m.get("num") or "").strip("<> ")
            msg_keys.append(key)
            if key:
                targets.append(key)
        if not targets:
            if budget_info is not None:
                budget_info["truncated"] = False
                budget_info["truncated_count"] = 0
                budget_info["total_bytes"] = 0
            return messages

        by_key: dict[str, dict[str, Any]] = {}
        for i in range(0, len(targets), MAX_BATCH_MESSAGES):
            chunk = targets[i : i + MAX_BATCH_MESSAGES]
            batch = self.get_messages_batch(chunk)
            if not batch.get("available"):
                continue
            for detail in batch.get("messages") or []:
                for k in (detail.get("message_id"), str(detail.get("num") or "")):
                    ck = str(k or "").strip("<> ")
                    if ck:
                        by_key.setdefault(ck, detail)
                for mid_alias in detail.get("mids") or ():
                    ck = str(mid_alias or "").strip("<> ")
                    if ck:
                        by_key.setdefault(ck, detail)

        enriched: list[dict[str, Any]] = []
        cap = max(256, int(max_bytes or DEFAULT_MAIL_MAX_BYTES))
        total_cap = int(max_total_bytes) if max_total_bytes is not None and int(max_total_bytes) > 0 else None
        used_bytes = 0
        budget_truncated = False
        budget_truncated_count = 0

        for m, key in zip(messages, msg_keys):
            out_m = dict(m)
            msg_budget_trunc = False
            detail = by_key.get(key)
            if detail is None and m.get("num") is not None:
                detail = by_key.get(str(m["num"]))
            if detail is not None:
                if detail.get("is_pull") is not None:
                    out_m["is_pull"] = bool(detail["is_pull"])
                if detail.get("is_patch") is not None:
                    out_m["is_patch"] = bool(detail["is_patch"]) and not bool(out_m.get("is_pull"))
                if detail.get("is_cover") is not None:
                    out_m["is_cover"] = bool(detail["is_cover"])
                is_non_patch_reply = not bool(out_m.get("is_patch")) and not bool(out_m.get("is_cover"))

                if include_body:
                    raw_body = str(detail.get("body") or "")
                    if strip_quotes and is_non_patch_reply:
                        raw_body = strip_quoted_reply(raw_body)
                    if total_cap is not None:
                        remaining = total_cap - used_bytes
                        orig_body_len = len(raw_body.encode("utf-8"))
                        if remaining <= 0:
                            if orig_body_len > 0:
                                out_m["body_truncated"] = True
                                out_m["body_bytes"] = orig_body_len
                                budget_truncated = True
                                msg_budget_trunc = True
                        else:
                            body_txt, body_trunc, body_len = truncate_utf8(raw_body, min(cap, remaining))
                            out_m["body"] = body_txt
                            used_bytes += len(body_txt.encode("utf-8"))
                            if body_trunc:
                                out_m["body_truncated"] = True
                                out_m["body_bytes"] = body_len
                                if body_len > remaining:
                                    budget_truncated = True
                                    msg_budget_trunc = True
                    else:
                        body_txt, body_trunc, body_len = truncate_utf8(raw_body, cap)
                        out_m["body"] = body_txt
                        used_bytes += len(body_txt.encode("utf-8"))
                        if body_trunc:
                            out_m["body_truncated"] = True
                            out_m["body_bytes"] = body_len
                    for extra_k in ("commentary", "diffstat", "trailers", "pull_request"):
                        if detail.get(extra_k):
                            out_m[extra_k] = detail[extra_k]
                elif detail.get("pull_request"):
                    out_m["pull_request"] = detail["pull_request"]

                if include_diff:
                    raw_diff = detail.get("diff")
                    if raw_diff is None:
                        if total_cap is None or (total_cap - used_bytes) > 0:
                            out_m["diff"] = None
                    elif total_cap is not None:
                        remaining = total_cap - used_bytes
                        _, _, orig_diff_len = truncate_diff_value(raw_diff, 0)
                        if remaining <= 0:
                            if orig_diff_len > 0:
                                out_m["diff_truncated"] = True
                                out_m["diff_bytes"] = orig_diff_len
                                budget_truncated = True
                                msg_budget_trunc = True
                        else:
                            diff_val, diff_trunc, diff_len = truncate_diff_value(raw_diff, min(cap, remaining))
                            written_len = (
                                len(diff_val.encode("utf-8"))
                                if isinstance(diff_val, str)
                                else len(json.dumps(diff_val, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
                            )
                            if written_len > remaining:
                                out_m["diff_truncated"] = True
                                out_m["diff_bytes"] = diff_len
                                budget_truncated = True
                                msg_budget_trunc = True
                            else:
                                out_m["diff"] = diff_val
                                used_bytes += written_len
                                if diff_trunc:
                                    out_m["diff_truncated"] = True
                                    out_m["diff_bytes"] = diff_len
                                    if diff_len > remaining:
                                        budget_truncated = True
                                        msg_budget_trunc = True
                    else:
                        diff_val, diff_trunc, diff_len = truncate_diff_value(raw_diff, cap)
                        out_m["diff"] = diff_val
                        if diff_trunc:
                            out_m["diff_truncated"] = True
                            out_m["diff_bytes"] = diff_len
            if msg_budget_trunc:
                budget_truncated_count += 1
            enriched.append(out_m)

        if budget_info is not None:
            budget_info["truncated"] = budget_truncated
            budget_info["truncated_count"] = budget_truncated_count
            budget_info["total_bytes"] = used_bytes
        return enriched

    def _live_get(self, cache: OrderedDict, key: Any) -> dict[str, Any] | None:
        """A cached thread/series/search answer younger than LIVE_CACHE_TTL (caller holds the lock)."""
        hit = cache.get(key)
        if hit is None:
            return None
        if time.monotonic() - hit[0] >= LIVE_CACHE_TTL:
            del cache[key]
            return None
        cache.move_to_end(key)
        return hit[1]

    def _live_put(self, cache: OrderedDict, key: Any, value: dict[str, Any], limit: int) -> None:
        cache[key] = (time.monotonic(), value)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)

    def _resolve_tid(self, tid: int, clean_mid: str) -> tuple[int, str]:
        """Resolve a thread ID from an explicit tid or an indexed `mid -> tid` lookup (without reading blobs)."""
        if tid > 0 or not clean_mid:
            return tid, clean_mid

        with self._lock:
            cached_tid = self._mid_tid_cache.get(clean_mid)
            if cached_tid:
                self._mid_tid_cache.move_to_end(clean_mid)
                return cached_tid, clean_mid
            cached_msg = self._email_cache.get(clean_mid)
            if cached_msg and cached_msg.get("available") and cached_msg.get("tid"):
                found_tid = int(cached_msg["tid"])
                self._mid_tid_cache[clean_mid] = found_tid
                return found_tid, clean_mid

        client = self._get_client()
        if client is not None:
            resolve_fn = getattr(client, "resolve_tid", None)
            if callable(resolve_fn):
                try:
                    resolved = resolve_fn(clean_mid)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Indexed resolve_tid failed for %s: %s", clean_mid, exc)
                    resolved = None
                if isinstance(resolved, int) and not isinstance(resolved, bool):
                    if resolved <= 0 and " " in clean_mid:
                        alt_mid = clean_mid.replace(" ", "+")
                        try:
                            alt_resolved = resolve_fn(alt_mid)
                        except Exception:  # noqa: BLE001
                            alt_resolved = 0
                        if isinstance(alt_resolved, int) and not isinstance(alt_resolved, bool) and alt_resolved > 0:
                            clean_mid = alt_mid
                            resolved = alt_resolved
                    if resolved > 0:
                        with self._lock:
                            self._mid_tid_cache[clean_mid] = resolved
                            while len(self._mid_tid_cache) > self._max_email_cache * 2:
                                self._mid_tid_cache.popitem(last=False)
                        return resolved, clean_mid
                    return 0, clean_mid

        msg = self.get_message(clean_mid)
        if (not msg.get("available") or not msg.get("tid")) and " " in clean_mid:
            clean_mid = clean_mid.replace(" ", "+")
            msg = self.get_message(clean_mid)
        if msg.get("available") and msg.get("tid"):
            tid = int(msg["tid"])
        return tid, clean_mid

    def resolve_tid(self, mid: str) -> int:
        """Public helper resolving a Message-ID or article number to its thread ID."""
        clean_mid = urllib.parse.unquote(str(mid or "")).strip("<> ")
        if not clean_mid:
            return 0
        resolved, _ = self._resolve_tid(0, clean_mid)
        return int(resolved or 0)

    @staticmethod
    def _filter_subthread_messages(
        messages: list[dict[str, Any]],
        *,
        target_sid: int,
        clean_mid: str,
    ) -> list[dict[str, Any]]:
        """Isolate a single `sid` subthread (and direct `Re:` replies to `clean_mid` when not a cover letter)."""
        mid_low = clean_mid.lower()
        target_msg = next(
            (
                m for m in messages
                if mid_low and (
                    str(m.get("message_id") or "").strip("<> ").lower() == mid_low
                    or any(str(x).strip("<> ").lower() == mid_low for x in (m.get("mids") or ()))
                    or str(m.get("num") or "") == clean_mid
                )
            ),
            None,
        )
        is_cover = bool(target_msg and target_msg.get("is_cover"))
        kept: list[dict[str, Any]] = []
        for m in messages:
            m_sid = int(m.get("sid") or 0)
            if target_sid > 0 and m_sid == target_sid:
                kept.append(m)
                continue
            if mid_low:
                m_mid = str(m.get("message_id") or "").strip("<> ").lower()
                if m_mid == mid_low or str(m.get("num") or "") == clean_mid:
                    kept.append(m)
                    continue
                if not is_cover and _REPLY_PREFIX_RE.match(str(m.get("subject") or "")):
                    refs = [str(r).strip("<> ").lower() for r in (m.get("references") or ())]
                    if mid_low in refs:
                        kept.append(m)
        return kept

    def get_thread(
        self,
        tid: int,
        mid_hint: str = "",
        *,
        sid: int = 0,
        subthread: bool = False,
    ) -> dict[str, Any]:
        """Fetch messages in a thread (or `sid` subthread) by thread ID or starting Message-ID."""
        clean_mid = urllib.parse.unquote(mid_hint).strip("<> ")
        tid, clean_mid = self._resolve_tid(tid, clean_mid)

        if tid <= 0:
            return {
                "available": False,
                "tid": 0,
                "error": "Thread identifier not found",
                "lore_url": f"{LORE_BASE_URL}{clean_mid}/" if clean_mid else LORE_BASE_URL,
                "total": 0,
                "messages": [],
            }

        cached_res = None
        with self._lock:
            cached_res = self._live_get(self._thread_cache, tid)

        if cached_res is None:
            client = self._get_client()
            if client is None:
                return {
                    "available": False,
                    "tid": tid,
                    "error": self._client_init_error or "Mailing list archive unavailable",
                    "lore_url": f"{LORE_BASE_URL}{clean_mid}/" if clean_mid else LORE_BASE_URL,
                    "total": 0,
                    "messages": [],
                }

            try:
                thread_data = client.get_thread(tid)
                if thread_data.get("error") or thread_data.get("available") is False:
                    return {
                        "available": False,
                        "degraded": True,
                        "tid": tid,
                        "error": str(thread_data.get("error") or "Thread lookup failed"),
                        "lore_url": f"{LORE_BASE_URL}t/{tid}" if tid else LORE_BASE_URL,
                        "total": 0,
                        "messages": [],
                    }
                cached_res = {
                    "available": True,
                    "lore_url": f"{LORE_BASE_URL}t/{tid}" if tid else LORE_BASE_URL,
                    **thread_data,
                }

                with self._lock:
                    self._live_put(self._thread_cache, tid, cached_res, self._max_thread_cache)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Error retrieving thread %d: %s", tid, exc)
                return {
                    "available": False,
                    "degraded": True,
                    "tid": tid,
                    "error": str(exc),
                    "lore_url": LORE_BASE_URL,
                    "total": 0,
                    "messages": [],
                }

        full_msgs = list(cached_res.get("messages") or [])
        full_total = int(cached_res.get("total") or len(full_msgs))

        target_sid = int(sid or 0)
        if not subthread and target_sid <= 0:
            return {**cached_res, "total": len(full_msgs)}

        if target_sid <= 0 and clean_mid:
            mid_low = clean_mid.lower()
            for m in full_msgs:
                m_mid = str(m.get("message_id") or "").strip("<> ").lower()
                if m_mid == mid_low or any(str(x).strip("<> ").lower() == mid_low for x in (m.get("mids") or ())) or str(m.get("num") or "") == clean_mid:
                    target_sid = int(m.get("sid") or 0)
                    break
            if target_sid <= 0:
                msg_detail = self.get_message(clean_mid)
                if msg_detail.get("available") and msg_detail.get("sid"):
                    target_sid = int(msg_detail["sid"])

        scoped_msgs = self._filter_subthread_messages(full_msgs, target_sid=target_sid, clean_mid=clean_mid)

        # If the thread was truncated or yielded no rows for target_sid, query the store directly by sid.
        if target_sid > 0 and (cached_res.get("truncated") or not scoped_msgs):
            client = self._get_client()
            if client is not None:
                try:
                    sub_data = client.get_thread(tid, sid=target_sid)
                    sub_list = list(sub_data.get("messages") or [])
                    if sub_list:
                        scoped_msgs = sub_list
                except TypeError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Direct subthread fetch failed for tid=%d sid=%d: %s", tid, target_sid, exc)

        participants = sorted({str(m["author"]) for m in scoped_msgs if m.get("author")})
        sub_subject = scoped_msgs[0].get("subject", "") if scoped_msgs else cached_res.get("subject", "")
        return {
            **cached_res,
            "subject": sub_subject,
            "participants": participants,
            "messages": scoped_msgs,
            "total": len(scoped_msgs),
            "thread_total": full_total,
            "sid": target_sid,
            "subthread": True,
            "truncated": False,
        }

    @staticmethod
    def _absorb_version_thread(
        entries: dict[int, dict[str, Any]],
        payload: dict[str, Any],
        tid: int,
    ) -> set[int]:
        """Fold one thread's messages into the per-version entries; returns the versions it holds."""
        messages = list(payload.get("messages") or [])
        if not messages:
            return set()

        # Replies whose subject carries no patch tag belong to the revision this
        # thread was opened with, which is the earliest series message in it.
        anchors = [m for m in messages if _is_series_message(m)] or messages
        earliest = min(anchors, key=lambda m: int(m.get("timestamp") or 0))
        dominant = int(earliest.get("patch_version") or 1)

        seen: set[int] = set()
        for msg in messages:
            version = int(msg.get("patch_version") or 1) if _is_series_message(msg) else dominant
            seen.add(version)
            entry = entries.setdefault(version, {
                "version": version,
                "tid": int(msg.get("tid") or tid),
                "subject": msg.get("subject", ""),
                "root_message_id": msg.get("message_id", ""),
                "cover_message_id": "",
                "author": msg.get("author", ""),
                "timestamp": 0,
                "date_iso": "",
                "total": 0,
                "patches": 0,
            })
            entry["total"] += 1
            if _is_series_message(msg):
                entry["patches"] += 1
            if msg.get("is_cover") and not entry["cover_message_id"]:
                entry["cover_message_id"] = msg.get("message_id", "")

            ts = int(msg.get("timestamp") or 0)
            if not entry["timestamp"] or (ts and ts < entry["timestamp"]):
                entry["timestamp"] = ts
                entry["date_iso"] = msg.get("date_iso", "")
                entry["author"] = msg.get("author", "")
                entry["subject"] = msg.get("subject", "")
                entry["root_message_id"] = msg.get("message_id", "")
                entry["tid"] = int(msg.get("tid") or tid)
        return seen

    def get_thread_versions(self, tid: int, mid_hint: str = "") -> dict[str, Any]:
        """List every revision (v1, v2, ...) of the patch series a thread belongs to.

        Revisions of a series are normally posted as separate threads sharing one
        base subject, so the series is reconstructed by normalizing the subject of
        the requested thread and matching it against the archive search index.
        """
        clean_mid = urllib.parse.unquote(mid_hint).strip("<> ")
        tid, clean_mid = self._resolve_tid(tid, clean_mid)

        if tid <= 0:
            return {
                "available": False,
                "tid": 0,
                "error": "Thread identifier not found",
                "base_subject": "",
                "current_version": 0,
                "versions": [],
                "lore_url": LORE_BASE_URL,
            }

        cache_key = f"{tid}:{clean_mid}"
        with self._lock:
            cached = self._live_get(self._version_cache, cache_key)
            if cached is not None:
                return cached

        thread = self.get_thread(tid)
        if not thread.get("available"):
            return {
                "available": False,
                "tid": tid,
                "error": thread.get("error") or "Thread unavailable",
                "base_subject": "",
                "current_version": 0,
                "versions": [],
                "lore_url": LORE_BASE_URL,
            }

        messages = thread.get("messages") or []
        base_subject = normalize_series_subject(
            thread.get("subject") or (messages[0].get("subject", "") if messages else "")
        )

        entries: dict[int, dict[str, Any]] = {}
        current_versions = self._absorb_version_thread(entries, thread, tid)

        # Sibling threads: other revisions of the same series, found by base subject.
        candidate_tids: list[int] = []
        if base_subject:
            for query in (f's:"{base_subject}"', base_subject):
                found = self.search(query=query, page=1, limit=100)
                rows = found.get("results") or []
                for row in rows:
                    row_tid = int(row.get("tid") or 0)
                    if row_tid <= 0 or row_tid == tid or row_tid in candidate_tids:
                        continue
                    if not _subject_matches_series(row.get("subject", ""), base_subject):
                        continue
                    candidate_tids.append(row_tid)
                    if len(candidate_tids) >= MAX_VERSION_THREADS:
                        break
                if candidate_tids:
                    break

        for other_tid in candidate_tids:
            sibling = self.get_thread(other_tid)
            if sibling.get("available"):
                self._absorb_version_thread(entries, sibling, other_tid)

        versions = sorted(entries.values(), key=lambda e: (e["version"], e["timestamp"]))
        current_version = min(current_versions) if current_versions else 0

        # A Message-ID hint pins the revision precisely, which matters for the rare
        # thread that carries messages of more than one revision.
        if clean_mid and len(current_versions) > 1:
            target = clean_mid.lower()
            for msg in messages:
                mids = [str(x).strip("<> ").lower() for x in (msg.get("mids") or [])]
                if msg.get("message_id"):
                    mids.append(str(msg["message_id"]).strip("<> ").lower())
                if target in mids and _is_series_message(msg):
                    current_version = int(msg.get("patch_version") or current_version)
                    break
        for entry in versions:
            entry["is_current"] = entry["version"] == current_version

        result: dict[str, Any] = {
            "available": True,
            "tid": tid,
            "base_subject": base_subject,
            "current_version": current_version,
            "total_versions": len(versions),
            "versions": versions,
            "lore_url": (
                f"{LORE_BASE_URL}?q={urllib.parse.quote(base_subject)}"
                if base_subject else LORE_BASE_URL
            ),
        }

        with self._lock:
            self._live_put(self._version_cache, cache_key, result, self._max_thread_cache)

        return result

    def search(
        self,
        query: str = "",
        page: int = 1,
        limit: int = 50,
        filter_type: str = "all",
        offset: int | None = None,
    ) -> dict[str, Any]:
        """Search mailing list messages by query and filter with pagination.

        `offset` (a raw result position, any value) overrides the page-derived
        `(page - 1) * limit`; the archive returns positions `[offset, offset + limit)`
        of one Message-ID-unique sequence, so any offset is a valid page start.
        """
        clean_q = (query or "").strip()
        p = max(1, page)
        lim = max(1, min(100, limit))
        offset = (p - 1) * lim if offset is None else max(0, int(offset))
        cache_key = f"{clean_q}:{offset}:{lim}:{filter_type}"

        with self._lock:
            cached = self._live_get(self._search_cache, cache_key)
            if cached is not None:
                return cached

        client = self._get_client()
        if client is None:
            return {
                "available": False,
                "query": clean_q,
                "page": p,
                "limit": lim,
                "total": 0,
                "results": [],
                "error": self._client_init_error or "Mailing list archive unavailable",
                "lore_url": _lore_search_url(clean_q),
            }

        try:
            search_data = client.search_emails(
                query=clean_q,
                limit=lim,
                offset=offset,
                filter_type=filter_type,
            )
            if search_data.get("available") is False or (
                search_data.get("error") and not (search_data.get("degraded") and search_data.get("results"))
            ):
                return {
                    "available": False,
                    "degraded": True,
                    "query": clean_q,
                    "page": p,
                    "limit": lim,
                    "total": 0,
                    "results": [],
                    "error": str(search_data.get("error") or "Mailing list search failed"),
                    "lore_url": _lore_search_url(clean_q),
                }
            if not clean_q:
                search_data = _drop_future_dated(search_data)
            search_data = _dedupe_search_results(search_data)
            result: dict[str, Any] = {
                "available": True,
                "page": p,
                "lore_url": _lore_search_url(clean_q),
                **search_data,
            }

            if not result.get("error") and not result.get("degraded"):
                with self._lock:
                    self._live_put(self._search_cache, cache_key, result, self._max_search_cache)

            return result
        except Exception as exc:  # noqa: BLE001
            logger.debug("Error executing mailing list search '%s': %s", clean_q, exc)
            return {
                "available": False,
                "degraded": True,
                "query": clean_q,
                "page": p,
                "limit": lim,
                "total": 0,
                "results": [],
                "error": str(exc),
                "lore_url": _lore_search_url(clean_q),
            }


# Singleton service export
mailing_list_service = MailingListService()
