"""tests/test_webapp_disk_cache.py - Disk cache of derived data (webapp/API.md section 2.14)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webapp.backend.services import disk_cache
from webapp.backend.services.disk_cache import (
    BinaryDiskCache,
    DiskCache,
    compute_backend_code_fingerprint,
    ensure_fresh_disk_cache,
    fingerprint,
)


class TestDiskCache(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"KERNELINFO_CACHE_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_round_trip_and_hashed_names(self) -> None:
        cache = DiskCache("unit-test")
        self.assertIsNone(cache.get("missing"))
        self.assertTrue(cache.put("linux|v3.0|anything goes", {"a": [1, 2, 3], "b": "é"}))
        self.assertEqual(cache.get("linux|v3.0|anything goes"), {"a": [1, 2, 3], "b": "é"})
        files = list((Path(self.tmp.name) / "unit-test").glob("*.json.gz"))
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^[0-9a-f]{40}\.json\.gz$")
        # Hex keys keep their name (the Kconfig model cache predates the helper)
        cache.put("ab" * 20, [1])
        self.assertTrue((Path(self.tmp.name) / "unit-test" / f"{'ab' * 20}.json.gz").is_file())

    def test_invalid_namespace(self) -> None:
        for bad in ("../x", "", "A/B", "x" * 80):
            with self.assertRaises(ValueError):
                DiskCache(bad)

    def test_atomic_write_leaves_no_partial_file(self) -> None:
        cache = DiskCache("unit-test")
        cache.put("k", {"v": 1})
        with patch("webapp.backend.services.disk_cache.os.replace", side_effect=OSError("crash")):
            self.assertFalse(cache.put("k", {"v": 2}))
        self.assertEqual(cache.get("k"), {"v": 1})
        leftovers = [p.name for p in (Path(self.tmp.name) / "unit-test").iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        # Unserializable objects are refused, never half written
        self.assertFalse(cache.put("bad", {"x": object()}))
        self.assertIsNone(cache.get("bad"))

    def test_lru_eviction_by_size_and_count(self) -> None:
        cache = DiskCache("unit-test", max_entries=3)
        for i in range(3):
            cache.put(f"k{i}", {"i": i})
            os.utime(cache.path_for(f"k{i}"), (time.time() - 100 + i, time.time() - 100 + i))
        cache.get("k0")  # refreshed: now the most recently used
        cache.put("k3", {"i": 3})
        self.assertIsNotNone(cache.get("k0"))
        self.assertIsNone(cache.get("k1"))
        self.assertIsNotNone(cache.get("k3"))
        small = DiskCache("unit-small", max_bytes=1)
        small.put("a", {"x": "y" * 100})
        self.assertIsNone(small.get("a"))

    def test_global_cap(self) -> None:
        with patch("webapp.backend.services.disk_cache.total_cap_bytes", return_value=200):
            a = DiskCache("ns-a")
            b = DiskCache("ns-b")
            a.put("old", {"pad": os.urandom(64).hex()})
            os.utime(a.path_for("old"), (time.time() - 1000, time.time() - 1000))
            b.put("new", {"pad": os.urandom(64).hex()})
            self.assertIsNone(a.get("old"))
            self.assertIsNotNone(b.get("new"))
        names = {u["name"] for u in disk_cache.usage()}
        self.assertIn("ns-b", names)

    def test_fingerprint_changes_with_source(self) -> None:
        src = Path(self.tmp.name) / "producer.py"
        src.write_text("x = 1\n")
        disk_cache._FINGERPRINTS.clear()
        first = fingerprint(src)
        src.write_text("x = 2\n")
        disk_cache._FINGERPRINTS.clear()
        self.assertNotEqual(first, fingerprint(src))
        self.assertNotEqual(fingerprint(src), fingerprint(src, salt="v2"))

    def test_kconfig_models_keep_their_location(self) -> None:
        from webapp.backend.services import kconfig_service
        self.assertEqual(kconfig_service._MODEL_DISK.directory, Path(self.tmp.name) / "kconfig-models")
        kconfig_service._disk_store("cd" * 20, {"model": {"version": "x"}})
        self.assertTrue((Path(self.tmp.name) / "kconfig-models" / f"{'cd' * 20}.json.gz").is_file())
        self.assertEqual(kconfig_service._disk_load("cd" * 20), {"model": {"version": "x"}})


class TestDiskCacheFaultInjectionAndSyncInvalidation(unittest.TestCase):
    """Verify BE-016 corrupt-gzip/NaN handling and BE-017 parse-dependent cache clearing."""

    def test_corrupt_gzip_unlinked_and_nan_rejected(self) -> None:
        import gzip
        from unittest.mock import patch

        from webapp.backend.services.disk_cache import DiskCache

        with tempfile.TemporaryDirectory() as tmp, patch(
            "webapp.backend.services.disk_cache.cache_root", return_value=Path(tmp)
        ):
            cache = DiskCache("fault")
            self.assertTrue(cache.put("ok", {"v": 1}))
            self.assertFalse(cache.put("nan", {"bad": float("nan")}))

            corrupt_path = cache.path_for("broken")
            corrupt_path.parent.mkdir(parents=True, exist_ok=True)
            # Valid gzip header followed by garbage triggers zlib.error on read
            with gzip.open(corrupt_path, "wb") as fh:
                fh.write(b'{"a": 1}')
            raw = corrupt_path.read_bytes()
            corrupt_path.write_bytes(raw[:12] + b"\xff\xff\x00\x00")
            self.assertTrue(corrupt_path.exists())
            self.assertIsNone(cache.get("broken"))
            self.assertFalse(corrupt_path.exists())

    def test_clear_parse_dependent_caches_clears_secondary_caches(self) -> None:
        from webapp.backend.services import (
            filesystem_service,
            hover_service,
            kapi_diff_service,
            outline_service,
            scope_service,
            sync_service,
        )

        filesystem_service._OBJECT_CACHE["__test__"] = {"x": 1}
        hover_service.hover_service._cache[("sha", "sym", "x86", "")] = {"found": True}
        scope_service.scope_service._models[("v3.0", "x86")] = object()  # type: ignore[assignment]
        scope_service.scope_service._answers[("v3.0", "x86", "CONFIG_X")] = {}
        outline_service.outline_service._cache[("sha", "a.c")] = {}
        kapi_diff_service._CACHE[("a", "b")] = {}

        sync_service.clear_parse_dependent_caches()

        self.assertNotIn("__test__", filesystem_service._OBJECT_CACHE)
        self.assertEqual(len(hover_service.hover_service._cache), 0)
        self.assertEqual(len(scope_service.scope_service._models), 0)
        self.assertEqual(len(scope_service.scope_service._answers), 0)
        self.assertEqual(len(outline_service.outline_service._cache), 0)
        self.assertEqual(len(kapi_diff_service._CACHE), 0)


def _make_sample_repo(root: Path) -> dict[str, Path]:
    """Create a minimal synthetic repo tree exercising backend, data, lazy parser imports, and ignored files."""
    backend = root / "webapp" / "backend"
    services = backend / "services"
    data = backend / "data"
    parser_pkg = root / "parser" / "sub"
    core_pkg = root / "core"
    tests_dir = root / "tests"
    backend_tests = backend / "tests"
    pycache = services / "__pycache__"
    logs = root / "logs"

    for d in (services, data, parser_pkg, core_pkg, tests_dir, backend_tests, pycache, logs):
        d.mkdir(parents=True, exist_ok=True)

    (backend / "__init__.py").write_text("", encoding="utf-8")
    (services / "__init__.py").write_text("", encoding="utf-8")
    svc_py = services / "sample.py"
    svc_py.write_text(
        "from core.helper import build_value\n\n"
        "def run():\n"
        "    from parser.sub.payload import shape\n"
        "    return shape(build_value())\n",
        encoding="utf-8",
    )
    domains = data / "email_domains.json"
    domains.write_text('{"domains": {"example.com": "Example"}, "personal": []}\n', encoding="utf-8")

    (root / "parser" / "__init__.py").write_text("", encoding="utf-8")
    (parser_pkg / "__init__.py").write_text("from .helper_rel import REL_TAG\n", encoding="utf-8")
    (parser_pkg / "helper_rel.py").write_text("REL_TAG = 'v1'\n", encoding="utf-8")
    payload_py = parser_pkg / "payload.py"
    payload_py.write_text("def shape(v):\n    return {'v': v}\n", encoding="utf-8")

    (core_pkg / "__init__.py").write_text("", encoding="utf-8")
    core_helper = core_pkg / "helper.py"
    core_helper.write_text("def build_value():\n    return 1\n", encoding="utf-8")
    unused_parser = root / "parser" / "unused_module.py"
    unused_parser.write_text("UNUSED = 1\n", encoding="utf-8")

    # Ignored artifacts
    (pycache / "sample.cpython-312.pyc").write_bytes(b"\x00\x01\x02")
    (services / "sample.pyo").write_bytes(b"\x00\x03")
    (tests_dir / "test_sample.py").write_text("assert True\n", encoding="utf-8")
    (backend_tests / "test_internal.py").write_text("assert True\n", encoding="utf-8")
    (logs / "webapp.log").write_text("INFO started\n", encoding="utf-8")

    return {
        "svc_py": svc_py,
        "domains": domains,
        "payload_py": payload_py,
        "helper_rel": parser_pkg / "helper_rel.py",
        "core_helper": core_helper,
        "unused_parser": unused_parser,
        "pyc": pycache / "sample.cpython-312.pyc",
        "pyo": services / "sample.pyo",
        "test_py": tests_dir / "test_sample.py",
        "backend_test_py": backend_tests / "test_internal.py",
        "log_file": logs / "webapp.log",
    }


class TestStartupCodeFingerprintCacheInvalidation(unittest.TestCase):
    """Startup deterministic code fingerprint, active disk purge, multi-worker safety, and config handling."""

    def setUp(self) -> None:
        self.repo_tmp = tempfile.TemporaryDirectory()
        self.cache_tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.repo_tmp.name)
        self.cache_dir = Path(self.cache_tmp.name) / "cache-root"
        self.files = _make_sample_repo(self.repo_root)
        self.env = patch.dict(os.environ, {"KERNELINFO_CACHE_DIR": str(self.cache_dir)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.cache_tmp.cleanup()
        self.repo_tmp.cleanup()

    def test_unchanged_code_across_restarts_preserves_warm_cache(self) -> None:
        # Missing directory initializes cleanly
        self.assertFalse(self.cache_dir.exists())
        with self.assertLogs(disk_cache.logger, "INFO") as logs:
            first = ensure_fresh_disk_cache(repo_root=self.repo_root)
        self.assertTrue(first["refreshed"])
        self.assertEqual(first["reason"], "missing stamp")
        self.assertTrue((self.cache_dir / disk_cache._STAMP_FILE).is_file())
        self.assertTrue(any("missing stamp" in msg and first["fingerprint"][:12] in msg for msg in logs.output))

        # Populate DiskCache and BinaryDiskCache
        dcache = DiskCache("kconfig-models")
        bcache = BinaryDiskCache("source-index-rev")
        self.assertTrue(dcache.put("v3.0|x86_64", {"symbols": 42}))
        self.assertTrue(bcache.put_bytes("deadbeef" * 5, b"binary-payload"))

        # Restart with unchanged code: no purge, warm cache intact
        second = ensure_fresh_disk_cache(repo_root=self.repo_root)
        self.assertFalse(second["refreshed"])
        self.assertEqual(second["reason"], "match")
        self.assertEqual(second["fingerprint"], first["fingerprint"])
        self.assertEqual(dcache.get("v3.0|x86_64"), {"symbols": 42})
        self.assertEqual(bcache.get_bytes("deadbeef" * 5), b"binary-payload")

    def test_code_and_data_changes_purge_disk_sqlite_and_memory_caches(self) -> None:
        from cache_engine import INT, TEXT, StoreSpec, get_cache_engine
        from webapp.backend.services import (
            cve_service,
            insights_service,
            kbuild_index_service,
        )

        first = ensure_fresh_disk_cache(repo_root=self.repo_root)
        old_fp = first["fingerprint"]

        dcache = DiskCache("insights")
        bcache = BinaryDiskCache("source-index-rev")
        self.assertTrue(dcache.put("report", {"ok": True}))
        self.assertTrue(bcache.put_bytes("abc123", b"payload"))

        # Populate a SQLite cache_engine space in the same cache root
        sqlite_eng = get_cache_engine("sqlite")
        specs = (StoreSpec("items", (INT("id"), TEXT("val")), key=("id",)),)
        space = sqlite_eng.open("release-index", "linux-v1", specs)
        space.store("items").put((1, "cached"))
        space.set_meta("built_at", "123")
        space.close()

        # Populate in-memory caches that clear_in_memory_caches() must drop
        cve_service._MEM.update(built_at=1, head="h", records={"CVE-1": {}})
        insights_service._DOMAINS = {"domains": {"a.com": "A"}, "personal": []}
        kbuild_index_service._MEM["k"] = {"ok": True}

        # 1. Edit a tracked backend Python file
        self.files["svc_py"].write_text(
            "from core.helper import build_value\n\n"
            "def run():\n"
            "    from parser.sub.payload import shape\n"
            "    return {'changed': shape(build_value())}\n",
            encoding="utf-8",
        )
        with self.assertLogs(disk_cache.logger, "INFO") as logs:
            res = ensure_fresh_disk_cache(repo_root=self.repo_root)
        self.assertTrue(res["refreshed"])
        self.assertEqual(res["reason"], "code fingerprint changed")
        self.assertEqual(res["previous_fingerprint"], old_fp)
        self.assertNotEqual(res["fingerprint"], old_fp)
        self.assertGreaterEqual(res["purged"], 3)
        self.assertTrue(
            any(
                "code fingerprint changed" in msg and old_fp[:12] in msg and res["fingerprint"][:12] in msg
                for msg in logs.output
            )
        )
        self.assertIsNone(dcache.get("report"))
        self.assertIsNone(bcache.get_bytes("abc123"))
        self.assertFalse(sqlite_eng.exists("release-index", "linux-v1"))
        self.assertEqual(cve_service._MEM["records"], {})
        self.assertIsNone(insights_service._DOMAINS)
        self.assertEqual(len(kbuild_index_service._MEM), 0)

        # 2. Edit a lazily-imported parser module and relative-imported submodule and static data file
        fp_after_svc = res["fingerprint"]
        self.files["payload_py"].write_text("def shape(v):\n    return {'v': v + 1}\n", encoding="utf-8")
        fp_after_payload = compute_backend_code_fingerprint(self.repo_root, cache_dir=self.cache_dir)
        self.assertNotEqual(fp_after_payload, fp_after_svc)

        self.files["helper_rel"].write_text("REL_TAG = 'v2'\n", encoding="utf-8")
        fp_after_rel = compute_backend_code_fingerprint(self.repo_root, cache_dir=self.cache_dir)
        self.assertNotEqual(fp_after_rel, fp_after_payload)

        self.files["domains"].write_text('{"domains": {"example.org": "Org"}, "personal": []}\n', encoding="utf-8")
        fp_after_data = compute_backend_code_fingerprint(self.repo_root, cache_dir=self.cache_dir)
        self.assertNotEqual(fp_after_data, fp_after_rel)

        # 3. Edit an imported core module
        self.files["core_helper"].write_text("def build_value():\n    return 2\n", encoding="utf-8")
        fp_after_core = compute_backend_code_fingerprint(self.repo_root, cache_dir=self.cache_dir)
        self.assertNotEqual(fp_after_core, fp_after_data)

    def test_corrupt_or_missing_stamp_triggers_safe_purge(self) -> None:
        ensure_fresh_disk_cache(repo_root=self.repo_root)
        dcache = DiskCache("kapi")
        dcache.put("k", {"v": 1})
        stamp_path = self.cache_dir / disk_cache._STAMP_FILE

        for bad_payload in ("{broken json", json.dumps({"version": 99, "fingerprint": "a" * 64}), json.dumps({"version": 1, "fingerprint": "bad"})):
            dcache.put("k", {"v": 1})
            stamp_path.write_text(bad_payload, encoding="utf-8")
            with self.assertLogs(disk_cache.logger, "INFO") as logs:
                res = ensure_fresh_disk_cache(repo_root=self.repo_root)
            self.assertTrue(res["refreshed"])
            self.assertEqual(res["reason"], "corrupt stamp")
            self.assertIsNone(dcache.get("k"))
            self.assertTrue(any("corrupt stamp" in msg for msg in logs.output))

        # Missing stamp with stale files
        dcache.put("k", {"v": 1})
        stamp_path.unlink()
        res = ensure_fresh_disk_cache(repo_root=self.repo_root)
        self.assertTrue(res["refreshed"])
        self.assertEqual(res["reason"], "missing stamp")
        self.assertIsNone(dcache.get("k"))

    def test_ignored_and_cache_files_do_not_invalidate(self) -> None:
        # Place cache dir INSIDE the repo tree to verify self-writes never alter the fingerprint
        in_repo_cache = self.repo_root / "webapp" / "backend" / "runtime_cache"
        with patch.dict(os.environ, {"KERNELINFO_CACHE_DIR": str(in_repo_cache)}):
            first = ensure_fresh_disk_cache(repo_root=self.repo_root)
            dcache = DiskCache("cve-index")
            dcache.put("item", {"a": 1})

            self.files["pyc"].write_bytes(b"\xff\xfe\xfd")
            self.files["pyo"].write_bytes(b"\x99\x88")
            self.files["test_py"].write_text("assert 1 == 1\n", encoding="utf-8")
            self.files["backend_test_py"].write_text("assert 2 == 2\n", encoding="utf-8")
            self.files["log_file"].write_text("INFO more logs\n", encoding="utf-8")
            self.files["unused_parser"].write_text("UNUSED = 999\n", encoding="utf-8")
            (self.repo_root / "webapp" / "backend" / ".hidden.py").write_text("X = 1\n", encoding="utf-8")

            second = ensure_fresh_disk_cache(repo_root=self.repo_root)
            self.assertFalse(second["refreshed"])
            self.assertEqual(second["fingerprint"], first["fingerprint"])
            self.assertEqual(dcache.get("item"), {"a": 1})

    def test_disabled_cache_mode_and_custom_config_path(self) -> None:
        from webapp.backend.config import get_backend_cache_config

        disabled_root = self.cache_dir / "should-not-exist"
        with patch.dict(os.environ, {"KERNELINFO_CACHE_DIR": str(disabled_root), "KERNELINFO_CACHE_ENABLED": "0"}):
            self.assertFalse(get_backend_cache_config()["enabled"])
            res = ensure_fresh_disk_cache(repo_root=self.repo_root)
            self.assertFalse(res["enabled"])
            self.assertFalse(res["refreshed"])
            self.assertEqual(res["reason"], "disabled")
            self.assertFalse(disabled_root.exists())

            dcache = DiskCache("disabled-ns")
            self.assertFalse(dcache.put("k", {"v": 1}))
            self.assertIsNone(dcache.get("k"))
            bcache = BinaryDiskCache("disabled-bin")
            self.assertFalse(bcache.put_bytes("k", b"abc"))
            self.assertIsNone(bcache.get_bytes("k"))
            self.assertFalse(disabled_root.exists())

        # Custom webapp.cache.dir when KERNELINFO_CACHE_DIR is unset
        custom_dir = Path(self.cache_tmp.name) / "custom-wa-cache"
        with patch.dict(os.environ, {"KERNELINFO_CACHE_DIR": ""}), patch(
            "core.config.get_config",
            return_value={"cache": {"engine": "ram", "dir": ""}, "webapp": {"cache": {"dir": str(custom_dir), "max_mb": 64}}},
        ):
            self.assertEqual(disk_cache.cache_root(), custom_dir)
            res = ensure_fresh_disk_cache(repo_root=self.repo_root)
            self.assertTrue(res["enabled"])
            self.assertTrue((custom_dir / disk_cache._STAMP_FILE).is_file())

    def test_concurrent_multi_worker_startup_is_race_free(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        stale_ns = self.cache_dir / "kconfig-models"
        stale_ns.mkdir()
        (stale_ns / ("ab" * 20 + ".json.gz")).write_bytes(b"stale")
        (self.cache_dir / disk_cache._STAMP_FILE).write_text(
            json.dumps({"version": 1, "fingerprint": "0" * 64}), encoding="utf-8"
        )

        workers = 6
        barrier = threading.Barrier(workers)
        results: list[dict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def boot_worker() -> None:
            try:
                barrier.wait(timeout=5)
                res = ensure_fresh_disk_cache(repo_root=self.repo_root)
                with lock:
                    results.append(res)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=boot_worker) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), workers)
        self.assertEqual(sum(1 for r in results if r["refreshed"]), 1)
        self.assertEqual(sum(1 for r in results if not r["refreshed"] and r["reason"] == "match"), workers - 1)
        self.assertFalse(stale_ns.exists())

    def test_webapp_lifespan_and_api_startup_share_invalidation(self) -> None:
        from fastapi.testclient import TestClient

        from api.app import startup_resources
        from webapp.backend.app import create_app
        from webapp.backend.services.jobs import jobs

        self.addCleanup(jobs.reset)

        # Real-repo fingerprint must stay identical across webapp and api startups
        with patch("webapp.backend.app._db_engine") as wa_db, \
                patch("webapp.backend.routers.versions.start_prewarm"), \
                patch("core.ssh_tunnel.stop_ssh_tunnel"), \
                patch("api.app._db_engine") as api_db:
            wa_db.return_value.warm_up.return_value = None
            wa_db.return_value.shutdown.return_value = None
            api_db.return_value.warm_up.return_value = None

            # Seed a stale cache entry with an outdated stamp
            dcache = DiskCache("kconfig-models")
            dcache.put("stale-key", {"stale": True})
            (self.cache_dir / disk_cache._STAMP_FILE).write_text(
                json.dumps({"version": 1, "fingerprint": "1" * 64}), encoding="utf-8"
            )

            # Webapp lifespan startup purges the stale entry and stamps the real code fingerprint
            with TestClient(create_app()):
                pass
            self.assertIsNone(dcache.get("stale-key"))
            self.assertTrue(dcache.put("warm-key", {"fresh": True}))

            # API startup on the same shared cache dir keeps the warm cache intact
            startup_resources()
            self.assertEqual(dcache.get("warm-key"), {"fresh": True})


if __name__ == "__main__":
    unittest.main()
