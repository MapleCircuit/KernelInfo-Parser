"""api/mcp_sessions.py - Multi-worker persistent SQLite-backed MCP session store.

Stores stateful Streamable HTTP MCP sessions (`Mcp-Session-Id`) via `cache_engine.sqlite_cache.SQLiteCacheEngine`
(WAL mode, `BEGIN IMMEDIATE` write serialization, per-thread connections, 60 s busy timeout) so multiple
Uvicorn/FastAPI workers behind a reverse proxy share session state safely without importing `sqlite3` in `api/`.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from api.config import (
    DEFAULT_MCP_MAX_SESSIONS,
    DEFAULT_MCP_SESSION_CLEANUP_INTERVAL_SECONDS,
    DEFAULT_MCP_SESSION_TTL_SECONDS,
    VALID_MCP_TOOLSETS,
    get_api_server_config,
    get_mcp_session_store_dir,
)
from cache_engine import (
    FLOAT,
    INT,
    TEXT,
    CacheCorruptError,
    CacheSpace,
    Range,
    StoreSpec,
)
from cache_engine.sqlite_cache import SQLiteCacheEngine

logger = logging.getLogger(__name__)

MAX_SESSION_ID_LENGTH = 128
_SESSION_NAMESPACE = "mcp"
_DEFAULT_SPACE_NAME = "sessions-v1"
_STORE_NAME = "sessions"

_SESSIONS_SPEC = StoreSpec(
    name=_STORE_NAME,
    fields=(
        TEXT("session_id"),
        TEXT("toolset"),
        TEXT("repo"),
        TEXT("protocol_version"),
        FLOAT("created_at"),
        FLOAT("last_seen_at"),
        FLOAT("expires_at"),
        TEXT("auth_fingerprint"),
        INT("read_only"),
        INT("allow_writes"),
        INT("toolset_version"),
        TEXT("fixed_toolset"),
    ),
    key=("session_id",),
    indexes=(("expires_at",), ("last_seen_at",)),
)


@dataclass(frozen=True)
class McpSession:
    """Persisted state of one MCP Streamable HTTP session."""

    session_id: str
    toolset: str
    repo: str
    protocol_version: str
    created_at: float
    last_seen_at: float
    expires_at: float
    auth_fingerprint: str
    read_only: bool
    allow_writes: bool
    toolset_version: int = 0
    fixed_toolset: str = ""


def validate_session_id(value: str | None) -> bool:
    """MCP Streamable HTTP session IDs must be non-empty visible ASCII (0x21..0x7E) within length bounds."""
    if not isinstance(value, str) or not value or len(value) > MAX_SESSION_ID_LENGTH:
        return False
    return all(0x21 <= ord(ch) <= 0x7E for ch in value)


def compute_auth_fingerprint(
    *,
    principal_id: str | None,
    scopes: Iterable[str],
    allow_writes: bool,
) -> str:
    """Hash caller identity, effective scopes, and write ceiling into a fixed-length session binding token."""
    norm_principal = (principal_id or "").strip() or "__anonymous__"
    norm_scopes = sorted({str(s).strip() for s in scopes if str(s).strip()})
    canonical = json.dumps(
        {
            "principal": norm_principal,
            "scopes": norm_scopes,
            "allow_writes": bool(allow_writes),
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _record_to_session(rec: tuple[Any, ...]) -> McpSession:
    return McpSession(
        session_id=str(rec[0]),
        toolset=str(rec[1]),
        repo=str(rec[2]),
        protocol_version=str(rec[3]),
        created_at=float(rec[4]),
        last_seen_at=float(rec[5]),
        expires_at=float(rec[6]),
        auth_fingerprint=str(rec[7]),
        read_only=bool(rec[8]),
        allow_writes=bool(rec[9]),
        toolset_version=int(rec[10]),
        fixed_toolset=str(rec[11] or ""),
    )


def _session_to_record(sess: McpSession) -> tuple[Any, ...]:
    return (
        sess.session_id,
        sess.toolset,
        sess.repo,
        sess.protocol_version,
        float(sess.created_at),
        float(sess.last_seen_at),
        float(sess.expires_at),
        sess.auth_fingerprint,
        1 if sess.read_only else 0,
        1 if sess.allow_writes else 0,
        int(sess.toolset_version),
        str(sess.fixed_toolset or ""),
    )


def _resolve_root_and_space(raw_path: Path) -> tuple[Path, str, bool]:
    """Accept either a directory path or a `.sqlite`/`.sqlite3`/`.db` file path."""
    if raw_path.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
        return raw_path.parent, raw_path.stem or _DEFAULT_SPACE_NAME, True
    return raw_path, _DEFAULT_SPACE_NAME, False


class McpSessionStore:
    """Multi-worker persistent SQLite-backed store for MCP sessions with sliding TTL and bounded LRU cap."""

    def __init__(
        self,
        store_dir: str | Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._fixed_dir: Path | None = Path(store_dir).expanduser().resolve() if store_dir is not None else None
        self._clock: Callable[[], float] = clock or time.time
        self._lock = threading.RLock()
        self._engine_key: tuple[Path, str] | None = None
        self._engine: SQLiteCacheEngine | None = None
        self._space: CacheSpace | None = None
        self._last_cleanup: float = 0.0

    def _runtime_settings(self) -> tuple[int, int, int]:
        cfg = get_api_server_config().get("mcp_sessions") or {}
        ttl = int(cfg.get("ttl_seconds", DEFAULT_MCP_SESSION_TTL_SECONDS))
        max_sessions = int(cfg.get("max_sessions", DEFAULT_MCP_MAX_SESSIONS))
        cleanup_interval = int(cfg.get("cleanup_interval_seconds", DEFAULT_MCP_SESSION_CLEANUP_INTERVAL_SECONDS))
        return max(1, ttl), max(1, max_sessions), max(1, cleanup_interval)

    def _open_space(self) -> CacheSpace:
        target = self._fixed_dir if self._fixed_dir is not None else get_mcp_session_store_dir()
        root, space_name, is_file_path = _resolve_root_and_space(target)
        key = (root, space_name)
        with self._lock:
            if self._space is not None and self._engine_key == key:
                return self._space
            if self._engine is not None:
                with contextlib.suppress(Exception):
                    self._engine.close()
                self._engine = None
                self._space = None
                self._engine_key = None
            with contextlib.suppress(OSError):
                root.mkdir(parents=True, exist_ok=True)
                if not is_file_path:
                    os.chmod(root, 0o700)
            engine = SQLiteCacheEngine(root=root)
            try:
                space = engine.open(_SESSION_NAMESPACE, space_name, (_SESSIONS_SPEC,))
            except CacheCorruptError:
                db_path = Path(engine.location(_SESSION_NAMESPACE, space_name))
                logger.warning("Corrupt MCP session store at %s; recreating cleanly.", db_path)
                for suffix in ("", "-wal", "-shm"):
                    with contextlib.suppress(OSError):
                        Path(str(db_path) + suffix).unlink()
                space = engine.open(_SESSION_NAMESPACE, space_name, (_SESSIONS_SPEC,))
            space_path = Path(space.location)
            with contextlib.suppress(OSError):
                os.chmod(space_path.parent, 0o700)
                os.chmod(space_path, 0o600)
            self._engine = engine
            self._space = space
            self._engine_key = key
            return space

    @property
    def location(self) -> str:
        return self._open_space().location

    def close(self) -> None:
        with self._lock:
            if self._engine is not None:
                with contextlib.suppress(Exception):
                    self._engine.close()
            self._engine = None
            self._space = None
            self._engine_key = None

    def clear(self) -> None:
        space = self._open_space()
        space.clear()
        self._last_cleanup = 0.0

    def _maybe_cleanup_locked(self, space: CacheSpace, now: float, cleanup_interval: int, *, force: bool = False) -> int:
        if not force and (now - self._last_cleanup) < cleanup_interval:
            return 0
        self._last_cleanup = now
        return space.store(_STORE_NAME).delete_where(Range("expires_at", le=now))

    def cleanup_expired(self, *, force: bool = True) -> int:
        now = float(self._clock())
        _, _, cleanup_interval = self._runtime_settings()
        space = self._open_space()
        with space.batch():
            return self._maybe_cleanup_locked(space, now, cleanup_interval, force=force)

    def create(
        self,
        *,
        toolset: str,
        repo: str,
        protocol_version: str,
        auth_fingerprint: str,
        read_only: bool = True,
        allow_writes: bool = False,
        fixed_toolset: str | None = None,
        ttl_seconds: int | None = None,
        max_sessions: int | None = None,
    ) -> McpSession:
        norm_ts = (toolset or "").strip().lower()
        if norm_ts not in VALID_MCP_TOOLSETS:
            raise ValueError(f"Invalid MCP toolset: {toolset!r}")
        norm_fixed = (fixed_toolset or "").strip().lower()
        if norm_fixed and norm_fixed not in VALID_MCP_TOOLSETS:
            raise ValueError(f"Invalid fixed MCP toolset: {fixed_toolset!r}")
        cfg_ttl, cfg_max, cleanup_interval = self._runtime_settings()
        eff_ttl = max(1, int(ttl_seconds if ttl_seconds is not None else cfg_ttl))
        eff_max = max(1, int(max_sessions if max_sessions is not None else cfg_max))
        now = float(self._clock())
        session_id = secrets.token_urlsafe(32)
        sess = McpSession(
            session_id=session_id,
            toolset=norm_ts,
            repo=(repo or "").strip(),
            protocol_version=str(protocol_version or ""),
            created_at=now,
            last_seen_at=now,
            expires_at=now + eff_ttl,
            auth_fingerprint=auth_fingerprint,
            read_only=bool(read_only),
            allow_writes=bool(allow_writes),
            toolset_version=0,
            fixed_toolset=norm_fixed,
        )
        space = self._open_space()
        store = space.store(_STORE_NAME)
        with space.batch():
            self._maybe_cleanup_locked(space, now, cleanup_interval, force=False)
            current = store.count()
            if current >= eff_max:
                self._maybe_cleanup_locked(space, now, cleanup_interval, force=True)
                current = store.count()
                if current >= eff_max:
                    excess = current - eff_max + 1
                    evict_ids = [
                        row[0]
                        for row in store.scan(columns=("session_id",), order_by=("last_seen_at",), limit=excess)
                    ]
                    if evict_ids:
                        store.delete_many(evict_ids)
            store.put(_session_to_record(sess))
        return sess

    def get(
        self,
        session_id: str,
        *,
        touch: bool = False,
        ttl_seconds: int | None = None,
    ) -> McpSession | None:
        if not validate_session_id(session_id):
            return None
        cfg_ttl, _, cleanup_interval = self._runtime_settings()
        eff_ttl = max(1, int(ttl_seconds if ttl_seconds is not None else cfg_ttl))
        now = float(self._clock())
        space = self._open_space()
        store = space.store(_STORE_NAME)
        rec = store.get(session_id)
        if rec is None:
            return None
        sess = _record_to_session(rec)
        if sess.expires_at > now and not touch:
            return sess
        with space.batch():
            fresh = store.get(session_id)
            if fresh is None:
                return None
            sess = _record_to_session(fresh)
            if sess.expires_at <= now:
                store.delete(session_id)
                self._maybe_cleanup_locked(space, now, cleanup_interval, force=False)
                return None
            if touch:
                new_exp = now + eff_ttl
                store.update_where(
                    {"session_id": session_id},
                    {"last_seen_at": now, "expires_at": new_exp},
                )
                self._maybe_cleanup_locked(space, now, cleanup_interval, force=False)
                return McpSession(
                    session_id=sess.session_id,
                    toolset=sess.toolset,
                    repo=sess.repo,
                    protocol_version=sess.protocol_version,
                    created_at=sess.created_at,
                    last_seen_at=now,
                    expires_at=new_exp,
                    auth_fingerprint=sess.auth_fingerprint,
                    read_only=sess.read_only,
                    allow_writes=sess.allow_writes,
                    toolset_version=sess.toolset_version,
                    fixed_toolset=sess.fixed_toolset,
                )
            return sess

    def verify_and_touch(
        self,
        session_id: str,
        *,
        auth_fingerprint: str,
        ttl_seconds: int | None = None,
    ) -> tuple[McpSession | None, str]:
        """Verify session existence, expiry, and auth binding; refresh sliding TTL on success.

        Returns `(session, "ok")` or `(None, "not_found" | "expired" | "auth_mismatch")`.
        """
        if not validate_session_id(session_id):
            return None, "not_found"
        cfg_ttl, _, cleanup_interval = self._runtime_settings()
        eff_ttl = max(1, int(ttl_seconds if ttl_seconds is not None else cfg_ttl))
        now = float(self._clock())
        space = self._open_space()
        store = space.store(_STORE_NAME)
        with space.batch():
            rec = store.get(session_id)
            if rec is None:
                return None, "not_found"
            sess = _record_to_session(rec)
            if sess.expires_at <= now:
                store.delete(session_id)
                self._maybe_cleanup_locked(space, now, cleanup_interval, force=False)
                return None, "expired"
            if not hmac.compare_digest(sess.auth_fingerprint, auth_fingerprint):
                return None, "auth_mismatch"
            new_exp = now + eff_ttl
            store.update_where(
                {"session_id": session_id},
                {"last_seen_at": now, "expires_at": new_exp},
            )
            self._maybe_cleanup_locked(space, now, cleanup_interval, force=False)
            return (
                McpSession(
                    session_id=sess.session_id,
                    toolset=sess.toolset,
                    repo=sess.repo,
                    protocol_version=sess.protocol_version,
                    created_at=sess.created_at,
                    last_seen_at=now,
                    expires_at=new_exp,
                    auth_fingerprint=sess.auth_fingerprint,
                    read_only=sess.read_only,
                    allow_writes=sess.allow_writes,
                    toolset_version=sess.toolset_version,
                    fixed_toolset=sess.fixed_toolset,
                ),
                "ok",
            )

    def update_toolset(
        self,
        session_id: str,
        toolset: str,
        *,
        auth_fingerprint: str | None = None,
        ttl_seconds: int | None = None,
    ) -> tuple[McpSession | None, bool, str]:
        """Atomically update a session's active toolset.

        Returns `(updated_session, changed, status)` where status is `"ok" | "not_found" | "expired" | "auth_mismatch"`.
        """
        norm_ts = (toolset or "").strip().lower()
        if norm_ts not in VALID_MCP_TOOLSETS:
            raise ValueError(f"Invalid MCP toolset: {toolset!r}")
        if not validate_session_id(session_id):
            return None, False, "not_found"
        cfg_ttl, _, _ = self._runtime_settings()
        eff_ttl = max(1, int(ttl_seconds if ttl_seconds is not None else cfg_ttl))
        now = float(self._clock())
        space = self._open_space()
        store = space.store(_STORE_NAME)
        with space.batch():
            rec = store.get(session_id)
            if rec is None:
                return None, False, "not_found"
            sess = _record_to_session(rec)
            if sess.expires_at <= now:
                store.delete(session_id)
                return None, False, "expired"
            if auth_fingerprint is not None and not hmac.compare_digest(sess.auth_fingerprint, auth_fingerprint):
                return None, False, "auth_mismatch"
            changed = sess.toolset != norm_ts
            new_version = sess.toolset_version + (1 if changed else 0)
            new_exp = now + eff_ttl
            store.update_where(
                {"session_id": session_id},
                {
                    "toolset": norm_ts,
                    "toolset_version": new_version,
                    "last_seen_at": now,
                    "expires_at": new_exp,
                },
            )
            return (
                McpSession(
                    session_id=sess.session_id,
                    toolset=norm_ts,
                    repo=sess.repo,
                    protocol_version=sess.protocol_version,
                    created_at=sess.created_at,
                    last_seen_at=now,
                    expires_at=new_exp,
                    auth_fingerprint=sess.auth_fingerprint,
                    read_only=sess.read_only,
                    allow_writes=sess.allow_writes,
                    toolset_version=new_version,
                    fixed_toolset=sess.fixed_toolset,
                ),
                changed,
                "ok",
            )

    def delete(self, session_id: str, *, auth_fingerprint: str | None = None) -> str:
        """Delete a session if it exists, is unexpired, and matches `auth_fingerprint` (when supplied).

        Returns `"deleted" | "not_found" | "expired" | "auth_mismatch"`.
        """
        if not validate_session_id(session_id):
            return "not_found"
        now = float(self._clock())
        space = self._open_space()
        store = space.store(_STORE_NAME)
        with space.batch():
            rec = store.get(session_id)
            if rec is None:
                return "not_found"
            sess = _record_to_session(rec)
            if sess.expires_at <= now:
                store.delete(session_id)
                return "expired"
            if auth_fingerprint is not None and not hmac.compare_digest(sess.auth_fingerprint, auth_fingerprint):
                return "auth_mismatch"
            store.delete(session_id)
            return "deleted"

    def count_active(self) -> int:
        now = float(self._clock())
        space = self._open_space()
        return space.store(_STORE_NAME).count(Range("expires_at", gt=now))


mcp_session_store = McpSessionStore()

__all__ = [
    "MAX_SESSION_ID_LENGTH",
    "McpSession",
    "McpSessionStore",
    "compute_auth_fingerprint",
    "mcp_session_store",
    "validate_session_id",
]
