"""api/nodemap_drafts.py - Bounded LRU + TTL store for incremental MCP NodeMap editing and webapp viewing."""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from api.config import get_nodemap_draft_store_dir
from cache_engine import (
    FLOAT,
    TEXT,
    CacheCorruptError,
    CacheSpace,
    Range,
    StoreSpec,
)
from cache_engine.sqlite_cache import SQLiteCacheEngine

logger = logging.getLogger(__name__)

DEFAULT_MAX_DRAFTS = 128
DEFAULT_DRAFT_TTL_SECONDS = 1800.0  # 30 minutes

_DRAFT_NAMESPACE = "nodemap"
_DEFAULT_SPACE_NAME = "drafts-v1"
_STORE_NAME = "drafts"

_DRAFTS_SPEC = StoreSpec(
    name=_STORE_NAME,
    fields=(
        TEXT("draft_id"),
        TEXT("repo"),
        TEXT("version"),
        TEXT("name"),
        TEXT("canvas_json"),
        FLOAT("updated_at"),
        FLOAT("expires_at"),
    ),
    key=("draft_id",),
    indexes=(("expires_at",), ("updated_at",)),
)


def webapp_draft_url(version: str, draft_id: str) -> str:
    """Return the webapp deep-link hash URL to open an ephemeral NodeMap draft."""
    ver = str(version or "v3.0").strip() or "v3.0"
    return f"/#v={ver}&tab=nodemap&draft={draft_id}"


@dataclass
class NodemapDraft:
    """One NodeMap canvas draft."""

    draft_id: str
    repo: str
    version: str
    name: str
    canvas: dict[str, Any]
    updated_at: float

    def clone(self) -> NodemapDraft:
        return NodemapDraft(
            draft_id=self.draft_id,
            repo=self.repo,
            version=self.version,
            name=self.name,
            canvas=copy.deepcopy(self.canvas),
            updated_at=self.updated_at,
        )


def _record_to_draft(rec: tuple[Any, ...]) -> NodemapDraft:
    return NodemapDraft(
        draft_id=str(rec[0]),
        repo=str(rec[1]),
        version=str(rec[2]),
        name=str(rec[3]),
        canvas=json.loads(str(rec[4])),
        updated_at=float(rec[5]),
    )


def _draft_to_record(draft: NodemapDraft, expires_at: float) -> tuple[Any, ...]:
    return (
        draft.draft_id,
        draft.repo,
        draft.version,
        draft.name,
        json.dumps(draft.canvas, separators=(",", ":"), ensure_ascii=False),
        float(draft.updated_at),
        float(expires_at),
    )


class NodemapDraftStore:
    """Thread-safe bounded LRU + TTL store for NodeMap canvas drafts (in-memory or SQLite-backed)."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_DRAFTS,
        ttl_seconds: float = DEFAULT_DRAFT_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
        persist: bool = False,
        store_dir: str | Path | None = None,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._max_entries = int(max_entries)
        self._ttl_seconds = float(ttl_seconds)
        self._persist = bool(persist or store_dir is not None)
        self._fixed_dir: Path | None = Path(store_dir).expanduser().resolve() if store_dir is not None else None
        self._clock: Callable[[], float] = clock or (time.time if self._persist else time.monotonic)
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, NodemapDraft] = OrderedDict()
        self._engine_key: Path | None = None
        self._engine: SQLiteCacheEngine | None = None
        self._space: CacheSpace | None = None

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    def _open_space_locked(self) -> CacheSpace:
        root = self._fixed_dir if self._fixed_dir is not None else get_nodemap_draft_store_dir()
        if self._space is not None and self._engine_key == root and Path(self._space.location).exists():
            return self._space
        if self._engine is not None:
            with contextlib.suppress(Exception):
                self._engine.close()
            self._engine = None
            self._space = None
            self._engine_key = None
        with contextlib.suppress(OSError):
            root.mkdir(parents=True, exist_ok=True)
            os.chmod(root, 0o700)
        engine = SQLiteCacheEngine(root=root)
        try:
            space = engine.open(_DRAFT_NAMESPACE, _DEFAULT_SPACE_NAME, (_DRAFTS_SPEC,))
        except CacheCorruptError:
            db_path = Path(engine.location(_DRAFT_NAMESPACE, _DEFAULT_SPACE_NAME))
            logger.warning("Corrupt NodeMap draft store at %s; recreating cleanly.", db_path)
            for suffix in ("", "-wal", "-shm"):
                with contextlib.suppress(OSError):
                    Path(str(db_path) + suffix).unlink()
            space = engine.open(_DRAFT_NAMESPACE, _DEFAULT_SPACE_NAME, (_DRAFTS_SPEC,))
        space_path = Path(space.location)
        with contextlib.suppress(OSError):
            os.chmod(space_path.parent, 0o700)
            os.chmod(space_path, 0o600)
        self._engine = engine
        self._space = space
        self._engine_key = root
        return space

    def close(self) -> None:
        with self._lock:
            if self._engine is not None:
                with contextlib.suppress(Exception):
                    self._engine.close()
            self._engine = None
            self._space = None
            self._engine_key = None

    def _evict_expired_locked(self, now: float) -> None:
        expired = [
            key
            for key, entry in self._entries.items()
            if (now - entry.updated_at) >= self._ttl_seconds
        ]
        for key in expired:
            self._entries.pop(key, None)

    def _trim_lru_locked(self) -> None:
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def _trim_sqlite_lru_locked(self, space: CacheSpace) -> None:
        store = space.store(_STORE_NAME)
        total = store.count()
        if total <= self._max_entries:
            return
        excess = total - self._max_entries
        victims = [row[0] for row in store.scan(columns=("draft_id",), order_by=("updated_at",), limit=excess)]
        if victims:
            store.delete_many(victims)

    def create(
        self,
        canvas: dict[str, Any],
        *,
        repo: str,
        version: str,
        name: str = "Preview Canvas",
    ) -> NodemapDraft:
        """Allocate a new `draft_id`, store a deep copy of `canvas`, and evict expired/LRU entries."""
        with self._lock:
            now = self._clock()
            if not self._persist:
                self._evict_expired_locked(now)
                draft_id = f"draft_{secrets.token_hex(6)}"
                while draft_id in self._entries:
                    draft_id = f"draft_{secrets.token_hex(6)}"
                entry = NodemapDraft(
                    draft_id=draft_id,
                    repo=repo,
                    version=version,
                    name=name,
                    canvas=copy.deepcopy(canvas),
                    updated_at=now,
                )
                self._entries[draft_id] = entry
                self._trim_lru_locked()
                return entry.clone()

            space = self._open_space_locked()
            with space.batch():
                store = space.store(_STORE_NAME)
                store.delete_where(Range("expires_at", le=now))
                draft_id = f"draft_{secrets.token_hex(6)}"
                while store.get(draft_id) is not None:
                    draft_id = f"draft_{secrets.token_hex(6)}"
                entry = NodemapDraft(
                    draft_id=draft_id,
                    repo=repo,
                    version=version,
                    name=name,
                    canvas=copy.deepcopy(canvas),
                    updated_at=now,
                )
                store.put(_draft_to_record(entry, now + self._ttl_seconds))
                self._trim_sqlite_lru_locked(space)
            return entry.clone()

    def get(self, draft_id: str, *, repo: str | None = None) -> NodemapDraft | None:
        """Return a deep copy of a live draft (refreshing LRU order and TTL), or None if missing/expired/mismatched."""
        if not isinstance(draft_id, str) or not draft_id:
            return None
        with self._lock:
            now = self._clock()
            if not self._persist:
                self._evict_expired_locked(now)
                entry = self._entries.get(draft_id)
                if entry is None:
                    return None
                if repo is not None and entry.repo and entry.repo != repo:
                    return None
                entry.updated_at = now
                self._entries.move_to_end(draft_id)
                return entry.clone()

            space = self._open_space_locked()
            with space.batch():
                store = space.store(_STORE_NAME)
                store.delete_where(Range("expires_at", le=now))
                rec = store.get(draft_id)
                if rec is None:
                    return None
                entry = _record_to_draft(rec)
                if repo is not None and entry.repo and entry.repo != repo:
                    return None
                entry.updated_at = now
                store.put(_draft_to_record(entry, now + self._ttl_seconds))
            return entry.clone()

    def put(
        self,
        draft_id: str,
        canvas: dict[str, Any],
        *,
        repo: str,
        version: str,
        name: str = "Preview Canvas",
    ) -> NodemapDraft:
        """Store or replace `draft_id` with a deep copy of `canvas`, refreshing LRU order and TTL."""
        with self._lock:
            now = self._clock()
            if not self._persist:
                self._evict_expired_locked(now)
                entry = NodemapDraft(
                    draft_id=draft_id,
                    repo=repo,
                    version=version,
                    name=name,
                    canvas=copy.deepcopy(canvas),
                    updated_at=now,
                )
                self._entries[draft_id] = entry
                self._entries.move_to_end(draft_id)
                self._trim_lru_locked()
                return entry.clone()

            space = self._open_space_locked()
            with space.batch():
                store = space.store(_STORE_NAME)
                store.delete_where(Range("expires_at", le=now))
                entry = NodemapDraft(
                    draft_id=draft_id,
                    repo=repo,
                    version=version,
                    name=name,
                    canvas=copy.deepcopy(canvas),
                    updated_at=now,
                )
                store.put(_draft_to_record(entry, now + self._ttl_seconds))
                self._trim_sqlite_lru_locked(space)
            return entry.clone()

    def delete(self, draft_id: str) -> bool:
        with self._lock:
            if not self._persist:
                return self._entries.pop(draft_id, None) is not None
            space = self._open_space_locked()
            with space.batch():
                return space.store(_STORE_NAME).delete(draft_id)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            if self._persist:
                self._open_space_locked().clear()

    def size(self) -> int:
        with self._lock:
            now = self._clock()
            if not self._persist:
                self._evict_expired_locked(now)
                return len(self._entries)
            space = self._open_space_locked()
            with space.batch():
                store = space.store(_STORE_NAME)
                store.delete_where(Range("expires_at", le=now))
                return store.count()


nodemap_draft_store = NodemapDraftStore(persist=True)

__all__ = [
    "DEFAULT_DRAFT_TTL_SECONDS",
    "DEFAULT_MAX_DRAFTS",
    "NodemapDraft",
    "NodemapDraftStore",
    "nodemap_draft_store",
    "webapp_draft_url",
]
