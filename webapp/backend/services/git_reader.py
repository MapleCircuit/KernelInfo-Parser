"""webapp/backend/services/git_reader.py - Persistent Git Object Reader via git cat-file.

Provides a thread-safe, high-performance reader for version-specific file contents
and directory checks in the Linux Git repository, using a small pool of persistent
'git cat-file --batch' processes per repository.
"""
from __future__ import annotations

import atexit
import logging
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from core.globalstuff import is_safe_git_spec
from webapp.backend.config import LINUX_REPO_DIR, get_repo_dir

logger = logging.getLogger(__name__)


class GitReader:
    """Thread-safe persistent git cat-file --batch manager for sub-millisecond source retrieval."""

    def __init__(self, repo_dir: Path | str | None = None) -> None:
        self.repo_dir = Path(repo_dir or LINUX_REPO_DIR).resolve()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None

    def _ensure_process(self) -> subprocess.Popen[bytes]:
        """Ensure the git cat-file process is active, spawning or respawning if necessary."""
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        self._close_process()

        git_dir = self.repo_dir / ".git"
        if not git_dir.exists() and not self.repo_dir.exists():
            raise FileNotFoundError(f"Git repository directory not found: {self.repo_dir}")

        cmd = ["git", "-C", str(self.repo_dir), "cat-file", "--batch"]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,  # Unbuffered binary streams for precise byte reading
            )
            logger.info("Spawned persistent git cat-file --batch process (PID: %d) in %s", self._proc.pid, self.repo_dir)
        except Exception as e:
            logger.error("Failed to spawn git cat-file --batch in %s: %s", self.repo_dir, e)
            raise

        return self._proc

    def _close_process(self) -> None:
        """Terminate the active subprocess safely."""
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                if self._proc.stdout:
                    self._proc.stdout.close()
                if self._proc.stderr:
                    self._proc.stderr.close()
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError, ValueError):
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.debug("Failed to kill git cat-file process: %s", exc)
            finally:
                self._proc = None

    def close(self) -> None:
        """Close the reader and release subprocess resources."""
        with self._lock:
            self._close_process()

    def read_object(self, rev: str, path: str) -> tuple[str, bytes | None, str | None]:
        """Read a Git object at rev:path.

        Args:
            rev: Git revision / tag name (e.g. 'v3.0', 'HEAD').
            path: Relative repository file or directory path.

        Returns:
            tuple: (object_type, content_bytes, object_sha1)
                   object_type is 'blob', 'tree', or 'missing'.
                   If missing, content_bytes and object_sha1 are None.
        """
        clean_path = path.strip().strip("/")
        if not clean_path:
            target_spec = rev
        else:
            target_spec = f"{rev}:{clean_path}"

        # One request per line: a newline inside the spec would inject further requests and
        # desynchronize every later answer on this shared stream.
        if not is_safe_git_spec(target_spec):
            return ("missing", None, None)

        with self._lock:
            return self._read_with_retry(target_spec)

    def _read_with_retry(self, target_spec: str) -> tuple[str, bytes | None, str | None]:
        """Execute read with a single retry on pipe errors / process termination."""
        for attempt in range(2):
            try:
                proc = self._ensure_process()
                assert proc.stdin is not None
                assert proc.stdout is not None

                proc.stdin.write(f"{target_spec}\n".encode())
                proc.stdin.flush()

                header_bytes = proc.stdout.readline()
                if not header_bytes:
                    raise BrokenPipeError("Empty header read from git cat-file stdout.")

                header = header_bytes.decode("utf-8", errors="replace").strip()
                if header.endswith("missing"):
                    return ("missing", None, None)

                # Format: <sha1> <type> <size>
                parts = header.split()
                if len(parts) < 3:
                    raise ValueError(f"Malformed git cat-file header: {header}")

                sha1 = parts[0]
                obj_type = parts[1]
                size = int(parts[2])
                if size < 0:
                    raise ValueError(f"Negative git object size: {size}")

                # Read exact byte payload
                data = bytearray()
                while len(data) < size:
                    chunk = proc.stdout.read(size - len(data))
                    if not chunk:
                        raise BrokenPipeError("Unexpected EOF while reading git blob content.")
                    data.extend(chunk)

                # Consume the trailing newline emitted by git cat-file --batch
                trailing = proc.stdout.read(1)
                if len(trailing) < 1:
                    raise BrokenPipeError("Unexpected EOF reading trailing newline")

                return (obj_type, bytes(data), sha1)

            except (BrokenPipeError, OSError, ValueError) as err:
                logger.warning(
                    "git cat-file error on '%s' (attempt %d/2): %s; respawning...",
                    target_spec,
                    attempt + 1,
                    err,
                )
                self._close_process()
                if attempt == 1:
                    raise

        return ("missing", None, None)

    def read_file(self, rev: str, path: str) -> tuple[bytes | None, bool, str | None]:
        """High-level file helper.

        Returns:
            (raw_bytes, is_directory, sha1)
            - If object is a tree: (None, True, sha1)
            - If object is a blob: (raw_bytes, False, sha1)
            - If missing: (None, False, None)
        """
        obj_type, data, sha1 = self.read_object(rev, path)
        if obj_type == "tree":
            return (None, True, sha1)
        if obj_type == "blob":
            return (data, False, sha1)
        return (None, False, None)


# Concurrent readers per repository. One `git cat-file --batch` stream answers one request at a
# time, so a single reader made file views wait behind history timelines (hundreds of blobs),
# Kconfig model builds and include walks. Cold-start bootstrap is serialized and a short grace wait
# prefers reusing an active warm reader before scaling up to `READERS_PER_REPO`.
READERS_PER_REPO = 4
SCALE_WAIT_SECONDS = 0.05


class _RepoReaders:
    """Up to `size` GitReaders of one repository; a read checks out an idle one (most recently used first)."""

    def __init__(self, repo_dir: str, size: int, scale_wait: float = SCALE_WAIT_SECONDS) -> None:
        self.repo_dir = repo_dir
        self.size = max(1, size)
        self._scale_wait = max(0.0, float(scale_wait))
        self.readers: list[GitReader] = []
        self._idle: list[GitReader] = []
        self._spawning: bool = False
        self._closed: bool = False
        self._cond = threading.Condition()

    @contextmanager
    def checkout(self) -> Iterator[GitReader]:
        deadline = time.monotonic() + 30.0
        reader: GitReader | None = None
        is_bootstrap = False
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError("Git reader pool is closed")
                if self._idle:
                    reader = self._idle.pop()
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise RuntimeError("Timed out waiting for git reader")
                if self._spawning:
                    self._cond.wait(timeout=rem)
                    continue
                if not self.readers:
                    reader = GitReader(self.repo_dir)
                    self.readers.append(reader)
                    self._spawning = True
                    is_bootstrap = True
                    break
                if len(self.readers) < self.size:
                    if self._scale_wait > 0:
                        self._cond.wait(timeout=min(self._scale_wait, rem))
                        if self._closed:
                            raise RuntimeError("Git reader pool is closed")
                        if self._idle:
                            reader = self._idle.pop()
                            break
                        if self._spawning:
                            continue
                    if len(self.readers) < self.size:
                        reader = GitReader(self.repo_dir)
                        self.readers.append(reader)
                        break
                    continue
                self._cond.wait(timeout=rem)

        if is_bootstrap:
            try:
                with reader._lock:
                    reader._ensure_process()
            except Exception:
                with self._cond:
                    if reader in self.readers:
                        self.readers.remove(reader)
                    self._spawning = False
                    self._cond.notify_all()
                raise
            with self._cond:
                self._spawning = False
                self._cond.notify_all()

        try:
            yield reader
        finally:
            close_now = False
            with self._cond:
                if self._closed:
                    if reader in self.readers:
                        self.readers.remove(reader)
                    close_now = True
                else:
                    self._idle.append(reader)
                    self._cond.notify()
            if close_now:
                reader.close()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            to_close = list(self.readers)
            self.readers.clear()
            self._idle.clear()
            self._spawning = False
            self._cond.notify_all()
        for reader in to_close:
            reader.close()


class GitReaderPool:
    """Dispatches reads to a small pool of persistent GitReaders per repository (the request's active one)."""

    def __init__(self, size: int = READERS_PER_REPO) -> None:
        self._size = size
        self._groups: dict[str, _RepoReaders] = {}
        self._lock = threading.Lock()

    def _group(self) -> _RepoReaders:
        key = str(Path(get_repo_dir()).resolve())
        with self._lock:
            group = self._groups.get(key)
            if group is None:
                group = _RepoReaders(key, self._size)
                self._groups[key] = group
            return group

    def read_object(self, rev: str, path: str) -> tuple[str, bytes | None, str | None]:
        with self._group().checkout() as reader:
            return reader.read_object(rev, path)

    def read_file(self, rev: str, path: str) -> tuple[bytes | None, bool, str | None]:
        with self._group().checkout() as reader:
            return reader.read_file(rev, path)

    def close(self) -> None:
        with self._lock:
            for group in self._groups.values():
                group.close()
            self._groups.clear()


# Default module-level instance (routes reads to the active repository)
git_reader = GitReaderPool()
atexit.register(git_reader.close)
