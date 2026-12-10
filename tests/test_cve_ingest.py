"""tests/test_cve_ingest.py - The parser's CVE list ingestion (parser/cve/cve_ingest.py, core/API.md section 9)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import DBLayout as D
from db_engine import SQLiteDB
from parser.cve import cve_ingest as ci
from parser.cve import cve_records as cr
from tests.test_webapp_cve import FIX, INTRO, STABLE_FIX, cna_record, other_record


CVE_TABLES = (
    D.m_cve_source,
    D.m_cve,
    D.m_cve_commit,
    D.m_cve_commit_hash,
    D.m_cve_file,
    D.m_repository,
    D.m_release_segment,
    D.m_cve_release_state,
    D.m_cve_release,
)


def cve_db() -> SQLiteDB:
    """An in-memory SQLite database with the CVE tables."""
    db = SQLiteDB(":memory:", foreign_keys=False)
    db.create_table(list(CVE_TABLES))
    return db


def ids(db: SQLiteDB) -> list[str]:
    """The cve_id of every stored m_cve row, sorted."""
    return sorted(str(r[0]) for r in db.select_rows("m_cve", ["cve_id"]))


class TestRows(unittest.TestCase):
    def test_record_and_commit_rows(self) -> None:
        rec = cr.parse_record(cna_record("CVE-2024-0001"))
        row = ci.record_row("cves/2024/0xxx/CVE-2024-0001.json", rec)
        self.assertEqual(row[:8], ("CVE-2024-0001", 2024, cr.KINDS["cna"], 1714521600, 0, 78, 0, "cves/2024/0xxx/CVE-2024-0001.json"))
        self.assertEqual(json.loads(zlib.decompress(row[9])), json.loads(json.dumps(rec)))
        self.assertEqual(sorted(ci.commit_rows(rec)), sorted([(FIX, cr.ROLE_FIX, "CVE-2024-0001"), (INTRO, cr.ROLE_INTRODUCED, "CVE-2024-0001"),
                                                              (STABLE_FIX, cr.ROLE_FIX, "CVE-2024-0001")]))
        other = cr.parse_record(other_record("CVE-2016-5195", "Linux kernel before 4.8.3",
                                             ["https://git.kernel.org/linus/" + FIX[:12]]))
        self.assertEqual(ci.commit_rows(other), [(FIX[:12], cr.ROLE_FIX, "CVE-2016-5195")])
        other_row = ci.record_row("x", other)
        self.assertEqual(other_row[1], 2016)
        self.assertEqual(other_row[6], 1, "listed in CISA's KEV")

    def test_cve_short_sha_and_cwe(self) -> None:
        data = {
            "cveMetadata": {
                "cveId": "CVE-2024-9999",
                "state": "PUBLISHED",
                "assignerShortName": "Linux",
            },
            "containers": {
                "cna": {
                    "problemTypes": [
                        {
                            "descriptions": [
                                {
                                    "cweId": "CWE-416",
                                    "description": "Use After Free",
                                }
                            ]
                        }
                    ],
                    "affected": [
                        {
                            "product": "Linux",
                            "versions": [
                                {
                                    "versionType": "git",
                                    "version": "123456789abc",
                                    "lessThan": "abcdef123456",
                                    "status": "affected",
                                }
                            ]
                        }
                    ]
                }
            }
        }
        rec = cr.parse_record(data)
        self.assertIsNotNone(rec)
        self.assertIn("CWE-416", rec.get("cwes", []))
        self.assertEqual(len(rec.get("ranges", [])), 1)
        self.assertEqual(rec["ranges"][0]["introduced"], "123456789abc")
        self.assertEqual(rec["ranges"][0]["fixed"], "abcdef123456")

    def test_version_status_and_classify_cve_version_unaffected_bounds(self) -> None:
        # 1. Introduced in v6.8, unfixed -> unaffected at v3.0, unfixed at v6.8
        intro_6_8 = {
            "entries": [{
                "default": "affected",
                "versions": [
                    {"version": "0", "lessThan": "6.8", "status": "unaffected"},
                    {"version": "6.8", "status": "affected"},
                ],
            }]
        }
        self.assertEqual(cr.version_status(intro_6_8["entries"], "3.0"), "unaffected")
        self.assertEqual(cr.classify_cve_version(intro_6_8, "v3.0"), "unaffected")
        self.assertEqual(cr.classify_cve_version(intro_6_8, "6.8"), "unfixed")

        # 2. Fixed in v6.9 with NO introducing version -> unfixed at v3.0, fixed at v6.9 (never unaffected)
        fix_only_6_9 = {
            "entries": [{
                "default": "unaffected",
                "versions": [{"version": "0", "lessThan": "6.9", "status": "affected"}],
            }]
        }
        self.assertEqual(cr.version_status(fix_only_6_9["entries"], "3.0"), "affected")
        self.assertEqual(cr.classify_cve_version(fix_only_6_9, "v3.0"), "unfixed")
        self.assertEqual(cr.classify_cve_version(fix_only_6_9, "6.9"), "fixed")

        # 3. Default=affected with fix at 6.9 and NO version:0 unaffected rule -> unfixed at v3.0
        fix_default_aff = {
            "entries": [{
                "default": "affected",
                "versions": [{"version": "6.9", "lessThanOrEqual": "*", "status": "unaffected"}],
            }]
        }
        self.assertEqual(cr.version_status(fix_default_aff["entries"], "3.0"), "affected")
        self.assertEqual(cr.classify_cve_version(fix_default_aff, "3.0"), "unfixed")
        self.assertEqual(cr.classify_cve_version(fix_default_aff, "6.9"), "fixed")

        # 4. Default=None explicit range 6.8..<6.9 -> unaffected at v3.0, fixed at v6.9
        explicit_range = {
            "entries": [{
                "default": None,
                "versions": [{"version": "6.8", "lessThan": "6.9", "status": "affected"}],
            }]
        }
        self.assertEqual(cr.version_status(explicit_range["entries"], "3.0"), "unaffected")
        self.assertEqual(cr.classify_cve_version(explicit_range, "v3.0"), "unaffected")
        self.assertEqual(cr.classify_cve_version(explicit_range, "6.8"), "unfixed")
        self.assertEqual(cr.classify_cve_version(explicit_range, "6.9"), "fixed")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class TestIngest(unittest.TestCase):
    env = {**os.environ, "GIT_AUTHOR_NAME": "c", "GIT_AUTHOR_EMAIL": "c@x", "GIT_COMMITTER_NAME": "c",
           "GIT_COMMITTER_EMAIL": "c@x", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}

    def commit(self, tmp: str) -> str:
        subprocess.run(["git", "-C", tmp, "add", "-A"], check=True, env=self.env)
        subprocess.run(["git", "-C", tmp, "commit", "-q", "-m", "x"], check=True, env=self.env)
        return subprocess.run(["git", "-C", tmp, "rev-parse", "HEAD"], check=True, env=self.env, capture_output=True, text=True).stdout.strip()

    def test_cvelist_full_then_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=self.env)
            d = repo / "cves" / "2024" / "0xxx"
            d.mkdir(parents=True)
            for i in (1, 2):
                (d / f"CVE-2024-{i:04d}.json").write_text(json.dumps(cna_record(f"CVE-2024-{i:04d}"), indent=4))
            (d / "CVE-2024-0003.json").write_text(json.dumps(other_record("CVE-2024-0003", "A bug in a web server", [])))
            (repo / "cves" / "delta.json").write_text("{}")
            head1 = self.commit(tmp)

            db = cve_db()
            db.insert_rows("m_cve", ["cve_id", "year", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
                           [("CVE-1999-0001", 1999, 1, 0, 0, 0, 0, "old.json", "stale", b"")])
            db.insert_rows("m_cve_commit", ["commit_hash", "role", "cve_id"], [("a" * 40, 1, "CVE-1999-0001")])
            res = ci.ingest(db, repo)
            self.assertEqual((res["state"], res["layout"], res["records"]), ("full", "cvelist", 2))
            self.assertEqual(ids(db), ["CVE-2024-0001", "CVE-2024-0002"], "a full ingestion replaces everything")
            links = {(str(r[0]), int(r[1]), str(r[2])) for r in db.select_rows("m_cve_commit", ["commit_hash", "role", "cve_id"])}
            self.assertIn((FIX, cr.ROLE_FIX, "CVE-2024-0002"), links)
            self.assertNotIn(("a" * 40, 1, "CVE-1999-0001"), links)
            source = ci.source_state(db)
            self.assertEqual((source["name"], source["layout"], source["head"], source["format"], source["records"]),
                             (repo.name, "cvelist", head1, cr.RECORD_FORMAT, 2))

            # Same HEAD: nothing to do
            self.assertEqual(ci.ingest(db, repo)["state"], "current")

            # A new HEAD: one record removed, one added, one rejected
            (d / "CVE-2024-0001.json").unlink()
            (d / "CVE-2024-0004.json").write_text(json.dumps(cna_record("CVE-2024-0004")))
            rejected = cna_record("CVE-2024-0002")
            rejected["cveMetadata"]["state"] = "REJECTED"
            (d / "CVE-2024-0002.json").write_text(json.dumps(rejected))
            self.commit(tmp)
            res2 = ci.ingest(db, repo)
            self.assertEqual((res2["state"], res2["changed"], res2["paths"]), ("incremental", 1, 3))
            self.assertEqual(ids(db), ["CVE-2024-0004"])
            self.assertEqual(ci.source_state(db)["records"], 1, "the source row follows the stored record count")

            # Another record format: everything again
            db.update_rows("m_cve_source", {"format": cr.RECORD_FORMAT - 1}, {"name": repo.name})
            self.assertEqual(ci.ingest(db, repo)["state"], "full")

    def test_vulns_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=self.env)
            (repo / "cve" / "published" / "2024").mkdir(parents=True)
            (repo / "cve" / "published" / "2024" / "CVE-2024-00001.json").write_text(json.dumps(cna_record("CVE-2024-00001")))
            (repo / "cve" / "published" / "2024" / "CVE-2024-00001.sha1").write_text(FIX)
            self.commit(tmp)
            plan = ci.prepare(repo, None)
            self.assertEqual((plan["state"], plan["layout"]), ("full", "vulns"))
            self.assertEqual(list(plan["records"]), ["CVE-2024-00001"])

    def test_not_a_cve_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=self.env)
            (Path(tmp) / "README").write_text("x")
            self.commit(tmp)
            self.assertEqual(ci.ingest(cve_db(), Path(tmp)), {"state": "missing"})
        self.assertIsNone(ci.repo_dir(""), "an empty cve.repo_dir turns the CVE list off")


if __name__ == "__main__":
    unittest.main()


class TestCommitPrefixes(unittest.TestCase):
    """Abbreviated CVE commit hashes resolved in the kernel repository (m_cve_commit_hash, D09)."""

    env = TestIngest.env

    def test_prefixes_resolved_ambiguous_left_and_full_clears(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=self.env)
            (Path(tmp) / "a").write_text("1")
            sha = TestIngest.commit(self, tmp)
            db = cve_db()
            db.insert_rows("m_cve_commit", ["commit_hash", "role", "cve_id"],
                           [(sha[:12], 1, "CVE-2024-0001"), ("deadbeef0000", 1, "CVE-2024-0001"),
                            (sha, 1, "CVE-2024-0002"), ("abcdef012345", 1, "CVE-2024-0003")])
            db.insert_rows("m_cve_commit_hash", ["repo_id", "prefix", "commit_hash"], [(7, "abcdef012345", b"\x01" * 20)])
            out = ci.resolve_commit_prefixes(db, tmp, 7)
            self.assertEqual(out, {"pending": 2, "resolved": 1}, "a full hash and a prefix with a row are not pending")
            stored = {(int(r[0]), str(r[1])): bytes(r[2]) for r in db.select_rows("m_cve_commit_hash", ["repo_id", "prefix", "commit_hash"])}
            self.assertEqual(stored[(7, sha[:12])], bytes.fromhex(sha))               # the unknown one gets no row
            self.assertNotIn((7, "deadbeef0000"), stored)
            self.assertEqual(ci.resolve_commit_prefixes(db, tmp, 7), {"pending": 1, "resolved": 0}, "an unresolved prefix is tried again")
        db = cve_db()
        db.insert_rows("m_cve_commit_hash", ["repo_id", "prefix", "commit_hash"], [(7, "abcdef012345", b"\x01" * 20)])
        db.insert_rows("m_cve_file", ["cve_id", "file_path"], [("CVE-1", "a.c")])
        db.insert_rows("m_cve", ["cve_id", "year", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
                       [("CVE-1", 0, 1, 0, 0, 0, 0, "p", "t", b"")])
        db.insert_rows("m_cve_release", ["segment_id", "cve_id", "state", "basis", "fixed_here"], [(1, "CVE-1", 1, 1, 0)])
        db.insert_rows("m_cve_release_state", ["segment_id", "repo_id", "tag_hash", "cve_head", "cve_layout", "cve_format", "rel_format", "built_at", "max_segment_id"],
                       [(1, 7, b"\x01" * 20, b"\x02" * 20, "cvelist", 4, 1, 100, 1)])
        ci.write(db, {"state": "full", "records": {}, "name": "x", "layout": "cvelist", "head": "ab" * 20})
        self.assertEqual(db.count_rows("m_cve_commit_hash"), 0)
        self.assertEqual(db.count_rows("m_cve_file"), 0)
        self.assertEqual(db.count_rows("m_cve_release"), 0)
        self.assertEqual(db.count_rows("m_cve_release_state"), 0)

    def test_pull_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp) / "upstream.git"
            work = Path(tmp) / "work"
            clone = Path(tmp) / "clone"
            subprocess.run(["git", "init", "--bare", "-q", str(upstream)], check=True, env=self.env)
            subprocess.run(["git", "init", "-q", str(work)], check=True, env=self.env)
            (work / "a.txt").write_text("1")
            h1 = TestIngest.commit(self, str(work))
            subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(upstream)], check=True, env=self.env)
            subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:main"], check=True, env=self.env)
            subprocess.run(["git", "-C", str(upstream), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, env=self.env)
            subprocess.run(["git", "clone", "-q", str(upstream), str(clone)], check=True, env=self.env)

            (work / "a.txt").write_text("2")
            h2 = TestIngest.commit(self, str(work))
            subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:main"], check=True, env=self.env)

            res = ci.pull_repo(clone)
            self.assertTrue(res["pulled"], res)
            self.assertEqual((res["before"], res["after"]), (h1, h2))
            self.assertIsNone(res["error"])

    def test_m_cve_file_insertion_and_deletion(self) -> None:
        """m_cve_file table is populated on insert and cleaned up on delete."""
        from parser.cve import cve_records as cr
        rec = {
            "id": "CVE-2024-99999",
            "kind": "cna",
            "published": "2024-01-01",
            "updated": "2024-01-02",
            "cvss": {"score": 7.5},
            "kev": None,
            "title": "Bug in fs/ext4",
            "files": ["fs/ext4/inode.c", "fs/ext4/super.c"],
            "ranges": [],
            "entries": [],
        }
        db = cve_db()
        ci._insert(db, {"path.json": ("path.json", rec)})
        files = sorted((str(r[0]), str(r[1])) for r in db.select_rows("m_cve_file", ["cve_id", "file_path"]))
        self.assertEqual(files, [("CVE-2024-99999", "fs/ext4/inode.c"), ("CVE-2024-99999", "fs/ext4/super.c")])

        ci._delete_ids(db, ["CVE-2024-99999"])
        self.assertEqual(db.count_rows("m_cve_file"), 0)
        self.assertEqual(ids(db), [])

    def test_root_commit_12_char_filtered(self) -> None:
        """Abbreviated 12-char root commit 1da177e4c3f4 is filtered out as introducing commit."""
        from parser.cve import cve_records as cr
        raw_rec = {
            "cveMetadata": {"cveId": "CVE-2024-11111", "state": "PUBLISHED", "assignerShortName": "Linux"},
            "containers": {
                "cna": {
                    "descriptions": [{"lang": "en", "value": "A kernel issue since the beginning"}],
                    "affected": [
                        {
                            "product": "Linux",
                            "programFiles": ["kernel/fork.c"],
                            "versions": [
                                {
                                    "version": "1da177e4c3f4",
                                    "lessThan": "b" * 40,
                                    "status": "affected",
                                    "versionType": "git",
                                }
                            ],
                        }
                    ],
                }
            },
        }
        parsed = cr.parse_record(raw_rec)
        self.assertIsNotNone(parsed)
        self.assertIsNone(parsed["ranges"][0]["introduced"])
        self.assertEqual(parsed["ranges"][0]["fixed"], "b" * 40)

    def test_version_rollback_does_not_touch_it(self) -> None:
        from core import ingest_state as I
        from core.DBLayout import TABLES
        marks = {t.table_name: 10 for t, _ in I.marked_tables(TABLES)}
        self.assertNotIn("m_cve_commit_hash", {d.table for d in I.rollback_plan(TABLES, marks, 10, [3])})

    def test_cat_file_drains_non_blob_objects_without_desync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=TestIngest.env)
            sub = repo / "cves" / "2024" / "0xxx"
            sub.mkdir(parents=True)
            payload = b'{"ok": true}\n'
            (sub / "CVE-2024-0001.json").write_bytes(payload)
            head = TestIngest.commit(self, tmp)

            items = list(ci.cat_file(repo, head, ["cves/2024/0xxx", "cves/2024/0xxx/CVE-2024-0001.json", "missing.json"]))
            self.assertEqual(
                items,
                [
                    ("cves/2024/0xxx", None),
                    ("cves/2024/0xxx/CVE-2024-0001.json", payload),
                    ("missing.json", None),
                ],
            )

    def test_candidate_paths_failure_does_not_wipe_database(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=TestIngest.env)
            d = repo / "cves" / "2024" / "0xxx"
            d.mkdir(parents=True)
            (d / "CVE-2024-0001.json").write_text(json.dumps(cna_record("CVE-2024-0001")))
            head = TestIngest.commit(self, tmp)

            db = cve_db()
            first = ci.ingest(db, repo)
            self.assertEqual(first["records"], 1)

            # git grep exit code 1 (no matches) returns [], while exit code 128 returns None -> prepare() yields "missing"
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if "grep" in cmd:
                    return mock.Mock(returncode=128, stdout=b"")
                return real_run(cmd, *args, **kwargs)

            with mock.patch("parser.cve.cve_ingest.subprocess.run", return_value=mock.Mock(returncode=1, stdout=b"")):
                self.assertEqual(ci.candidate_paths(repo, head, "cvelist"), [])
            with mock.patch("parser.cve.cve_ingest.subprocess.run", side_effect=fake_run):
                self.assertIsNone(ci.candidate_paths(repo, head, "cvelist"))
                plan = ci.prepare(repo, None)
                self.assertEqual(plan["state"], "missing")
                res = ci.ingest(db, repo, force=True)
                self.assertEqual(res["state"], "missing")
            self.assertEqual(ids(db), ["CVE-2024-0001"])


class TestSchemaMigration(unittest.TestCase):
    """Startup schema migration adds missing m_cve.year / cve_year_idx / m_release_person columns and re-ingests."""

    env = TestIngest.env

    def test_ensure_declared_columns_and_indexes_for_legacy_cve_and_release_person(self) -> None:
        from core.TableHandling import Table
        from db_engine.spec import INT, MEDIUMBLOB, SMALLINT, TINYINT, VARCHAR
        from pipeline.db_setup import ensure_declared_columns, ensure_declared_indexes

        legacy_cve = Table(
            table_id=50,
            table_name="m_cve",
            columns=(
                ("cve_id", VARCHAR(24, bin_collation=True)),
                ("kind", TINYINT(unsigned=True)),
                ("published", INT(unsigned=True)),
                ("updated", INT(unsigned=True)),
                ("score", SMALLINT(unsigned=True)),
                ("kev", TINYINT(unsigned=True)),
                ("record_path", VARCHAR(255, bin_collation=True)),
                ("title", VARCHAR(512, bin_collation=True)),
                ("data", MEDIUMBLOB()),
            ),
            primary=("cve_id",),
            indexes=(("cve_path_idx", ("record_path",)),),
        )
        legacy_release_person = Table(
            table_id=53,
            table_name="m_release_person",
            columns=(
                ("segment_id", INT()),
                ("person_id", INT()),
                ("role_type", TINYINT(unsigned=True)),
                ("commits", INT(unsigned=True)),
            ),
            primary=("segment_id", "person_id", "role_type"),
        )
        db = SQLiteDB(":memory:", foreign_keys=False)
        db.create_table([D.m_cve_source, legacy_cve, legacy_release_person])
        db.insert_rows(
            "m_cve",
            ["cve_id", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
            [("CVE-2024-0001", 1, 0, 0, 0, 0, "p", "t", b"")],
        )

        added_cols = ensure_declared_columns(db)
        self.assertEqual(
            added_cols,
            ["m_cve.year", "m_release_person.lines_added", "m_release_person.lines_removed", "m_release_person.kconfig_added"],
        )
        self.assertTrue(db.column_exists("m_cve", "year"))
        for col in ("lines_added", "lines_removed", "kconfig_added"):
            self.assertTrue(db.column_exists("m_release_person", col))

        added_idx = ensure_declared_indexes(db, (D.m_cve,))
        self.assertEqual(added_idx, ["cve_year_idx"])
        self.assertTrue(db.index_exists("cve_year_idx", D.m_cve))

    def test_record_format_bump_triggers_full_reingest_from_format_3(self) -> None:
        self.assertGreaterEqual(cr.RECORD_FORMAT, 4)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True, env=TestIngest.env)
            d = repo / "cves" / "2024" / "0xxx"
            d.mkdir(parents=True)
            (d / "CVE-2024-0001.json").write_text(json.dumps(cna_record("CVE-2024-0001")))
            head = TestIngest.commit(self, tmp)

            db = cve_db()
            db.insert_rows("m_cve_source", ["name", "layout", "head", "format", "records", "built_at"],
                           [(repo.name, "cvelist", bytes.fromhex(head), 3, 1, 100)])
            db.insert_rows("m_cve", ["cve_id", "year", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
                           [("CVE-2024-0001", 0, 1, 0, 0, 0, 0, "p", "t", b"")])
            res = ci.ingest(db, repo)
            self.assertEqual(res["state"], "full")
            self.assertEqual(db.select_one("m_cve", ["year"], {"cve_id": "CVE-2024-0001"})[0], 2024)
            self.assertEqual(ci.source_state(db)["format"], cr.RECORD_FORMAT)
