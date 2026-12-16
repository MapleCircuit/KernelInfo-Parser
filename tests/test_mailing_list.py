"""Unit tests for the Mailing List Commit Resolver Subsystem (parser/mailing_list)."""

import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock
import urllib.request
import zlib
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path

from db_engine import create_foreign_sqlite
from db_engine.spec import INT, MEDIUMBLOB, TEXT
from parser.mailing_list.ml_types import (
    CommitFeatures,
    MLMatchTier,
    MLRelationType,
    ResolvedCommitContext,
    SmsgRecord,
)
from parser.mailing_list.ml_store import PublicInboxLocalStore
from parser.mailing_list.ml_resolver import (
    KernelCommitEmailResolver,
    extract_patch_metadata,
)
from parser.mailing_list.ml_server import MLServerRequestHandler
from parser.mailing_list.ml_client import MailingListClient



def over_writer(path: Path):
    """A writer on a public-inbox lookalike `over.sqlite3` (tables `over` and `id2num`)."""
    w = create_foreign_sqlite(path)
    w.create_table("over", {"num": INT(), "tid": INT(null=True), "sid": INT(null=True), "ts": INT(null=True),
                           "ds": INT(null=True), "ddd": MEDIUMBLOB(null=True)}, primary=("num",))
    w.create_table("id2num", {"id": TEXT(), "num": INT(null=True)}, primary=("id",))
    return w


OVER_COLUMNS = ["num", "tid", "sid", "ts", "ds", "ddd"]


class TestPatchMetadataExtraction(unittest.TestCase):
    """Test subject line parsing for patch version, sequence index, and total count."""

    def test_single_patch_default(self):
        v, idx, total = extract_patch_metadata("[PATCH] fs/ext4: fix null pointer dereference")
        self.assertEqual(v, 1)
        self.assertEqual(idx, 1)
        self.assertEqual(total, 1)

    def test_numbered_patch_series(self):
        v, idx, total = extract_patch_metadata("[PATCH v3 02/10] mm/slub: optimize kmalloc fast path")
        self.assertEqual(v, 3)
        self.assertEqual(idx, 2)
        self.assertEqual(total, 10)

    def test_cover_letter(self):
        v, idx, total = extract_patch_metadata("[PATCH v4 0/8] btrfs: improve transaction commit latency")
        self.assertEqual(v, 4)
        self.assertEqual(idx, 0)
        self.assertEqual(total, 8)

    def test_rfc_patch(self):
        v, idx, total = extract_patch_metadata("[RFC PATCH v2 1/3] sched/fair: balance wakeups")
        self.assertEqual(v, 2)
        self.assertEqual(idx, 1)
        self.assertEqual(total, 3)

    def test_no_patch_prefix(self):
        v, idx, total = extract_patch_metadata("Merge tag 'pull-request' of git://git.kernel.org")
        self.assertEqual(v, 1)
        self.assertEqual(idx, 1)
        self.assertEqual(total, 1)


class TestTypeSerialization(unittest.TestCase):
    """Test to_dict and from_dict serialization of DTO classes."""

    def test_commit_features_round_trip(self):
        feat = CommitFeatures(
            commit_id=42,
            commit_hash="0123456789abcdef0123456789abcdef01234567",
            subject="net: core: improve buffer recycling",
            author_name="Alice Dev",
            author_email="alice@example.org",
            author_date=1600000000,
            commit_message="Signed-off-by: Alice Dev <alice@example.org>\nLink: https://lore.kernel.org/r/20200913.patch1@example.org",
            patch_id="deadbeefcafebabe11223344556677889900aabb",
            blob_hashes=["feedface0123456789abcdef0123456789abcdef"],
        )
        d = feat.to_dict()
        restored = CommitFeatures.from_dict(d)
        self.assertEqual(restored.commit_id, 42)
        self.assertEqual(restored.commit_hash, "0123456789abcdef0123456789abcdef01234567")
        self.assertEqual(restored.patch_id, "deadbeefcafebabe11223344556677889900aabb")
        self.assertEqual(len(restored.blob_hashes), 1)

    def test_commit_features_extracts_root_path_lore_links(self):
        feat = CommitFeatures(
            commit_id=43,
            commit_hash="a" * 40,
            subject="fat: preallocate space",
            commit_message=(
                "Link: https://lore.kernel.org/20261012171106.146243-4-matheus.aalmeida@inf.ufrgs.br\n"
                "Link: https://lore.kernel.org/20261024013021.251898-1-matheus.aalmeida@inf.ufrgs.br/\n"
            ),
        )
        self.assertEqual(
            feat.trailer_mids,
            [
                "20261012171106.146243-4-matheus.aalmeida@inf.ufrgs.br",
                "20261024013021.251898-1-matheus.aalmeida@inf.ufrgs.br",
            ],
        )

    def test_commit_features_non_numeric_commit_id_resilience(self):
        # Unparsed Git commits have SHA as commit_id in GitService; must safely normalize to 0
        feat = CommitFeatures(commit_id="06a9a4408697aaf0b4bd88936a3075a9a0b30124", commit_hash="06a9a4408697aaf0b4bd88936a3075a9a0b30124")
        self.assertEqual(feat.commit_id, 0)
        d = {"commit_id": "06a9a4408697aaf0b4bd88936a3075a9a0b30124", "sha": "06a9a4408697aaf0b4bd88936a3075a9a0b30124"}
        restored = CommitFeatures.from_dict(d)
        self.assertEqual(restored.commit_id, 0)
        restored_ctx = ResolvedCommitContext.from_dict(d)
        self.assertEqual(restored_ctx.commit_id, 0)

    def test_resolved_context_round_trip(self):
        patch = SmsgRecord(
            num=101,
            ts=1600000100,
            ds=1600000100,
            blob="feedface0123456789abcdef0123456789abcdef",
            mids=["20200913.patch1@example.org"],
            tid=100,
            subj="[PATCH v2 1/2] net: core: improve buffer recycling",
            from_hdr="Alice Dev <alice@example.org>",
            bytes=2048,
            lines=50,
        )
        cover = SmsgRecord(
            num=100,
            ts=1600000000,
            ds=1600000000,
            blob="aabbccdd0123456789abcdef0123456789abcdef",
            mids=["20200913.cover@example.org"],
            tid=100,
            subj="[PATCH v2 0/2] net: core buffer series",
            from_hdr="Alice Dev <alice@example.org>",
            bytes=1500,
            lines=35,
        )
        ctx = ResolvedCommitContext(
            commit_id=42,
            commit_hash="0123456789abcdef0123456789abcdef01234567",
            patch_email=patch,
            cover_letter=cover,
            pull_request=None,
            matched_tier=MLMatchTier.Trailer,
            patch_version=2,
            patch_idx=1,
            patch_total=2,
        )
        d = ctx.to_dict()
        restored = ResolvedCommitContext.from_dict(d)
        self.assertEqual(restored.commit_id, 42)
        self.assertEqual(restored.matched_tier, MLMatchTier.Trailer)
        self.assertEqual(restored.patch_version, 2)
        self.assertIsNotNone(restored.patch_email)
        self.assertEqual(restored.patch_email.mids[0], "20200913.patch1@example.org")
        self.assertIsNotNone(restored.cover_letter)
        self.assertEqual(restored.cover_letter.mids[0], "20200913.cover@example.org")

    def test_from_dict_handles_none_fields(self):
        rec = SmsgRecord(num=1, tid=None, sid=None, ts=None, ds=None, bytes=None, lines=None, subj=None, from_hdr=None)
        self.assertEqual((rec.num, rec.tid, rec.sid, rec.ts, rec.ds, rec.bytes, rec.lines), (1, 0, 0, 0, 0, 0, 0))
        self.assertEqual((rec.subject, rec.author), ("", ""))

        smsg = SmsgRecord.from_dict({
            "num": 7, "tid": None, "sid": None, "ts": None, "ds": None,
            "subject": None, "author": None, "references": None, "mids": None,
            "bytes": None, "lines": None,
        })
        self.assertEqual((smsg.num, smsg.tid, smsg.sid, smsg.ts, smsg.ds, smsg.bytes, smsg.lines), (7, 0, 0, 0, 0, 0, 0))
        self.assertEqual((smsg.subject, smsg.author, smsg.references, smsg.mids), ("", "", [], []))

        feat = CommitFeatures.from_dict({
            "sha": "a" * 40, "author_ts": None, "commit_ts": None, "commit_id": None,
            "subject": None, "message": None, "trailer_mids": None, "patch_ids": None, "file_blobs": None,
        })
        self.assertEqual((feat.author_ts, feat.commit_ts, feat.commit_id, feat.subject, feat.message), (0, 0, 0, "", ""))

        ctx = ResolvedCommitContext.from_dict({
            "commit_sha": "b" * 40, "matched_tier": None, "patch_email": smsg.to_dict(),
            "sibling_patches": None, "patch_version": None, "patch_idx": None, "patch_total": None, "commit_id": None,
        })
        self.assertEqual((ctx.matched_tier, ctx.patch_version, ctx.patch_idx, ctx.patch_total, ctx.commit_id), (0, 1, 0, 0, 0))
        self.assertEqual(ResolvedCommitContext.from_dict({"commit_sha": "b" * 40, "patch_version": 0}).patch_version, 0)


class TestPublicInboxLocalStore(unittest.TestCase):
    """Test SQLite operations over public-inbox v2 format."""

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.storage_dir = Path(self.test_dir.name)

        # 1. Create over.sqlite3
        conn = over_writer(self.storage_dir / "over.sqlite3")

        # Create compressed ddd blob
        # Format: subject\nfrom\nrefs\nmessage_id\nkv\n
        from_hdr = "Alice Dev <alice@example.org>"
        subj = "[PATCH 1/2] driver: core: bus probe"
        mid = "20210515.patch1@example.org"
        refs = ""
        blob_sha = ":deadbeef0123456789abcdef0123456789abcdef"
        raw_ddd = f"{subj}\n{from_hdr}\n{refs}\n{mid}\n{blob_sha}\n".encode("utf-8")
        compressed_ddd = zlib.compress(raw_ddd)

        conn.insert_rows("over", OVER_COLUMNS, [(10, 10, 1, 1621000000, 1621000000, compressed_ddd)])
        conn.insert_rows("id2num", ["id", "num"], [(mid, 10)])

        # Cover letter
        c_subj = "[PATCH 0/2] driver: core: bus series"
        c_mid = "20210515.cover@example.org"
        c_blob = ":feedface0123456789abcdef0123456789abcdef"
        c_raw = f"{c_subj}\n{from_hdr}\n{refs}\n{c_mid}\n{c_blob}\n".encode("utf-8")
        conn.insert_rows("over", OVER_COLUMNS, [(9, 10, 1, 1620999900, 1620999900, zlib.compress(c_raw))])
        conn.insert_rows("id2num", ["id", "num"], [(c_mid, 9)])
        conn.close()

        # 2. Create msgmap.sqlite3
        conn2 = create_foreign_sqlite(self.storage_dir / "msgmap.sqlite3")
        conn2.create_table("msg_map", {"num": INT(), "mid": TEXT(null=True)}, primary=("num",))
        conn2.insert_rows("msg_map", ["num", "mid"], [(10, mid), (9, c_mid)])
        conn2.close()

        self.store = PublicInboxLocalStore(self.storage_dir)

    def tearDown(self):
        self.store.close()
        self.test_dir.cleanup()

    def test_lookup_by_mid(self):
        rec = self.store.lookup_by_mid("20210515.patch1@example.org")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.num, 10)
        self.assertEqual(rec.tid, 10)
        self.assertEqual(rec.blob, "deadbeef0123456789abcdef0123456789abcdef")
        self.assertIn("20210515.patch1@example.org", rec.mids)

    def test_lookup_by_blob(self):
        recs = self.store.lookup_by_blob("deadbeef0123456789abcdef0123456789abcdef")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].num, 10)

    def test_lookup_thread(self):
        thread = self.store.lookup_thread(10)
        self.assertEqual(len(thread), 2)

    def _insert_future_dated_message(self):
        """Add a message whose Date: header is a year ahead of now; returns its Message-ID."""
        mid = "20990101.future@example.org"
        raw = (
            "[PATCH 1/1] driver: core: dated in the future\n"
            "Bob Dev <bob@example.org>\n"
            "\n"
            f"{mid}\n"
            ":abcdef010123456789abcdef0123456789abcdef\n"
        ).encode("utf-8")
        ahead = int(time.time()) + 86400 * 365
        conn = create_foreign_sqlite(self.storage_dir / "over.sqlite3")
        conn.insert_rows("over", OVER_COLUMNS, [(11, 11, 2, ahead, ahead, zlib.compress(raw))])
        conn.insert_rows("id2num", ["id", "num"], [(mid, 11)])
        conn.close()
        return mid

    def test_empty_query_browse_excludes_future_dated(self):
        self._insert_future_dated_message()
        found = self.store.search_emails(query="", limit=50)
        nums = sorted(r["num"] for r in found["results"])
        self.assertEqual(nums, [9, 10])
        self.assertEqual(found["total"], 2)

    def test_empty_query_browse_skips_ghosts(self):
        """Ghost rows (num <= 0) carry no ds; the browse filter (`ds <=`, index-driven) drops them."""
        conn = create_foreign_sqlite(self.storage_dir / "over.sqlite3")
        conn.insert_rows("over", OVER_COLUMNS, [(-3, 10, None, None, None, zlib.compress(b"ghost"))])
        conn.close()
        found = self.store.search_emails(query="", limit=50)
        self.assertEqual(sorted(r["num"] for r in found["results"]), [9, 10])

    def test_explicit_query_still_finds_future_dated(self):
        self._insert_future_dated_message()
        found = self.store.search_emails(query="dated in the future", limit=50)
        self.assertEqual([r["num"] for r in found["results"]], [11])

    def test_unpack_standard_public_inbox_ddd(self):
        raw_ddd = (
            "[GIT PULL] hwmon updates for v7.4\n"
            "Guenter Roeck <linux@roeck-us.net>\n"
            "<ref1@example.org> <ref2@example.org>\n"
            "Linus Torvalds <torvalds@linux-foundation.org>\n"
            "linux-hwmon@vger.kernel.org\n"
            "97d1c1e335274a9b7fe1944f10f568c3b9fb81c8\n"
            "20261025145958.3032379-1-linux@roeck-us.net\n"
            "24650\n"
            "428\n"
        ).encode("utf-8")
        row = (100, 50, 1, 1600000000, 1600000000, zlib.compress(raw_ddd))
        rec = PublicInboxLocalStore._unpack_row(row)
        self.assertEqual(rec.subject, "[GIT PULL] hwmon updates for v7.4")
        self.assertEqual(rec.author, "Guenter Roeck <linux@roeck-us.net>")
        self.assertEqual(rec.references, ["ref1@example.org", "ref2@example.org"])
        self.assertEqual(rec.mids, ["20261025145958.3032379-1-linux@roeck-us.net"])
        self.assertEqual(rec.git_blob, "97d1c1e335274a9b7fe1944f10f568c3b9fb81c8")
        self.assertEqual(rec.bytes, 24650)
        self.assertEqual(rec.lines, 428)


class MockStore:
    """Mock PublicInboxLocalStore for tier resolution tests."""

    def __init__(self):
        self.mid_map: dict[str, SmsgRecord] = {}
        self.blob_map: dict[str, list[SmsgRecord]] = {}
        self.threads: dict[int, list[SmsgRecord]] = {}
        self.root = Path("/tmp")
        self.idx_dir = Path("/tmp")
        self.shard_count = 0
        self.xap_db = None
        self.qp = None

    def add_record(self, rec: SmsgRecord):
        for mid in rec.mids:
            self.mid_map[mid] = rec
        if rec.blob:
            self.blob_map.setdefault(rec.blob, []).append(rec)
        self.threads.setdefault(rec.tid, []).append(rec)

    def lookup_by_mid(self, mid: str) -> SmsgRecord | None:
        return self.mid_map.get(mid)

    get_by_mid = lookup_by_mid

    def lookup_by_blob(self, blob_sha: str) -> list[SmsgRecord]:
        return self.blob_map.get(blob_sha, [])

    def lookup_thread(self, tid: int, limit: int = 1000, offset: int = 0) -> list[SmsgRecord]:
        return self.threads.get(tid, [])[offset : offset + limit]

    get_thread_by_tid = lookup_thread

    def search_over_subjects(self, pattern: str, limit: int = 20, scan_limit: int = 500) -> list[SmsgRecord]:
        matches = []
        for r in self.mid_map.values():
            if pattern.lower() in r.subject.lower():
                matches.append(r)
        return matches[:limit]

    def search_patch_id(self, patch_id: str) -> list[SmsgRecord]:
        return []

    def search_metadata(self, author_name: str, author_date: int, subject: str) -> list[SmsgRecord]:
        results = []
        for r in self.mid_map.values():
            if author_name.lower() in r.from_hdr.lower() and abs(author_date - r.ds) < 86400 * 7:
                results.append(r)
        return results

    def search_pull_request(self, tag_or_branch: str, repo_url: str | None = None) -> list[SmsgRecord]:
        results = []
        for r in self.mid_map.values():
            if "pull" in r.subj.lower() and tag_or_branch.lower() in r.subj.lower():
                results.append(r)
        return results

    def get_email_detail(self, mid_or_num):
        rec = self.mid_map.get(str(mid_or_num))
        if not rec:
            for r in self.mid_map.values():
                if r.num == mid_or_num or str(r.num) == str(mid_or_num):
                    rec = r
                    break
        if not rec:
            return None
        return {
            "num": rec.num,
            "tid": rec.tid,
            "sid": rec.sid,
            "subject": rec.subject,
            "author": rec.author,
            "timestamp": rec.ts,
            "message_id": rec.mids[0] if rec.mids else "",
            "mids": rec.mids,
            "body": "Mock body content",
            "is_patch": "[patch" in rec.subject.lower(),
            "raw": f"From: {rec.author}\nSubject: {rec.subject}\n\nMock body content\n",
        }

    def get_thread_messages(self, tid, limit=1000, offset=0):
        thread = self.threads.get(tid, [])
        total = len(thread)
        thread = thread[offset : offset + limit]
        return {
            "tid": tid,
            "subject": thread[0].subject if thread else "",
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": (offset + len(thread)) < total,
            "participants": list({r.author for r in thread}),
            "messages": [
                {
                    "num": r.num,
                    "tid": r.tid,
                    "sid": r.sid,
                    "subject": r.subject,
                    "author": r.author,
                    "timestamp": r.ts,
                    "message_id": r.mids[0] if r.mids else "",
                }
                for r in thread
            ],
        }

    def search_emails(self, query="", limit=50, offset=0, filter_type="all"):
        matches = []
        for r in self.mid_map.values():
            if not query or query.lower() in r.subject.lower():
                matches.append(r)
        return {
            "query": query,
            "total": len(matches),
            "results": [
                {"num": r.num, "tid": r.tid, "subject": r.subject, "message_id": r.mids[0] if r.mids else ""}
                for r in matches[offset : offset + limit]
            ],
        }

    def close(self):
        pass


class TestKernelCommitEmailResolver(unittest.TestCase):
    """Test the 5-tier waterfall resolution in KernelCommitEmailResolver."""

    def setUp(self):
        self.mock_store = MockStore()
        self.resolver = KernelCommitEmailResolver(self.mock_store)

    def test_tier_1_trailer_resolution(self):
        rec = SmsgRecord(
            num=1,
            ts=1600000000,
            ds=1600000000,
            blob="abc123",
            mids=["20201010.patch@lore.kernel.org"],
            tid=1,
            subj="[PATCH 1/1] kbuild: fix typo",
            from_hdr="Bob Developer <bob@kernel.org>",
            bytes=1000,
            lines=20,
        )
        self.mock_store.add_record(rec)

        commit = CommitFeatures(
            commit_id=1,
            commit_hash="aaaa1111bbbb2222cccc3333dddd4444eeee5555",
            subject="kbuild: fix typo",
            author_name="Bob Developer",
            author_email="bob@kernel.org",
            author_date=1600000000,
            commit_message="Fix typo in Makefile\n\nLink: https://lore.kernel.org/r/20201010.patch@lore.kernel.org\nSigned-off-by: Bob Developer <bob@kernel.org>",
        )

        ctx = self.resolver.resolve_commit(commit)
        self.assertEqual(ctx.matched_tier, MLMatchTier.Trailer)
        self.assertIsNotNone(ctx.patch_email)
        self.assertEqual(ctx.patch_email.mids[0], "20201010.patch@lore.kernel.org")

    def test_tier_3_blob_resolution(self):
        rec = SmsgRecord(
            num=2,
            ts=1600000000,
            ds=1600000000,
            blob="0123456789abcdef0123456789abcdef01234567",
            mids=["20201011.blob@lore.kernel.org"],
            tid=2,
            subj="[PATCH 1/2] fs: optimize lookup",
            from_hdr="Carol Dev <carol@kernel.org>",
            bytes=2000,
            lines=40,
        )
        self.mock_store.add_record(rec)

        commit = CommitFeatures(
            commit_id=2,
            commit_hash="bbbb1111bbbb2222cccc3333dddd4444eeee5555",
            subject="fs: optimize lookup",
            author_name="Carol Dev",
            author_email="carol@kernel.org",
            author_date=1600000000,
            commit_message="FS improvements without link trailers.",
            blob_hashes=["0123456789abcdef0123456789abcdef01234567"],
        )

        ctx = self.resolver.resolve_commit(commit)
        self.assertEqual(ctx.matched_tier, MLMatchTier.BlobHash)
        self.assertIsNotNone(ctx.patch_email)
        self.assertEqual(ctx.patch_email.mids[0], "20201011.blob@lore.kernel.org")

    def test_tier_5_metadata_fallback(self):
        rec = SmsgRecord(
            num=3,
            ts=1600000000,
            ds=1600000000,
            blob="someblob",
            mids=["20201012.meta@lore.kernel.org"],
            tid=3,
            subj="[PATCH] sched: update balance threshold",
            from_hdr="Dave Engineer <dave@kernel.org>",
            bytes=1500,
            lines=30,
        )
        self.mock_store.add_record(rec)

        commit = CommitFeatures(
            commit_id=3,
            commit_hash="cccc1111bbbb2222cccc3333dddd4444eeee5555",
            subject="sched: update balance threshold",
            author_name="Dave Engineer",
            author_email="dave@kernel.org",
            author_date=1600000010,
            commit_message="Sched tune without links or blob matches.",
        )

        ctx = self.resolver.resolve_commit(commit)
        self.assertEqual(ctx.matched_tier, MLMatchTier.MetadataFallback)
        self.assertIsNotNone(ctx.patch_email)
        self.assertEqual(ctx.patch_email.mids[0], "20201012.meta@lore.kernel.org")

    def test_pull_request_resolution(self):
        pr_rec = SmsgRecord(
            num=4,
            ts=1600000000,
            ds=1600000000,
            blob="prblob",
            mids=["20201015.pull@lore.kernel.org"],
            tid=4,
            subj="[GIT PULL] ext4 fixes for v5.10-rc1",
            from_hdr="Theodore Ts'o <tytso@mit.edu>",
            bytes=5000,
            lines=100,
        )
        self.mock_store.add_record(pr_rec)

        commit = CommitFeatures(
            commit_id=4,
            commit_hash="dddd1111bbbb2222cccc3333dddd4444eeee5555",
            subject="Merge tag 'ext4_for_5.10-rc1' of git://git.kernel.org/pub/scm/linux/kernel/git/tytso/ext4",
            author_name="Linus Torvalds",
            author_email="torvalds@linux-foundation.org",
            author_date=1600001000,
            commit_message="Merge tag 'ext4_for_5.10-rc1'...",
        )

        ctx = self.resolver.resolve_commit(commit)
        self.assertIsNotNone(ctx.pull_request)
        self.assertEqual(ctx.pull_request.mids[0], "20201015.pull@lore.kernel.org")


class TestStagingAndPropagation(unittest.TestCase):
    """Test staging resolved records into TableEngine bridge format."""

    class MockTableEngine:
        def __init__(self):
            self.rows = []

        def set(self, table_id, row):
            self.rows.append((table_id, row))

    def test_stage_resolved_context(self):
        te = self.MockTableEngine()
        patch = SmsgRecord(
            num=1,
            ts=1600000000,
            ds=1600000000,
            blob="b1",
            mids=["patch@example.org"],
            tid=10,
            subj="[PATCH v2 1/3] driver: update",
            from_hdr="Eve <eve@example.org>",
            bytes=100,
            lines=10,
        )
        cover = SmsgRecord(
            num=2,
            ts=1600000000,
            ds=1600000000,
            blob="b2",
            mids=["cover@example.org"],
            tid=10,
            subj="[PATCH v2 0/3] driver: series",
            from_hdr="Eve <eve@example.org>",
            bytes=200,
            lines=20,
        )
        ctx = ResolvedCommitContext(
            commit_id=99,
            commit_hash="abcdef",
            patch_email=patch,
            cover_letter=cover,
            pull_request=None,
            matched_tier=MLMatchTier.Trailer,
            patch_version=2,
            patch_idx=1,
            patch_total=3,
        )

        staged = MailingListClient.stage_resolved_context(te, 99, ctx)
        self.assertEqual(len(staged), 2)
        self.assertEqual(len(te.rows), 2)
        # Check relation types: Patch (1), CoverLetter (2)
        self.assertEqual(te.rows[0][1][3], int(MLRelationType.Patch))
        self.assertEqual(te.rows[1][1][3], int(MLRelationType.CoverLetter))

    def test_propagate_pull_request(self):
        te = self.MockTableEngine()
        count = MailingListClient.propagate_pull_request_to_children(
            te,
            child_commit_ids=[101, 102, 103],
            pr_mid="pr-mid@example.org",
            pr_tid=555,
        )
        self.assertEqual(count, 3)
        self.assertEqual(len(te.rows), 3)
        for _, row in te.rows:
            self.assertEqual(row[1], "pr-mid@example.org")
            self.assertEqual(row[2], 555)
            self.assertEqual(row[3], int(MLRelationType.PullRequest))
            self.assertEqual(row[4], int(MLMatchTier.PullRequest))

    def test_stage_resolved_context_with_table_schema(self):
        """Verify staging works when passing Table instance (m_commit_email) into G.TE."""
        from core.DBLayout import m_commit_email
        from core.globalstuff import G

        te = self.MockTableEngine()
        orig_te = getattr(G, "TE", None)
        G.TE = te
        try:
            ctx = ResolvedCommitContext(
                commit_id=123,
                commit_hash="abcdef123",
                patch_email=SmsgRecord(
                    num=1, ts=1, ds=1, blob="b", mids=["p@ex.org"], tid=10, subj="[PATCH] test", from_hdr="A", bytes=1, lines=1
                ),
                matched_tier=MLMatchTier.Trailer,
                patch_version=1,
                patch_idx=1,
                patch_total=1,
            )
            staged = MailingListClient.stage_resolved_context(m_commit_email, 123, ctx)
            self.assertEqual(len(staged), 1)
            self.assertEqual(len(te.rows), 1)
            self.assertEqual(te.rows[0][0], m_commit_email.table_id)
            self.assertEqual(te.rows[0][1][0], 123)
            self.assertEqual(te.rows[0][1][1], "p@ex.org")
        finally:
            G.TE = orig_te


class TestServerClientHTTPRoundTrip(unittest.TestCase):
    """Test HTTP daemon requests between MLServerRequestHandler and MailingListClient."""

    @classmethod
    def setUpClass(cls):
        # Create a mock resolver on the server
        mock_store = MockStore()
        rec = SmsgRecord(
            num=1,
            ts=1600000000,
            ds=1600000000,
            blob="b_http",
            mids=["http.test@example.org"],
            tid=77,
            subj="[PATCH 1/1] net: http test",
            from_hdr="Frank <frank@example.org>",
            bytes=500,
            lines=25,
        )
        mock_store.add_record(rec)
        cls.resolver = KernelCommitEmailResolver(mock_store)

        # Start HTTP server on an ephemeral port
        cls.server = HTTPServer(("127.0.0.1", 0), MLServerRequestHandler)
        cls.server.resolver = cls.resolver
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_health_check(self):
        url = f"http://127.0.0.1:{self.port}/health"
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data.get("status"), "ok")

    def test_resolve_batch_over_http(self):
        commit = CommitFeatures(
            commit_id=10,
            commit_hash="ffff111122223333444455556666777788889999",
            subject="net: http test",
            author_name="Frank",
            author_email="frank@example.org",
            author_date=1600000000,
            commit_message="Trailer Link: https://lore.kernel.org/r/http.test@example.org",
        )
        url = f"http://127.0.0.1:{self.port}/resolve_batch"
        payload = json.dumps({"commits": [commit.to_dict()]}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            results = data.get("results", {})
            self.assertIn("ffff111122223333444455556666777788889999", results)
            res = ResolvedCommitContext.from_dict(results["ffff111122223333444455556666777788889999"])
            self.assertIsNotNone(res.patch_email)
            self.assertEqual(res.patch_email.mids[0], "http.test@example.org")

    def test_get_message_over_http(self):
        url = f"http://127.0.0.1:{self.port}/message?mid=http.test@example.org"
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            msg = data.get("message")
            self.assertIsNotNone(msg)
            self.assertEqual(msg.get("message_id"), "http.test@example.org")
            self.assertEqual(msg.get("subject"), "[PATCH 1/1] net: http test")

    def test_get_thread_over_http(self):
        url = f"http://127.0.0.1:{self.port}/thread?tid=77"
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data.get("tid"), 77)
            self.assertEqual(data.get("total"), 1)
            self.assertEqual(len(data.get("messages", [])), 1)

    def test_search_over_http(self):
        url = f"http://127.0.0.1:{self.port}/search?q=http+test"
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(data.get("total", 0), 1)
            self.assertEqual(data.get("results")[0]["message_id"], "http.test@example.org")


class TestMemoryBounds(unittest.TestCase):
    """Query results must stay proportional to the page, not to the archive.

    The archive this runs against holds 22M messages in a 19GB overview database, where
    one unbounded fetch exhausted the host's RAM and got the daemon OOM-killed.
    """

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.storage_dir = Path(self.test_dir.name)
        conn = over_writer(self.storage_dir / "over.sqlite3")
        # One thread of 40 messages, newest last.
        for i in range(40):
            subj = f"[PATCH {i}/40] subsystem: change number {i}"
            ddd = zlib.compress(
                f"{subj}\nDev <dev@example.org>\n\nTo\nCc\n{'a' * 40}\nmid{i}@example.org\n100\n5\n".encode()
            )
            conn.insert_rows("over", OVER_COLUMNS, [(i + 1, 7, 1, 1600000000 + i, 1600000000 + i, ddd)])
            conn.insert_rows("id2num", ["id", "num"], [(f"mid{i}@example.org", i + 1)])
        conn.close()
        self.store = PublicInboxLocalStore(self.storage_dir)

    def tearDown(self):
        self.store.close()
        self.test_dir.cleanup()

    def test_thread_fetch_is_bounded_and_reports_real_total(self):
        self.assertEqual(self.store.count_thread_messages(7), 40)
        page = self.store.get_thread_by_tid(7, limit=10)
        self.assertEqual(len(page), 10)
        data = self.store.get_thread_messages(7, limit=10)
        self.assertEqual(len(data["messages"]), 10)
        self.assertEqual(data["total"], 40, "total must be the real thread size")
        self.assertTrue(data["truncated"])

    def test_thread_fetch_cap_cannot_be_exceeded_by_a_caller(self):
        from parser.mailing_list.ml_store import MAX_THREAD_MESSAGES

        page = self.store.get_thread_by_tid(7, limit=MAX_THREAD_MESSAGES * 100)
        self.assertLessEqual(len(page), MAX_THREAD_MESSAGES)

    def test_thread_offset_pages_without_overlap(self):
        first = self.store.get_thread_by_tid(7, limit=10, offset=0)
        second = self.store.get_thread_by_tid(7, limit=10, offset=10)
        self.assertEqual(len(second), 10)
        self.assertFalse({r.num for r in first} & {r.num for r in second})

    def test_search_page_size_is_independent_of_offset(self):
        """A deep page must not materialize everything skipped before it."""
        shallow = self.store.search_emails(query="", limit=5, offset=0)
        deep = self.store.search_emails(query="", limit=5, offset=30)
        self.assertEqual(len(shallow["results"]), 5)
        self.assertEqual(len(deep["results"]), 5)
        self.assertFalse(
            {r["num"] for r in shallow["results"]} & {r["num"] for r in deep["results"]},
            "offset must be applied by the query, not by slicing a fetched list",
        )

    def test_search_clamps_hostile_limit_and_offset(self):
        from parser.mailing_list.ml_store import MAX_SEARCH_LIMIT, MAX_SEARCH_OFFSET

        out = self.store.search_emails(query="", limit=10_000_000, offset=10 ** 12)
        self.assertEqual(out["limit"], MAX_SEARCH_LIMIT)
        self.assertEqual(out["offset"], MAX_SEARCH_OFFSET)
        self.assertLessEqual(len(out["results"]), MAX_SEARCH_LIMIT)

    def test_search_reports_has_more(self):
        page = self.store.search_emails(query="", limit=5, offset=0)
        self.assertTrue(page["has_more"])
        tail = self.store.search_emails(query="", limit=5, offset=38)
        self.assertFalse(tail["has_more"])

    def test_cat_file_payload_rejects_implausible_size(self):
        """A desynchronized cat-file stream must not be handed a huge read()."""
        from parser.mailing_list.ml_store import MAX_RAW_EMAIL_BYTES

        class _Proc:
            class stdout:
                @staticmethod
                def read(n):
                    raise AssertionError("read() must not be called for a bogus size")

        with self.assertRaises(ValueError):
            PublicInboxLocalStore._read_cat_payload(_Proc(), MAX_RAW_EMAIL_BYTES + 1, keep=1024)
        with self.assertRaises(ValueError):
            PublicInboxLocalStore._read_cat_payload(_Proc(), -5, keep=1024)

    def test_cat_file_payload_drains_oversized_body_without_keeping_it(self):
        """The tail beyond `keep` is consumed to resync, not retained."""
        body = b"x" * 4096

        class _Proc:
            def __init__(self):
                self.buf = body + b"\n"

            class _Out:
                def __init__(self, outer):
                    self.outer = outer

                def read(self, n):
                    chunk = self.outer.buf[:n]
                    self.outer.buf = self.outer.buf[n:]
                    return chunk

            @property
            def stdout(self):
                if not hasattr(self, "_out"):
                    self._out = self._Out(self)
                return self._out

        proc = _Proc()
        kept = PublicInboxLocalStore._read_cat_payload(proc, len(body), keep=100)
        self.assertEqual(len(kept), 100)
        self.assertEqual(proc.buf, b"", "payload tail and trailing LF must be consumed")


class TestXapianSerialization(unittest.TestCase):
    """A xapian.Database is not thread-safe: searching must hold the store lock.

    Concurrent searches on the shared handle abort the daemon process inside
    libxapian, so `execute_xapian` and `parse_query` must serialize on `_qp_lock`.
    """

    class _FakeMSet(list):
        """Stands in for a xapian.MSet, which is a sequence plus match estimates."""

        def get_matches_estimated(self) -> int:
            return len(self)

    @staticmethod
    def _bare_store() -> PublicInboxLocalStore:
        """A store with only the Xapian attributes set, bypassing on-disk discovery."""
        store = object.__new__(PublicInboxLocalStore)
        store._qp_lock = threading.Lock()
        store.xap_db = object()
        store.qp = None
        store.get_by_mid = lambda mid: None
        return store

    def test_execute_xapian_holds_lock_while_searching(self):
        import parser.mailing_list.ml_store as ml_store

        held: list[bool] = []
        store = self._bare_store()

        class _FakeEnquire:
            def __init__(self, db):
                held.append(store._qp_lock.locked())

            def set_query(self, q):
                pass

            def set_weighting_scheme(self, w):
                pass

            def set_sort_by_value(self, slot, reverse):
                pass

            def get_mset(self, start, limit):
                held.append(store._qp_lock.locked())
                return TestXapianSerialization._FakeMSet()

        class _FakeXapian:
            Enquire = _FakeEnquire
            DatabaseModifiedError = RuntimeError

            @staticmethod
            def BoolWeight():
                return None

        orig_xapian, orig_has = ml_store.xapian, ml_store.HAS_XAPIAN
        ml_store.xapian, ml_store.HAS_XAPIAN = _FakeXapian, True
        try:
            self.assertEqual(store.execute_xapian(object(), limit=5), [])
        finally:
            ml_store.xapian, ml_store.HAS_XAPIAN = orig_xapian, orig_has

        self.assertEqual(held, [True, True], "Xapian search ran without holding _qp_lock")
        self.assertFalse(store._qp_lock.locked(), "lock was not released")

    def test_parse_query_holds_lock(self):
        import parser.mailing_list.ml_store as ml_store

        seen: list[bool] = []

        class _FakeQP:
            def parse_query(self, q, flags=None):
                seen.append(store._qp_lock.locked())
                return "query"

        store = self._bare_store()
        store.qp = _FakeQP()

        orig_has = ml_store.HAS_XAPIAN
        orig_xapian = ml_store.xapian
        ml_store.HAS_XAPIAN, ml_store.xapian = True, object()
        try:
            self.assertEqual(store.parse_query("s:test"), "query")
            self.assertEqual(store.parse_query("s:test", 3), "query")
        finally:
            ml_store.HAS_XAPIAN, ml_store.xapian = orig_has, orig_xapian

        self.assertEqual(seen, [True, True], "parse_query ran without holding _qp_lock")
        self.assertFalse(store._qp_lock.locked())

    def test_xapian_failure_is_not_silently_masked_as_empty_success(self):
        import parser.mailing_list.ml_store as ml_store

        store = self._bare_store()
        store.shard_errors = []
        store.qp = object()
        store.parse_query = lambda q, flags=None: (_ for _ in ()).throw(RuntimeError("corrupt shard B-tree"))
        store.search_over_subjects = lambda *a, **k: []

        orig_has, orig_xapian = ml_store.HAS_XAPIAN, ml_store.xapian
        ml_store.HAS_XAPIAN, ml_store.xapian = True, object()
        try:
            with self.assertRaises(RuntimeError) as ctx:
                store.search_emails(query="ext3", limit=10)
            self.assertIn("Primary Xapian search failed", str(ctx.exception))
        finally:
            ml_store.HAS_XAPIAN, ml_store.xapian = orig_has, orig_xapian

    def test_foreign_sqlite_defaults_to_mutable_safe_ro_and_quick_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "over.sqlite3"
            w = over_writer(db_path)
            w.close()
            st = PublicInboxLocalStore(Path(tmp))
            try:
                self.assertFalse(st.over_db.immutable)
                integrity = st.check_integrity(full=True)
                self.assertTrue(integrity["ok"])
                self.assertEqual(integrity["over_sqlite"]["status"].lower(), "ok")
            finally:
                st.close()


class TestRankedSearch(unittest.TestCase):
    """Plain-text search ranks Subject matches ahead of newer body-only traffic and returns each article once."""

    # (mid, num, subject, body, date): newest first by date; "t@x" is indexed in two shards (a cross-post)
    DOCS = (
        ("r1@x", 1, "Re: [PATCH] mm: unrelated", "quoting ext2: mark as deprecated", 500),
        ("r2@x", 2, "[GIT PULL] vfs", "ext2 mark as deprecated", 400),
        ("rep@x", 3, "Re: [PATCH] ext2: mark as deprecated", "", 200),
        ("t@x", 4, "[PATCH] ext2: mark as deprecated", "", 100),
        ("t@x", 4, "[PATCH] ext2: mark as deprecated", "", 100),
        ("old@x", 5, "ext2: mark as deprecated and more", "", 50),
    )

    def _store(self, docs=None):
        from parser.mailing_list import ml_store
        docs = self.DOCS if docs is None else docs

        class Q:
            def __init__(self, pred):
                self.pred = pred

        class FakeQP:
            def parse_query(self, text, flags=None):
                if text.startswith("s:"):
                    words = [w[2:].lower() for w in text.split()]
                    return Q(lambda d: all(w in ml_store._WORD_RE.findall(d[2].lower()) for w in words))
                words = ml_store._WORD_RE.findall(text.lower())
                return Q(lambda d: all(w in ml_store._WORD_RE.findall((d[2] + " " + d[3]).lower()) for w in words))

        class Term:
            def __init__(self, t):
                self.term = t.encode()

        class Doc:
            def __init__(self, mid):
                self.mid = mid

            def termlist(self):
                return [Term("XSUBJ"), Term(f"Q{self.mid}")]

        class Match:
            def __init__(self, mid):
                self.document = Doc(mid)

        class MSet(list):
            total = 0

            def get_matches_estimated(self):
                return self.total

        class FakeEnquire:
            def __init__(self, db):
                self.q = None

            def set_query(self, q):
                self.q = q

            def set_weighting_scheme(self, w):
                pass

            def set_sort_by_value(self, slot, reverse):
                pass

            def set_sort_by_relevance_then_value(self, slot, reverse):
                pass

            def get_mset(self, start, limit, check=0):
                hits = sorted((d for d in docs if self.q.pred(d)), key=lambda d: -d[4])
                out = MSet(Match(d[0]) for d in hits[start:start + limit])
                out.total = len(hits)
                return out

        class FakeQuery:
            OP_AND_NOT = "and_not"

            def __new__(cls, op, a, b):
                return Q(lambda d: a.pred(d) and not b.pred(d))

        class FakeXapian:
            Enquire = FakeEnquire
            Query = FakeQuery
            DatabaseModifiedError = RuntimeError

            @staticmethod
            def BoolWeight():
                return None

            @staticmethod
            def BM25Weight():
                return None

        store = object.__new__(PublicInboxLocalStore)
        store._qp_lock = threading.Lock()
        store.xap_db = object()
        store.qp = FakeQP()
        store.shard_errors = []
        by_mid = {d[0]: d for d in docs}
        store.get_by_mid = lambda mid: SmsgRecord(num=by_mid[mid][1], tid=1, subject=by_mid[mid][2],
                                                  ds=by_mid[mid][4], mids=[mid])
        orig = (ml_store.xapian, ml_store.HAS_XAPIAN)
        ml_store.xapian, ml_store.HAS_XAPIAN = FakeXapian, True
        self.addCleanup(lambda: setattr(ml_store, "xapian", orig[0]) or setattr(ml_store, "HAS_XAPIAN", orig[1]))
        return store

    def test_subject_matches_rank_first_and_hits_are_unique(self):
        store = self._store()
        out = store.search_emails(query="ext2: mark as deprecated", limit=10)
        subjects = [r["subject"] for r in out["results"]]
        nums = [r["num"] for r in out["results"]]
        self.assertEqual(len(nums), len(set(nums)), "a cross-posted message must appear once")
        self.assertEqual(subjects[:2], ["Re: [PATCH] ext2: mark as deprecated", "[PATCH] ext2: mark as deprecated"])
        self.assertEqual(subjects[2], "ext2: mark as deprecated and more")
        self.assertEqual(set(subjects[3:]), {"Re: [PATCH] mm: unrelated", "[GIT PULL] vfs"})

    def test_paging_crosses_the_subject_tier_without_overlap(self):
        store = self._store()
        first = store.search_emails(query="ext2 mark deprecated", limit=2, offset=0)["results"]
        second = store.search_emails(query="ext2 mark deprecated", limit=2, offset=2)["results"]
        third = store.search_emails(query="ext2 mark deprecated", limit=2, offset=4)["results"]
        nums = [r["num"] for r in first + second + third]
        self.assertEqual(nums[:2], [3, 4])  # subject tier first
        self.assertEqual(nums[-2:], [1, 2])  # then the body-only matches, newest first
        # A cross-posted article appears exactly once across every page
        self.assertEqual(len(nums), len(set(nums)))
        self.assertEqual(set(nums), {1, 2, 3, 4, 5})

    def _walk(self, store, query, limit, filter_type="all"):
        """All pages at a limit: (concatenated nums, per-page (len, has_more))."""
        nums, pages, offset = [], [], 0
        while True:
            out = store.search_emails(query=query, limit=limit, offset=offset, filter_type=filter_type)
            got = [r["num"] for r in out["results"]]
            pages.append((len(got), out["has_more"]))
            nums += got
            self.assertGreaterEqual(out["total"], offset + len(got) + (1 if out["has_more"] else 0))
            if not out["has_more"]:
                return nums, pages
            offset += limit
            self.assertLess(len(pages), 50, "paging did not terminate")

    def test_every_limit_walks_the_same_deduped_sequence(self):
        store = self._store()
        full, _ = self._walk(store, "ext2 mark deprecated", 100)
        self.assertEqual(full, [3, 4, 5, 1, 2])
        for limit in (1, 2, 3, 4):
            nums, pages = self._walk(store, "ext2 mark deprecated", limit)
            self.assertEqual(nums, full, f"limit={limit}")
            for n, more in pages[:-1]:
                self.assertEqual((n, more), (limit, True))
            self.assertFalse(pages[-1][1])
            self.assertTrue(0 < pages[-1][0] <= limit)

    def test_duplicates_across_page_boundary_and_tier_boundary(self):
        # "x@x" is a Tier 1 doc (subject hit) and also a Tier 2 doc (body-only copy, newer);
        # "d@x" is cross-posted straight across a page boundary.
        docs = (
            ("x@x", 10, "ext2 mark deprecated", "", 90),
            ("d@x", 11, "[PATCH] ext2 mark deprecated", "", 80),
            ("d@x", 11, "[PATCH] ext2 mark deprecated", "", 80),
            ("b@x", 12, "mm: other", "ext2 mark deprecated", 700),
            ("x@x", 10, "ext2 mark deprecated", "", 90),
            ("c@x", 13, "mm: more", "ext2 mark deprecated", 600),
        )
        store = self._store(docs)
        full, _ = self._walk(store, "ext2 mark deprecated", 100)
        self.assertEqual(sorted(full), [10, 11, 12, 13])
        self.assertEqual(len(full), 4)
        for limit in (1, 2, 3):
            nums, pages = self._walk(store, "ext2 mark deprecated", limit)
            self.assertEqual(nums, full)
            self.assertEqual([n for n, _ in pages[:-1]], [limit] * (len(pages) - 1))

    def test_untiered_syntax_query_pages_without_repeats(self):
        docs = tuple(
            (f"m{i}@x", i, f"ext2 note {i}", "", 1000 - i) for i in range(1, 7)
        ) + (("m2@x", 2, "ext2 note 2", "", 998), ("m3@x", 3, "ext2 note 3", "", 997))
        store = self._store(docs)
        q = "s:ext2"
        full, _ = self._walk(store, q, 100)
        self.assertEqual(full, [1, 2, 3, 4, 5, 6])
        for limit in (1, 2, 4):
            nums, pages = self._walk(store, q, limit)
            self.assertEqual(nums, full)
            self.assertTrue(all(n == limit for n, _ in pages[:-1]))
        self.assertFalse(store.search_emails(query=q, limit=6)["has_more"])
        self.assertTrue(store.search_emails(query=q, limit=5)["has_more"])

    def test_filter_type_pages_apply_filter_before_counting(self):
        docs = tuple(
            (f"p{i}@x", i, ("[PATCH] ext2 fix %d" if i % 3 == 0 else "ext2 chatter %d") % i, "", 1000 - i)
            for i in range(1, 16)
        ) + (("p3@x", 3, "[PATCH] ext2 fix 3", "", 997),)
        store = self._store(docs)
        expected = [3, 6, 9, 12, 15]
        for limit in (1, 2, 3):
            nums, pages = self._walk(store, "ext2", limit, filter_type="patch")
            self.assertEqual(nums, expected, f"limit={limit}")
            self.assertTrue(all(n == limit for n, _ in pages[:-1]))

    def _capped(self, cap, count=40):
        from parser.mailing_list import ml_store
        docs = tuple((f"c{i}@x", i, f"ext2 thing {i}", "", 5000 - i) for i in range(1, count + 1))
        store = self._store(docs)
        orig = ml_store.MAX_SEARCH_SCAN
        ml_store.MAX_SEARCH_SCAN = cap
        self.addCleanup(lambda: setattr(ml_store, "MAX_SEARCH_SCAN", orig))
        return store

    def test_page_straddling_the_cap_continues_natively(self):
        store = self._capped(10)
        out = store.search_emails(query="ext2", limit=4, offset=8)
        self.assertEqual([r["num"] for r in out["results"]], [9, 10, 11, 12])
        self.assertTrue(out["has_more"])
        self.assertTrue(out["scan_capped"])

    def test_offset_beyond_the_cap_stays_reachable(self):
        store = self._capped(10)
        out = store.search_emails(query="ext2", limit=4, offset=20)
        self.assertEqual([r["num"] for r in out["results"]], [21, 22, 23, 24])
        self.assertTrue(out["has_more"])
        self.assertTrue(out["scan_capped"])
        last = store.search_emails(query="ext2", limit=4, offset=36)
        self.assertEqual([r["num"] for r in last["results"]], [37, 38, 39, 40])
        self.assertFalse(last["has_more"])
        past = store.search_emails(query="ext2", limit=4, offset=60)
        self.assertEqual(past["results"], [])
        self.assertFalse(past["has_more"])
        self.assertFalse(past.get("scan_capped", False))

    def test_cap_ending_exactly_at_the_results_is_not_flagged(self):
        store = self._capped(10, count=10)
        out = store.search_emails(query="ext2", limit=4, offset=8)
        self.assertEqual([r["num"] for r in out["results"]], [9, 10])
        self.assertFalse(out["has_more"])
        self.assertNotIn("scan_capped", out)

    def test_unresolved_message_id_keeps_positions_stable(self):
        store = self._store()
        orig = store.get_by_mid
        store.get_by_mid = lambda mid: None if mid == "rep@x" else orig(mid)
        full = [r["num"] for r in store.search_emails(query="ext2 mark deprecated", limit=100)["results"]]
        self.assertEqual(full, [4, 5, 1, 2])  # rep@x (num 3) is gone but nothing shifts
        pages = [
            [r["num"] for r in store.search_emails(query="ext2 mark deprecated", limit=2, offset=o)["results"]]
            for o in (0, 2, 4)
        ]
        self.assertEqual(pages, [[4], [5, 1], [2]])

    def test_total_is_identical_on_every_page(self):
        store = self._store()
        totals = {store.search_emails(query="ext2 mark deprecated", limit=2, offset=o)["total"] for o in (0, 2, 4)}
        self.assertEqual(len(totals), 1)

    def test_skipped_prefix_is_not_resolved(self):
        store = self._store()
        calls = []
        orig = store.get_by_mid
        store.get_by_mid = lambda mid: calls.append(mid) or orig(mid)
        store.search_emails(query="ext2 mark deprecated", limit=2, offset=2)
        self.assertEqual(len(calls), 3)  # page of 2 + 1 probe, nothing of the prefix

    def test_query_syntax_runs_untiered(self):
        store = self._store()
        self.assertIsNone(store.subject_tier_query("s:ext2 deprecated"))
        self.assertIsNone(store.subject_tier_query('"mark as deprecated"'))
        self.assertIsNone(store.subject_tier_query("ext2 OR ext3"))
        self.assertIsNotNone(store.subject_tier_query("ext2: drain in-flight DIO"))

    def test_subject_match_tier(self):
        from parser.mailing_list.ml_store import subject_match_tier
        self.assertEqual(subject_match_tier("ext2: mark as deprecated", "Re: [PATCH v2 1/3] ext2: mark as deprecated"), 0)
        self.assertEqual(subject_match_tier("Remove ext3 filesystem driver", "[PATCH] fs: Remove ext3 filesystem driver"), 1)
        self.assertEqual(subject_match_tier("ext2: drain in-flight DIO", "DIO: drain ext2 in-flight"), 2)
        self.assertEqual(subject_match_tier("ext2 deprecated", "mm: something"), 3)

    def test_service_page_drops_repeated_articles(self):
        from webapp.backend.services.mailing_list_service import _dedupe_search_results
        page = {"results": [{"num": 1, "message_id": "a"}, {"num": 1, "message_id": "a"}, {"num": 2, "message_id": "b"},
                            {"num": 3, "message_id": "b"}]}
        self.assertEqual([r["num"] for r in _dedupe_search_results(page)["results"]], [1, 2])


class TestBlobQueryConstruction(unittest.TestCase):
    """A blob term must never reach Xapian as a bare prefix.

    A deleted file has no post-image, and the extractor represents it as an empty
    string. `"".startswith("0000000")` is False, so the old guard let the term become
    the bare prefix `XDFPOST`, whose wildcard expands to every blob term in the
    archive: over a gigabyte per commit, which grew the daemon until the kernel killed
    it, and a candidate list so broad it could produce false BlobHash matches.
    """

    class _FakeQuery:
        OP_OR = "OR"
        OP_WILDCARD = "WILDCARD"
        WILDCARD_LIMIT_FIRST = "FIRST"
        built: list[tuple] = []

        def __init__(self, op, arg, *rest):
            type(self).built.append((op, arg, rest))
            self.op, self.arg, self.rest = op, arg, rest

    def setUp(self):
        import parser.mailing_list.ml_resolver as mr

        self.mr = mr
        self._orig = mr.xapian
        self._FakeQuery.built = []

        class _FakeXapian:
            Query = self._FakeQuery

        mr.xapian = _FakeXapian

    def tearDown(self):
        self.mr.xapian = self._orig

    def test_empty_and_placeholder_blobs_are_rejected(self):
        norm = KernelCommitEmailResolver._normalize_blob
        self.assertEqual(norm(""), "")
        self.assertEqual(norm(None), "")
        self.assertEqual(norm("0" * 40), "")
        self.assertEqual(norm("0000000"), "")
        self.assertEqual(norm("abc"), "", "too short to be selective")
        self.assertEqual(norm("zzzznothex1234"), "")
        self.assertEqual(norm("DEADBEEF12345678"), "deadbeef12345678")

    def test_deletion_falls_back_to_the_pre_image(self):
        """A deletion has no post-image, so its pre-image term is used instead."""
        pre = "a" * 40
        queries = KernelCommitEmailResolver.blob_queries_for([(pre, "", "fs/removed.c")])
        self.assertEqual(len(queries), 1)
        patterns = [arg for op, arg, _ in self._FakeQuery.built if op == "WILDCARD"]
        self.assertEqual(patterns, ["XDFPRE" + pre[:10]])

    def test_no_query_is_built_when_both_sides_are_missing(self):
        self.assertEqual(KernelCommitEmailResolver.blob_queries_for([("", "", "x.c")]), [])
        self.assertEqual(KernelCommitEmailResolver.blob_queries_for([("0" * 40, "", "x.c")]), [])
        self.assertEqual(self._FakeQuery.built, [])

    def test_bare_prefix_wildcard_is_never_constructed(self):
        blobs = [
            ("b" * 40, "", "deleted.c"),          # deletion
            ("", "c" * 40, "added.c"),            # addition
            ("d" * 40, "e" * 40, "modified.c"),   # modification
            ("", "", "nothing.c"),                # neither side
            ("0" * 40, "0" * 40, "zeroes.c"),     # placeholders
        ]
        KernelCommitEmailResolver.blob_queries_for(blobs)
        patterns = [arg for op, arg, _ in self._FakeQuery.built if op == "WILDCARD"]
        for pattern in patterns:
            self.assertNotIn(pattern, ("XDFPOST", "XDFPRE"), "bare prefix wildcard built")
            self.assertGreater(
                len(pattern.replace("XDFPOST", "").replace("XDFPRE", "")),
                KernelCommitEmailResolver.MIN_BLOB_PREFIX - 1,
            )

    def test_probe_count_is_capped(self):
        blobs = [("", f"{i:040x}", f"f{i}.c") for i in range(1, 40)]
        queries = KernelCommitEmailResolver.blob_queries_for(blobs)
        self.assertEqual(len(queries), KernelCommitEmailResolver.MAX_BLOB_PROBES)

    def test_wildcard_expansion_is_bounded(self):
        """Every wildcard carries an expansion limit, whatever the pattern looks like."""
        KernelCommitEmailResolver.blob_queries_for([("", "f" * 40, "x.c")])
        wildcards = [(arg, rest) for op, arg, rest in self._FakeQuery.built if op == "WILDCARD"]
        self.assertEqual(len(wildcards), 1)
        _arg, rest = wildcards[0]
        self.assertEqual(rest[0], KernelCommitEmailResolver.MAX_WILDCARD_EXPANSION)
        self.assertEqual(rest[1], "FIRST")


class TestDaemonLightBrowse(unittest.TestCase):
    """An empty-query /search (newest messages) must not queue behind ingest's heavy requests."""

    def test_is_heavy_request_classification(self):
        from parser.mailing_list.ml_server import LIGHT_BROWSE_MAX_OFFSET, is_heavy_request

        self.assertFalse(is_heavy_request("/search", {"q": "", "limit": "1"}))
        self.assertFalse(is_heavy_request("/search", {"q": "  ", "offset": str(LIGHT_BROWSE_MAX_OFFSET)}))
        self.assertTrue(is_heavy_request("/search", {"q": "", "offset": str(LIGHT_BROWSE_MAX_OFFSET + 1)}))
        self.assertTrue(is_heavy_request("/search", {"q": "", "offset": "bogus"}))
        self.assertTrue(is_heavy_request("/search", {"q": "s:fix"}))
        self.assertTrue(is_heavy_request("/search", None))
        self.assertTrue(is_heavy_request("/resolve_batch", {"q": ""}))
        self.assertFalse(is_heavy_request("/message", {"num": "7"}))
        self.assertFalse(is_heavy_request("/health"))

    def test_browse_answers_while_all_slots_are_held(self):
        import json as _json
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer

        store = MagicMock()
        store.search_emails.return_value = {"results": [{"num": 7}], "total": 1}

        class Handler(MLServerRequestHandler):
            resolver = MagicMock(store=store)
            memory_guard = None
            request_slots = threading.BoundedSemaphore(1)

            def log_message(self, format, *args):
                pass

        Handler.request_slots.acquire()  # ingest holds every slot
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urllib.request.urlopen(f"{base}/search?q=&limit=1", timeout=5) as resp:
                self.assertEqual(_json.loads(resp.read())["results"][0]["num"], 7)
            req = urllib.request.Request(
                f"{base}/search", data=_json.dumps({"q": "", "limit": 1}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(_json.loads(resp.read())["results"][0]["num"], 7)
        finally:
            server.shutdown()
            server.server_close()
            Handler.request_slots.release()


class TestDaemonMemoryGuard(unittest.TestCase):
    """The daemon must refuse work rather than become the host's OOM victim."""

    def test_soft_limit_refuses_heavy_requests(self):
        from parser.mailing_list.ml_server import MemoryGuard
        import parser.mailing_list.ml_server as ml_server

        guard = MemoryGuard(max_rss_mb=100)
        orig = ml_server.current_rss_mb
        try:
            ml_server.current_rss_mb = lambda: 10.0
            self.assertIsNone(guard.check("/resolve_batch"), "well under the limit must pass")
            ml_server.current_rss_mb = lambda: 80.0
            self.assertEqual(guard.check("/resolve_batch"), 80.0, "above 75% must be reported")
        finally:
            ml_server.current_rss_mb = orig

    def test_peak_is_tracked_for_health(self):
        from parser.mailing_list.ml_server import MemoryGuard
        import parser.mailing_list.ml_server as ml_server

        guard = MemoryGuard(max_rss_mb=1000)
        orig = ml_server.current_rss_mb
        try:
            ml_server.current_rss_mb = lambda: 42.0
            guard.observe()
            ml_server.current_rss_mb = lambda: 17.0
            guard.observe()
        finally:
            ml_server.current_rss_mb = orig
        self.assertEqual(guard.peak_mb, 42.0)

    def test_heap_limit_is_applied(self):
        """RLIMIT_DATA turns a runaway allocation into a MemoryError, mid-request."""
        import resource as res
        from parser.mailing_list.ml_server import MemoryGuard

        original = res.getrlimit(res.RLIMIT_DATA)
        try:
            MemoryGuard(max_rss_mb=512).apply_heap_limit()
            soft, _hard = res.getrlimit(res.RLIMIT_DATA)
            self.assertNotEqual(soft, res.RLIM_INFINITY, "heap must be bounded")
            self.assertLessEqual(soft, int((512 + 256) * 1024 * 1024))
        finally:
            res.setrlimit(res.RLIMIT_DATA, original)

    def test_resolve_batch_defers_under_memory_pressure(self):
        """A stop predicate must defer the rest of the batch, like the time budget."""
        store = MockStore()
        resolver = KernelCommitEmailResolver(store)
        feats = [
            CommitFeatures(commit_hash=f"cc{i:038d}", subject=f"net: pressure {i}", author_name="Ida")
            for i in range(6)
        ]
        results, pending = resolver.resolve_batch_until(feats, deadline=None, should_stop=lambda: True)
        self.assertEqual(len(pending), 5)
        self.assertEqual(pending, [c.sha for c in feats[1:]])


class TestResolveBatchTimeBudget(unittest.TestCase):
    """Time-budget deferral in the resolver and adaptive chunk retry in the client."""

    @staticmethod
    def _features(count: int, prefix: str = "ab") -> list:
        return [
            CommitFeatures(
                commit_hash=f"{prefix}{i:038d}",
                subject=f"net: budget test {i}",
                author_name="Grace",
                author_email="grace@example.org",
                author_date=1600000000,
            )
            for i in range(count)
        ]

    def test_resolver_defers_commits_past_deadline(self):
        """An exhausted budget returns partial results plus the deferred SHAs."""
        store = MockStore()
        resolver = KernelCommitEmailResolver(store)
        feats = self._features(5)

        # Deadline already elapsed: first commit still runs, the rest are deferred.
        results, pending = resolver.resolve_batch_until(feats, deadline=time.monotonic() - 1.0)
        self.assertEqual(len(pending), 4)
        self.assertEqual(pending, [c.sha for c in feats[1:]])
        self.assertNotIn(feats[1].sha, results)

    def test_resolver_no_deadline_processes_everything(self):
        store = MockStore()
        resolver = KernelCommitEmailResolver(store)
        feats = self._features(3)
        _results, pending = resolver.resolve_batch_until(feats, deadline=None)
        self.assertEqual(pending, [])

    def _make_client(self, port: int, batch_size: int, timeout: float) -> MailingListClient:
        """Build a tunnel-mode client bound to a local stub daemon, bypassing _init_backend."""
        client = object.__new__(MailingListClient)
        client.cfg = {}
        client.git_dir = ""
        client.storage_dir = "/srv/lore"
        client.port = port
        client.batch_size = batch_size
        client.request_timeout = timeout
        client.auto_start = False
        client.tunnel_cfg = {}
        client.use_tunnel = True
        client._in_process_resolver = None
        client._effective_port = port
        return client

    def test_client_splits_chunk_on_timeout(self):
        """A chunk that times out is halved and retried instead of aborting the run."""
        slow_threshold = 4
        seen_sizes: list[int] = []

        class _StubHandler(MLServerRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                commits = req.get("commits", [])
                seen_sizes.append(len(commits))
                if len(commits) >= slow_threshold:
                    # Simulate a daemon too slow to answer within the client timeout.
                    time.sleep(2.0)
                try:
                    self._send_json(200, {"count": 0, "results": {}, "pending": []})
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, fmt, *args):
                pass

        # Threaded, so the abandoned slow request does not block the retries behind it.
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        server.daemon_threads = True
        server.resolver = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = self._make_client(server.server_port, batch_size=4, timeout=1.0)
            client.resolve_commits(self._features(4, prefix="cd"))
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(seen_sizes[0], 4)
        self.assertTrue(seen_sizes[1:], "timed-out chunk was never retried")
        self.assertTrue(all(n < slow_threshold for n in seen_sizes[1:]))
        self.assertEqual(sum(seen_sizes[1:]), 4)

    def test_client_requeues_pending_shas(self):
        """SHAs the daemon defers are re-sent in smaller chunks and still resolved."""
        requests: list[int] = []

        class _StubHandler(MLServerRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                commits = req.get("commits", [])
                requests.append(len(commits))
                # First call resolves one commit and defers the rest; later calls resolve all.
                if len(requests) == 1:
                    head, tail = commits[:1], commits[1:]
                else:
                    head, tail = commits, []
                results = {
                    c["sha"]: ResolvedCommitContext(
                        commit_sha=c["sha"],
                        matched_tier=int(MLMatchTier.Trailer),
                        patch_email=SmsgRecord(num=1, tid=5, subject="[PATCH] x", mids=["m@e.org"]),
                    ).to_dict()
                    for c in head
                }
                self._send_json(200, {
                    "count": len(results),
                    "results": results,
                    "pending": [c["sha"] for c in tail],
                })

            def log_message(self, fmt, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), _StubHandler)
        server.resolver = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = self._make_client(server.server_port, batch_size=4, timeout=10.0)
            feats = self._features(4, prefix="ef")
            results = client.resolve_commits(feats)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(len(results), 4)
        self.assertGreater(len(requests), 1)

    def test_client_shrinks_chunk_on_503_backpressure(self):
        """A daemon refusing work for memory reasons must shrink the request, not fail."""
        sizes: list[int] = []

        class _StubHandler(MLServerRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                commits = req.get("commits", [])
                sizes.append(len(commits))
                if len(commits) > 1:
                    self._send_json(503, {"error": "above memory soft limit"})
                else:
                    self._send_json(200, {"count": 0, "results": {}, "pending": []})

            def log_message(self, fmt, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        server.daemon_threads = True
        server.resolver = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = self._make_client(server.server_port, batch_size=4, timeout=10.0)
            client.BACKPRESSURE_SLEEP = 0.0
            results = client.resolve_commits(self._features(4, prefix="bp"))
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(results, {})
        self.assertEqual(sizes[0], 4)
        self.assertEqual(sizes[-1], 1, "chunks must shrink to single commits under backpressure")
        self.assertEqual(sizes.count(1), 4, "every commit must still be attempted")

    def test_client_sends_budget_below_timeout(self):
        """The daemon budget must be strictly below the client socket timeout."""
        captured: list[float] = []

        class _StubHandler(MLServerRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append(float(req.get("budget_s", 0)))
                self._send_json(200, {"count": 0, "results": {}, "pending": []})

            def log_message(self, fmt, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), _StubHandler)
        server.resolver = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = self._make_client(server.server_port, batch_size=10, timeout=100.0)
            client.resolve_commits(self._features(2, prefix="01"))
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(len(captured), 1)
        self.assertGreater(captured[0], 0.0)
        self.assertLess(captured[0], 100.0)

    def test_line_counter_and_commentary_isolation(self):
        """Hunk parsing respects hunk header counts and isolates post-diff commentary."""
        from parser.mailing_list.ml_patch_parser import parse_patch_from_body, extract_review_trailers
        patch_email = (
            "From: dev@example.com\n"
            "Subject: [PATCH] fix counter bug\n\n"
            "Fix the counter decrement logic.\n"
            "---\n"
            " counter.c | 2 +-\n"
            " 1 file changed, 1 insertion(+), 1 deletion(-)\n\n"
            "diff --git a/counter.c b/counter.c\n"
            "--- a/counter.c\n"
            "+++ b/counter.c\n"
            "@@ -10,3 +10,3 @@ int decrement(void)\n"
            " int a = 1;\n"
            "---count;\n"
            "+--counter;\n"
            " return a;\n\n"
            "Great patch, tested thoroughly.\n"
            "Reviewed-by: Reviewer <rev@example.com>\n"
            "Tested-by: Tester <test@example.com>\n"
            "-- \n"
            "2.43.0\n"
        )
        res = parse_patch_from_body(patch_email)
        self.assertTrue(res["is_patch"])
        self.assertEqual(len(res["diff"]["files"]), 1)
        f = res["diff"]["files"][0]
        self.assertEqual(len(f["hunks"]), 1)
        h = f["hunks"][0]
        # Hunk lines should have: 1 context ("int a = 1;"), 1 del ("--count;"), 1 add ("--counter;"), 1 context ("return a;")
        self.assertEqual(len(h["lines"]), 4)
        del_line = [l for l in h["lines"] if l[0] == "-"][0]
        self.assertEqual(del_line[3], "--count;")
        add_line = [l for l in h["lines"] if l[0] == "+"][0]
        self.assertEqual(add_line[3], "--counter;")

        # Commentary and reviews must NOT be inside the hunk!
        all_hunk_text = "".join(l[3] for l in h["lines"])
        self.assertNotIn("Great patch", all_hunk_text)
        self.assertNotIn("Reviewed-by", all_hunk_text)

        # Review trailers must be extracted
        trailers = res.get("review_trailers", [])
        trailer_types = {t["type"]: t["name"] for t in trailers}
        self.assertEqual(trailer_types.get("Reviewed-by"), "Reviewer")
        self.assertEqual(trailer_types.get("Tested-by"), "Tester")

    def test_pull_from_and_branch_merge_auto_extraction(self):
        """CommitFeatures auto-extracts maintainer pull_from and branch terms."""
        merge_msg = (
            "Merge tag 'v6.1-fixes' of git://git.kernel.org/pub/scm/linux/kernel/git/arm64/linux\n\n"
            "Pull arm64 fixes from Will Deacon <will@kernel.org>:\n\n"
            "arm64 core fixes for v6.1:\n"
            "- Fix kexec page fault\n"
        )
        feat = CommitFeatures(
            sha="abcdef" * 6 + "0123",
            subject="Merge tag 'v6.1-fixes' of git://...",
            message=merge_msg,
            is_merge=True,
        )
        self.assertEqual(feat.pull_from_name, "Will Deacon")
        self.assertEqual(feat.pull_from_email, "will@kernel.org")
        self.assertEqual(feat.merge_branch, "v6.1-fixes")


class TestRemoteDaemonBundle(unittest.TestCase):
    """Verify remote ml_server code sync includes db_engine/core and imports without mysql.connector."""

    def test_remote_daemon_bundle_imports_ml_server_isolated_without_mysql(self) -> None:
        import io
        import subprocess
        import sys
        import tarfile
        from parser.mailing_list.ml_client import _build_remote_daemon_bundle

        repo_root = Path(__file__).resolve().parents[1]
        bundle = _build_remote_daemon_bundle(repo_root)
        with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as tf:
            names = [m.name for m in tf.getmembers()]
            for required in (
                "parser/mailing_list/ml_server.py",
                "parser/mailing_list/ml_store.py",
                "db_engine/__init__.py",
                "db_engine/errors.py",
                "db_engine/foreign.py",
                "db_engine/spec.py",
                "core/__init__.py",
                "core/DBLayout.py",
            ):
                self.assertIn(required, names)
            self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))

            with tempfile.TemporaryDirectory() as tmp:
                tf.extractall(tmp)
                script = (
                    "import sys;"
                    f"sys.path.insert(0, {tmp!r});"
                    "sys.modules['mysql'] = None;"
                    "sys.modules['mysql.connector'] = None;"
                    "import parser.mailing_list.ml_server as s;"
                    "assert hasattr(s, 'DAEMON_VERSION')"
                )
                res = subprocess.run(
                    [sys.executable, "-I", "-c", script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, f"Isolated import failed:\n{res.stderr}\n{res.stdout}")


class TestDaemonReuse(unittest.TestCase):
    """Auto-start opens a daemon only when none is usable and never stops one in use."""

    def _client(self):
        from unittest import mock
        from parser.mailing_list.ml_client import MailingListClient

        with mock.patch.object(MailingListClient, "_init_backend"):
            client = MailingListClient(config={"storage_dir": "/srv/lore"})
        client.tunnel_cfg = {"host": "lore", "port": 22, "user": "u", "remote_port": 8192}
        client.DAEMON_START_TIMEOUT = 1.0
        return client

    def test_reuse_reason(self):
        from parser.mailing_list.ml_client import DAEMON_IDLE_RESTART_SECONDS, DAEMON_VERSION, daemon_reuse_reason

        self.assertIsNone(daemon_reuse_reason(None))
        self.assertEqual(daemon_reuse_reason({"version": DAEMON_VERSION}), "current")
        self.assertEqual(daemon_reuse_reason({"version": "99.0.0"}), "newer")
        self.assertEqual(daemon_reuse_reason({"version": "1.0.0"}), "unknown")
        self.assertEqual(daemon_reuse_reason({"version": "1.0.0", "in_flight": 1, "idle_s": 999}), "in use")
        self.assertEqual(daemon_reuse_reason({"version": "1.0.0", "in_flight": 0, "idle_s": 5}), "in use")
        self.assertIsNone(daemon_reuse_reason(
            {"version": "1.0.0", "in_flight": 0, "idle_s": DAEMON_IDLE_RESTART_SECONDS + 1}))

    def test_in_use_outdated_daemon_is_reused_without_ssh(self):
        from unittest import mock

        client = self._client()
        health = {"status": "ok", "version": "1.0.0", "in_flight": 2, "idle_s": 0.0}
        with mock.patch.object(client, "_probe_health", return_value=health), \
                mock.patch("parser.mailing_list.ml_client.subprocess.run") as run:
            client._ensure_remote_daemon_running()
        run.assert_not_called()

    def test_missing_daemon_ships_bundle_and_starts(self):
        from unittest import mock
        from parser.mailing_list.ml_client import DAEMON_VERSION

        client = self._client()
        probes = iter([None, {"status": "ok", "version": DAEMON_VERSION}])
        with mock.patch.object(client, "_probe_health", side_effect=lambda timeout=2.0: next(probes)), \
                mock.patch("parser.mailing_list.ml_client.time.sleep"), \
                mock.patch("parser.mailing_list.ml_client.subprocess.run") as run:
            run.return_value = mock.MagicMock(returncode=0, stdout=b"STARTED\n", stderr=b"")
            client._ensure_remote_daemon_running()
        run.assert_called_once()
        cmd, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(cmd[:4], ["ssh", "-p", "22", "-o"])
        self.assertNotIn("-f", cmd)
        self.assertIn("u@lore", cmd)
        self.assertIn("tar -xzf - -C ~/KernelInfo-Parser", cmd[-1])
        self.assertIsInstance(kwargs["input"], bytes)
        self.assertGreater(len(kwargs["input"]), 1024)

    def test_remote_keep_answer_reuses_daemon(self):
        from unittest import mock

        client = self._client()
        old = {"status": "ok", "version": "1.0.0"}  # no idle_s: the remote host judges it
        with mock.patch.object(client, "_probe_health", return_value=old), \
                mock.patch("parser.mailing_list.ml_client.subprocess.run") as run:
            run.return_value = mock.MagicMock(returncode=0, stdout=b"KEEP in use (version 1.0.0, idle 3s)\n", stderr=b"")
            client._ensure_remote_daemon_running()
        run.assert_called_once()

    def test_remote_probe_keeps_in_use_and_replaces_idle(self):
        """Run the remote probe script against a fake /health."""
        import re
        import subprocess
        import sys
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import json as _json

        payload = {}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = _json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_address[1]
            script = self._client()._remote_start_script(port)
            probe = re.search(r"if keep=\$\(printf '%s' ('.*?') \| python3 -", script, re.S).group(1)
            import shlex
            probe_src = shlex.split(probe)[0]

            def run_probe(p):
                payload.clear()
                payload.update(p)
                return subprocess.run([sys.executable, "-I", "-c", probe_src], capture_output=True, text=True, timeout=30)

            busy = run_probe({"status": "ok", "version": "1.0.0", "in_flight": 1, "idle_s": 0})
            self.assertEqual(busy.returncode, 0)
            self.assertIn("KEEP in use", busy.stdout)
            idle = run_probe({"status": "ok", "version": "1.0.0", "in_flight": 0, "idle_s": 10_000})
            self.assertEqual(idle.returncode, 1)
            newer = run_probe({"status": "ok", "version": "99.0"})
            self.assertIn("KEEP newer", newer.stdout)
        finally:
            server.shutdown()
            server.server_close()

    def test_health_reports_activity(self):
        from parser.mailing_list.ml_server import ActivityTracker

        tracker = ActivityTracker()
        tracker.begin()
        self.assertEqual(tracker.snapshot()[0], 1)
        tracker.end()
        in_flight, idle = tracker.snapshot()
        self.assertEqual(in_flight, 0)
        self.assertLess(idle, 5)


class TestPullRequestParsingAndSearchSafety(unittest.TestCase):
    """[GIT PULL] parsing/classification, patch_version rules, PR-merge tiers, sid scoping, and query safety."""

    SAMPLE_PR_BODY = (
        "Hey Linus,\n\n"
        "/* Summary */\n"
        "Sync close_range and exec.\n\n"
        "/* Conflicts */\n\n"
        "diff --cc fs/coredump.c\n"
        "index 8074f81c829c,6f4c6a900dc5..000000000000\n"
        "--- a/fs/coredump.c\n"
        "+++ b/fs/coredump.c\n"
        "@@@ -563,9 -557,9 +564,9 @@@ static void coredump_finish()\n"
        " \tspin_lock_irq(&lock);\n\n"
        "The following changes since commit fd73f4a6659897191fa0d40695fe370925dd3780:\n\n"
        "  Linux 7.3-rc3 (2026-09-13 14:38:02 -0700)\n\n"
        "are available in the Git repository at:\n\n"
        "  git@gitolite.kernel.org:pub/scm/linux/kernel/git/vfs/vfs tags/vfs-7.4-rc1.sync_close\n\n"
        "for you to fetch changes up to 02de8d0c3512108620cae8db0c71fe227f1da5bd:\n\n"
        "  Merge patch series \"files: fixes\" (2026-10-05 13:11:51 +0200)\n\n"
        "----------------------------------------------------------------\n"
        "vfs-7.4-rc1.sync_close\n\n"
        "Thanks!\nChristian\n"
    )

    def test_pull_request_classification_body_and_metadata(self) -> None:
        from parser.mailing_list.ml_patch_parser import (
            classify_mail_subject,
            extract_pr_tracker_bot_merge,
            parse_patch_from_body,
        )
        from parser.mailing_list.ml_resolver import extract_patch_metadata

        cls = classify_mail_subject("[GIT PULL 19/19 for v7.4] vfs sync_close")
        self.assertEqual(cls, {"is_pull": True, "is_cover": False, "is_patch": False})
        self.assertEqual(extract_patch_metadata("[GIT PULL 19/19 for v7.4] vfs sync_close"), (1, 19, 19))
        self.assertEqual(extract_patch_metadata("[PATCH for v6.18 1/3] ext4: fix"), (1, 1, 3))
        self.assertEqual(extract_patch_metadata("[PATCH v7.4-rc1 0/4] cover"), (1, 0, 4))
        self.assertEqual(extract_patch_metadata("[PATCH v3 for v6.18 2/5] ext4: fix"), (3, 2, 5))
        self.assertEqual(extract_patch_metadata("[RFC v4] net: test"), (4, 1, 1))

        parsed = parse_patch_from_body(self.SAMPLE_PR_BODY, is_pull=True)
        self.assertFalse(parsed["is_patch"])
        self.assertTrue(parsed["is_pull"])
        self.assertIsNone(parsed["diff"])
        self.assertEqual(parsed["body"], self.SAMPLE_PR_BODY)
        self.assertEqual(parsed["base_commit"], "fd73f4a6659897191fa0d40695fe370925dd3780")
        self.assertEqual(
            parsed["pull_request"],
            {
                "base_commit": "fd73f4a6659897191fa0d40695fe370925dd3780",
                "head_commit": "02de8d0c3512108620cae8db0c71fe227f1da5bd",
                "url": "git@gitolite.kernel.org:pub/scm/linux/kernel/git/vfs/vfs",
                "tag": "vfs-7.4-rc1.sync_close",
            },
        )

        # Even without is_pull=True, a combined diff block in prose must not yield a fake empty-hunks patch
        combined_only = "Conflict note:\n\ndiff --cc fs/coredump.c\nindex 1,2..0\n--- a/fs/coredump.c\n+++ b/fs/coredump.c\n@@@ -1,2 -1,2 +1,2 @@@\n line\n"
        parsed_c = parse_patch_from_body(combined_only)
        self.assertFalse(parsed_c["is_patch"])
        self.assertIsNone(parsed_c["diff"])
        self.assertEqual(parsed_c["body"], combined_only)

        bot_body = (
            "The pull request you sent on Fri, 16 Oct 2026 12:27:04 +0200:\n\n"
            "> git@gitolite.kernel.org:pub/scm/linux/kernel/git/vfs/vfs tags/vfs-7.4-rc1.sync_close\n\n"
            "has been merged into torvalds/linux.git:\n"
            "https://git.kernel.org/torvalds/c/f47d223627f80cb7a1eb14c585fe6cb35de5e984\n"
        )
        bot_info = extract_pr_tracker_bot_merge(bot_body, "pr-tracker-bot@kernel.org")
        self.assertIsNotNone(bot_info)
        self.assertEqual(bot_info["merge_commit"], "f47d223627f80cb7a1eb14c585fe6cb35de5e984")
        self.assertEqual(bot_info["tag"], "vfs-7.4-rc1.sync_close")

    def test_resolver_pr_tiers_and_staging(self) -> None:
        from parser.mailing_list.ml_client import MailingListClient
        from parser.mailing_list.ml_resolver import KernelCommitEmailResolver
        from parser.mailing_list.ml_types import CommitFeatures, MLMatchTier, MLRelationType, SmsgRecord

        pr_mid = "20261016-vfs-7.4-rc1.sync_close-2e203cb16139@brauner"
        bot_mid = "179248035174.pr-tracker-bot@kernel.org"
        merge_sha = "f47d223627f80cb7a1eb14c585fe6cb35de5e984"
        head_sha = "02de8d0c3512108620cae8db0c71fe227f1da5bd"
        p1_sha = "58aeff92eebcad28da1f01e6d16b04794f7ea4f2"

        pr_rec = SmsgRecord(num=10, tid=1143961, sid=6577450, ds=1700000100,
                            subject="[GIT PULL 19/19 for v7.4] vfs sync_close",
                            author="Christian Brauner <brauner@kernel.org>", mids=[pr_mid])
        bot_rec = SmsgRecord(num=11, tid=1143961, sid=6577450, ds=1700000200,
                             subject="Re: [GIT PULL 19/19 for v7.4] vfs sync_close",
                             author="pr-tracker-bot@kernel.org", mids=[bot_mid], references=[pr_mid])
        bot_body = (
            "has been merged into torvalds/linux.git:\n"
            f"https://git.kernel.org/torvalds/c/{merge_sha}\n"
        )

        class _Store:
            xap_db = None
            qp = None
            def __init__(self, *, include_bot: bool, dup_tag: bool = False):
                self.include_bot = include_bot
                self.dup_tag = dup_tag
            def get_by_mid(self, mid):
                return {pr_mid: pr_rec, bot_mid: bot_rec}.get(mid)
            def find_pr_tracker_bot_for_commit(self, sha, limit=5):
                return [bot_rec] if (self.include_bot and sha == merge_sha) else []
            def find_pull_requests_by_token(self, tok, limit=10):
                if self.dup_tag and tok == "vfs-7.4-rc1.sync_close":
                    pr2 = SmsgRecord(num=12, tid=1143961, sid=6577451, ds=1700000110,
                                     subject="[GIT PULL] dup", author="A <a@b>", mids=["dup@brauner"])
                    return [pr_rec, pr2]
                return [pr_rec]
            def search_over_subjects(self, pat, limit=20):
                return []
            def get_email_detail(self, num):
                if num == 11:
                    return {"body": bot_body, "headers": {"in-reply-to": f"<{pr_mid}>"}}
                return {"body": self.pr_body if hasattr(self, "pr_body") else TestPullRequestParsingAndSearchSafety.SAMPLE_PR_BODY,
                        "pull_request": {"tag": "vfs-7.4-rc1.sync_close", "head_commit": head_sha}}

        # Tier 1: pr-tracker-bot match
        feat = CommitFeatures(sha=merge_sha, subject="Merge tag 'vfs-7.4-rc1.sync_close' of git://...",
                              parents=[p1_sha, head_sha], commit_ts=1700000300, is_merge=True)
        ctx1 = KernelCommitEmailResolver(_Store(include_bot=True)).resolve(feat)
        self.assertIsNotNone(ctx1)
        self.assertEqual(ctx1.matched_tier, int(MLMatchTier.PRTrackerBot))
        self.assertEqual(ctx1.pull_request.mids[0], pr_mid)
        self.assertEqual(ctx1.bot_reply.mids[0], bot_mid)

        # Tier 2: PR head_commit == parent 2
        ctx2 = KernelCommitEmailResolver(_Store(include_bot=False)).resolve(feat)
        self.assertIsNotNone(ctx2)
        self.assertEqual(ctx2.matched_tier, int(MLMatchTier.PRHeadCommit))
        self.assertEqual(ctx2.pull_request.mids[0], pr_mid)

        # Tier 3: Unambiguous merge tag (no head_commit parent match)
        feat_tag = CommitFeatures(sha=merge_sha, subject="Merge tag 'vfs-7.4-rc1.sync_close' of git://...",
                                  parents=[p1_sha, "1" * 40], commit_ts=1700000300, is_merge=True)
        ctx3 = KernelCommitEmailResolver(_Store(include_bot=False)).resolve(feat_tag)
        self.assertIsNotNone(ctx3)
        self.assertEqual(ctx3.matched_tier, int(MLMatchTier.PRMergeTag))

        # Tier 3 rejected when ambiguous (>1 PR with same tag)
        ctx_ambig = KernelCommitEmailResolver(_Store(include_bot=False, dup_tag=True)).resolve(feat_tag)
        self.assertIsNone(ctx_ambig)

        # Staging preserves matched_tier and stages PRTrackerBot (relation 5)
        class _TE:
            def __init__(self):
                self.rows = []
            def set(self, _tid, row):
                self.rows.append(row)
        te = _TE()
        staged = MailingListClient.stage_resolved_context(te, 501, ctx1)
        self.assertEqual(len(staged), 2)
        self.assertEqual(te.rows[0][3], int(MLRelationType.PullRequest))
        self.assertEqual(te.rows[0][4], int(MLMatchTier.PRTrackerBot))
        self.assertEqual(te.rows[1][3], int(MLRelationType.PRTrackerBot))
        self.assertEqual(te.rows[1][4], int(MLMatchTier.PRTrackerBot))

    def test_parse_query_safe_and_subthread_sid(self) -> None:
        import parser.mailing_list.ml_store as ml_store
        from parser.mailing_list.ml_store import PublicInboxLocalStore

        class _QPErr(Exception):
            pass

        class _FakeXapian:
            QueryParserError = _QPErr
            class Query:
                OP_AND = 1
                def __init__(self, *args):
                    self.args = args
                def empty(self):
                    return not bool(self.args)

        class _FakeQP:
            def parse_query(self, q, flags=None):
                if flags != 0 and ("OR" in q or '"' in q):
                    raise _QPErr("Syntax: <expression> OR <expression>")
                return _FakeXapian.Query(q)

        store = object.__new__(PublicInboxLocalStore)
        store._qp_lock = threading.Lock()
        store.xap_db = object()
        store.qp = _FakeQP()
        orig = (ml_store.xapian, ml_store.HAS_XAPIAN)
        ml_store.xapian, ml_store.HAS_XAPIAN = _FakeXapian, True
        try:
            q_bad = store.parse_query_safe("foo OR")
            self.assertFalse(q_bad.empty())
            q_quote = store.parse_query_safe('"unbalanced')
            self.assertFalse(q_quote.empty())
        finally:
            ml_store.xapian, ml_store.HAS_XAPIAN = orig

        # Subthread sid scoping in over.sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            w = over_writer(Path(tmp) / "over.sqlite3")
            rows = [
                (1, 100, 100, 10, 10, "[GIT PULL 00/02] vfs", "A <a@k>", "", "cover@k"),
                (2, 100, 200, 20, 20, "[GIT PULL 01/02] sub1", "A <a@k>", "<cover@k>", "p1@k"),
                (3, 100, 300, 30, 30, "[GIT PULL 02/02] sub2", "A <a@k>", "<cover@k>", "p2@k"),
                (4, 100, 300, 40, 40, "Re: [GIT PULL 02/02] sub2", "bot@k", "<p2@k>", "b2@k"),
            ]
            w.insert_rows(
                "over",
                OVER_COLUMNS,
                [
                    (num, tid, sid, ts, ds, zlib.compress(f"{subj}\n{author}\n{refs}\n{mid}\n:deadbeef\n".encode("utf-8")))
                    for num, tid, sid, ts, ds, subj, author, refs, mid in rows
                ],
            )
            w.insert_rows("id2num", ["id", "num"], [(mid, num) for num, *_mid, mid in rows])
            w.close()
            w2 = create_foreign_sqlite(Path(tmp) / "msgmap.sqlite3")
            w2.create_table("msg_map", {"num": INT(), "mid": TEXT(null=True)}, primary=("num",))
            w2.insert_rows("msg_map", ["num", "mid"], [(num, mid) for num, *_mid, mid in rows])
            w2.close()
            st = PublicInboxLocalStore(Path(tmp))
            try:
                self.assertEqual(st.resolve_tid_sid("p2@k"), (100, 300))
                sub = st.get_thread_messages(100, sid=300)
                self.assertTrue(sub["subthread"])
                self.assertEqual(sub["sid"], 300)
                self.assertEqual(sub["total"], 2)
                self.assertEqual([m["message_id"] for m in sub["messages"]], ["p2@k", "b2@k"])

                # Thread-shape fields (thread_total, subthread_total, is_root) and Re: reply classification
                from unittest.mock import patch
                from parser.mailing_list.ml_patch_parser import classify_mail_subject, parse_patch_from_body

                with patch.object(st, "get_raw_email", return_value="Subject: Re: [GIT PULL 02/02] sub2\nFrom: bot@k\n\nMerged"):
                    bot_det = st.get_email_detail("b2@k")
                self.assertIsNotNone(bot_det)
                self.assertFalse(bot_det["is_pull"])
                self.assertFalse(bot_det["is_patch"])
                self.assertFalse(bot_det["is_cover"])
                self.assertEqual((bot_det["patch_version"], bot_det["patch_idx"], bot_det["patch_total"]), (1, 0, 0))
                self.assertEqual(bot_det["thread_total"], 4)
                self.assertEqual(bot_det["subthread_total"], 2)
                self.assertFalse(bot_det["is_root"])

                with patch.object(st, "get_raw_email", return_value="Subject: [GIT PULL 00/02] vfs\nFrom: A <a@k>\n\nPull cover"):
                    root_det = st.get_email_detail("cover@k")
                self.assertTrue(root_det["is_pull"])
                self.assertFalse(root_det["is_patch"])
                self.assertTrue(root_det["is_root"])
                self.assertEqual(root_det["thread_total"], 4)
                self.assertEqual(root_det["subthread_total"], 1)

                # Reply subjects with Re: / Aw: / Fwd: never classify as pull/patch/cover or populate patch_idx/total
                self.assertEqual(classify_mail_subject("Re: [GIT PULL 19/19 for v7.4] sync_close"), {"is_pull": False, "is_cover": False, "is_patch": False})
                self.assertEqual(classify_mail_subject("Re: [PATCH v3 2/5] ext4: fix"), {"is_pull": False, "is_cover": False, "is_patch": False})
                self.assertEqual(classify_mail_subject("Re: [PATCH v3 0/5] ext4: cover"), {"is_pull": False, "is_cover": False, "is_patch": False})
                self.assertEqual(extract_patch_metadata("Re: [GIT PULL 19/19 for v7.4] sync_close"), (1, 0, 0))
                self.assertEqual(extract_patch_metadata("Re: [PATCH v3 2/5] ext4: fix"), (3, 0, 0))
                self.assertEqual(extract_patch_metadata("Aw: [PATCH] net: fix"), (1, 0, 0))

                parsed_reply = parse_patch_from_body(
                    "On Mon wrote:\n> --- a/x.c\n> +++ b/x.c\nThe following changes since commit " + ("a" * 40)
                    + "\nfor you to fetch changes up to " + ("b" * 40) + "\nare available in the Git repository at:\n  git://git.kernel.org/x\n",
                    is_reply=True,
                )
                self.assertFalse(parsed_reply["is_pull"])
                self.assertFalse(parsed_reply["is_patch"])
                self.assertIsNone(parsed_reply["diff"])
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()
