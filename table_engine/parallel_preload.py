"""table_engine/parallel_preload.py - Multi-core, multi-connection parallel preload for large cached tables.

Partitions large `te_cached` tables (both `CARRIED_TABLES` on cold start and regular tables above
`PARALLEL_PRELOAD_MIN_BYTES`) into disjoint integer ranges across forked worker processes. Each worker
opens its own database connection via `worker_engine_factory()`, decodes rows on its own CPU core,
packs `SharedTableReader` segments into `memfd_create` descriptors (or persisted `.tehp` files for
`CARRIED_TABLES`), and passes zero-copy handles back to the parent `SharedTableSegments`.
"""
from __future__ import annotations

import logging
import multiprocessing as mp
from multiprocessing.connection import wait as mp_wait
from multiprocessing.reduction import recv_handle, send_handle
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from db_engine import subprocess_quiet, worker_engine_factory
from table_engine.shared_buffer import (
    SharedTableBuilder,
    SharedTableReader,
    estimate_packed_bytes,
)

if TYPE_CHECKING:
    from core.TableHandling import Table

logger = logging.getLogger(__name__)

_WORKER_MAX_FLUSH_BYTES = 512 * 1024 * 1024


class ParallelTableTask(NamedTuple):
    """Preload specification for one table eligible for multi-core range partitioning."""

    table: Table
    col_idx: int
    min_val: int
    max_val: int
    min_vid: int | None
    chunk_rows: int
    is_carried: bool
    cache_dir: Path | None


class ParallelSlice(NamedTuple):
    """One disjoint `[lo, hi]` work unit for a preload worker."""

    task_idx: int
    slice_idx: int
    lo: int
    hi: int


def _build_slices(tasks: list[ParallelTableTask], num_workers: int) -> list[ParallelSlice]:
    slices: list[ParallelSlice] = []
    for task_idx, task in enumerate(tasks):
        span = task.max_val - task.min_val + 1
        if span <= 0:
            continue
        mult = 4 if task.is_carried else 2
        n_slices = max(1, min(span, num_workers * mult))
        for s_idx in range(n_slices):
            lo = task.min_val + (span * s_idx) // n_slices
            hi = task.min_val + (span * (s_idx + 1)) // n_slices - 1
            if lo <= hi:
                slices.append(ParallelSlice(task_idx, s_idx, lo, hi))
    return slices


def _project_chunk(table: Any, raw_chunk: list[tuple[Any, ...]], rows_normalized: bool) -> list[tuple[Any, ...]]:
    from table_engine.te_cached_db import TECachedDB

    cached_cols = getattr(table, "cached_columns", None)
    is_partial = cached_cols is not None and len(cached_cols) < table.length
    if not is_partial:
        if rows_normalized and raw_chunk and type(raw_chunk[0]) is tuple:
            return raw_chunk
        return [TECachedDB._project_row(table, r) for r in raw_chunk]
    return [TECachedDB._reconstruct_partial_row(table, r, cached_cols) for r in raw_chunk]


def _preload_worker_main(
    worker_id: int,
    parent_pid: int,
    db_factory: Any,
    tasks: list[ParallelTableTask],
    hugepages: str,
    worker_flush_bytes: int,
    conn: Any,
) -> None:
    """Worker process entry: pulls `(task_idx, slice_idx, lo, hi)` slices and packs shared segments."""
    worker_db = None
    try:
        with subprocess_quiet():
            worker_db = worker_engine_factory(db_factory)()
        rows_normalized = bool(getattr(worker_db, "_preload_rows_normalized", False))

        buf: list[tuple[Any, ...]] = []
        buf_bytes = 0
        buf_task_idx: int | None = None
        buf_slice_idx: int = 0
        prev_hi: int | None = None
        seg_seq = 0

        def _flush_buf() -> None:
            nonlocal buf, buf_bytes, seg_seq
            if not buf or buf_task_idx is None:
                return
            t = tasks[buf_task_idx]
            tbl = t.table
            builder = SharedTableBuilder(mode=hugepages)
            builder.add_table(tbl.table_id, tbl.length, tbl.primary, buf)
            row_count = len(buf)
            if t.cache_dir is not None:
                fname = f"seg_w{worker_id}_{seg_seq:04d}.tehp"
                seg_path = t.cache_dir / fname
                res = builder.build_to_file(seg_path)
                buf = []
                buf_bytes = 0
                if res is not None:
                    pk_bounds, aligned_size = res
                    conn.send((
                        "file",
                        buf_task_idx,
                        buf_slice_idx,
                        seg_seq,
                        row_count,
                        pk_bounds,
                        str(seg_path),
                        aligned_size,
                    ))
                    seg_seq += 1
            else:
                res = builder.build_to_memfd()
                buf = []
                buf_bytes = 0
                if res is not None:
                    fd, pk_bounds, aligned_size = res
                    try:
                        conn.send((
                            "memfd",
                            buf_task_idx,
                            buf_slice_idx,
                            seg_seq,
                            row_count,
                            pk_bounds,
                            aligned_size,
                        ))
                        send_handle(conn, fd, parent_pid)
                    finally:
                        os.close(fd)
                    seg_seq += 1

        conn.send(("ready", worker_id))
        while True:
            item = conn.recv()
            if item is None:
                _flush_buf()
                break
            task_idx, slice_idx, lo, hi = item
            task = tasks[task_idx]
            # Flush when switching tables or jumping non-contiguously in a PK-ordered table
            if buf and (
                buf_task_idx != task_idx
                or (not task.is_carried and prev_hi is not None and prev_hi + 1 != lo)
            ):
                _flush_buf()

            if buf_task_idx != task_idx:
                buf_task_idx = task_idx
                buf_slice_idx = slice_idx
            elif not buf:
                buf_slice_idx = slice_idx

            for raw_chunk in worker_db.select_preload_range(
                task.table,
                task.col_idx,
                lo,
                hi,
                cached_columns=getattr(task.table, "cached_columns", None),
                min_vid=task.min_vid,
                chunk_size=task.chunk_rows,
            ):
                if not raw_chunk:
                    continue
                proj = _project_chunk(task.table, raw_chunk, rows_normalized)
                del raw_chunk
                c_bytes = estimate_packed_bytes(task.table.length, proj)
                if buf and buf_bytes + c_bytes > worker_flush_bytes:
                    _flush_buf()
                    buf_task_idx = task_idx
                    buf_slice_idx = slice_idx
                if not buf:
                    buf = proj if isinstance(proj, list) else list(proj)
                else:
                    buf.extend(proj)
                del proj
                buf_bytes += c_bytes
                if buf_bytes >= worker_flush_bytes:
                    _flush_buf()
            prev_hi = hi
            conn.send(("slice_done", worker_id))

        conn.send(("done", worker_id))
    except BaseException as exc:
        try:
            conn.send(("error", worker_id, f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
    finally:
        if worker_db is not None:
            try:
                worker_db.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass


def run_parallel_preload(
    te: Any,
    db_factory: Any,
    tasks: list[ParallelTableTask],
    num_workers: int,
) -> dict[int, list[tuple[SharedTableReader, str | None, int, int]]] | None:
    """Execute parallel range preload across forked workers.

    Returns `{table_id: [(reader, filename_or_None, row_count, nbytes), ...]}` sorted by slice/segment
    order on success, or `None` if parallel execution failed so caller can fall back cleanly.
    """
    if not tasks or num_workers <= 1:
        return None

    slices = _build_slices(tasks, num_workers)
    if len(slices) <= 1:
        return None

    active_workers = min(num_workers, len(slices))
    worker_flush_bytes = min(int(te.preload_flush_bytes), _WORKER_MAX_FLUSH_BYTES)
    worker_flush_bytes = max(worker_flush_bytes, 1024 * 1024) if te.preload_flush_bytes >= 1024 * 1024 else te.preload_flush_bytes

    # Close parent DB handle before fork so workers never inherit a live socket
    parent_db = getattr(te, "db", None)
    te.db = None
    if parent_db is not None:
        try:
            parent_db.close()
        except Exception:
            pass

    ctx = mp.get_context("fork")
    parent_pid = os.getpid()
    procs: dict[int, Any] = {}
    conns: dict[int, Any] = {}
    conn_to_wid: dict[Any, int] = {}

    results_by_table: dict[int, list[tuple[int, int, SharedTableReader, str | None, int, int]]] = {
        t.table.table_id: [] for t in tasks
    }
    created_readers: list[SharedTableReader] = []
    slice_iter = iter(slices)
    done_workers: set[int] = set()
    had_error: str | None = None

    try:
        for wid in range(active_workers):
            parent_conn, child_conn = ctx.Pipe(duplex=True)
            p = ctx.Process(
                target=_preload_worker_main,
                args=(
                    wid,
                    parent_pid,
                    db_factory,
                    tasks,
                    te.hugepages,
                    worker_flush_bytes,
                    child_conn,
                ),
            )
            p.start()
            child_conn.close()
            procs[wid] = p
            conns[wid] = parent_conn
            conn_to_wid[parent_conn] = wid

        pending_readers = list(conns.values())
        while pending_readers and had_error is None:
            ready = mp_wait(pending_readers, timeout=1.0)
            if not ready:
                dead = [wid for wid, p in procs.items() if wid not in done_workers and not p.is_alive()]
                if dead:
                    had_error = f"preload worker {dead[0]} exited unexpectedly (exitcode={procs[dead[0]].exitcode})"
                    break
                continue
            for r_conn in ready:
                wid = conn_to_wid[r_conn]
                try:
                    msg = r_conn.recv()
                except EOFError:
                    if wid not in done_workers:
                        had_error = f"preload worker {wid} closed channel unexpectedly"
                    pending_readers.remove(r_conn)
                    continue

                kind = msg[0]
                if kind in ("ready", "slice_done"):
                    nxt = next(slice_iter, None)
                    r_conn.send(nxt)
                elif kind == "memfd":
                    _k, t_idx, s_idx, seq, rc, pk_bounds, aligned_size = msg
                    fd = recv_handle(r_conn)
                    reader = SharedTableReader.from_memfd(fd, pk_bounds=pk_bounds)
                    created_readers.append(reader)
                    results_by_table[tasks[t_idx].table.table_id].append(
                        (s_idx, seq, reader, None, rc, aligned_size)
                    )
                elif kind == "file":
                    _k, t_idx, s_idx, seq, rc, pk_bounds, seg_path, aligned_size = msg
                    reader = SharedTableReader.from_file(seg_path, pk_bounds=pk_bounds)
                    created_readers.append(reader)
                    results_by_table[tasks[t_idx].table.table_id].append(
                        (s_idx, seq, reader, Path(seg_path).name, rc, aligned_size)
                    )
                elif kind == "done":
                    done_workers.add(wid)
                    pending_readers.remove(r_conn)
                elif kind == "error":
                    had_error = str(msg[2])
                    pending_readers.remove(r_conn)
                    break

        if had_error is not None:
            raise RuntimeError(had_error)

        ordered: dict[int, list[tuple[SharedTableReader, str | None, int, int]]] = {}
        for t_id, entries in results_by_table.items():
            entries.sort(key=lambda e: (e[0], e[1]))
            ordered[t_id] = [(r, fname, rc, sz) for _s, _q, r, fname, rc, sz in entries]
        return ordered
    except Exception as exc:
        logger.warning(f"[TECachedDB] Parallel preload failed ({exc}); falling back to sequential preload.")
        for r in created_readers:
            try:
                r.close()
            except Exception:
                pass
        for t in tasks:
            if t.cache_dir is not None:
                from table_engine.carried_cache import invalidate_table_cache
                invalidate_table_cache(t.cache_dir)
        for p in procs.values():
            if p.is_alive():
                p.terminate()
        return None
    finally:
        for conn in conns.values():
            try:
                conn.close()
            except Exception:
                pass
        for p in procs.values():
            p.join(timeout=5.0)
            if p.is_alive():
                p.kill()
                p.join(timeout=2.0)
        with subprocess_quiet():
            te.db = db_factory()
