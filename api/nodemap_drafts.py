"""api/nodemap_drafts.py - Ephemeral in-memory LRU + TTL store for incremental MCP NodeMap editing."""
from __future__ import annotations

import copy
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_DRAFTS = 128
DEFAULT_DRAFT_TTL_SECONDS = 1800.0  # 30 minutes


@dataclass
class NodemapDraft:
    """One ephemeral in-memory NodeMap canvas draft."""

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


class NodemapDraftStore:
    """Thread-safe bounded in-memory LRU + TTL store for NodeMap canvas drafts (zero disk/DB persistence)."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_DRAFTS,
        ttl_seconds: float = DEFAULT_DRAFT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._max_entries = int(max_entries)
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, NodemapDraft] = OrderedDict()

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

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

    def get(self, draft_id: str, *, repo: str | None = None) -> NodemapDraft | None:
        """Return a deep copy of a live draft (refreshing LRU order and TTL), or None if missing/expired/mismatched."""
        if not isinstance(draft_id, str) or not draft_id:
            return None
        with self._lock:
            now = self._clock()
            self._evict_expired_locked(now)
            entry = self._entries.get(draft_id)
            if entry is None:
                return None
            if repo is not None and entry.repo and entry.repo != repo:
                return None
            entry.updated_at = now
            self._entries.move_to_end(draft_id)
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

    def delete(self, draft_id: str) -> bool:
        with self._lock:
            return self._entries.pop(draft_id, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        with self._lock:
            self._evict_expired_locked(self._clock())
            return len(self._entries)


nodemap_draft_store = NodemapDraftStore()

__all__ = [
    "DEFAULT_DRAFT_TTL_SECONDS",
    "DEFAULT_MAX_DRAFTS",
    "NodemapDraft",
    "NodemapDraftStore",
    "nodemap_draft_store",
]
