"""table_engine/carried_cache.py - Persistent local disk cache & delta sync for CARRIED_TABLES.

Persists packed `SharedTableReader` segments for append-only carried tables (such as `m_ast_hash`)
under `<cache_root>/te_carried/<db_instance_hash>/<table_name>/`, keyed by the database's
`m_db_instance` fingerprint. On startup, segments are `mmap`-ed read-only in milliseconds, validated
against live DB bounds and boundary sample rows, and synced incrementally for rows above
`max_delta_id` instead of reloading the entire table over the network.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from db_engine.base import CAP_PERSISTENT
from table_engine.shared_buffer import (
    SHARED_BUFFER_MAGIC,
    SharedTableBuilder,
    SharedTableReader,
    SharedTableSegments,
)

if TYPE_CHECKING:
    from core.TableHandling import Table

logger = logging.getLogger(__name__)

_MANIFEST_VERSION = 1
_MANIFEST_NAME = "manifest.json"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _encode_val(val: Any) -> Any:
    """Encode SafeDataType (including bytes/tuple keys) into JSON-safe representation."""
    if val is None or isinstance(val, (int, float, bool, str)):
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(val)).decode("ascii")}
    if isinstance(val, tuple):
        return {"__tup__": [_encode_val(x) for x in val]}
    return val


def _decode_val(obj: Any) -> Any:
    """Inverse of `_encode_val()`."""
    if isinstance(obj, dict):
        if "__b64__" in obj:
            return base64.b64decode(obj["__b64__"])
        if "__tup__" in obj:
            return tuple(_decode_val(x) for x in obj["__tup__"])
    return obj


def resolve_carried_cache_root(configured_dir: Path | str | bool | None = None) -> Path | None:
    """Resolve base directory for persistent carried-table segments, or None when disabled."""
    if configured_dir is False:
        return None
    if configured_dir is not None and str(configured_dir).strip():
        return Path(configured_dir).expanduser()
    try:
        from cache_engine import cache_root
        return cache_root() / "te_carried"
    except Exception:
        return Path("~/.cache/kernelinfo").expanduser() / "te_carried"


def resolve_db_instance_hash(db: Any) -> str | None:
    """Return the active persistent database's sanitized `m_db_instance.instance_hash`, or None."""
    if db is None:
        return None
    try:
        if not db.has_capability(CAP_PERSISTENT):
            return None
        from core.DBLayout import m_db_instance

        row = db.select(m_db_instance, (None,) * m_db_instance.length)
        if not row or not row[0]:
            return None
        raw = str(row[0]).strip()
        if not raw:
            return None
        return _SAFE_ID_RE.sub("_", raw)[:64]
    except Exception:
        return None


def table_cache_dir(base_root: Path, instance_hash: str, table_name: str) -> Path:
    """Directory holding persisted carried segments and manifest for `(instance_hash, table_name)`."""
    safe_tbl = _SAFE_ID_RE.sub("_", table_name)
    return base_root / instance_hash / safe_tbl


def invalidate_table_cache(cache_dir: Path) -> None:
    """Delete persisted manifest and `.tehp` segment files for a carried table."""
    try:
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
    except OSError:
        pass


def pk_from_row(table: Table, row: tuple[Any, ...]) -> Any:
    """Extract primary key value/tuple from a full row."""
    if len(table.primary) == 1:
        return row[table.primary[0]]
    return tuple(row[i] for i in table.primary)


def _sample_record(table: Table, row: tuple[Any, ...], delta_col_idx: int) -> dict[str, Any]:
    return {
        "pk": _encode_val(pk_from_row(table, row)),
        "delta_id": int(row[delta_col_idx]),
    }


def _verify_sample_in_db(db: Any, table: Table, delta_col_idx: int, sample: dict[str, Any]) -> bool:
    pk = _decode_val(sample.get("pk"))
    expected_delta = int(sample["delta_id"])
    filt = [None] * table.length
    if len(table.primary) == 1:
        filt[table.primary[0]] = pk
    elif isinstance(pk, tuple) and len(pk) == len(table.primary):
        for col_i, val in zip(table.primary, pk):
            filt[col_i] = val
    else:
        return False
    row = db.select(table, tuple(filt))
    if row is None or row[delta_col_idx] is None:
        return False
    return int(row[delta_col_idx]) == expected_delta


def _load_manifest(cache_dir: Path) -> dict[str, Any] | None:
    m_path = cache_dir / _MANIFEST_NAME
    if not m_path.is_file():
        return None
    try:
        data = json.loads(m_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_manifest(
    cache_dir: Path,
    table: Table,
    delta_col_idx: int,
    min_delta_id: int,
    max_delta_id: int,
    total_rows: int,
    samples: list[dict[str, Any]],
    segment_entries: list[dict[str, Any]],
) -> None:
    """Atomically write `manifest.json` describing the persisted `.tehp` segments."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": _MANIFEST_VERSION,
        "table_name": table.table_name,
        "table_id": table.table_id,
        "col_count": table.length,
        "primary": list(table.primary),
        "delta_col": table.init_columns[delta_col_idx][0],
        "delta_col_idx": delta_col_idx,
        "min_delta_id": int(min_delta_id),
        "max_delta_id": int(max_delta_id),
        "total_rows": int(total_rows),
        "samples": samples,
        "segments": segment_entries,
    }
    m_path = cache_dir / _MANIFEST_NAME
    tmp = cache_dir / f"{_MANIFEST_NAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, m_path)


def segment_entry_from_meta(
    table_id: int,
    filename: str,
    rows: int,
    nbytes: int,
    pk_bounds: dict[int, tuple[Any, Any]] | None,
) -> dict[str, Any]:
    """Build one segment descriptor dict for `manifest.json`."""
    entry: dict[str, Any] = {"file": filename, "rows": int(rows), "bytes": int(nbytes)}
    bounds = (pk_bounds or {}).get(table_id)
    if bounds is not None:
        entry["min_pk"] = _encode_val(bounds[0])
        entry["max_pk"] = _encode_val(bounds[1])
    return entry


def persist_reader_segments(
    cache_dir: Path,
    table: Table,
    readers: list[SharedTableReader],
    delta_col_idx: int,
    min_delta_id: int,
    max_delta_id: int,
    samples: list[dict[str, Any]],
) -> bool:
    """Write in-memory `SharedTableReader` segments of `table` to `cache_dir` and write `manifest.json`."""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = []
        total_rows = 0
        for idx, reader in enumerate(readers):
            meta = reader.tables.get(table.table_id, {})
            rc = int(meta.get("row_count", 0))
            if rc == 0:
                continue
            fname = f"seg_{idx:04d}.tehp"
            nbytes = reader.write_to_file(cache_dir / fname)
            total_rows += rc
            entries.append(
                segment_entry_from_meta(table.table_id, fname, rc, nbytes, getattr(reader, "_pk_bounds", None))
            )
        if not entries:
            invalidate_table_cache(cache_dir)
            return False
        write_manifest(cache_dir, table, delta_col_idx, min_delta_id, max_delta_id, total_rows, samples, entries)
        return True
    except Exception as exc:
        logger.warning(f"[TECachedDB] Could not persist carried cache for {table.table_name}: {exc}")
        invalidate_table_cache(cache_dir)
        return False


def try_load_and_sync_persisted(
    cache_dir: Path,
    table: Table,
    db: Any,
    chunk_rows: int,
    flush_bytes: int,
    hugepages: str,
) -> tuple[list[SharedTableReader], int, int] | None:
    """Validate persisted carried segments, `mmap` them, and delta-sync rows above `max_delta_id`.

    Returns `(readers, base_rows, delta_rows)` on cache hit, or `None` if no valid persisted cache
    exists (invalidating stale/corrupted files on mismatch).
    """
    manifest = _load_manifest(cache_dir)
    if manifest is None:
        return None
    table_id = table.table_id
    if (
        manifest.get("version") != _MANIFEST_VERSION
        or manifest.get("table_name") != table.table_name
        or manifest.get("table_id") != table_id
        or manifest.get("col_count") != table.length
        or manifest.get("primary") != list(table.primary)
    ):
        invalidate_table_cache(cache_dir)
        return None

    seg_entries = manifest.get("segments")
    if not isinstance(seg_entries, list) or not seg_entries:
        invalidate_table_cache(cache_dir)
        return None

    delta_col_idx = manifest.get("delta_col_idx")
    if not isinstance(delta_col_idx, int) or not (0 <= delta_col_idx < table.length):
        invalidate_table_cache(cache_dir)
        return None

    bounds = db.preload_range_bounds(table)
    if bounds is None or bounds[0] != delta_col_idx:
        invalidate_table_cache(cache_dir)
        return None
    _col_idx, db_min_id, db_max_id = bounds

    cached_min_id = manifest.get("min_delta_id")
    cached_max_id = manifest.get("max_delta_id")
    if cached_min_id is None or cached_max_id is None:
        invalidate_table_cache(cache_dir)
        return None
    if db_min_id != int(cached_min_id) or db_max_id < int(cached_max_id):
        invalidate_table_cache(cache_dir)
        return None

    samples = manifest.get("samples") or []
    if not samples:
        invalidate_table_cache(cache_dir)
        return None
    for sample in samples:
        if not _verify_sample_in_db(db, table, delta_col_idx, sample):
            invalidate_table_cache(cache_dir)
            return None

    # Map existing segment files read-only
    readers: list[SharedTableReader] = []
    base_rows = 0
    try:
        for entry in seg_entries:
            seg_path = cache_dir / str(entry["file"])
            if not seg_path.is_file() or seg_path.stat().st_size != int(entry["bytes"]):
                raise ValueError("segment size mismatch")
            pk_bounds: dict[int, tuple[Any, Any]] | None = None
            if "min_pk" in entry and "max_pk" in entry:
                pk_bounds = {table_id: (_decode_val(entry["min_pk"]), _decode_val(entry["max_pk"]))}
            reader = SharedTableReader.from_file(seg_path, pk_bounds=pk_bounds)
            if (
                bytes(reader.mv[:4]) != SHARED_BUFFER_MAGIC
                or reader.tables.get(table_id, {}).get("row_count") != int(entry["rows"])
            ):
                reader.close()
                raise ValueError("segment header/row count mismatch")
            readers.append(reader)
            base_rows += int(entry["rows"])
    except Exception:
        for r in readers:
            r.close()
        invalidate_table_cache(cache_dir)
        return None

    if db_max_id <= int(cached_max_id):
        return readers, base_rows, 0

    # Incremental delta sync for rows committed since `cached_max_id`
    delta_rows = 0
    new_entries: list[dict[str, Any]] = list(seg_entries)
    next_seg_idx = len(new_entries)
    buf: list[tuple[Any, ...]] = []
    buf_bytes = 0
    max_seen_delta = int(cached_max_id)
    last_sample: dict[str, Any] | None = None

    from table_engine.shared_buffer import estimate_packed_bytes

    def _flush_delta_buf() -> None:
        nonlocal buf, buf_bytes, next_seg_idx, delta_rows
        if not buf:
            return
        fname = f"seg_delta_{next_seg_idx:04d}.tehp"
        next_seg_idx += 1
        seg_path = cache_dir / fname
        builder = SharedTableBuilder(mode=hugepages)
        builder.add_table(table_id, table.length, table.primary, buf)
        res = builder.build_to_file(seg_path)
        if res is None:
            buf = []
            buf_bytes = 0
            return
        pk_b, nbytes = res
        reader = SharedTableReader.from_file(seg_path, pk_bounds=pk_b)
        readers.append(reader)
        new_entries.append(segment_entry_from_meta(table_id, fname, len(buf), nbytes, pk_b))
        delta_rows += len(buf)
        buf = []
        buf_bytes = 0

    try:
        for chunk in db.select_preload_range(
            table,
            delta_col_idx,
            int(cached_max_id) + 1,
            db_max_id,
            chunk_size=chunk_rows,
        ):
            if not chunk:
                continue
            for row in chunk:
                d_val = int(row[delta_col_idx])
                if d_val >= max_seen_delta:
                    max_seen_delta = d_val
                    last_sample = _sample_record(table, row, delta_col_idx)
            c_bytes = estimate_packed_bytes(table.length, chunk)
            if buf and buf_bytes + c_bytes > flush_bytes:
                _flush_delta_buf()
            if not buf:
                buf = list(chunk)
            else:
                buf.extend(chunk)
            buf_bytes += c_bytes
            if buf_bytes >= flush_bytes:
                _flush_delta_buf()
        if buf:
            _flush_delta_buf()
    except Exception:
        for r in readers:
            r.close()
        raise

    if delta_rows > 0:
        updated_samples = list(samples[:1])
        if last_sample is not None:
            updated_samples.append(last_sample)
        write_manifest(
            cache_dir,
            table,
            delta_col_idx,
            int(cached_min_id),
            max_seen_delta,
            base_rows + delta_rows,
            updated_samples,
            new_entries,
        )
    return readers, base_rows, delta_rows


def collect_samples_from_readers(
    table: Table,
    readers: list[SharedTableReader],
    delta_col_idx: int,
) -> list[dict[str, Any]]:
    """Inspect packed readers to capture boundary samples `(pk, delta_id)` for manifest validation."""
    samples: list[dict[str, Any]] = []
    seen_pks: set[Any] = set()
    nonempty = [r for r in readers if r.tables.get(table.table_id, {}).get("row_count", 0) > 0]
    if not nonempty:
        return samples
    candidates: list[tuple[Any, ...]] = []
    first_r = nonempty[0]
    candidates.append(first_r.row_at(table.table_id, 0))
    last_r = nonempty[-1]
    last_rc = last_r.tables[table.table_id]["row_count"]
    candidates.append(last_r.row_at(table.table_id, last_rc - 1))
    for row in candidates:
        if row[delta_col_idx] is None:
            continue
        pk = pk_from_row(table, row)
        if pk in seen_pks:
            continue
        seen_pks.add(pk)
        samples.append(_sample_record(table, row, delta_col_idx))
    return samples
