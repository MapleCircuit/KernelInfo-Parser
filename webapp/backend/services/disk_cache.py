"""webapp/backend/services/disk_cache.py - Persistent cache of derived data (webapp/API.md section 2.14).

Expensive results computed from Git (Kconfig models, indexes, per-release passes, reports) survive
server restarts as gzipped JSON files under ``KERNELINFO_CACHE_DIR`` (default
``~/.cache/kernelinfo``), one directory per namespace. This lives outside the database, which the
webapp never writes (section 2.5).

Rules for callers:
- keys include the repository name and the fingerprint of the producing code (``fingerprint()``);
- failures, partial and timed-out results are never stored.
"""
from __future__ import annotations

import ast
import contextlib
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_SUFFIX = ".json.gz"
_BIN_SUFFIX = ".bin"
_SUFFIXES = (_SUFFIX, _BIN_SUFFIX)
_NAMESPACE_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_KEY_RE = re.compile(r"[0-9a-f]{16,64}")
_DEFAULT_TOTAL_MB = 1024
_GLOBAL_EVICT_INTERVAL_S = 60.0
_GLOBAL_EVICT_WRITES = 32
_GLOBAL_LARGE_WRITE_BYTES = 1 << 20
_GLOBAL_EVICT_LOCK = threading.Lock()
_GLOBAL_WRITE_COUNT = 0
_GLOBAL_EVICT_AT = 0.0

_STAMP_FILE = ".code-fingerprint.json"
_LOCK_FILE = ".code-fingerprint.lock"
_STAMP_VERSION = 1
_STAMP_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_STARTUP_LOCK = threading.Lock()
_EXCLUDED_TOP_DIRS = frozenset(
    {"tests", "unit_test", "tool", "repos", "oauth-data", "nodemap-canvases", "logs", "build", "dist"}
)
_EXCLUDED_PATH_PARTS = frozenset(
    {"__pycache__", "tests", "unit_test", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}
)
_EXCLUDED_FILE_SUFFIXES = (".pyc", ".pyo", ".pyd", ".tmp", ".log")


def _backend_cache_config() -> dict[str, Any]:
    try:
        from webapp.backend.config import get_backend_cache_config
        return get_backend_cache_config()
    except Exception as exc:  # noqa: BLE001 - fall back to defaults if config unavailable
        logger.debug("Using default backend cache config: %s", exc)
        return {"enabled": True, "dir": None, "max_mb": _DEFAULT_TOTAL_MB}


def cache_enabled() -> bool:
    """True when the webapp disk cache is enabled in configuration."""
    return bool(_backend_cache_config().get("enabled", True))


def cache_root() -> Path:
    """Directory holding every namespace (``KERNELINFO_CACHE_DIR``, ``webapp.cache.dir``,
    config ``cache.dir``, else ``~/.cache/kernelinfo``)."""
    cfg_dir = _backend_cache_config().get("dir")
    if cfg_dir is not None:
        return Path(cfg_dir)
    from cache_engine import cache_root as _root
    return _root()


def total_cap_bytes() -> int:
    """Global cap over all namespaces, from ``webapp.cache.max_mb`` (default 1024 MB)."""
    try:
        mb = _backend_cache_config().get("max_mb", _DEFAULT_TOTAL_MB)
        return max(1, int(mb)) << 20
    except (OSError, TypeError, ValueError) as exc:
        logger.debug("Using default disk cache cap: %s", exc)
        return _DEFAULT_TOTAL_MB << 20


_FINGERPRINTS: dict[tuple[str, ...], str] = {}
_FP_LOCK = threading.Lock()


def fingerprint(*paths: str | Path, salt: str = "") -> str:
    """Hash of the source files that shape a cached result (computed once per process).

    A missing file hashes its name, so the fingerprint stays stable but still differs from the
    one of a present file."""
    key = (salt, *(str(p) for p in paths))
    with _FP_LOCK:
        cached = _FINGERPRINTS.get(key)
        if cached is not None:
            return cached
    h = hashlib.sha1(salt.encode())
    for p in paths:
        try:
            h.update(Path(p).read_bytes())
        except OSError:
            h.update(str(p).encode())
    value = h.hexdigest()
    with _FP_LOCK:
        _FINGERPRINTS[key] = value
    return value


def module_fingerprint(*module_files: str | Path, salt: str = "") -> str:
    """``fingerprint()`` of Python source files given relative to the repository root."""
    root = Path(__file__).resolve().parents[3]
    return fingerprint(*(root / p for p in module_files), salt=salt)


class DiskCache:
    """One namespace of the disk cache: ``get(key)`` / ``put(key, obj)``, LRU eviction by mtime.

    ``key`` may be any string: names are hashed unless already a hex digest (which keeps the file
    names of caches that predate this helper, such as ``kconfig-models``)."""

    suffix = _SUFFIX

    def __init__(self, namespace: str, max_bytes: int = 256 << 20, max_entries: int | None = None) -> None:
        if not _NAMESPACE_RE.fullmatch(namespace):
            raise ValueError(f"invalid disk cache namespace: {namespace!r}")
        self.namespace = namespace
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return cache_root() / self.namespace

    @staticmethod
    def file_key(key: str) -> str:
        return key if _KEY_RE.fullmatch(key) else hashlib.sha1(key.encode("utf-8")).hexdigest()

    def path_for(self, key: str) -> Path:
        return self.directory / f"{self.file_key(key)}{self.suffix}"

    def get(self, key: str) -> Any | None:
        if not cache_enabled():
            return None
        path = self.path_for(key)
        try:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        except (ValueError, EOFError, zlib.error, gzip.BadGzipFile):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        except OSError:
            return None
        try:
            os.utime(path)  # least recently used eviction by mtime
        except OSError:
            pass
        return data

    def contains(self, key: str) -> bool:
        if not cache_enabled():
            return False
        return self.path_for(key).is_file()

    def put(self, key: str, obj: Any) -> bool:
        """Store ``obj`` atomically (temporary file, then rename). Never raises; returns success."""
        if not cache_enabled():
            return False
        directory = self.directory
        name = self.file_key(key)
        tmp = directory / f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
        dst = directory / f"{name}{self.suffix}"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as fh:
                json.dump(obj, fh, separators=(",", ":"), allow_nan=False)
            os.replace(tmp, dst)
            try:
                wrote_bytes = dst.stat().st_size
            except OSError:
                wrote_bytes = 0
        except (OSError, TypeError, ValueError) as exc:
            logger.debug("Disk cache %s: %s not stored: %s", self.namespace, name, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        self.evict(wrote_bytes=wrote_bytes, force_global=False)
        return True

    def delete(self, key: str) -> None:
        try:
            self.path_for(key).unlink(missing_ok=True)
        except OSError:
            pass

    def entries(self) -> list[tuple[Path, int, float]]:
        """(path, size, mtime) of the namespace's entries, oldest first."""
        out = []
        try:
            for p in self.directory.glob(f"*{self.suffix}"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append((p, st.st_size, st.st_mtime))
        except OSError:
            return []
        out.sort(key=lambda e: e[2])
        return out

    def size_bytes(self) -> int:
        return sum(size for _p, size, _m in self.entries())

    def evict(self, *, wrote_bytes: int = 0, force_global: bool = True) -> int:
        """Drop the least recently used entries beyond this namespace's caps and the global cap."""
        removed = 0
        with self._lock:
            entries = self.entries()
            total = sum(size for _p, size, _m in entries)
            cap = total_cap_bytes()
            limit = min(self.max_bytes, cap)
            keep_count = self.max_entries if self.max_entries is not None else len(entries)
            while entries and (total > limit or len(entries) > keep_count):
                path, size, _mtime = entries.pop(0)
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
                total -= size
            if _should_evict_global(
                force_global=force_global,
                has_max_entries=self.max_entries is not None,
                wrote_bytes=wrote_bytes,
                cap=cap,
            ):
                removed += _evict_global()
        return removed


class BinaryDiskCache(DiskCache):
    """A namespace of raw byte entries (``get_bytes`` / ``put_bytes``), e.g. assembled indexes written in their
    own format; same LRU eviction and global cap as the JSON entries."""

    suffix = _BIN_SUFFIX

    def get_bytes(self, key: str) -> bytes | None:
        if not cache_enabled():
            return None
        path = self.path_for(key)
        try:
            data = path.read_bytes()
        except OSError:
            return None
        try:
            os.utime(path)
        except OSError:
            pass
        return data

    def put_bytes(self, key: str, data: bytes) -> bool:
        """Store ``data`` atomically. Never raises; returns success."""
        if not cache_enabled():
            return False
        directory = self.directory
        name = self.file_key(key)
        tmp = directory / f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, directory / f"{name}{self.suffix}")
        except OSError as exc:
            logger.debug("Disk cache %s: %s not stored: %s", self.namespace, name, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        self.evict(wrote_bytes=len(data), force_global=False)
        return True

    def get(self, key: str) -> Any | None:
        raise TypeError("BinaryDiskCache holds bytes: use get_bytes()")

    def put(self, key: str, obj: Any) -> bool:
        raise TypeError("BinaryDiskCache holds bytes: use put_bytes()")


def _should_evict_global(*, force_global: bool, has_max_entries: bool, wrote_bytes: int, cap: int) -> bool:
    global _GLOBAL_WRITE_COUNT, _GLOBAL_EVICT_AT
    now = time.monotonic()
    with _GLOBAL_EVICT_LOCK:
        _GLOBAL_WRITE_COUNT += 1
        large_write = wrote_bytes >= _GLOBAL_LARGE_WRITE_BYTES or (cap > 0 and wrote_bytes >= cap // 2)
        due = (
            force_global
            or has_max_entries
            or large_write
            or _GLOBAL_WRITE_COUNT >= _GLOBAL_EVICT_WRITES
            or now - _GLOBAL_EVICT_AT >= _GLOBAL_EVICT_INTERVAL_S
        )
        if due:
            _GLOBAL_WRITE_COUNT = 0
            _GLOBAL_EVICT_AT = now
        return due


def _evict_global() -> int:
    """Keep the sum of every namespace under ``webapp.cache.max_mb`` (oldest files go first)."""
    root = cache_root()
    try:
        files = []
        for p in (q for suffix in _SUFFIXES for q in root.glob(f"*/*{suffix}")):
            try:
                st = p.stat()
            except OSError:
                continue
            files.append((p, st.st_size, st.st_mtime))
    except OSError:
        return 0
    total = sum(s for _p, s, _m in files)
    cap = total_cap_bytes()
    if total <= cap:
        return 0
    files.sort(key=lambda e: e[2])
    removed = 0
    for path, size, _mtime in files:
        if total <= cap:
            break
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
        total -= size
    return removed


def usage() -> list[dict[str, Any]]:
    """Per-namespace size and entry count (used by the status page, G11)."""
    root = cache_root()
    out = []
    try:
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return out
    for d in dirs:
        size = count = 0
        for p in (q for suffix in _SUFFIXES for q in d.glob(f"*{suffix}")):
            try:
                size += p.stat().st_size
                count += 1
            except OSError:
                continue
        out.append({"name": d.name, "entries": count, "bytes": size})
    return out


# --------------------------------------------------------------------------- startup code fingerprint & purge


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _configured_excluded_dirs(root: Path, cache_dir: Path | None) -> tuple[Path, ...]:
    """Runtime output directories (cache, logs) resolved relative to ``root`` to exclude from hashing."""
    excluded: list[Path] = []
    if cache_dir is not None:
        with contextlib.suppress(OSError):
            excluded.append(cache_dir.resolve())
    try:
        from core.config import get_config

        log_cfg = (get_config() or {}).get("logging")
        if isinstance(log_cfg, dict):
            for section in log_cfg.values():
                if isinstance(section, dict):
                    for key in ("dir", "error_dir"):
                        raw = str(section.get(key) or "").strip()
                        if raw:
                            p = Path(raw).expanduser()
                            if not p.is_absolute():
                                p = root / p
                            with contextlib.suppress(OSError):
                                excluded.append(p.resolve())
    except Exception as exc:  # noqa: BLE001 - config may be uninitialized in isolated calls
        logger.debug("Log exclusion lookup skipped: %s", exc)
    return tuple(excluded)


def _is_excluded_path(path: Path, root_resolved: Path, extra_excluded: tuple[Path, ...]) -> bool:
    try:
        resolved = path.resolve()
        rel = resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return True
    parts = rel.parts
    if not parts or parts[0] in _EXCLUDED_TOP_DIRS:
        return True
    for part in parts:
        if part.startswith(".") or part in _EXCLUDED_PATH_PARTS:
            return True
    if path.name.endswith(_EXCLUDED_FILE_SUFFIXES):
        return True
    return any(resolved.is_relative_to(ex) for ex in extra_excluded)


def _resolve_repo_module(
    mod_name: str,
    root: Path,
    top_pkgs: frozenset[str],
    mod_cache: dict[str, tuple[Path, ...]],
) -> tuple[Path, ...]:
    """Resolve a dotted module name to in-repo ``.py`` / ``__init__.py`` files (cached)."""
    if not mod_name:
        return ()
    cached = mod_cache.get(mod_name)
    if cached is not None:
        return cached
    parts = [part for part in mod_name.split(".") if part]
    if not parts or parts[0] not in top_pkgs:
        mod_cache[mod_name] = ()
        return ()
    out: list[Path] = []
    for i in range(1, len(parts) + 1):
        pkg_init = root.joinpath(*parts[:i], "__init__.py")
        if pkg_init.is_file():
            out.append(pkg_init)
    for i in range(len(parts), 0, -1):
        sub = parts[:i]
        found = False
        for cand in (root.joinpath(*sub).with_suffix(".py"), root.joinpath(*sub, "__init__.py")):
            if cand.is_file():
                out.append(cand)
                found = True
        if found:
            break
    res = tuple(dict.fromkeys(out))
    mod_cache[mod_name] = res
    return res


def _imported_repo_paths(
    py_path: Path,
    root: Path,
    root_resolved: Path,
    top_pkgs: frozenset[str],
    mod_cache: dict[str, tuple[Path, ...]],
) -> list[Path]:
    """Parse ``py_path`` once and return candidate in-repo module files it imports."""
    try:
        tree = ast.parse(py_path.read_bytes())
    except (OSError, SyntaxError, ValueError):
        return []
    targets: list[Path] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.extend(_resolve_repo_module(alias.name, root, top_pkgs, mod_cache))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module:
                    targets.extend(_resolve_repo_module(node.module, root, top_pkgs, mod_cache))
                    for alias in node.names:
                        if alias.name != "*":
                            targets.extend(_resolve_repo_module(f"{node.module}.{alias.name}", root, top_pkgs, mod_cache))
            else:
                base = py_path.parent
                for _ in range(node.level - 1):
                    base = base.parent
                try:
                    base_rel = base.resolve().relative_to(root_resolved)
                except (OSError, ValueError):
                    continue
                rel_pkg = ".".join(base_rel.parts)
                if node.module:
                    mod = f"{rel_pkg}.{node.module}" if rel_pkg else node.module
                    targets.extend(_resolve_repo_module(mod, root, top_pkgs, mod_cache))
                    for alias in node.names:
                        if alias.name != "*":
                            targets.extend(_resolve_repo_module(f"{mod}.{alias.name}", root, top_pkgs, mod_cache))
                else:
                    if rel_pkg:
                        targets.extend(_resolve_repo_module(rel_pkg, root, top_pkgs, mod_cache))
                    for alias in node.names:
                        if alias.name != "*":
                            target = f"{rel_pkg}.{alias.name}" if rel_pkg else alias.name
                            targets.extend(_resolve_repo_module(target, root, top_pkgs, mod_cache))
    return targets


def collect_backend_tracked_files(repo_root: Path | None = None, *, cache_dir: Path | None = None) -> list[Path]:
    """Deterministically collect tracked webapp backend source, static data, and imported in-repo modules.

    Sorted by relative POSIX path; excludes ``__pycache__/``, ``.pyc``/``.pyo``, test directories,
    dotfiles/dotdirs, and runtime cache/log/repo output directories.
    """
    root = Path(repo_root) if repo_root is not None else _repo_root()
    try:
        root_resolved = root.resolve()
    except OSError:
        return []
    effective_cache = cache_dir if cache_dir is not None else cache_root()
    extra_excluded = _configured_excluded_dirs(root_resolved, effective_cache)
    try:
        top_pkgs = frozenset(
            p.name
            for p in root_resolved.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name not in _EXCLUDED_TOP_DIRS
        )
    except OSError:
        top_pkgs = frozenset()

    backend_dir = root_resolved / "webapp" / "backend"
    data_dir = backend_dir / "data"

    tracked: dict[str, Path] = {}
    queue: list[Path] = []
    if backend_dir.is_dir():
        for p in sorted(backend_dir.rglob("*.py")):
            if not _is_excluded_path(p, root_resolved, extra_excluded):
                queue.append(p.resolve())
    if data_dir.is_dir():
        for p in sorted(data_dir.rglob("*")):
            if p.is_file() and not _is_excluded_path(p, root_resolved, extra_excluded):
                rel = p.resolve().relative_to(root_resolved).as_posix()
                tracked[rel] = p.resolve()

    visited: set[Path] = set()
    mod_cache: dict[str, tuple[Path, ...]] = {}
    while queue:
        py_path = queue.pop()
        if py_path in visited:
            continue
        visited.add(py_path)
        if not py_path.is_file() or _is_excluded_path(py_path, root_resolved, extra_excluded):
            continue
        resolved = py_path.resolve()
        rel = resolved.relative_to(root_resolved).as_posix()
        tracked[rel] = resolved
        for target in _imported_repo_paths(resolved, root_resolved, root_resolved, top_pkgs, mod_cache):
            t_res = target.resolve()
            if t_res not in visited:
                queue.append(t_res)

    return [tracked[rel] for rel in sorted(tracked)]


def compute_backend_code_fingerprint(repo_root: Path | None = None, *, cache_dir: Path | None = None) -> str:
    """Compute deterministic SHA-256 over tracked webapp backend sources, data, and imported modules."""
    root = Path(repo_root) if repo_root is not None else _repo_root()
    root_resolved = root.resolve()
    files = collect_backend_tracked_files(root_resolved, cache_dir=cache_dir)
    h = hashlib.sha256(b"kip-backend-cache-fp-v1\0")
    for path in files:
        rel = path.relative_to(root_resolved).as_posix()
        h.update(rel.encode("utf-8", "surrogateescape"))
        h.update(b"\0")
        try:
            h.update(path.read_bytes())
        except OSError:
            h.update(b"<unreadable>")
        h.update(b"\0")
    return h.hexdigest()


def _read_fingerprint_stamp(stamp_path: Path) -> tuple[str | None, str]:
    """Return ``(hex_fingerprint, status)`` where status is ``'ok'``, ``'missing stamp'``, or ``'corrupt stamp'``."""
    if stamp_path.is_symlink():
        return None, "corrupt stamp"
    if not stamp_path.exists():
        return None, "missing stamp"
    if not stamp_path.is_file():
        return None, "corrupt stamp"
    try:
        raw = stamp_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None, "corrupt stamp"
    if not isinstance(data, dict) or data.get("version") != _STAMP_VERSION:
        return None, "corrupt stamp"
    fp = data.get("fingerprint")
    if not isinstance(fp, str) or not _STAMP_FP_RE.fullmatch(fp):
        return None, "corrupt stamp"
    return fp, "ok"


def _write_fingerprint_stamp(root: Path, fp: str) -> None:
    """Atomically persist ``fp`` to ``root / _STAMP_FILE`` via temporary file + ``os.replace``."""
    stamp_path = root / _STAMP_FILE
    if stamp_path.is_dir() and not stamp_path.is_symlink():
        shutil.rmtree(stamp_path, ignore_errors=True)
    elif stamp_path.is_symlink():
        with contextlib.suppress(OSError):
            stamp_path.unlink(missing_ok=True)
    tmp = root / f".code-fingerprint.{os.getpid()}.{threading.get_ident()}.tmp"
    payload = json.dumps({"version": _STAMP_VERSION, "fingerprint": fp}, separators=(",", ":")) + "\n"
    try:
        root.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        os.replace(tmp, stamp_path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _startup_file_lock(root: Path) -> Iterator[None]:
    """Serialize startup cache inspection/purge across worker processes and threads."""
    with _STARTUP_LOCK:
        if fcntl is None:
            yield
            return
        root.mkdir(parents=True, exist_ok=True)
        lock_path = root / _LOCK_FILE
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _close_cache_engines(root: Path) -> None:
    """Close or discard in-process ``cache_engine`` spaces targeting ``root`` before disk deletion."""
    try:
        import cache_engine

        engines = list(getattr(cache_engine, "_INSTANCES", {}).values())
        if not engines:
            with contextlib.suppress(Exception):
                engines = [cache_engine.get_cache_engine()]
        for eng in engines:
            discard_scope = getattr(eng, "discard_scope", None)
            if callable(discard_scope):
                with contextlib.suppress(Exception):
                    discard_scope(root)
            else:
                with contextlib.suppress(Exception):
                    eng.close()
    except Exception as exc:  # noqa: BLE001 - best-effort engine cleanup
        logger.debug("Cache engine cleanup skipped: %s", exc)


def _count_tree_files(path: Path) -> int:
    count = 0
    try:
        for _root, _dirs, files in os.walk(path):
            count += len(files)
    except OSError:
        pass
    return max(1, count)


def _purge_cache_directory(root: Path) -> int:
    """Remove all stale cache entries/directories under ``root`` except lock and stamp metadata."""
    purged = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.name == _LOCK_FILE:
            continue
        if entry.name == _STAMP_FILE and not entry.is_dir():
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                purged += _count_tree_files(entry)
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
                purged += 1
        except OSError:
            continue
    return purged


def clear_in_memory_caches() -> None:
    """Clear all webapp backend in-memory caches (including those hydrated at startup or from disk)."""
    with _FP_LOCK:
        _FINGERPRINTS.clear()

    app_mod = sys.modules.get("webapp.backend.app")
    if app_mod is not None and hasattr(app_mod, "_INDEX_CACHE"):
        with contextlib.suppress(Exception):
            app_mod._INDEX_CACHE.clear()

    clearers: list[Any] = []
    try:
        from webapp.backend.services import sync_service
        clearers.append(sync_service.clear_parse_dependent_caches)
    except Exception as exc:  # noqa: BLE001
        logger.debug("sync_service cache clear skipped: %s", exc)

    for mod_path, attr in (
        ("webapp.backend.services.cve_service", "clear_cache"),
        ("webapp.backend.services.kapi_service", "clear_cache"),
        ("webapp.backend.services.kbuild_index_service", "clear_cache"),
        ("webapp.backend.services.source_index", "clear_cache"),
        ("webapp.backend.services.insights_service", "clear_cache"),
        ("webapp.backend.services.commit_relations", "clear_cache"),
        ("webapp.backend.services.git_service", "clear_cache"),
        ("webapp.backend.services.maintainer_service", "clear_cache"),
        ("webapp.backend.routers.versions", "clear_caches"),
        ("webapp.backend.routers.system", "clear_cache"),
    ):
        try:
            mod = sys.modules.get(mod_path)
            if mod is None:
                mod = __import__(mod_path, fromlist=[attr])
            fn = getattr(mod, attr, None)
            if callable(fn):
                clearers.append(fn)
        except Exception as exc:  # noqa: BLE001
            logger.debug("In-memory cache clear registration skipped for %s: %s", mod_path, exc)

    try:
        from webapp.backend.services.jobs import jobs
        clearers.append(jobs.clear_done)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Job cache clear skipped: %s", exc)

    api_common = sys.modules.get("api.routers.common")
    if api_common is not None:
        docs_svc = getattr(api_common, "_docs_service", None)
        if docs_svc is not None and hasattr(docs_svc, "clear_cache"):
            clearers.append(docs_svc.clear_cache)

    docs_router = sys.modules.get("webapp.backend.routers.docs")
    if docs_router is not None:
        docs_svc = getattr(docs_router, "docs_service", None)
        if docs_svc is not None and hasattr(docs_svc, "clear_cache"):
            clearers.append(docs_svc.clear_cache)

    for fn in clearers:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - best-effort in-memory cache clear
            logger.debug("In-memory cache clear skipped: %s", exc)


def ensure_fresh_disk_cache(repo_root: Path | None = None) -> dict[str, Any]:
    """Validate the startup backend code fingerprint against the disk cache stamp.

    When the stored stamp is missing, corrupt, or differs from the current code fingerprint,
    purges all stale disk-cache entries and ``cache_engine`` spaces under ``cache_root()``,
    clears in-memory caches, atomically persists the new fingerprint, and logs the refresh.
    """
    root = cache_root()
    if not cache_enabled():
        clear_in_memory_caches()
        logger.debug("Webapp disk cache disabled by configuration; skipping startup cache validation.")
        return {
            "enabled": False,
            "refreshed": False,
            "reason": "disabled",
            "fingerprint": "",
            "previous_fingerprint": None,
            "purged": 0,
            "root": str(root),
        }

    current_fp = compute_backend_code_fingerprint(repo_root=repo_root, cache_dir=root)
    try:
        with _startup_file_lock(root):
            stamp_path = root / _STAMP_FILE
            previous_fp, status = _read_fingerprint_stamp(stamp_path)
            if status == "ok" and previous_fp == current_fp:
                logger.debug("Webapp disk cache at %s matches code fingerprint %s.", root, current_fp[:12])
                return {
                    "enabled": True,
                    "refreshed": False,
                    "reason": "match",
                    "fingerprint": current_fp,
                    "previous_fingerprint": previous_fp,
                    "purged": 0,
                    "root": str(root),
                }

            reason = "code fingerprint changed" if status == "ok" else status
            _close_cache_engines(root)
            purged = _purge_cache_directory(root)
            clear_in_memory_caches()
            _write_fingerprint_stamp(root, current_fp)
            if previous_fp is not None:
                logger.info(
                    "Refreshed webapp disk cache at %s (%s: %s -> %s); purged %d stale item(s).",
                    root,
                    reason,
                    previous_fp[:12],
                    current_fp[:12],
                    purged,
                )
            else:
                logger.info(
                    "Refreshed webapp disk cache at %s (%s; fingerprint %s); purged %d stale item(s).",
                    root,
                    reason,
                    current_fp[:12],
                    purged,
                )
            return {
                "enabled": True,
                "refreshed": True,
                "reason": reason,
                "fingerprint": current_fp,
                "previous_fingerprint": previous_fp,
                "purged": purged,
                "root": str(root),
            }
    except OSError as exc:
        logger.warning("Webapp disk cache validation skipped at %s: %s", root, exc)
        return {
            "enabled": True,
            "refreshed": False,
            "reason": f"error: {exc}",
            "fingerprint": current_fp,
            "previous_fingerprint": None,
            "purged": 0,
            "root": str(root),
        }
