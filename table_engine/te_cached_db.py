"""table_engine/te_cached_db.py - In-Memory Cached Table Engine (TECachedDB).

===============================================================================
TABLE ENGINE (TECachedDB) ARCHITECTURAL GUIDE & CONTRACT SPECIFICATION
===============================================================================
This module implements the In-Memory Cached Table Engine (TECachedDB) for
KernelInfo-Parser. Extending TEDirectDB, it provides in-memory preloading,
multi-index acceleration (Primary Key, unique deduplication, and column indices),
and zero-latency query resolution for tables marked with `Table.te_cached`.

KEY RESPONSIBILITIES:
1. SELECTIVE TABLE PRELOADING:
   Preloads records from the database at startup (`start()`) for tables
   where `table.te_cached` is configured, eliminating repeated database SELECT queries.
   For tables with column-level caching, only cached columns are retained in memory.
   A cached table measured above `cache_max_bytes` (`parser.cache_max_table_mb`) is left
   out of the cache entirely and served straight from the database (`TEDirectDB`).

2. MULTI-INDEX IN-MEMORY ACCELERATION:
   - `_pk_index`: O(1) row retrieval via Primary Key (`itemgetter(*table.primary)`).
   - `_nodup_index`: O(1) deduplication and ID resolution on `columns[1:]`.
   - `_col_indices`: In-memory inverted column indices for fast partial filter matching.

3. REAL-TIME CACHE SYNCHRONIZATION:
   Staged inserts (`set()`), updates (`update()`), and decomposed views (`view_set()`)
   immediately update in-memory caches and indices so queries reflect live modifications.

4. TRANSACTION COMMIT CONTINUITY:
   Flushes staged queues (`queued_set`, `queued_update`) to the database via
   `commit()` and `commit_all()` while retaining in-memory caches and indices.
===============================================================================
"""
from __future__ import annotations

from collections.abc import Iterator
import logging
import os
from pathlib import Path
import time
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Callable, Iterable, Sequence

from core.globalstuff import SafeDataType
from db_engine import subprocess_quiet
from db_engine.base import CAP_CONCURRENT_CONNECTIONS, estimate_column_bytes
from table_engine.carried_cache import (
    collect_samples_from_readers,
    invalidate_table_cache,
    persist_reader_segments,
    resolve_carried_cache_root,
    resolve_db_instance_hash,
    segment_entry_from_meta,
    table_cache_dir,
    try_load_and_sync_persisted,
    write_manifest,
)
from table_engine.parallel_preload import ParallelTableTask, run_parallel_preload
from table_engine.shared_buffer import (
    estimate_packed_bytes,
    SharedTableBuilder,
    SharedTablePKView,
    SharedTableRowSequenceView,
    SharedTableSegments,
)
from table_engine.te_direct_db import CommitBatch, TEDirectDB, _is_hash_keyed

if TYPE_CHECKING:
    from core.TableHandling import Table

logger = logging.getLogger(__name__)


class TECachedDB(TEDirectDB):
    """In-Memory Cached Table Engine with selective table preloading and internal indexing."""

    # Hash-keyed deduplication tables, written only through this TableEngine and needed in full. Their snapshot
    # outlives close()/start() (single writer): the next start reuses it plus the rows committed since, instead
    # of fetching, indexing and repacking millions of hashes for every version.
    CARRIED_TABLES = frozenset({"m_ast_hash"})
    # Reload carried tables from the database once rows committed since the snapshot exceed this share of it
    CARRY_RELOAD_RATIO = 0.5
    # Rebuild carried segments from memory once an overlay exceeds this row count, even below CARRY_RELOAD_RATIO
    CARRY_RELOAD_MAX_ROWS = 250_000
    # Default budget (MB) of preloaded rows held on the heap before they are packed into a shared-memory
    # segment and dropped; overridden by `parser.preload_flush_mb`. Preloading every cached table first and
    # packing afterwards needed the rows twice over (heap plus segment) at its peak.
    PRELOAD_FLUSH_MB = 512
    # Maximum number of rows requested per preload DB page (further bounded by `preload_flush_bytes` and
    # `PRELOAD_TARGET_CHUNK_BYTES`)
    PRELOAD_CHUNK_ROWS = 1_000_000
    # Target packed-byte ceiling per DB preload page so large `preload_flush_mb` values avoid hundreds of tiny
    # queries without risking a large transient heap spike while projecting raw driver rows.
    PRELOAD_TARGET_CHUNK_BYTES = 128 * 1024 * 1024
    # Default ceiling (MB) on the size of one cached table; a table the database reports above it is not
    # preloaded and not cached at all, however `te_cached` configures it. 0 disables the ceiling.
    # Overridden by `parser.cache_max_table_mb`.
    CACHE_MAX_TABLE_MB = 0
    # Minimum estimated table size (bytes) to spawn multi-core parallel preload workers
    PARALLEL_PRELOAD_MIN_BYTES = 32 * 1024 * 1024
    # Tables whose committed rows leave the heap at each commit (their keys stay in _committed_pks)
    WRITE_HEAVY_TABLES = frozenset({
        "m_ast_hash", "m_blob_symbol_def", "m_ast_container", "m_bridge_tag", "m_bridge_checkpoint", "m_blob_transition",
    })
    # Values per database read of `prefetch_nodup()` (one `select_in()` call each)
    NODUP_PREFETCH_CHUNK = 1000

    def __init__(
        self,
        hugepages: str | None = None,
        preload_flush_mb: int | None = None,
        cache_max_table_mb: int | None = None,
        preload_workers: int | None = None,
        carried_cache_dir: Path | str | bool | None = None,
    ) -> None:
        """Initialize Table Engine state and in-memory cache structures.

        Args:
            hugepages: Huge page allocation mode, or None for `parser.hugepages`.
            preload_flush_mb: MB of preloaded rows held on the heap before they are packed into a
                shared-memory segment, or None for `parser.preload_flush_mb`.
            cache_max_table_mb: Ceiling (MB) on the size of one cached table, 0 for no ceiling, or
                None for `parser.cache_max_table_mb`.
            preload_workers: Worker processes for multi-core parallel preload of large cached tables
                (0 or 1 disables), or None for `parser.preload_workers`.
            carried_cache_dir: Local directory for persisted `CARRIED_TABLES` segment files, None for
                `<cache_root>/te_carried`, or False to disable disk persistence.
        """
        super().__init__()
        self._cached_rows: dict[int, list[tuple[SafeDataType, ...]]] = {}
        self._cached_rows_pos: dict[int, dict[Any, int]] = {}
        self._pk_index: dict[int, dict[Any, tuple[SafeDataType, ...]]] = {}
        self._nodup_index: dict[int, dict[tuple[SafeDataType, ...], int]] = {}
        # No-duplicate tables whose _nodup_index holds every row the database has (preloaded and indexed
        # since): a key they miss is new, so it needs no lookup (`_committed_nodup_id()`).
        self._nodup_complete: set[int] = set()
        # Distributed mode: no-duplicate keys `prefetch_nodup()` found absent from the database, per table. Kept
        # until this engine's own next commit of the table (`_take_staged()`), so a key it stages leaves it.
        self._nodup_neg: dict[int, set[Any]] = {}
        self._col_indices: dict[int, dict[int, dict[SafeDataType, list[tuple[SafeDataType, ...]]]]] = {}
        self.update_in_mem_indexes: bool = True
        self._shared_buffer: Any | None = None
        # Carried tables (CARRIED_TABLES): their snapshot reader and, per table, the rows committed since
        self._carried_reader: Any | None = None
        self._carried_overlays: dict[int, dict[Any, tuple[SafeDataType, ...]]] = {}
        self._carried_instance_hash: str | None = None
        # Carried tables with rows staged while `update_in_mem_indexes` was off (not in their overlay yet)
        self._carried_unindexed: set[int] = set()
        # Tables with staged rows kept only in `queued_set` (deferred `m_ast_hash` or restored unindexed rows)
        self._deferred_unindexed: set[int] = set()
        # Rows were committed (or preloaded) since the last write-heavy eviction and heap trim of `commit_all()`
        self._upkeep_due: bool = True
        # Version-scoped tables preloaded in full from a version on: table_id -> (version column, first version).
        # A primary-key miss at or after that version is final (`_miss_is_final()`).
        self._preload_window: dict[int, tuple[int, int]] = {}
        # Cached tables the size ceiling excluded at the last start: table_id -> measured bytes
        self._oversized: dict[int, int] = {}
        self._measured_sizes: dict[int, int] = {}
        # Cached tables whose preload failed at the last start: served from the database like oversized ones
        self._preload_failed: set[int] = set()
        try:
            from core.config import get_parser_config
            parser_cfg = get_parser_config()
        except Exception:
            parser_cfg = {}
        if hugepages is None:
            hugepages = parser_cfg.get("hugepages", "auto")
        self.hugepages: str = str(hugepages).lower().strip()
        if preload_flush_mb is None:
            preload_flush_mb = parser_cfg.get("preload_flush_mb", self.PRELOAD_FLUSH_MB)
        try:
            flush_mb = max(1, int(preload_flush_mb))
        except (TypeError, ValueError):
            flush_mb = self.PRELOAD_FLUSH_MB
        # Preloaded rows are packed into a shared-memory segment once a batch reaches this many bytes
        self.preload_flush_bytes: int = flush_mb * 1024 * 1024
        if cache_max_table_mb is None:
            cache_max_table_mb = parser_cfg.get("cache_max_table_mb", self.CACHE_MAX_TABLE_MB)
        try:
            max_table_mb = max(0, int(cache_max_table_mb))
        except (TypeError, ValueError):
            max_table_mb = self.CACHE_MAX_TABLE_MB
        # A cached table measured above this many bytes is not cached at all (0: no ceiling)
        self.cache_max_bytes: int = max_table_mb * 1024 * 1024
        if preload_workers is None:
            default_pw = min(4, max(1, (os.cpu_count() or 2) // 2))
            preload_workers = parser_cfg.get("preload_workers", default_pw)
        try:
            self.preload_workers: int = max(0, int(preload_workers))
        except (TypeError, ValueError):
            self.preload_workers = min(4, max(1, (os.cpu_count() or 2) // 2))
        self.carried_cache_dir: Path | str | bool | None = carried_cache_dir

    def _is_cached(self, table: Table) -> bool:
        """Check if target table is configured for in-memory caching and fits the cache size ceiling.

        A table the ceiling excluded (`_apply_cache_ceiling()`) reports as uncached, so every one of its
        reads and writes takes the `TEDirectDB` path to the database instead of the in-memory caches.
        """
        return (
            bool(getattr(table, "te_cached", False))
            and table.table_id not in self._oversized
            and table.table_id not in self._preload_failed
        )

    def _apply_cache_ceiling(self) -> None:
        """Measure every cached table and exclude the ones above `cache_max_bytes` from caching.

        Each table is measured as it would be cached: only its cached columns, and for a version-scoped
        table only its working window, which is what `_load_preload_rows()` goes on to read.
        Run before preloading on each start, so a table that grew past the ceiling since the last version
        is dropped from the cache instead of preloaded, and one that is back under it is cached again.
        A table whose size the driver cannot report (its `table_size()` reports 0, or it raised) is cached as configured.
        """
        self._oversized = {}
        self._measured_sizes = {}
        if not self.cache_max_bytes or self.db is None:
            return
        min_active_vid = self._get_min_active_vid()
        for table in self.tables.values():
            if not getattr(table, "te_cached", False):
                continue
            if table.table_name in self.CARRIED_TABLES:
                continue
            min_vid = min_active_vid if (self._is_version_scoped(table) and min_active_vid > 0) else None
            try:
                size = self.db.table_size(table, getattr(table, "cached_columns", None), min_vid)
            except Exception as e:
                logger.warning(f"[TECachedDB] Could not measure {table.table_name}: {e}. Caching it as configured.")
                continue
            self._measured_sizes[table.table_id] = size
            if size > self.cache_max_bytes:
                self._oversized[table.table_id] = size
        if self._oversized:
            excluded = ", ".join(
                f"{self.tables[t_id].table_name} {size // (1024 * 1024):,}MB"
                for t_id, size in sorted(self._oversized.items(), key=lambda kv: -kv[1])
            )
            logger.info(
                f"[TECachedDB] {len(self._oversized)} cached table(s) above the "
                f"{self.cache_max_bytes // (1024 * 1024):,}MB ceiling are read straight from the database: {excluded}"
            )

    def _is_version_scoped(self, table: Table) -> bool:
        """Check if target table is configured for version-scoped or blob-scoped working-window caching."""
        return bool(getattr(table, "blob_scoped", False) or getattr(table, "version_scoped", False))

    def _get_vid_col_idx(self, table: Table) -> int | None:
        """Locate the 0-indexed column position of the version scope column ('vid', 'vid_s' or 'commit_id').

        Blob ids are a different id space than the commit id the preload window is expressed in.
        """
        for idx, col in enumerate(table.init_columns):
            if col[0] in ("vid", "vid_s", "commit_id"):
                return idx
        return None

    def _get_min_active_vid(self) -> int:
        """Retrieve minimum active version ID (Old_VID) from global state if available."""
        import sys
        main_mod = sys.modules.get("__main__")
        if main_mod is not None:
            gp = getattr(main_mod, "gp", None)
            if gp is not None:
                return getattr(gp, "Old_VID", 0)
        return 0

    @staticmethod
    def _sanitize_key(key: Any) -> Any:
        """Coerce mutable bytearray or memoryview objects inside keys to immutable hashable bytes."""
        if type(key) in (int, str, bytes):
            return key
        if isinstance(key, (bytearray, memoryview)):
            return bytes(key)
        if isinstance(key, tuple):
            if any(isinstance(x, (bytearray, memoryview)) for x in key):
                return tuple(bytes(x) if isinstance(x, (bytearray, memoryview)) else x for x in key)
        return key

    @classmethod
    def _project_row(cls, table: Table, row: tuple[SafeDataType, ...]) -> tuple[SafeDataType, ...]:
        """Project row to only retain configured cached columns, substituting un-cached with None.

        Binary values arrive as `bytes` (the database engines normalize them); mutable buffers are frozen.
        """
        cached_cols = getattr(table, "cached_columns", None)
        if cached_cols is None or len(cached_cols) == table.length:
            if type(row) is tuple:
                for val in row:
                    if isinstance(val, (bytearray, memoryview)):
                        return tuple(bytes(v) if isinstance(v, (bytearray, memoryview)) else v for v in row)
                return row
            return tuple(bytes(val) if isinstance(val, (bytearray, memoryview)) else val for val in row)
        return tuple(
            (bytes(row[i]) if isinstance(row[i], (bytearray, memoryview)) else row[i]) if i in cached_cols else None
            for i in range(table.length)
        )

    @classmethod
    def _reconstruct_partial_row(
        cls,
        table: Table,
        selected_row: tuple[SafeDataType, ...],
        cached_cols: tuple[int, ...],
    ) -> tuple[SafeDataType, ...]:
        """Reconstruct full canonical row of length table.length from a column-projected query result."""
        full_row = [None] * table.length
        for idx, col_pos in enumerate(cached_cols):
            val = selected_row[idx]
            full_row[col_pos] = bytes(val) if isinstance(val, (bytearray, memoryview)) else val
        return tuple(full_row)

    @staticmethod
    def _match_columns(table: Table, row: tuple[SafeDataType, ...], filter_cols: tuple[SafeDataType, ...]) -> bool:
        """Check if row matches non-None column filter criteria for cached columns."""
        cached_cols = getattr(table, "cached_columns", None)
        has_cached_filter = False
        for i, val in enumerate(filter_cols):
            if val is not None:
                match_val = bytes(val) if isinstance(val, (bytearray, memoryview)) else val
                if cached_cols is not None and i not in cached_cols:
                    if row[i] is not None and row[i] != match_val:
                        return False
                else:
                    has_cached_filter = True
                    if row[i] != match_val:
                        return False
        if cached_cols is not None and len(cached_cols) < table.length:
            any_filter = any(val is not None for val in filter_cols)
            if any_filter and not has_cached_filter:
                return False
        return True

    def _index_row(self, table: Table, row: tuple[SafeDataType, ...]) -> None:
        """Add row to internal primary key, deduplication, and column indices."""
        table_id = table.table_id
        cached_cols = getattr(table, "cached_columns", None)
        pk_set = set(table.primary) if table.primary else set()

        # 1. Primary Key Index
        if all(row[i] is not None for i in table.primary):
            pk = self._pk_of(table_id, row)
            self._pk_index[table_id][pk] = row

        # 2. Deduplication Index (for no_duplicate=True tables)
        if table.no_duplicate:
            self._index_nodup_row(table, row)

        # 3. Secondary Column Indices (Skip columns covered by Primary Key to eliminate redundant memory allocations)
        for col_idx in range(table.length):
            if col_idx in pk_set:
                continue
            if cached_cols is None or col_idx in cached_cols:
                val = row[col_idx]
                if val is not None:
                    val = bytes(val) if isinstance(val, (bytearray, memoryview)) else val
                    self._col_indices[table_id].setdefault(col_idx, {}).setdefault(val, []).append(row)

    def _index_nodup_row(self, table: Table, row: tuple[SafeDataType, ...]) -> None:
        """Index a row's deduplication key, the one index a shared-memory backed table keeps on the heap.

        Its primary-key and column lookups are answered by its segment, but a deduplication key is the
        whole row minus its id, which no index inside the segment is keyed by.
        """
        if len(row) > 1 and all(c is not None for c in row[1:]):
            nodup_key = self._sanitize_key(row[1:])
            self._nodup_index[table.table_id][nodup_key] = int(row[0]) if isinstance(row[0], int) else row[0]

    def _unindex_row(self, table: Table, row: tuple[SafeDataType, ...]) -> None:
        """Remove row from internal indices prior to updating."""
        table_id = table.table_id
        cached_cols = getattr(table, "cached_columns", None)
        pk_set = set(table.primary) if table.primary else set()

        # 1. Primary Key Index
        if all(row[i] is not None for i in table.primary):
            pk = self._pk_of(table_id, row)
            self._pk_index[table_id].pop(pk, None)

        # 2. Deduplication Index
        if table.no_duplicate and len(row) > 1:
            if all(c is not None for c in row[1:]):
                nodup_key = self._sanitize_key(row[1:])
                self._nodup_index[table_id].pop(nodup_key, None)

        # 3. Secondary Column Indices
        for col_idx in range(table.length):
            if col_idx in pk_set:
                continue
            if cached_cols is None or col_idx in cached_cols:
                val = row[col_idx]
                if val is not None:
                    val = bytes(val) if isinstance(val, (bytearray, memoryview)) else val
                    if col_idx in self._col_indices[table_id] and val in self._col_indices[table_id][col_idx]:
                        try:
                            self._col_indices[table_id][col_idx][val].remove(row)
                        except ValueError:
                            pass

    def _ensure_table(self, table_id: int) -> None:
        """Ensure internal cache and index structures exist for the given table_id."""
        if table_id not in self._cached_rows:
            table = self.tables.get(table_id)
            length = table.length if table is not None else 0
            pk_set = set(table.primary) if table is not None and table.primary else set()
            self._cached_rows[table_id] = []
            self._cached_rows_pos[table_id] = {}
            self._pk_index[table_id] = {}
            self._nodup_index[table_id] = {}
            self._col_indices[table_id] = {col_idx: {} for col_idx in range(length) if col_idx not in pk_set}

    def clear_cache(self) -> None:
        """Clear all in-memory row storage and internal index structures (carried tables stay attached)."""
        self._cached_rows.clear()
        self._cached_rows_pos.clear()
        self._pk_index.clear()
        self._nodup_index.clear()
        self._nodup_complete.clear()
        self._nodup_neg.clear()
        self._col_indices.clear()
        self._deferred_unindexed.clear()
        self._shared_buffer = None
        self._preload_window.clear()
        self._attach_carried_views()

    def _attach_carried_views(self) -> None:
        """Expose each carried table as a view over its snapshot whose local overlay holds the rows since."""
        for table_id, overlay in self._carried_overlays.items():
            reader = self._carried_reader.reader_for(table_id)
            self._cached_rows[table_id] = SharedTableRowSequenceView(reader, table_id)
            self._cached_rows_pos[table_id] = {}
            self._pk_index[table_id] = SharedTablePKView(reader, table_id, local=overlay)
            self._nodup_index[table_id] = {}
            self._col_indices[table_id] = {}

    def _detach_carried(self) -> None:
        """Forget the carried snapshot; the next start reloads those tables from the database."""
        for table_id in self._carried_overlays:
            for cache in (self._cached_rows, self._cached_rows_pos, self._pk_index, self._nodup_index, self._col_indices):
                cache.pop(table_id, None)
        self._carried_overlays = {}
        self._carried_reader = None
        self._carried_unindexed.clear()

    def _drop_uncommitted_carried(self) -> None:
        """Remove rows staged but never committed from the carried overlays (the database does not have them)."""
        for table_id, overlay in self._carried_overlays.items():
            for pk in self.queued_set.get(table_id, ()):
                overlay.pop(pk, None)

    def _carry_rebuildable(self, carried_ids: set[int]) -> bool:
        """True if the carried snapshot and overlays still mirror the database for every carried table."""
        return bool(carried_ids) and set(self._carried_overlays) == carried_ids and self._carried_reader is not None

    def _carry_reusable(self, carried_ids: set[int]) -> bool:
        """True if every carried table has a snapshot and has not outgrown it since (CARRY_RELOAD_RATIO / CARRY_RELOAD_MAX_ROWS)."""
        if not self._carry_rebuildable(carried_ids):
            return False
        for table_id, overlay in self._carried_overlays.items():
            snapshot_rows = self._carried_reader.tables.get(table_id, {}).get("row_count", 0)
            if len(overlay) > self.CARRY_RELOAD_RATIO * max(snapshot_rows, 1):
                return False
            if self.CARRY_RELOAD_MAX_ROWS > 0 and len(overlay) > self.CARRY_RELOAD_MAX_ROWS:
                return False
        return True

    def _preload_chunk_rows(self, table: Table) -> int:
        """Bounded rows fetched per preload DB page so a chunk stays within `preload_flush_bytes` and target page bytes."""
        cached_cols = getattr(table, "cached_columns", None)
        if cached_cols is not None and len(cached_cols) < table.length:
            cols = [table.init_columns[i] for i in cached_cols]
        else:
            cols = table.init_columns
        est_var = sum(estimate_column_bytes(c) for c in cols)
        est_row_bytes = max(table.length * 9 + 32, table.length * 9 + 32 + est_var // 2)
        budget = min(self.preload_flush_bytes, self.PRELOAD_TARGET_CHUNK_BYTES)
        by_budget = max(1, budget // max(1, est_row_bytes))
        return min(self.PRELOAD_CHUNK_ROWS, by_budget)

    def _split_chunk_by_budget(
        self,
        col_count: int,
        chunk: list[tuple[SafeDataType, ...]],
    ) -> Iterator[tuple[list[tuple[SafeDataType, ...]], int]]:
        """Yield `(sub_chunk, est_bytes)` whole when it fits `preload_flush_bytes`, or drained into smaller sub-chunks."""
        if not chunk:
            return
        chunk_bytes = estimate_packed_bytes(col_count, chunk)
        if chunk_bytes <= self.preload_flush_bytes or len(chunk) <= 1:
            holder = [chunk]
            del chunk
            yield holder.pop(), chunk_bytes
            return
        avg_row_bytes = max(1, chunk_bytes // len(chunk))
        sub_size = max(1, self.preload_flush_bytes // avg_row_bytes)
        # Drain in order from the back so the original list shrinks as sub-chunks are emitted
        chunk.reverse()
        while chunk:
            sub: list[tuple[SafeDataType, ...]] = []
            for _ in range(sub_size):
                if not chunk:
                    break
                sub.append(chunk.pop())
            sub_bytes = estimate_packed_bytes(col_count, sub)
            holder = [sub]
            del sub
            yield holder.pop(), sub_bytes

    def _carried_rows_in_memory(self) -> dict[int, list[tuple[SafeDataType, ...]]]:
        """Every row the carried tables currently hold: snapshot rows (minus overlay replacements), then overlay rows.

        Retained as a non-destructive inspection helper; `start_new_db()` streams rebuilds chunk-by-chunk via
        `_rebuild_carried_from_memory()` / `_iter_carried_rebuild_chunks()` instead of materializing all rows.
        """
        rows_by_table: dict[int, list[tuple[SafeDataType, ...]]] = {}
        if self._carried_reader is None:
            return rows_by_table
        for table_id, overlay in self._carried_overlays.items():
            table = self.tables[table_id]
            pk_fn = self._pk_getters.get(table_id) or itemgetter(*table.primary)
            rows: list[tuple[SafeDataType, ...]] = []
            for row in self._carried_reader.iter_rows(table_id):
                if overlay and self._sanitize_key(pk_fn(row)) in overlay:
                    continue
                rows.append(row)
            rows.extend(overlay.values())
            rows_by_table[table_id] = rows
        return rows_by_table

    def _iter_carried_rebuild_chunks(
        self,
        table_id: int,
        old_reader: SharedTableSegments,
        overlay: dict[Any, tuple[SafeDataType, ...]],
        chunk_rows: int,
    ) -> Iterator[list[tuple[SafeDataType, ...]]]:
        """Stream a carried table's snapshot rows (minus overlay replacements) then overlay rows in bounded chunks.

        Each old segment is unmapped as soon as its rows are consumed so peak memory stays bounded during
        overlay-triggered rebuilds instead of materializing the whole table on the Python heap.
        """
        table = self.tables[table_id]
        pk_fn = self._pk_getters.get(table_id) or itemgetter(*table.primary)
        buf: list[tuple[SafeDataType, ...]] = []

        for old_seg in old_reader.segments_for(table_id):
            for row in old_seg.iter_rows(table_id):
                if overlay and self._sanitize_key(pk_fn(row)) in overlay:
                    continue
                buf.append(row)
                if len(buf) >= chunk_rows:
                    holder = [buf]
                    buf = []
                    yield holder.pop()
            if len(old_seg.tables) == 1:
                # Carried segments hold a single table: release the consumed mapping immediately
                old_seg.close()

        while overlay:
            _, row = overlay.popitem()
            buf.append(row)
            if len(buf) >= chunk_rows:
                holder = [buf]
                buf = []
                yield holder.pop()

        if buf:
            holder = [buf]
            buf = []
            yield holder.pop()

    def _pack_carried_table(
        self,
        table: Table,
        chunk_iter: Iterable[list[tuple[SafeDataType, ...]]],
        carried_segments: SharedTableSegments,
        fallback_segments: SharedTableSegments,
        heap_fallback: set[int],
    ) -> bool | None:
        """Pack one carried table incrementally from `chunk_iter` into `carried_segments`.

        Returns:
            True if at least one row was packed into `carried_segments`, None if `chunk_iter` yielded no rows,
            or False if `SharedTableBuilder.build()` failed (in which case any earlier chunks of `table` are
            transferred into `fallback_segments` and remaining rows are cached on the heap without losing state).
        """
        from core.globalstuff import reclaim_system_memory

        table_id = table.table_id
        buf: list[tuple[SafeDataType, ...]] = []
        buf_bytes = 0
        packed_any = False

        def _flush_buf() -> bool:
            nonlocal buf, buf_bytes, packed_any
            if not buf:
                return True
            builder = SharedTableBuilder(mode=self.hugepages)
            builder.add_table(table_id, table.length, table.primary, buf)
            try:
                reader = builder.build()
            except Exception as e:
                logger.warning(
                    f"[TECachedDB] Failed to build the carried table {table.table_name}'s shared buffer: {e}. Using the heap."
                )
                reader = None
            if reader is None:
                return False
            carried_segments.add_segment(reader)
            packed_any = True
            buf = []
            buf_bytes = 0
            reclaim_system_memory()
            return True

        def _fallback_to_heap() -> None:
            nonlocal buf, buf_bytes
            prior_segs = carried_segments.drop_table(table_id, close=False)
            if prior_segs:
                for seg in prior_segs:
                    fallback_segments.add_segment(seg)
                self._attach_shared_views(fallback_segments.reader_for(table_id), table_id)
            heap_fallback.add(table_id)
            for proj_row in buf:
                self._cache_row(table, proj_row)
            buf = []
            buf_bytes = 0

        build_failed = False
        for raw_chunk in chunk_iter:
            if not raw_chunk:
                continue
            if build_failed:
                for proj_row in raw_chunk:
                    self._cache_row(table, proj_row)
                del raw_chunk
                continue
            for chunk, chunk_bytes in self._split_chunk_by_budget(table.length, raw_chunk):
                if build_failed:
                    for proj_row in chunk:
                        self._cache_row(table, proj_row)
                    del chunk
                    continue
                if buf and buf_bytes + chunk_bytes > self.preload_flush_bytes:
                    if not _flush_buf():
                        _fallback_to_heap()
                        build_failed = True
                        for proj_row in chunk:
                            self._cache_row(table, proj_row)
                        del chunk
                        continue
                if not buf:
                    buf = chunk
                else:
                    buf.extend(chunk)
                del chunk
                buf_bytes += chunk_bytes
                if buf_bytes >= self.preload_flush_bytes:
                    if not _flush_buf():
                        _fallback_to_heap()
                        build_failed = True
            del raw_chunk

        if build_failed:
            return False
        if buf:
            if not _flush_buf():
                _fallback_to_heap()
                return False
        return True if packed_any else None

    def _pack_empty_carried_table(self, table: Table, carried_segments: SharedTableSegments) -> bool:
        """Pack an empty 0-row carried segment so all carried tables have a snapshot when at least one is non-empty."""
        builder = SharedTableBuilder(mode=self.hugepages)
        builder.add_table(table.table_id, table.length, table.primary, [])
        try:
            reader = builder.build()
        except Exception as e:
            logger.warning(
                f"[TECachedDB] Failed to build the carried table {table.table_name}'s shared buffer: {e}. Using the heap."
            )
            return False
        if reader is None:
            return False
        carried_segments.add_segment(reader)
        return True

    def _rebuild_carried_from_memory(
        self,
        old_reader: SharedTableSegments,
        old_overlays: dict[int, dict[Any, tuple[SafeDataType, ...]]],
        fallback_segments: SharedTableSegments,
        heap_fallback: set[int],
    ) -> None:
        """Repack carried tables from their old segments + overlays in chunks, releasing old segments as they drain."""
        new_segments = SharedTableSegments()
        packed_ids: list[int] = []
        empty_ids: list[int] = []
        try:
            for table_id in list(old_overlays):
                overlay = old_overlays.pop(table_id)
                table = self.tables[table_id]
                self._ensure_table(table_id)
                chunk_rows = self._preload_chunk_rows(table)
                chunk_iter = self._iter_carried_rebuild_chunks(table_id, old_reader, overlay, chunk_rows)
                status = self._pack_carried_table(table, chunk_iter, new_segments, fallback_segments, heap_fallback)
                if status is True:
                    packed_ids.append(table_id)
                elif status is None:
                    empty_ids.append(table_id)
        finally:
            old_reader.close()

        if packed_ids:
            for table_id in empty_ids:
                if self._pack_empty_carried_table(self.tables[table_id], new_segments):
                    packed_ids.append(table_id)
            self._carried_reader = new_segments
            self._carried_overlays = {t_id: {} for t_id in packed_ids}
            self._attach_carried_views()

    def _tracks_committed_pks(self, table_id: int) -> bool:
        """Carried tables find committed rows through their overlay, so they skip the `_committed_pks` copy."""
        return table_id not in self._carried_overlays

    def _build_carried(self, carried_rows: dict[int, list[tuple[SafeDataType, ...]]]) -> None:
        """Pack preloaded carried tables into their own long-lived multi-segment buffer and attach their views.

        Each table is packed in chunks bounded by `preload_flush_bytes`, releasing heap rows as segments are
        built. Any table that fails to pack falls back to the heap (with earlier segments transferred if needed)
        and is omitted from `_carried_overlays`, making the next start reload all carried tables.
        """
        segments = SharedTableSegments()
        fallback_segments = SharedTableSegments()
        heap_fallback: set[int] = set()
        packed_ids: list[int] = []
        empty_ids: list[int] = []
        for table_id in list(carried_rows):
            table = self.tables[table_id]
            self._ensure_table(table_id)
            rows = carried_rows.pop(table_id)
            if not rows:
                empty_ids.append(table_id)
                continue
            status = self._pack_carried_table(table, [rows], segments, fallback_segments, heap_fallback)
            del rows
            if status is True:
                packed_ids.append(table_id)
            elif status is None:
                empty_ids.append(table_id)
            else:
                break
        if packed_ids:
            for table_id in empty_ids:
                if self._pack_empty_carried_table(self.tables[table_id], segments):
                    packed_ids.append(table_id)
        if not segments:
            return
        self._carried_reader = segments
        self._carried_overlays = {t_id: {} for t_id in packed_ids}
        self._attach_carried_views()

    def _measure_table_size(self, table: Table, min_vid: int | None) -> int:
        """Return cached or fresh `db.table_size()` estimate in bytes (0 on unknown/error)."""
        cached = self._measured_sizes.get(table.table_id)
        if cached is not None:
            return cached
        if self.db is None:
            return 0
        try:
            size = int(self.db.table_size(table, getattr(table, "cached_columns", None), min_vid) or 0)
        except Exception:
            size = 0
        self._measured_sizes[table.table_id] = size
        return size

    def _index_packed_nodup_table(self, table: Table, readers: Sequence[Any]) -> None:
        """Populate `_nodup_index[table_id]` from packed shared-memory readers of a `no_duplicate=True` table."""
        if not table.no_duplicate:
            return
        t_id = table.table_id
        for reader in readers:
            for proj_row in reader.iter_rows(t_id):
                self._index_nodup_row(table, proj_row)

    def start_new_db(self, db: Callable[[], Any] | type[Any], is_worker: bool = False) -> None:
        """Start or restart database connection and preload cached tables.

        Args:
            db: Database class or factory callable (e.g., MariaDB or MockDB).
            is_worker: If True, connects dedicated DB socket but retains inherited shared huge-page buffer.
        """
        if is_worker:
            # A forked worker never owns the parent's background commit
            self._pending = None
            self._pending_error = None
            self.async_commits = False
        if is_worker and (self._shared_buffer is not None or self._carried_reader is not None):
            if getattr(self, "db", None) is not None:
                try:
                    self.db.close()
                except Exception:
                    pass
            with subprocess_quiet():
                self.db = db()
            self.queued_view = {}
            self._nodup_neg.clear()
            self._deferred_unindexed.clear()
            self._carried_unindexed.clear()
            self._upkeep_due = True
            for table_id, table in self.tables.items():
                self.queued_set[table_id] = {}
                self.queued_update[table_id] = []
                self._queued_sec_indexes[table_id] = {idx_cols: {} for idx_cols in self._table_sec_indexes.get(table_id, ())}
                self._queued_single_col_indexes[table_id] = {col_idx: {} for col_idx in self._table_single_col_indexes.get(table_id, ())}
                self._ensure_table(table_id)
                if table.no_duplicate:
                    self._committed_nodup_keys[table_id] = {}
                if getattr(table, "init_primary", ()) == ("hash",) or table.table_name == "m_ast_hash":
                    self._committed_pks[table_id] = set()
                if self.db is not None:
                    try:
                        self.next_id[table_id] = self.db.get_next_id(table)
                    except Exception as e:
                        logger.warning(f"[TECachedDB] Could not read the next id of {table.table_name}: {e}")
            self.update_in_mem_indexes = True
            return

        # Rows still queued from an unfinished version never reached the database
        self.wait_for_commit()
        self._drop_uncommitted_carried()
        super().start_new_db(db, is_worker=is_worker)
        self.clear_cache()
        self._deferred_unindexed.clear()
        self._carried_unindexed.clear()
        self.update_in_mem_indexes = True
        self._upkeep_due = True
        # Decided before anything is preloaded or carried: a table the ceiling excludes is not cached at all
        self._preload_failed = set()
        self._apply_cache_ceiling()

        carried_ids = {
            t.table_id for t in self.tables.values() if t.table_name in self.CARRIED_TABLES and self._is_cached(t)
        } if self.hugepages != "off" else set()
        reuse_carried = self._carry_reusable(carried_ids)
        rebuilt_carried = False
        t_rebuild = 0.0
        segments = SharedTableSegments()
        heap_fallback_tables: set[int] = set()

        # An overlay that outgrew its snapshot is repacked with it chunk-by-chunk from memory instead of reloading
        if not reuse_carried and self._carry_rebuildable(carried_ids):
            t_rebuild = time.perf_counter()
            old_reader = self._carried_reader
            old_overlays = self._carried_overlays
            for table_id in old_overlays:
                for cache in (self._cached_rows, self._cached_rows_pos, self._pk_index, self._nodup_index, self._col_indices):
                    cache.pop(table_id, None)
            self._carried_reader = None
            self._carried_overlays = {}
            self._carried_unindexed.clear()
            self._rebuild_carried_from_memory(old_reader, old_overlays, segments, heap_fallback_tables)
            rebuilt_carried = True
        elif not reuse_carried:
            self._detach_carried()

        skip_carried_load = reuse_carried or rebuilt_carried
        carried_segments = SharedTableSegments()
        carried_packed_ids: list[int] = []
        carried_empty_ids: list[int] = []
        persisted_carried_hits: set[int] = set()
        parallel_done_ids: set[int] = set()

        min_active_vid = self._get_min_active_vid()
        # Rows read but not packed yet, and the shared-memory bytes they are estimated to take. A batch is
        # packed and dropped from the heap as soon as it reaches `preload_flush_bytes`, splitting large tables
        # across multiple segments so peak heap stays bounded to one chunk.
        pending: dict[int, list[tuple[SafeDataType, ...]]] = {}
        pending_bytes = 0
        pack_shared = self.hugepages != "off"

        carried_cache_root = resolve_carried_cache_root(self.carried_cache_dir) if pack_shared else None
        instance_hash: str | None = None
        if carried_cache_root is not None and carried_ids and not skip_carried_load and self.db is not None:
            instance_hash = resolve_db_instance_hash(self.db)
            if instance_hash is not None:
                self._carried_instance_hash = instance_hash

        # 1. Fast-path: mmap persisted local segments for CARRIED_TABLES and delta-sync only new rows
        if not skip_carried_load and carried_cache_root is not None and instance_hash is not None and self.db is not None:
            for t_id in sorted(carried_ids):
                table = self.tables[t_id]
                self._ensure_table(t_id)
                t_dir = table_cache_dir(carried_cache_root, instance_hash, table.table_name)
                chunk_rows = self._preload_chunk_rows(table)
                try:
                    sync_res = try_load_and_sync_persisted(
                        t_dir, table, self.db, chunk_rows, self.preload_flush_bytes, self.hugepages
                    )
                except Exception as exc:
                    logger.warning(f"[TECachedDB] Carried cache sync failed for {table.table_name} ({exc}); reloading.")
                    invalidate_table_cache(t_dir)
                    sync_res = None
                if sync_res is not None:
                    readers_list, base_rows, delta_rows = sync_res
                    for r in readers_list:
                        carried_segments.add_segment(r)
                    carried_packed_ids.append(t_id)
                    persisted_carried_hits.add(t_id)
                    self._record_preload_metadata(table, min_active_vid)
                    logger.info(
                        f"[TECachedDB] Mapped persisted {table.table_name}: {base_rows:,} cached + "
                        f"{delta_rows:,} delta rows in {len(readers_list)} segment(s)."
                    )

        # 2. Multi-core parallel preload for cold CARRIED_TABLES and large te_cached tables
        parallel_tasks: list[ParallelTableTask] = []
        if (
            pack_shared
            and self.preload_workers > 1
            and self.db is not None
            and self.db.has_capability(CAP_CONCURRENT_CONNECTIONS)
        ):
            for table in self.tables.values():
                t_id = table.table_id
                if not self._is_cached(table):
                    continue
                is_carried = t_id in carried_ids
                if is_carried and (skip_carried_load or t_id in persisted_carried_hits):
                    continue
                t_min_vid = None if is_carried else (
                    min_active_vid if (self._is_version_scoped(table) and min_active_vid > 0) else None
                )
                est_bytes = self._measure_table_size(table, t_min_vid)
                if not is_carried and est_bytes < self.PARALLEL_PRELOAD_MIN_BYTES:
                    continue
                bounds = self.db.preload_range_bounds(table, getattr(table, "cached_columns", None), t_min_vid)
                if bounds is None or bounds[2] <= bounds[1]:
                    continue
                if is_carried and est_bytes < self.PARALLEL_PRELOAD_MIN_BYTES and (bounds[2] - bounds[1]) < 500_000:
                    continue
                t_dir: Path | None = None
                if is_carried and carried_cache_root is not None and instance_hash is not None:
                    t_dir = table_cache_dir(carried_cache_root, instance_hash, table.table_name)
                    invalidate_table_cache(t_dir)
                    t_dir.mkdir(parents=True, exist_ok=True)
                parallel_tasks.append(
                    ParallelTableTask(
                        table=table,
                        col_idx=bounds[0],
                        min_val=bounds[1],
                        max_val=bounds[2],
                        min_vid=t_min_vid,
                        chunk_rows=self._preload_chunk_rows(table),
                        is_carried=is_carried,
                        cache_dir=t_dir,
                    )
                )

        if parallel_tasks:
            t_par = time.perf_counter()
            parallel_results = run_parallel_preload(self, db, parallel_tasks, self.preload_workers)
            if parallel_results is not None:
                for task in parallel_tasks:
                    t_id = task.table.table_id
                    self._ensure_table(t_id)
                    entries = parallel_results.get(t_id, [])
                    if task.is_carried:
                        if entries:
                            readers_list = [r for r, _fn, _rc, _sz in entries]
                            for r in readers_list:
                                carried_segments.add_segment(r)
                            carried_packed_ids.append(t_id)
                            if task.cache_dir is not None:
                                seg_entries = [
                                    segment_entry_from_meta(t_id, fname, rc, sz, getattr(r, "_pk_bounds", None))
                                    for r, fname, rc, sz in entries
                                    if fname is not None
                                ]
                                total_rows = sum(rc for _r, _fn, rc, _sz in entries)
                                samples = collect_samples_from_readers(task.table, readers_list, task.col_idx)
                                if seg_entries and samples:
                                    write_manifest(
                                        task.cache_dir,
                                        task.table,
                                        task.col_idx,
                                        task.min_val,
                                        task.max_val,
                                        total_rows,
                                        samples,
                                        seg_entries,
                                    )
                        else:
                            carried_empty_ids.append(t_id)
                            if task.table.initial_insert:
                                for row in task.table.initial_insert:
                                    self._cache_row(task.table, self._project_row(task.table, row))
                        self._record_preload_metadata(task.table, min_active_vid)
                        parallel_done_ids.add(t_id)
                    else:
                        if entries:
                            readers_list = [r for r, _fn, _rc, _sz in entries]
                            for r in readers_list:
                                segments.add_segment(r)
                            self._attach_shared_views(segments.reader_for(t_id), t_id)
                            self._index_packed_nodup_table(task.table, readers_list)
                        elif task.table.initial_insert:
                            seed_rows = [self._project_row(task.table, row) for row in task.table.initial_insert]
                            if task.table.no_duplicate:
                                for proj_row in seed_rows:
                                    self._index_nodup_row(task.table, proj_row)
                            chunk_bytes = estimate_packed_bytes(task.table.length, seed_rows)
                            if pending and pending_bytes + chunk_bytes > self.preload_flush_bytes:
                                self._flush_preload_batch(pending, segments, heap_fallback_tables)
                                pending_bytes = 0
                            pending[t_id] = seed_rows
                            pending_bytes += chunk_bytes
                            if pending_bytes >= self.preload_flush_bytes:
                                self._flush_preload_batch(pending, segments, heap_fallback_tables)
                                pending_bytes = 0
                        self._record_preload_metadata(task.table, min_active_vid)
                        parallel_done_ids.add(t_id)
                logger.info(
                    f"[TECachedDB] Parallel-preloaded {len(parallel_done_ids)} large table(s) using "
                    f"{min(self.preload_workers, len(parallel_tasks) * 4)} workers in {time.perf_counter() - t_par:.1f}s."
                )

        for table in self.tables.values():
            table_id = table.table_id
            if (skip_carried_load and table_id in carried_ids) or table_id in persisted_carried_hits or table_id in parallel_done_ids:
                continue
            self._ensure_table(table_id)
            if not (self._is_cached(table) and self.db is not None):
                continue

            chunk_rows = self._preload_chunk_rows(table) if pack_shared else self.PRELOAD_CHUNK_ROWS

            # Carried tables stream straight into dedicated carried segments in bounded chunks
            if table_id in carried_ids:
                try:
                    chunk_iter = self._iter_preload_chunks(table, min_active_vid, chunk_rows)
                    status = self._pack_carried_table(
                        table, chunk_iter, carried_segments, segments, heap_fallback_tables
                    )
                except Exception:
                    carried_segments.close()
                    segments.close()
                    raise
                self._record_preload_metadata(table, min_active_vid)
                if status is True:
                    carried_packed_ids.append(table_id)
                    if carried_cache_root is not None and instance_hash is not None and self.db is not None:
                        bounds = self.db.preload_range_bounds(table, getattr(table, "cached_columns", None), None)
                        if bounds is not None:
                            readers_list = list(carried_segments.segments_for(table_id))
                            samples = collect_samples_from_readers(table, readers_list, bounds[0])
                            if samples:
                                t_dir = table_cache_dir(carried_cache_root, instance_hash, table.table_name)
                                persist_reader_segments(
                                    t_dir, table, readers_list, bounds[0], bounds[1], bounds[2], samples
                                )
                elif status is None:
                    carried_empty_ids.append(table_id)
                    if table.initial_insert:
                        # Empty database: seed rows stay available on heap/segment for this run
                        seed_rows = [self._project_row(table, row) for row in table.initial_insert]
                        for proj_row in seed_rows:
                            self._cache_row(table, proj_row)
                continue

            saw_rows = False
            failed = False
            try:
                for raw_chunk in self._iter_preload_chunks(table, min_active_vid, chunk_rows):
                    if not raw_chunk:
                        continue
                    saw_rows = True
                    if not pack_shared or table_id in heap_fallback_tables:
                        for proj_row in raw_chunk:
                            self._cache_row(table, proj_row)
                        del raw_chunk
                        continue

                    for chunk, chunk_bytes in self._split_chunk_by_budget(table.length, raw_chunk):
                        if table_id in heap_fallback_tables:
                            for proj_row in chunk:
                                self._cache_row(table, proj_row)
                            del chunk
                            continue
                        if table.no_duplicate:
                            for proj_row in chunk:
                                self._index_nodup_row(table, proj_row)
                        if pending and pending_bytes + chunk_bytes > self.preload_flush_bytes:
                            self._flush_preload_batch(pending, segments, heap_fallback_tables)
                            pending_bytes = 0
                        if table_id in heap_fallback_tables:
                            for proj_row in chunk:
                                self._cache_row(table, proj_row)
                            del chunk
                            continue
                        existing = pending.get(table_id)
                        if existing is None:
                            pending[table_id] = chunk
                        else:
                            existing.extend(chunk)
                        del chunk
                        pending_bytes += chunk_bytes
                        if pending_bytes >= self.preload_flush_bytes:
                            self._flush_preload_batch(pending, segments, heap_fallback_tables)
                            pending_bytes = 0
                    del raw_chunk
            except Exception as e:
                if _is_hash_keyed(table) or table.table_name in self.CARRIED_TABLES:
                    # Cached as empty, every hash lookup would miss and mint duplicates: the start must fail
                    carried_segments.close()
                    segments.close()
                    raise
                logger.warning(
                    f"[TECachedDB] Could not preload {table.table_name}: {e}. Reading it straight from the database."
                )
                pending_bytes = self._rollback_failed_preload(table, pending, segments, heap_fallback_tables)
                failed = True

            if failed:
                continue

            self._record_preload_metadata(table, min_active_vid)

            if not saw_rows and table.initial_insert:
                # The table holds no rows: its seed rows are the baseline
                seed_rows = [self._project_row(table, row) for row in table.initial_insert]
                if not pack_shared or table_id in heap_fallback_tables:
                    for proj_row in seed_rows:
                        self._cache_row(table, proj_row)
                else:
                    if table.no_duplicate:
                        for proj_row in seed_rows:
                            self._index_nodup_row(table, proj_row)
                    chunk_bytes = estimate_packed_bytes(table.length, seed_rows)
                    if pending and pending_bytes + chunk_bytes > self.preload_flush_bytes:
                        self._flush_preload_batch(pending, segments, heap_fallback_tables)
                        pending_bytes = 0
                    pending[table_id] = seed_rows
                    pending_bytes += chunk_bytes
                    if pending_bytes >= self.preload_flush_bytes:
                        self._flush_preload_batch(pending, segments, heap_fallback_tables)
                        pending_bytes = 0

        # Nothing to carry on an empty database: the first version keeps the heap cache and its eviction
        if carried_packed_ids:
            for table_id in carried_empty_ids:
                if self._pack_empty_carried_table(self.tables[table_id], carried_segments):
                    carried_packed_ids.append(table_id)
            self._carried_reader = carried_segments
            self._carried_overlays = {t_id: {} for t_id in carried_packed_ids}
            self._attach_carried_views()

        self._flush_preload_batch(pending, segments, heap_fallback_tables)
        self._shared_buffer = segments if segments else None

        for table in self.tables.values():
            t_id = table.table_id
            if t_id in self._carried_overlays or segments.contains_table(t_id) or t_id in self._preload_failed:
                # A packed or carried table resolves committed keys through its segment and overlay instead
                continue
            if table.no_duplicate:
                self._committed_nodup_keys[t_id] = dict(self._nodup_index.get(t_id, {}))
            if getattr(table, "init_primary", ()) == ("hash",) or table.table_name == "m_ast_hash":
                self._committed_pks[t_id] = set(self._pk_index.get(t_id, {}).keys())

        if segments:
            logger.info(
                f"[TECachedDB] Backed {len(segments.tables)} tables ({segments.total_size // (1024*1024)}MB) with "
                f"structured shared memory in {len(segments)} segment(s) "
                f"(page size: {segments.page_size // 1024}KB, mode: {self.hugepages}) and activated zero-copy views."
            )
        if self._carried_overlays:
            carried = ", ".join(
                f"{self.tables[t_id].table_name} {self._carried_reader.tables[t_id]['row_count']:,}+{len(overlay):,}"
                for t_id, overlay in self._carried_overlays.items()
            )
            if reuse_carried:
                how = "Reused"
            elif rebuilt_carried:
                how = f"Rebuilt from memory in {time.perf_counter() - t_rebuild:.1f}s"
            elif persisted_carried_hits:
                how = "Mapped+synced"
            else:
                how = "Loaded"
            logger.info(f"[TECachedDB] {how} carried tables (snapshot+since): {carried}")

    def _record_preload_metadata(self, table: Table, min_active_vid: int) -> None:
        """Record `_preload_window` and `_nodup_complete` after a table finishes preloading cleanly."""
        table_id = table.table_id
        is_v_scoped = self._is_version_scoped(table)
        min_vid = min_active_vid if (is_v_scoped and min_active_vid > 0) else None
        vid_col = self._get_vid_col_idx(table) if getattr(table, "version_scoped", False) else None
        if vid_col is not None:
            self._preload_window[table_id] = (vid_col, min_vid or 0)
        if table.no_duplicate and not is_v_scoped:
            # The query returned every row, so the index answers every deduplication key
            self._nodup_complete.add(table_id)

    def _rollback_failed_preload(
        self,
        table: Table,
        pending: dict[int, list[tuple[SafeDataType, ...]]],
        segments: SharedTableSegments,
        heap_fallback: set[int],
    ) -> int:
        """Discard partial state/segments for a table whose preload failed mid-stream and mark `_preload_failed`."""
        table_id = table.table_id
        self._preload_failed.add(table_id)
        pending.pop(table_id, None)
        segments.drop_table(table_id, close=True)
        heap_fallback.discard(table_id)
        pk_set = set(table.primary) if table.primary else set()
        self._cached_rows[table_id] = []
        self._cached_rows_pos[table_id] = {}
        self._pk_index[table_id] = {}
        self._nodup_index[table_id] = {}
        self._nodup_complete.discard(table_id)
        self._preload_window.pop(table_id, None)
        self._col_indices[table_id] = {c: {} for c in range(table.length) if c not in pk_set}
        return sum(estimate_packed_bytes(self.tables[tid].length, rows) for tid, rows in pending.items())

    def _iter_preload_chunks(
        self,
        table: Table,
        min_active_vid: int,
        chunk_size: int,
    ) -> Iterator[list[tuple[SafeDataType, ...]]]:
        """Stream a cached table's preload window in projected chunks without holding the full table on heap."""
        is_v_scoped = self._is_version_scoped(table)
        cached_cols = getattr(table, "cached_columns", None)
        min_vid = min_active_vid if (is_v_scoped and min_active_vid > 0) else None
        is_partial_query = cached_cols is not None and len(cached_cols) < table.length

        if hasattr(self.db, "select_preload_chunks"):
            rows_normalized = bool(getattr(self.db, "_preload_rows_normalized", False))
            raw_chunks: Iterable[list[tuple[SafeDataType, ...]]] = self.db.select_preload_chunks(
                table, cached_columns=cached_cols, min_vid=min_vid, chunk_size=chunk_size
            )
            for raw_chunk in raw_chunks:
                if not raw_chunk:
                    continue
                if not is_partial_query and rows_normalized and type(raw_chunk) is list and type(raw_chunk[0]) is tuple:
                    holder = [raw_chunk]
                    del raw_chunk
                    yield holder.pop()
                    continue
                pending_raw = list(raw_chunk)
                del raw_chunk
                pending_raw.reverse()
                projected: list[tuple[SafeDataType, ...]] = []
                while pending_raw:
                    row = pending_raw.pop()
                    if is_partial_query:
                        projected.append(self._reconstruct_partial_row(table, row, cached_cols))
                    else:
                        projected.append(self._project_row(table, row))
                holder = [projected]
                del projected
                yield holder.pop()
            return

        # Fallback for drivers/test doubles implementing only `select_preload()`
        raw_rows = self.db.select_preload(table, cached_columns=cached_cols, min_vid=min_vid)
        if not raw_rows:
            return
        pending_raw = list(raw_rows)
        del raw_rows
        pending_raw.reverse()
        step = max(1, int(chunk_size))
        while pending_raw:
            projected = []
            for _ in range(step):
                if not pending_raw:
                    break
                row = pending_raw.pop()
                if is_partial_query:
                    projected.append(self._reconstruct_partial_row(table, row, cached_cols))
                else:
                    projected.append(self._project_row(table, row))
            holder = [projected]
            del projected
            yield holder.pop()

    def _load_preload_rows(self, table: Table, min_active_vid: int) -> list[tuple[SafeDataType, ...]]:
        """Read a cached table's preload window from the database and project its rows.

        Retained for direct callers; `start_new_db()` streams via `_iter_preload_chunks()` to bound heap usage.
        """
        table_id = table.table_id
        rows: list[tuple[SafeDataType, ...]] = []
        try:
            for chunk in self._iter_preload_chunks(table, min_active_vid, self.PRELOAD_CHUNK_ROWS):
                rows.extend(chunk)
        except Exception as e:
            if _is_hash_keyed(table) or table.table_name in self.CARRIED_TABLES:
                raise
            logger.warning(
                f"[TECachedDB] Could not preload {table.table_name}: {e}. Reading it straight from the database."
            )
            self._preload_failed.add(table_id)
            return []
        self._record_preload_metadata(table, min_active_vid)
        return rows

    def _attach_shared_views(self, reader: Any, table_id: int) -> None:
        """Expose a packed table through zero-copy views over its segment(s), dropping its heap structures.

        The segment(s) answer primary-key probes and scans, so the heap keeps no rows, positions or column
        index for it; rows staged afterwards land in the views' local overlay.
        """
        self._cached_rows[table_id] = SharedTableRowSequenceView(reader, table_id)
        self._cached_rows_pos[table_id] = {}
        self._pk_index[table_id] = SharedTablePKView(reader, table_id)
        self._col_indices[table_id] = {}
        self._committed_pks[table_id] = set()
        self._committed_nodup_keys[table_id] = {}

    def _flush_preload_batch(
        self,
        pending: dict[int, list[tuple[SafeDataType, ...]]],
        segments: SharedTableSegments,
        heap_fallback: set[int] | None = None,
    ) -> None:
        """Pack the preloaded rows held on the heap into a shared-memory segment and free them.

        Called while preloading as soon as buffered chunks reach `preload_flush_bytes`, and once more for
        the remainder: a large table spans multiple segments while peak heap stays bounded to one chunk.
        A segment that cannot be allocated falls back cleanly to the heap cache without corrupting earlier
        packed segments of the same table.
        """
        if not pending:
            return
        try:
            builder = SharedTableBuilder(mode=self.hugepages)
            for t_id, rows in pending.items():
                table = self.tables[t_id]
                builder.add_table(t_id, table.length, table.primary, rows)
            reader = builder.build()
        except Exception as e:
            logger.warning(f"[TECachedDB] Failed to pack a preload batch into shared memory: {e}. Falling back to standard heap.")
            reader = None
        if reader is None:
            for t_id, rows in pending.items():
                if heap_fallback is not None:
                    heap_fallback.add(t_id)
                table = self.tables[t_id]
                for proj_row in rows:
                    self._cache_row(table, proj_row)
            pending.clear()
            return
        segments.add_segment(reader)
        for t_id in pending:
            self._attach_shared_views(segments.reader_for(t_id), t_id)
        # The rows now live in the segment: release the heap copy before the next chunks/tables are read
        pending.clear()
        from core.globalstuff import reclaim_system_memory
        reclaim_system_memory()

    def _cache_row(self, table: Table, proj_row: tuple[SafeDataType, ...]) -> None:
        """Append a preloaded row to the heap cache and index it."""
        table_id = table.table_id
        pos = len(self._cached_rows[table_id])
        self._cached_rows[table_id].append(proj_row)
        if table.primary and all(proj_row[i] is not None for i in table.primary):
            pk = self._pk_of(table_id, proj_row)
            self._cached_rows_pos[table_id][pk] = pos
        self._index_row(table, proj_row)

    def start(self, tables: Sequence[Table] | Table, db: Callable[[], Any] | type[Any]) -> None:
        """Initialize Table Engine, connect to database, and preload cached tables.

        Args:
            tables: Single Table instance or sequence of Table instances.
            db: Database class or factory callable (e.g., MariaDB or MockDB).
        """
        super().start(tables, db)

    def _find_in_deferred_staged(
        self, table: Table, table_id: int, columns: tuple[SafeDataType, ...]
    ) -> tuple[SafeDataType, ...] | None:
        """Check `queued_set[table_id]` when deferred or unindexed staged rows were kept out of cache indices."""
        if table_id not in self._deferred_unindexed:
            return None
        staged = self.queued_set.get(table_id)
        if not staged:
            return None
        if table.no_duplicate:
            q_row = self._find_in_staged_dict(table, table_id, columns, staged, check_committed_nodup=False)
            if q_row is not None and self._match_columns(table, q_row, columns):
                return q_row
            return None
        for q_row in staged.values():
            if self._match_columns(table, q_row, columns):
                return q_row
        return None

    def get(
        self,
        table_id: int,
        columns: tuple[SafeDataType, ...],
    ) -> tuple[SafeDataType, ...] | None:
        """Query single row matching non-None column filter criteria.

        For tables where `table.te_cached` is configured, resolves entirely from in-memory
        cache and internal indices with zero database SELECT queries.

        Args:
            table_id: Target table identifier integer.
            columns: Row filter tuple with None positions acting as wildcards.

        Returns:
            Matching row tuple or None.
        """
        table = self.tables[table_id]
        if not self._is_cached(table):
            return super().get(table_id, columns)

        self._ensure_table(table_id)

        # 1. Primary Key Fast-Path
        pk_specified = all(columns[i] is not None for i in table.primary)
        if pk_specified:
            pk = self._pk_of(table_id, columns)
            row = self._pk_index[table_id].get(pk)
            if row is not None and self._match_columns(table, row, columns):
                return row
            if table_id in self._deferred_unindexed:
                staged = self.queued_set.get(table_id)
                if staged:
                    q_row = (
                        self._find_in_staged_dict(table, table_id, columns, staged, check_committed_nodup=False)
                        if table.no_duplicate
                        else staged.get(pk)
                    )
                    if q_row is not None and self._match_columns(table, q_row, columns):
                        return q_row
            if self._shared_buffer is not None:
                shared_row = self._shared_buffer.get_row_by_pk(table_id, pk)
                if shared_row is not None and self._match_columns(table, shared_row, columns):
                    return shared_row
            if self._is_version_scoped(table) and self.db is not None and not self._miss_is_final(table_id, columns, pk):
                return self._select_with_pending(table_id, columns)
            return None

        # 2. Deduplication Key Fast-Path (no_duplicate=True)
        if table.no_duplicate and len(columns) > 1 and all(c is not None for c in columns[1:]):
            assigned_id = self._committed_nodup_id(table_id, columns)
            if assigned_id is not None:
                row = (assigned_id, *columns[1:])
                if self._match_columns(table, row, columns):
                    return row
            q_row = self._find_in_deferred_staged(table, table_id, columns)
            if q_row is not None:
                return q_row
            return None

        # 3. Column Index Accelerated Path
        indexed_cols = [
            (col_idx, val) for col_idx, val in enumerate(columns)
            if val is not None and col_idx in self._col_indices[table_id]
        ]
        if indexed_cols:
            # Pick column index with smallest candidate pool
            best_candidates: list[tuple[SafeDataType, ...]] | None = None
            for col_idx, val in indexed_cols:
                col_dict = self._col_indices[table_id].get(col_idx)
                if col_dict is not None:
                    lookup_val = bytes(val) if isinstance(val, (bytearray, memoryview)) else val
                    candidates = col_dict.get(lookup_val)
                    if candidates is None:
                        best_candidates = None
                        break
                    if best_candidates is None or len(candidates) < len(best_candidates):
                        best_candidates = candidates

            if best_candidates is not None:
                for row in best_candidates:
                    if self._match_columns(table, row, columns):
                        return row

            q_row = self._find_in_deferred_staged(table, table_id, columns)
            if q_row is not None:
                return q_row

            # If not matched in staged index, check shared buffer if table is preloaded
            if self._shared_buffer is not None and self._shared_buffer.contains_table(table_id):
                shared_row = self._shared_buffer.scan_matching(table_id, columns)
                if shared_row is not None:
                    return shared_row

            if self._is_version_scoped(table) and self.db is not None:
                return self._select_with_pending(table_id, columns)
            return None

        # 4. In-Memory Linear Scan Fallback with Hoisted Filters
        has_shared = self._shared_buffer is not None and self._shared_buffer.contains_table(table_id)
        is_shared_view = isinstance(self._cached_rows.get(table_id), SharedTableRowSequenceView)

        if is_shared_view:
            # Cached rows is a view over shared buffer: first scan appended rows, then shared buffer
            view = self._cached_rows[table_id]
            if getattr(view, "_appended", None):
                for row in view._appended:
                    if self._match_columns(table, row, columns):
                        return row
            if has_shared:
                shared_row = self._shared_buffer.scan_matching(table_id, columns)
                if shared_row is not None:
                    return shared_row
        else:
            non_none_filters = [
                (i, bytes(val) if isinstance(val, (bytearray, memoryview)) else val)
                for i, val in enumerate(columns)
                if val is not None
            ]
            if not non_none_filters:
                if self._cached_rows[table_id]:
                    return self._cached_rows[table_id][0]
            else:
                cached_cols = getattr(table, "cached_columns", None)
                is_full_cached = cached_cols is None or len(cached_cols) == table.length
                for row in self._cached_rows[table_id]:
                    if is_full_cached:
                        match = True
                        for i, match_val in non_none_filters:
                            if row[i] != match_val:
                                match = False
                                break
                        if match:
                            return row
                    else:
                        if self._match_columns(table, row, columns):
                            return row

            if has_shared:
                shared_row = self._shared_buffer.scan_matching(table_id, columns)
                if shared_row is not None:
                    return shared_row

        q_row = self._find_in_deferred_staged(table, table_id, columns)
        if q_row is not None:
            return q_row

        if self._is_version_scoped(table) and self.db is not None:
            return self._select_with_pending(table_id, columns)

        return None

    def _committed_nodup_id(self, table_id: int, columns: tuple[SafeDataType, ...]) -> int | None:
        """The id a no-duplicate key already has in the database, or None when the key is new.

        The in-memory indices answer this while they hold every row of the table. Once they were purged
        (`clear_cache()`, `commit(update_in_mem_indexes=False)`), a key they miss is resolved with one
        targeted read and memoized in `_committed_nodup_keys`, so staging it cannot mint a second id for
        content the database already stores (duplicate m_file_name rows, m_file_blob unique-key violations).
        """
        key = self._sanitize_key(columns[1:])
        assigned_id = self._nodup_index.get(table_id, {}).get(key)
        if assigned_id is not None:
            return assigned_id
        keys_map = self._committed_nodup_keys.get(table_id)
        if keys_map is not None and key in keys_map:
            return keys_map[key]
        if (table_id in self._nodup_complete and not self.distributed) or self.db is None:
            return None
        neg = self._nodup_neg.get(table_id)
        if neg and key in neg:
            return None
        table = self.tables[table_id]
        filter_cols = (None, *columns[1:]) + (None,) * (table.length - len(columns))
        row = self._db_read((table_id,), self.db.select, table, filter_cols)
        if not row:
            if not self.distributed:
                self._committed_nodup_keys.setdefault(table_id, {})[key] = None
            return None
        self._committed_nodup_keys.setdefault(table_id, {})[key] = row[0]
        return row[0]

    def _miss_is_final(self, table_id: int, columns: tuple[SafeDataType, ...], pk: Any) -> bool:
        """Whether a primary-key miss needs no database read: the key's version is inside the preloaded window,
        whose rows are all cached or staged, and it is not a row committed and evicted from the heap since.

        Saves one query per lookup of a version not written yet (e.g. the current version's checkpoint row of
        every unchanged file).
        """
        window = self._preload_window.get(table_id)
        if window is None or not self.update_in_mem_indexes:
            return False
        version = columns[window[0]]
        if type(version) is not int or version < window[1]:
            return False
        if self.distributed and version != self.current_commit_id and version != window[1]:
            # Peers write the versions between the base and this node's own after the preload
            return False
        return pk not in self._committed_pks.get(table_id, ())

    def prefetch_nodup(self, table_id: int, rows: Iterable[tuple[SafeDataType, ...]]) -> None:
        """Resolve the no-duplicate keys of `rows` (column tuples as `get()` / `set()` take them, id column None)
        with chunked database reads, so the lookups that follow need none.

        Only distributed mode reads: peers insert rows after this node's preload, so a key the cache misses is
        otherwise read on its own (`_committed_nodup_id()`). Keys the cache, the staging or an earlier lookup
        answers are skipped; the rest are read `NODUP_PREFETCH_CHUNK` values at a time with `select_in()` on the
        first key column (the remaining key columns are matched here). Hits go to `_committed_nodup_keys`
        (ids never change), misses to `_nodup_neg` until this engine's next commit of the table.
        """
        table = self.tables.get(table_id)
        if (
            not self.distributed
            or self.db is None
            or table is None
            or not table.no_duplicate
            or table.length < 2
            or not self._is_cached(table)
        ):
            return
        index = self._nodup_index.get(table_id, {})
        staged = self.queued_set.get(table_id, {})
        keys_map = self._committed_nodup_keys.setdefault(table_id, {})
        neg = self._nodup_neg.setdefault(table_id, set())
        wanted: dict[Any, None] = {}
        for row in rows:
            if len(row) < 2 or any(c is None for c in row[1:]):
                continue
            key = self._sanitize_key(tuple(row[1:]))
            if key in index or key in staged or key in keys_map or key in neg:
                continue
            wanted[key] = None
        if not wanted:
            return
        lengths = {len(k) for k in wanted}
        values = list(dict.fromkeys(k[0] for k in wanted))
        chunk = max(1, int(self.NODUP_PREFETCH_CHUNK))
        for start in range(0, len(values), chunk):
            found = self._db_read((table_id,), self.db.select_in, table, 1, tuple(values[start:start + chunk]))
            for db_row in found or ():
                for n in lengths:
                    key = self._sanitize_key(tuple(db_row[1:1 + n]))
                    if key in wanted:
                        keys_map[key] = db_row[0]
        for key in wanted:
            if key not in keys_map:
                neg.add(key)

    def set(
        self,
        table_id: int,
        columns: tuple[SafeDataType, ...],
    ) -> tuple[SafeDataType, ...]:
        """Stage an insert row in local memory, handling deduplication and sequence generation.

        Synchronizes in-memory caches and indices in real time for cached tables.

        Args:
            table_id: Target table identifier integer.
            columns: Row data tuple matching table column schema.

        Returns:
            Complete resolved row tuple.
        """
        table = self.tables[table_id]
        if not self._is_cached(table):
            return super().set(table_id, columns)

        if not self.update_in_mem_indexes:
            # Not indexed: the cache no longer holds every row of the window
            self._preload_window.pop(table_id, None)
            if table_id in self._carried_overlays:
                # Its overlay misses this row: the commit that takes it records it (`_take_staged()`)
                self._carried_unindexed.add(table_id)
            if table.no_duplicate and len(columns) > 1 and all(c is not None for c in columns[1:]):
                # Staging is not indexed, but a key the database already has must still resolve to its row
                existing_id = self._committed_nodup_id(table_id, columns)
                if existing_id is not None:
                    return (existing_id, *columns[1:])
            if table.primary and not table.no_duplicate and columns[0] is not None:
                pk = self._pk_of(table_id, columns)
                existing_row = self._pk_index.get(table_id, {}).get(pk)
                if existing_row is not None:
                    proj_row = self._project_row(table, columns)
                    if existing_row == proj_row:
                        return columns
            if table.no_duplicate:
                self._forget_nodup_miss(table_id, columns)
            return super().set(table_id, columns)

        self._ensure_table(table_id)

        if table.no_duplicate:
            key = self._sanitize_key(columns[1:])
            cached_id = self._nodup_index[table_id].get(key)
            if cached_id is not None:
                return (cached_id, *columns[1:])

            # Check staged queued_set
            staged_id = self.queued_set[table_id].get(key)
            if staged_id is not None:
                return (staged_id, *columns[1:])

            committed_id = self._committed_nodup_id(table_id, columns)
            if committed_id is not None:
                # Already in the database although the index misses it (the cache was purged): cache that row
                # instead of minting a second id for the same key
                row = (committed_id, *columns[1:])
                self._cache_row(table, self._project_row(table, row))
                return row

            if columns[0] is not None:
                assigned_id = columns[0]
                if isinstance(assigned_id, int) and assigned_id >= self.next_id[table_id]:
                    self.next_id[table_id] = assigned_id + 1
                    if table_id in self._id_cursor and assigned_id >= self._id_cursor[table_id]:
                        self._id_cursor[table_id] = assigned_id + 1
            else:
                assigned_id = self._allocate_id(table_id)
            self.queued_set[table_id][key] = assigned_id
            self._forget_nodup_miss(table_id, columns)
            row = (assigned_id, *columns[1:])
            proj_row = self._project_row(table, row)
            pos = len(self._cached_rows[table_id])
            self._cached_rows[table_id].append(proj_row)
            if table.primary:
                pk = self._pk_of(table_id, proj_row)
                self._cached_rows_pos[table_id][pk] = pos
            self._index_row(table, proj_row)
            self._index_staged_row(table_id, row)
            return row

        if columns[0] is None:
            assigned_id = self._allocate_id(table_id)
            row = (assigned_id, *columns[1:])
            self.queued_set[table_id][assigned_id] = row
            proj_row = self._project_row(table, row)
            pos = len(self._cached_rows[table_id])
            self._cached_rows[table_id].append(proj_row)
            if table.primary:
                pk = self._pk_of(table_id, proj_row)
                self._cached_rows_pos[table_id][pk] = pos
            self._index_row(table, proj_row)
            self._index_staged_row(table_id, row)
            return row

        pk = self._pk_of(table_id, columns)

        if _is_hash_keyed(table):
            if pk in self.queued_set[table_id]:
                return self.queued_set[table_id][pk]
            existing_row = self._pk_index[table_id].get(pk)
            if existing_row is not None:
                return existing_row
            if pk in self._committed_pks.get(table_id, set()):
                return columns
        else:
            if pk in self.queued_set[table_id]:
                raise ValueError(f"Duplicate primary key '{pk}' in table '{table.table_name}'")
            existing_row = self._pk_index[table_id].get(pk)
            if existing_row is not None:
                raise ValueError(f"Duplicate primary key '{pk}' in table '{table.table_name}'")

        self.queued_set[table_id][pk] = columns
        self._index_staged_row(table_id, columns)
        if self._is_deferred(table_id):
            # Deferred `m_ast_hash` stays only in `queued_set` until `defer_ast_hash` is cleared, avoiding double storage
            self._deferred_unindexed.add(table_id)
            if table_id in self._carried_overlays:
                self._carried_unindexed.add(table_id)
            return columns
        proj_row = self._project_row(table, columns)
        if table_id in self._carried_overlays:
            # Only primary-key lookups reach a carried table: its overlay (the PK view's local layer) is all it needs
            self._pk_index[table_id][pk] = proj_row
            return columns
        pos = len(self._cached_rows[table_id])
        self._cached_rows[table_id].append(proj_row)
        self._cached_rows_pos[table_id][pk] = pos
        self._index_row(table, proj_row)
        return columns

    def update(
        self,
        table_id: int,
        columns: tuple[SafeDataType, ...],
    ) -> tuple[SafeDataType, ...]:
        """Stage a row update in local memory and update in-memory cache and indices.

        Args:
            table_id: Target table identifier integer.
            columns: Fully resolved row tuple to update.

        Returns:
            The input columns tuple.
        """
        table = self.tables[table_id]
        super().update(table_id, columns)

        if self._is_cached(table) and self.update_in_mem_indexes:
            self._ensure_table(table_id)
            pk = self._pk_of(table_id, columns)
            existing_row = self._pk_index[table_id].get(pk)
            proj_row = self._project_row(table, columns)
            if existing_row is not None:
                if existing_row != proj_row:
                    self._unindex_row(table, existing_row)
                    pos = self._cached_rows_pos[table_id].get(pk)
                    if pos is not None and pos < len(self._cached_rows[table_id]) and self._cached_rows[table_id][pos] == existing_row:
                        self._cached_rows[table_id][pos] = proj_row
                    else:
                        try:
                            self._cached_rows[table_id].remove(existing_row)
                        except ValueError:
                            pass
                        pos = len(self._cached_rows[table_id])
                        self._cached_rows[table_id].append(proj_row)
                        self._cached_rows_pos[table_id][pk] = pos
                    self._index_row(table, proj_row)
            else:
                pos = len(self._cached_rows[table_id])
                self._cached_rows[table_id].append(proj_row)
                self._cached_rows_pos[table_id][pk] = pos
                self._index_row(table, proj_row)

        return columns

    def _forget_nodup_miss(self, table_id: int, columns: tuple[SafeDataType, ...]) -> None:
        """A key being staged is no longer absent: drop it from the remembered misses (`_nodup_neg`)."""
        neg = self._nodup_neg.get(table_id)
        if neg:
            neg.discard(self._sanitize_key(tuple(columns[1:])))

    def _take_staged(self, table_ids: Iterable[int]) -> CommitBatch | None:
        """`TEDirectDB._take_staged()`, then forget the remembered no-duplicate misses of every table it took:
        a miss never outlives this engine's next commit of its table."""
        batch = super()._take_staged(table_ids)
        if batch is not None:
            self._upkeep_due = True
            self._deferred_unindexed.difference_update(batch.staged)
            for t_id in batch.staged:
                self._nodup_neg.pop(t_id, None)
            unindexed = self._carried_unindexed.intersection(batch.staged)
            if unindexed:
                # Rows staged while indexing was off are not in the overlay yet; indexed ones are already
                self._record_carried({
                    t_id: list(batch.staged[t_id][0].items()) for t_id in unindexed if t_id in batch.table_ids
                })
                self._carried_unindexed.difference_update(unindexed)
        return batch

    def _record_carried(self, committed: dict[int, list[tuple[Any, tuple[SafeDataType, ...]]]]) -> None:
        """Add rows taken by a commit to the carried overlays (the rows staged while indexing was off)."""
        for t_id, items in committed.items():
            overlay = self._carried_overlays.get(t_id)
            if overlay is None:
                continue
            table = self.tables[t_id]
            for pk, row in items:
                overlay[self._sanitize_key(pk)] = self._project_row(table, row)

    def _evict_committed_rows(self, table_id: int) -> None:
        """Drop a write-heavy table's committed rows from the heap, keeping their keys for deduplication.

        Rows preloaded into a shared buffer stay reachable through its views, so only rows staged since then
        move to `_committed_pks` (copying every shared key into a set took seconds per commit). Carried tables
        keep their rows: they are the snapshot extension the next version reuses. A table without cache
        structures (e.g. after `clear_cache()`) is left alone: recreating only some of them made `_ensure_table()`
        skip the rest, and the next `set()` failed on `_col_indices`.

        Rows still staged (deferred `m_ast_hash` rows, or rows no commit took yet) are not in the database:
        they stay cached and their keys stay out of `_committed_pks`, which would make the commit that takes
        them skip them. The column index is rebuilt from the rows kept, so it never references evicted rows;
        `_nodup_index` keeps its keys (they are the deduplication keys).
        """
        if table_id in self._carried_overlays or table_id not in self._cached_rows:
            return
        if self._is_deferred(table_id):
            # Every staged row is held back from commits: none of them is in the database yet
            return
        table = self.tables[table_id]
        staged = self.queued_set.get(table_id)
        keep = staged if staged and not table.no_duplicate else None
        committed = self._committed_pks.setdefault(table_id, set())
        pk_index = self._pk_index.get(table_id)
        kept_rows: list[tuple[SafeDataType, ...]] = []
        if isinstance(pk_index, SharedTablePKView):
            for pk, row in zip(pk_index._local.keys(), pk_index._local.values()) if keep is not None else ():
                if pk in keep:
                    kept_rows.append(row)
            committed.update(pk for pk in pk_index.drain_local() if keep is None or pk not in keep)
        else:
            if pk_index:
                if keep is None:
                    committed.update(pk_index.keys())
                else:
                    for pk, row in pk_index.items():
                        if pk in keep:
                            kept_rows.append(row)
                        else:
                            committed.add(pk)
            self._pk_index[table_id] = {}
        rows = self._cached_rows.get(table_id)
        if isinstance(rows, SharedTableRowSequenceView):
            rows.drop_appended()
            self._col_indices[table_id] = {}
        else:
            self._cached_rows[table_id] = []
            pk_set = set(table.primary) if table.primary else set()
            self._col_indices[table_id] = {c: {} for c in range(table.length) if c not in pk_set}
        self._cached_rows_pos[table_id] = {}
        for row in kept_rows:
            self._cache_row(table, row)

    def commit(self, table_id: int, update_in_mem_indexes: bool = True) -> None:
        """Flush staged insert and update operations for target table to database.

        Args:
            table_id: Target table identifier integer.
            update_in_mem_indexes: If False, clears target table from in-memory cache structures.
        """
        super().commit(table_id, update_in_mem_indexes=update_in_mem_indexes)
        if not update_in_mem_indexes and table_id in self.tables:
            self._preload_window.pop(table_id, None)
            self._cached_rows.pop(table_id, None)
            self._cached_rows_pos.pop(table_id, None)
            self._pk_index.pop(table_id, None)
            self._nodup_index.pop(table_id, None)
            self._nodup_complete.discard(table_id)
            self._nodup_neg.pop(table_id, None)
            self._col_indices.pop(table_id, None)
            self._attach_carried_views()
        elif update_in_mem_indexes and table_id in self.tables:
            # Write-heavy deduplicated/bridge tables are evicted from heap on commit to bound RAM
            if self.tables[table_id].table_name in self.WRITE_HEAVY_TABLES:
                self._evict_committed_rows(table_id)

    def commit_all(self, max_workers: int | None = None, update_in_mem_indexes: bool = True) -> None:
        """Flush staged operations across ALL tables and optionally clear in-memory caches.

        With `async_commits` the rows are written by a background thread: the cache upkeep below (write-heavy
        eviction) runs meanwhile, as if the write had landed, and any database read of those tables
        waits for it (`_db_read()`).

        A call that takes no batch returns once the previous commit is joined when nothing was committed since
        the last eviction and trim (`_upkeep_due`).

        Args:
            max_workers: Maximum concurrent worker threads.
            update_in_mem_indexes: If False, immediately evacuates all in-memory caches and indices.
        """
        self.wait_for_commit()
        t_start = time.perf_counter()
        batch = self._take_staged(tuple(self.tables))
        if batch is None and update_in_mem_indexes and not self._upkeep_due:
            # Nothing staged and nothing committed since the last upkeep: eviction and trim would find nothing
            return
        background = batch is not None and self._background_commit_allowed(update_in_mem_indexes)
        if background:
            self._submit(batch, max_workers)
        elif batch is not None:
            # On failure the tables not committed are back in staging (see _restore_batch) and the error propagates
            self._write_batch(batch, max_workers)
        t_written = time.perf_counter()
        if not update_in_mem_indexes:
            self.clear_cache()
        else:
            # Bound RAM by purging write-heavy tables from heap cache while retaining compact deduplication keys
            for t_id, tbl in self.tables.items():
                if tbl.table_name in self.WRITE_HEAVY_TABLES:
                    self._evict_committed_rows(t_id)
        # Committed rows are freed by reference counting: return the freed C heap pages without a full GC pass
        from core.globalstuff import trim_heap
        trim_heap()
        self._upkeep_due = False
        elapsed = time.perf_counter() - t_start
        if batch is not None and not background and elapsed >= 2.0:
            logger.info(
                f"[TECachedDB] commit_all: {batch.rows:,} staged rows written in {t_written - t_start:.1f}s, "
                f"cache upkeep {elapsed - (t_written - t_start):.1f}s; slowest tables: {batch.slowest_tables()}"
            )

    def _on_background_commit_done(self, batch: CommitBatch) -> None:
        """Log a background commit that took a while, with how much of it the caller still had to wait for."""
        if batch.write_s >= 2.0:
            logger.info(
                f"[TECachedDB] background commit: {batch.rows:,} staged rows written in {batch.write_s:.1f}s "
                f"({max(0.0, batch.write_s - batch.wait_s):.1f}s overlapped, {batch.wait_s:.1f}s waited); "
                f"slowest tables: {batch.slowest_tables()}"
            )

    def _restore_batch(self, batch: CommitBatch, failed_ids: Any = None) -> None:
        """Put uncommitted tables back into staging, re-caching rows the commit had already evicted from the heap."""
        super()._restore_batch(batch, failed_ids)
        if any(t_id in self._carried_overlays for t_id in batch.restored):
            # The database may hold part of these rows: the carried snapshot can no longer be trusted
            self._detach_carried()
        for t_id in batch.restored:
            if self.queued_set.get(t_id) and (
                (t_id not in self._carried_overlays and not self.update_in_mem_indexes)
                or self._is_deferred(t_id)
            ):
                self._deferred_unindexed.add(t_id)
        if not self.update_in_mem_indexes:
            return
        for table, ins_payload, _upd in batch.tables_data:
            t_id = table.table_id
            if (
                t_id not in batch.restored
                or not ins_payload
                or not self._is_cached(table)
                or table.table_name not in self.WRITE_HEAVY_TABLES
            ):
                continue
            self._ensure_table(t_id)
            for row in ins_payload:
                proj_row = self._project_row(table, row)
                if table.primary and all(proj_row[i] is not None for i in table.primary):
                    pk = self._pk_of(t_id, proj_row)
                    if self._pk_index[t_id].get(pk) is not None:
                        continue
                    self._committed_pks.get(t_id, set()).discard(pk)
                self._cache_row(table, proj_row)

    def discard_carried(self) -> None:
        """Forget the carried tables' snapshot and overlays (rows were deleted outside the TableEngine,
        e.g. an interrupted version rolled back); the next start reloads them from the database."""
        self._detach_carried()
        root = resolve_carried_cache_root(self.carried_cache_dir)
        if root is not None and self._carried_instance_hash:
            for tbl_name in self.CARRIED_TABLES:
                invalidate_table_cache(table_cache_dir(root, self._carried_instance_hash, tbl_name))

    def close(self) -> None:
        """Safely clean up in-memory cache structures and close DB connection (carried tables are kept)."""
        self.wait_for_commit()
        self._drop_uncommitted_carried()
        self.clear_cache()
        self.update_in_mem_indexes = True
        super().close()
