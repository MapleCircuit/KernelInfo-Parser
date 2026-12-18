"""tests/test_webapp_mail.py - Unit & Integration Tests for WebApp Mailing List Subsystem.

Tests:
1. MailingListService lifecycle, status reporting, and fallback
2. Email message fetching, patch diff parsing, and LRU caching
3. Thread retrieval by TID and MID hint resolution, and series revision discovery
4. Search querying, pagination, and filter types
5. Commit-to-email linkage in get_commit_detail
6. On-demand live commit mail resolution (resolve_commit_mail) with read-only DB safety
7. FastAPI router endpoint mechanics
8. Frontend integration sanity checks (db.js, api.js, mail_view.js, mail.css, index.html)
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from db_engine import MockDB
from parser.mailing_list.ml_patch_parser import parse_patch_from_body
from parser.mailing_list.ml_types import (
    MLMatchTier,
    MLRelationType,
    ResolvedCommitContext,
    SmsgRecord,
)
from tests.db_fixtures import patch_reader
from webapp.backend.routers.mail import (
    get_mail_message,
    get_mail_status,
    get_mail_thread,
    get_mail_thread_versions,
    search_mailing_list,
)
from webapp.backend.services.git_service import GitService
from webapp.backend.services.mailing_list_service import (
    LORE_BASE_URL,
    MailingListService,
    normalize_series_subject,
)


class TestMailingListService(unittest.TestCase):
    """Test unit behavior, caching, and fallback logic of MailingListService."""

    def setUp(self) -> None:
        self.service = MailingListService(max_email_cache=5, max_thread_cache=5, max_search_cache=5)

    def test_status_when_subsystem_disabled(self) -> None:
        with patch("webapp.backend.services.mailing_list_service.get_mailing_list_config", return_value={"enabled": False}):
            status = self.service.get_status()
            self.assertFalse(status["enabled"])
            self.assertFalse(status["available"])
            self.assertEqual(status["lore_url"], LORE_BASE_URL)

    def test_status_when_daemon_online(self) -> None:
        mock_client = MagicMock()
        mock_client._in_process_resolver = None
        mock_client._check_health.return_value = True
        mock_client.use_tunnel = True
        mock_client._effective_port = 8089

        with patch("webapp.backend.services.mailing_list_service.get_mailing_list_config", return_value={"enabled": True}):
            self.service._client = mock_client
            status = self.service.get_status()
            self.assertTrue(status["enabled"])
            self.assertTrue(status["available"])
            self.assertEqual(status["port"], 8089)
            self.assertIsNone(status["reason"])

    def test_status_when_daemon_offline(self) -> None:
        mock_client = MagicMock()
        mock_client._in_process_resolver = None
        mock_client._check_health.return_value = False
        mock_client.use_tunnel = False
        mock_client._effective_port = 8088

        with patch("webapp.backend.services.mailing_list_service.get_mailing_list_config", return_value={"enabled": True}):
            self.service._client = mock_client
            status = self.service.get_status()
            self.assertTrue(status["enabled"])
            self.assertFalse(status["available"])
            self.assertIn("not responding", status["reason"])

    def test_get_message_success_and_caching(self) -> None:
        mock_client = MagicMock()
        fake_email = {
            "num": 42,
            "message_id": "test-msg-1@kernel.org",
            "subject": "[PATCH] net: fix socket leak",
            "from_name": "Alice Dev",
            "from_email": "alice@kernel.org",
            "date": 1600000000,
            "tid": 1001,
            "raw_body": "This fixes a leak.\n\nSigned-off-by: Alice <alice@kernel.org>\n",
            "is_patch": False,
        }
        mock_client.get_email_detail.return_value = fake_email
        self.service._client = mock_client

        # First retrieval - fetched from client
        msg = self.service.get_message("test-msg-1@kernel.org")
        self.assertTrue(msg["available"])
        self.assertEqual(msg["subject"], "[PATCH] net: fix socket leak")
        self.assertIn("lore_url", msg)
        self.assertEqual(mock_client.get_email_detail.call_count, 1)

        # Second retrieval - fetched from in-memory LRU cache
        cached_msg = self.service.get_message("test-msg-1@kernel.org")
        self.assertEqual(cached_msg["subject"], msg["subject"])
        self.assertEqual(mock_client.get_email_detail.call_count, 1)  # No extra client call

    def test_get_message_patch_diff_parsing(self) -> None:
        sample_patch = (
            "From: Alice <alice@kernel.org>\n"
            "Subject: [PATCH] drivers/net: fix null ptr\n\n"
            "Commit message.\n\n"
            "---\n"
            " drivers/net/eth.c | 2 +-\n"
            " 1 file changed, 1 insertion(+), 1 deletion(-)\n\n"
            "diff --git a/drivers/net/eth.c b/drivers/net/eth.c\n"
            "index 1111111..2222222 100644\n"
            "--- a/drivers/net/eth.c\n"
            "+++ b/drivers/net/eth.c\n"
            "@@ -10,3 +10,3 @@\n"
            "-    int a = 0;\n"
            "+    int a = 1;\n"
        )
        parsed = parse_patch_from_body(sample_patch)
        self.assertTrue(parsed["is_patch"])
        self.assertIn("Commit message", parsed["commit_message"])
        self.assertIn("drivers/net/eth.c | 2 +-", parsed["diffstat"])
        self.assertEqual(parsed["diff"]["additions"], 1)
        self.assertEqual(parsed["diff"]["deletions"], 1)
        self.assertEqual(len(parsed["diff"]["files"]), 1)
        self.assertEqual(parsed["diff"]["files"][0]["path"], "drivers/net/eth.c")

        mock_client = MagicMock()
        mock_client.get_email_detail.return_value = {
            "num": 43,
            "message_id": "patch-1@kernel.org",
            "subject": "[PATCH] drivers/net: fix null ptr",
            "raw_body": sample_patch,
            **parsed,
        }
        self.service._client = mock_client
        msg = self.service.get_message("patch-1@kernel.org")
        self.assertTrue(msg["available"])
        self.assertTrue(msg["is_patch"])
        self.assertIn("diff", msg)
        self.assertEqual(len(msg["diff"]["files"]), 1)

    def test_get_message_not_found(self) -> None:
        mock_client = MagicMock()
        mock_client.get_email_detail.return_value = None
        self.service._client = mock_client

        msg = self.service.get_message("non-existent@kernel.org")
        self.assertFalse(msg["available"])
        self.assertIn("not found", msg["error"])
        self.assertIn("lore.kernelinfo.org", msg["lore_url"])

    def test_get_thread_by_tid(self) -> None:
        mock_client = MagicMock()
        mock_client.get_thread.return_value = {
            "tid": 2002,
            "total": 2,
            "messages": [
                {"num": 1, "message_id": "m1@k.org", "subject": "[PATCH 0/1] Cover", "date": 100},
                {"num": 2, "message_id": "m2@k.org", "subject": "[PATCH 1/1] Code", "date": 105},
            ],
        }
        self.service._client = mock_client

        thread = self.service.get_thread(2002)
        self.assertTrue(thread["available"])
        self.assertEqual(thread["total"], 2)
        self.assertEqual(len(thread["messages"]), 2)
        self.assertEqual(mock_client.get_thread.call_count, 1)

        # LRU cache hit
        thread_cached = self.service.get_thread(2002)
        self.assertEqual(thread_cached["total"], 2)
        self.assertEqual(mock_client.get_thread.call_count, 1)

    def test_get_thread_by_mid_hint_resolution(self) -> None:
        mock_client = MagicMock()
        mock_client.get_email_detail.return_value = {
            "num": 10,
            "message_id": "hint@k.org",
            "tid": 3003,
            "subject": "Some Patch",
        }
        mock_client.get_thread.return_value = {
            "tid": 3003,
            "total": 1,
            "messages": [{"num": 10, "message_id": "hint@k.org", "subject": "Some Patch"}],
        }
        self.service._client = mock_client

        # tid=0, should resolve tid via get_message("hint@k.org") first
        thread = self.service.get_thread(0, mid_hint="hint@k.org")
        self.assertTrue(thread["available"])
        self.assertEqual(thread["tid"], 3003)
        self.assertEqual(thread["total"], 1)

    def test_search_pagination_and_cache(self) -> None:
        mock_client = MagicMock()
        mock_client.search_emails.return_value = {
            "total": 12,
            "results": [
                {"num": 1, "message_id": "s1@k.org", "subject": "Fix 1", "is_patch": True},
                {"num": 2, "message_id": "s2@k.org", "subject": "Fix 2", "is_patch": False},
            ],
        }
        self.service._client = mock_client

        res = self.service.search(query="fix", page=1, limit=10, filter_type="patch")
        self.assertTrue(res["available"])
        self.assertEqual(res["total"], 12)
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual(mock_client.search_emails.call_count, 1)

        # Cache hit
        res_cached = self.service.search(query="fix", page=1, limit=10, filter_type="patch")
        self.assertEqual(res_cached["total"], 12)
        self.assertEqual(mock_client.search_emails.call_count, 1)

    def test_search_raw_offset_pages_pass_through_and_cache_separately(self) -> None:
        seq = [{"num": n, "message_id": f"s{n}@k.org", "subject": f"Fix {n}"} for n in range(1, 8)]
        mock_client = MagicMock()
        mock_client.search_emails.side_effect = lambda query="", limit=50, offset=0, filter_type="all": {
            "total": len(seq),
            "has_more": offset + limit < len(seq),
            "results": seq[offset:offset + limit],
        }
        self.service._client = mock_client

        walked, offset = [], 0
        while True:
            res = self.service.search(query="fix", limit=3, offset=offset)
            walked += [r["num"] for r in res["results"]]
            if not res["has_more"]:
                break
            offset += 3
        self.assertEqual(walked, [1, 2, 3, 4, 5, 6, 7])
        # An offset that is not a page multiple reaches the client verbatim and is cached on its own
        mid = self.service.search(query="fix", limit=3, offset=2)
        self.assertEqual([r["num"] for r in mid["results"]], [3, 4, 5])
        self.assertEqual(mock_client.search_emails.call_args.kwargs["offset"], 2)
        calls = mock_client.search_emails.call_count
        self.service.search(query="fix", limit=3, offset=2)
        self.assertEqual(mock_client.search_emails.call_count, calls)

    @staticmethod
    def _dated_rows() -> dict[str, object]:
        """One past-dated and one future-dated search row, as the archive returns them."""
        now = int(time.time())
        return {
            "total": 40,
            "results": [
                {"num": 2, "message_id": "future@k.org", "subject": "Dated ahead", "timestamp": now + 86400 * 400},
                {"num": 1, "message_id": "past@k.org", "subject": "Dated now", "timestamp": now - 3600},
            ],
        }

    def test_browse_listing_excludes_future_dated_messages(self) -> None:
        mock_client = MagicMock()
        mock_client.search_emails.return_value = self._dated_rows()
        self.service._client = mock_client

        res = self.service.search(query="", page=1, limit=10, filter_type="all")
        mids = [r["message_id"] for r in res["results"]]
        self.assertEqual(mids, ["past@k.org"])
        # The reported total loses exactly what the page dropped.
        self.assertEqual(res["total"], 39)

    def test_explicit_query_keeps_future_dated_messages(self) -> None:
        mock_client = MagicMock()
        mock_client.search_emails.return_value = self._dated_rows()
        self.service._client = mock_client

        res = self.service.search(query="dated", page=1, limit=10, filter_type="all")
        mids = [r["message_id"] for r in res["results"]]
        self.assertEqual(mids, ["future@k.org", "past@k.org"])
        self.assertEqual(res["total"], 40)

    def test_search_propagates_client_error_as_unavailable(self) -> None:
        mock_client = MagicMock()
        mock_client.search_emails.return_value = {
            "available": False,
            "degraded": True,
            "total": 0,
            "results": [],
            "error": "Primary Xapian search failed: shard corrupt",
        }
        self.service._client = mock_client

        res = self.service.search(query="ext3", page=1, limit=10, filter_type="all")
        self.assertFalse(res["available"])
        self.assertTrue(res.get("degraded"))
        self.assertIn("Primary Xapian search failed", res["error"])
        # Failed search must not be cached
        self.assertEqual(len(self.service._search_cache), 0)


class TestSeriesVersionDiscovery(unittest.TestCase):
    """Test base-subject normalization and multi-revision patch series grouping."""

    @staticmethod
    def _msg(num, tid, subject, ts, *, is_patch=True, is_cover=False, version=1, idx=1, total=2, refs=()):
        return {
            "num": num,
            "tid": tid,
            "subject": subject,
            "author": f"Dev {num} <d{num}@kernel.org>",
            "timestamp": ts,
            "date_iso": "2021-05-15 12:00:00",
            "message_id": f"m{num}@kernel.org",
            "mids": [f"m{num}@kernel.org"],
            "references": list(refs),
            "is_patch": is_patch,
            "is_cover": is_cover,
            "is_pull": False,
            "patch_version": version,
            "patch_idx": idx,
            "patch_total": total,
        }

    def setUp(self) -> None:
        self.service = MailingListService(max_email_cache=5, max_thread_cache=5, max_search_cache=5)

        self.threads = {
            10: {
                "tid": 10,
                "subject": "[PATCH 0/2] mm: fix the thing",
                "participants": ["Dev 1 <d1@kernel.org>"],
                "messages": [
                    self._msg(1, 10, "[PATCH 0/2] mm: fix the thing", 100, is_cover=True, idx=0),
                    self._msg(2, 10, "[PATCH 1/2] mm: fix the thing part a", 101, idx=1, refs=["m1@kernel.org"]),
                    self._msg(3, 10, "[PATCH 2/2] mm: fix the thing part b", 102, idx=2, refs=["m1@kernel.org"]),
                    self._msg(4, 10, "Re: [PATCH 1/2] mm: fix the thing part a", 103,
                              is_patch=False, refs=["m1@kernel.org", "m2@kernel.org"]),
                    # Even if stale cached metadata flagged a Re: reply as is_patch=True, versions[].patches must ignore it
                    self._msg(8, 10, "Re: [PATCH 2/2] mm: fix the thing part b", 104,
                              is_patch=True, idx=2, total=2, refs=["m1@kernel.org", "m3@kernel.org"]),
                ],
            },
            20: {
                "tid": 20,
                "subject": "[PATCH v2 0/2] mm: fix the thing",
                "participants": ["Dev 5 <d5@kernel.org>"],
                "messages": [
                    self._msg(5, 20, "[PATCH v2 0/2] mm: fix the thing", 200, is_cover=True, version=2, idx=0),
                    self._msg(6, 20, "[PATCH v2 1/2] mm: fix the thing part a", 201, version=2, idx=1, refs=["m5@kernel.org"]),
                    self._msg(7, 20, "[PATCH v2 2/2] mm: fix the thing part b", 202, version=2, idx=2, refs=["m5@kernel.org"]),
                ],
            },
        }

        mock_client = MagicMock()
        mock_client.get_thread.side_effect = lambda tid: self.threads.get(tid, {"tid": tid, "messages": []})
        mock_client.search_emails.side_effect = lambda query="", limit=50, offset=0, filter_type="all": {
            "total": 7,
            "results": [m for t in self.threads.values() for m in t["messages"]],
        }
        self.mock_client = mock_client
        self.service._client = mock_client

    def test_normalize_series_subject_strips_reply_and_patch_tags(self) -> None:
        self.assertEqual(normalize_series_subject("Re: [PATCH v3 2/5] mm: fix it"), "mm: fix it")
        self.assertEqual(normalize_series_subject("[RFC PATCH 0/5]   mm: fix it "), "mm: fix it")
        self.assertEqual(normalize_series_subject("mm: fix it"), "mm: fix it")
        self.assertEqual(normalize_series_subject(""), "")

    def test_get_thread_versions_groups_revisions(self) -> None:
        res = self.service.get_thread_versions(10)
        self.assertTrue(res["available"])
        self.assertEqual(res["base_subject"], "mm: fix the thing")
        self.assertEqual(res["current_version"], 1)
        self.assertEqual(res["total_versions"], 2)

        v1, v2 = res["versions"]
        self.assertEqual((v1["version"], v1["tid"], v1["total"], v1["patches"]), (1, 10, 5, 3))
        self.assertEqual((v2["version"], v2["tid"], v2["total"], v2["patches"]), (2, 20, 3, 3))
        self.assertTrue(v1["is_current"])
        self.assertFalse(v2["is_current"])
        self.assertEqual(v1["cover_message_id"], "m1@kernel.org")
        self.assertEqual(v2["cover_message_id"], "m5@kernel.org")

    def test_get_thread_versions_marks_requested_revision_current(self) -> None:
        res = self.service.get_thread_versions(20)
        self.assertEqual(res["current_version"], 2)
        self.assertTrue(next(v for v in res["versions"] if v["version"] == 2)["is_current"])

    def test_get_thread_versions_is_cached(self) -> None:
        self.service.get_thread_versions(10)
        calls = self.mock_client.get_thread.call_count
        self.service.get_thread_versions(10)
        self.assertEqual(self.mock_client.get_thread.call_count, calls)

    def test_get_thread_versions_without_thread_identifier(self) -> None:
        res = self.service.get_thread_versions(0, mid_hint="")
        self.assertFalse(res["available"])
        self.assertEqual(res["versions"], [])
        self.assertEqual(res["lore_url"], LORE_BASE_URL)


class TestMailRouterEndpoints(unittest.TestCase):
    """Test FastAPI router functions for mail."""

    @patch("webapp.backend.routers.mail.mailing_list_service")
    def test_router_functions(self, mock_service: MagicMock) -> None:
        mock_service.get_status.return_value = {"enabled": True, "available": True}
        mock_service.get_message.return_value = {"available": True, "message_id": "m1@k.org"}
        mock_service.get_thread.return_value = {"available": True, "tid": 100, "messages": []}
        mock_service.search.return_value = {"available": True, "total": 0, "results": []}
        mock_service.get_thread_versions.return_value = {
            "available": True, "tid": 100, "current_version": 2, "versions": [{"version": 2}],
        }

        # 1. Status
        st = get_mail_status()
        self.assertTrue(st["available"])

        # 2. Message
        msg = get_mail_message(mid="m1@k.org")
        self.assertEqual(msg["message_id"], "m1@k.org")

        # 3. Thread
        th = get_mail_thread(tid=100, mid="")
        self.assertEqual(th["tid"], 100)

        # 4. Search
        s = search_mailing_list(q="ext4", page=1, limit=50, filter_type="patch")
        self.assertEqual(s["total"], 0)

        # 5. Series revisions
        vers = get_mail_thread_versions(tid=100, mid="")
        self.assertEqual(vers["current_version"], 2)
        self.assertEqual(len(vers["versions"]), 1)


class TestCommitMailIntegration(unittest.TestCase):
    """Test commit detail mail linkage and on-demand live resolution."""

    def test_get_commit_detail_includes_linked_emails(self) -> None:
        git_svc = GitService()

        commit_row = {
            "commit_id": 5001,
            "commit_hash": b"\xab\xcd\xef\x12\x34\x56\x78\x90\xab\xcd\xef\x12\x34\x56\x78\x90\xab\xcd\xef\x12",
            "subject": "btrfs: optimize block group allocation",
            "message": "Optimize allocation.\n",
            "author_id": 1,
            "author_date": 1600000000,
            "committer_id": 2,
            "committer_date": 1600001000,
            "parent_count": 1,
            "files_changed": 1,
            "lines_added": 10,
            "lines_deleted": 2,
        }
        mock_email_row = {
            "message_id": "patch-123@vger.kernel.org",
            "thread_id": 7777,
            "relation_type": 1,
            "match_tier": 2,
            "patch_version": 2,
            "patch_idx": 1,
            "patch_total": 1,
        }

        db = MockDB(use_global=False)
        commit_cols = ["commit_id", "commit_hash", "subject", "message", "author_id", "author_date"]
        db.insert_rows("m_commit", commit_cols, [tuple(commit_row[k] for k in commit_cols)])
        db.insert_rows("m_maintainer_person", ["person_id", "name", "email"], [(1, "Dev", "dev@btrfs.org")])
        db.insert_rows("m_commit_email", ["commit_id", *mock_email_row], [(5001, *mock_email_row.values())])
        with patch_reader(db):
            detail = git_svc.get_commit_detail("5001")
            self.assertEqual(detail["commit_id"], 5001)
            self.assertIn("linked_emails", detail)
            self.assertEqual(len(detail["linked_emails"]), 1)
            linked = detail["linked_emails"][0]
            self.assertEqual(linked["message_id"], "patch-123@vger.kernel.org")
            self.assertEqual(linked["thread_id"], 7777)
            self.assertEqual(linked["relation_type"], 1)
            self.assertIn("lore.kernelinfo.org", linked["lore_url"])

    def test_on_demand_resolve_commit_mail_read_only(self) -> None:
        git_svc = GitService()

        db = MockDB(use_global=False)
        c_hash = "deadbeef1234567890abcdef1234567890abcdef"
        mock_detail = {
            "commit_id": 5002,
            "commit_hash": c_hash,
            "subject": "ext4: fix use-after-free in ext4_ext_remove_space",
            "author_name": "Bob Dev",
            "author_email": "bob@kernel.org",
            "author_date": 1600000000,
            "message": "Fix UAF.\n",
            "linked_emails": [],
        }

        mock_smsg = SmsgRecord(
            num=101,
            mids=["bob-ext4-fix@vger.kernel.org"],
            tid=8888,
            ts=1600000000,
            author="Bob Dev <bob@kernel.org>",
            subject="[PATCH v2] ext4: fix use-after-free in ext4_ext_remove_space",
            bytes=1200,
            lines=40,
            git_blob="abc1234",
        )
        mock_resolved_ctx = ResolvedCommitContext(
            commit_id=5002,
            commit_hash=c_hash,
            patch_email=mock_smsg,
            cover_letter=None,
            matched_tier=MLMatchTier.MetadataFallback,
            patch_version=2,
            patch_idx=1,
            patch_total=1,
        )

        with patch.object(git_svc, "get_commit_detail", return_value=mock_detail), \
             patch("parser.mailing_list.ml_client.MailingListClient") as mock_client_cls, \
             patch_reader(db):

            mock_client_inst = MagicMock()
            mock_client_inst.resolve_commits.return_value = {c_hash: mock_resolved_ctx}
            mock_client_cls.return_value = mock_client_inst

            result = git_svc.resolve_commit_mail("5002")
            self.assertTrue(result["resolved"])
            self.assertEqual(len(result["linked_emails"]), 1)
            match = result["linked_emails"][0]
            self.assertEqual(match["message_id"], "bob-ext4-fix@vger.kernel.org")
            self.assertEqual(match["relation_type"], int(MLRelationType.Patch))
            self.assertEqual(match["match_tier"], int(MLMatchTier.MetadataFallback))

            # CRITICAL READ-ONLY INVARIANT: resolving mail wrote nothing to the database
            self.assertEqual(db.count_rows("m_commit_email"), 0)


class TestFrontendMailAssets(unittest.TestCase):
    """Sanity checks for frontend assets and wire-ins."""

    def test_mail_view_js_exists_and_contains_core_logic(self) -> None:
        view_path = os.path.join(REPO_ROOT, "webapp", "frontend", "js", "views", "mail", "mail_view.js")
        self.assertTrue(os.path.exists(view_path), f"File {view_path} does not exist")
        with open(view_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("class MailView", content)
        self.assertIn("api.getMailThread", content)
        self.assertIn("api.getMailThreadVersions", content)
        self.assertIn("renderThreadView", content)
        self.assertIn("buildThreadTree", content)
        self.assertIn("renderTree", content)
        self.assertIn("setListMode", content)
        self.assertIn("renderVersionSelector", content)
        self.assertIn("lore.kernelinfo.org", content)
        self.assertNotIn("mail-thread-outline", content)
        self.assertIn("renderPatchDiff", content)
        self.assertIn("wireDiffInteractions", content)
        self.assertIn("formatEmailBodyText", content)
        self.assertIn("copyToClipboard", content)

    def test_mail_css_exists_and_contains_styles(self) -> None:
        css_path = os.path.join(REPO_ROOT, "webapp", "frontend", "css", "mail.css")
        self.assertTrue(os.path.exists(css_path), f"File {css_path} does not exist")
        with open(css_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn(".mail-view-container", content)
        self.assertIn(".mail-list-col", content)
        self.assertIn(".mail-list-switcher", content)
        self.assertIn(".mail-tree-node", content)
        self.assertIn(".mail-version-chip", content)
        self.assertNotIn(".mail-thread-outline", content)
        self.assertIn(".mail-card", content)
        self.assertIn(".mail-raw-container", content)

    def test_db_js_includes_mail_store(self) -> None:
        db_path = os.path.join(REPO_ROOT, "webapp", "frontend", "js", "db.js")
        with open(db_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn('"mail"', content)
        # v4 added the mail store, v5 the updated_at index every data store is pruned by, v6 the user store (S06)
        self.assertIn("DB_VERSION = 6", content)
        self.assertIn('createIndex("updated_at", "updated_at")', content)

    def test_api_js_includes_mail_methods(self) -> None:
        api_path = os.path.join(REPO_ROOT, "webapp", "frontend", "js", "api.js")
        with open(api_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("getMailStatus(", content)
        self.assertIn("getMailMessage(", content)
        self.assertIn("getMailThread(", content)
        self.assertIn("getMailThreadVersions(", content)
        self.assertIn("searchMailingList(", content)
        self.assertIn("resolveCommitMail(", content)

    def test_index_html_includes_mail_tab_and_css(self) -> None:
        index_path = os.path.join(REPO_ROOT, "webapp", "frontend", "index.html")
        with open(index_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn('href="/static/css/mail.css"', content)
        self.assertIn('data-action="mail"', content)
        self.assertIn("Mailing List &amp; LKML Threads", content)


if __name__ == "__main__":
    unittest.main()


class TestMergedCommits(unittest.TestCase):
    """GET /webapi/mail/merged (P2): database path, trailer fallback, series aggregation, read-only SQL."""

    def _mail_db(self):
        from db_engine import MockDB
        db = MockDB(use_global=False)
        cols = ["commit_id", "network_id", "commit_hash", "author_id", "author_date", "committer_id", "committer_date", "subject", "message"]
        db.insert_rows("m_commit", cols, [
            (1, 4, bytes.fromhex("aa" * 20), 0, 0, 0, 0, "one", ""),
            (2, 4, bytes.fromhex("bb" * 20), 0, 0, 0, 0, "two", ""),
            (3, 5, bytes.fromhex("dd" * 20), 0, 0, 0, 0, "other network", ""),
        ])
        email = ["commit_id", "message_id", "thread_id", "relation_type", "match_tier", "patch_version", "patch_idx", "patch_total"]
        db.insert_rows("m_commit_email", email, [
            (1, "p1@x", 9, 1, 1, 2, 1, 3), (2, "p2@x", 9, 1, 1, 2, 2, 3),
            (3, "p3@x", 9, 1, 1, 2, 3, 3),   # another network's commit of the same thread
            (2, "r@x", 9, 4, 1, 2, 0, 3),    # relation outside patch / cover / sibling
        ])
        return db

    def test_db_path_and_series(self) -> None:
        from unittest.mock import patch

        from tests.db_fixtures import patch_reader
        from webapp.backend.services import merged_service as ms
        db = self._mail_db()
        badges = {"aa" * 20: {"released": True, "first_tag": "v3.1-rc1", "first_release": "v3.1"},
                  "bb" * 20: {"released": True, "first_tag": "v3.2-rc1", "first_release": "v3.2"}}
        with patch_reader(db), patch.object(ms, "get_active_network_id", return_value=4), \
                patch("webapp.backend.services.commit_facts.release_badges", return_value=badges):
            out = ms.merged_commits(mid="<p1@x>", tid=9)
        self.assertEqual(out["source"], "db")
        self.assertEqual(out["mid"], "p1@x")
        self.assertEqual(out["series"], {"total": 3, "merged": 2, "first_release": "v3.1"})
        self.assertEqual([c["hash"] for c in out["commits"]], ["aa" * 20, "bb" * 20])
        self.assertEqual([c["subject"] for c in out["commits"]], ["one", "two"])
        self.assertEqual(out["merges"], [])  # a patch series: no pull-request merge (webapp/API.md section 2.22)

    def test_trailer_fallback_without_indexes(self) -> None:
        from unittest.mock import patch

        from db_engine import MockDB
        from tests.db_fixtures import patch_reader
        from webapp.backend.services import merged_service as ms
        db = MockDB(use_global=False)
        with patch_reader(db), patch.object(ms, "get_active_network_id", return_value=4), \
                patch.object(ms, "indexes_present", return_value=False), \
                patch.object(ms, "_from_trailers", return_value=[{"hash": "cc" * 20, "subject": "s", "relation": "patch", "patch_idx": 0,
                                                                  "patch_total": 0, "message_id": "m@x"}]) as fb, \
                patch("webapp.backend.services.commit_facts.release_badges", return_value={}):
            out = ms.merged_commits(mid="m@x")
        fb.assert_called_once_with("m@x", 0)
        self.assertEqual(out["source"], "trailers")
        self.assertEqual(out["series"]["merged"], 1)
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            ms.merged_commits()

    def test_indexes_present_needs_both_declared_indexes(self) -> None:
        from core.DBLayout import m_commit_email
        from db_engine import SQLiteDB
        from webapp.backend.services import merged_service as ms
        db = SQLiteDB(":memory:", foreign_keys=False)
        db.create_table([m_commit_email])
        with db.reader() as reader:
            self.assertTrue(ms.indexes_present(reader))
        db.remove_index("commit_email_mid_idx", m_commit_email)
        with db.reader() as reader:
            self.assertFalse(ms.indexes_present(reader))
        db.close()

    def test_parser_creates_missing_declared_indexes(self) -> None:
        from unittest.mock import MagicMock

        from core.DBLayout import m_commit_email
        from pipeline.db_setup import ensure_declared_indexes
        db = MagicMock()
        db.index_exists.side_effect = lambda name, table: name == "commit_email_tid_idx"
        self.assertEqual(ensure_declared_indexes(db, (m_commit_email,)), ["commit_email_mid_idx"])
        name, table, cols = db.create_index.call_args[0]
        self.assertEqual((name, table, cols), ("commit_email_mid_idx", m_commit_email, (m_commit_email.message_id,)))

    def test_unmerged_short_circuits_immediately(self) -> None:
        from unittest.mock import patch

        from db_engine import MockDB
        from tests.db_fixtures import patch_reader
        from webapp.backend.services import commit_relations
        from webapp.backend.services import merged_service as ms

        db = MockDB(use_global=False)
        with patch_reader(db), patch.object(ms, "get_active_network_id", return_value=4), \
                patch.object(ms, "indexes_present", return_value=True), \
                patch.object(ms, "_resolve_mid_tid", return_value=0), \
                patch.object(ms, "_from_pull_request", return_value=[]), \
                patch.object(commit_relations, "db_commits_for_mids", return_value={"unmerged@x": []}), \
                patch("webapp.backend.services.commit_facts.release_badges") as badges_spy, \
                patch("webapp.backend.services.commit_facts.git_facts") as facts_spy:
            out = ms.merged_commits(mid="unmerged@x")
        self.assertEqual(out["commits"], [])
        self.assertEqual(out["series"], {"total": 0, "merged": 0, "first_release": None})
        badges_spy.assert_not_called()
        facts_spy.assert_not_called()

    def test_indexed_resolve_tid_and_batch_enrichment(self) -> None:
        svc = MailingListService(max_email_cache=8, max_thread_cache=8, max_search_cache=8)
        mock_client = MagicMock()
        mock_client.resolve_tid.return_value = 9009
        mock_client.get_thread.return_value = {
            "tid": 9009,
            "total": 2,
            "messages": [
                {"num": 1, "message_id": "p0@k.org", "subject": "[PATCH 0/1] cover"},
                {"num": 2, "message_id": "p1@k.org", "subject": "[PATCH 1/1] change"},
            ],
        }
        mock_client.get_email_details_batch.return_value = {
            "p0@k.org": {"num": 1, "message_id": "p0@k.org", "tid": 9009, "body": "cover text", "diff": None},
            "p1@k.org": {"num": 2, "message_id": "p1@k.org", "tid": 9009, "body": "B" * 400, "diff": "D" * 500},
        }
        svc._client = mock_client

        # Indexed mid -> tid skips full get_email_detail blob read
        thread = svc.get_thread(0, mid_hint="p0@k.org")
        self.assertTrue(thread["available"])
        self.assertEqual(thread["tid"], 9009)
        mock_client.resolve_tid.assert_called_once_with("p0@k.org")
        mock_client.get_email_detail.assert_not_called()

        # Enrich thread messages in one batch with byte truncation cap
        enriched = svc.enrich_thread_messages(thread["messages"], include_body=True, include_diff=True, max_bytes=256)
        self.assertEqual(mock_client.get_email_details_batch.call_count, 1)
        self.assertEqual(enriched[0]["body"], "cover text")
        self.assertTrue(enriched[1].get("body_truncated"))
        self.assertEqual(len(enriched[1]["body"].encode("utf-8")), 256)
        self.assertTrue(enriched[1].get("diff_truncated"))
        self.assertEqual(len(enriched[1]["diff"].encode("utf-8")), 256)

    def test_strip_quotes_and_max_total_bytes_budget(self) -> None:
        from webapp.backend.services.mailing_list_service import strip_quoted_reply

        wrapped_reply = (
            "On Tue, Feb 2, 2024 at 12:00:00PM +0000, Very Long Name\n"
            "<long.author@example.com> wrote:\n"
            "> old hunk line 1\n"
            "> old hunk line 2\n\n"
            "Please add a null check.\n\n"
            "Bob <bob@example.com> writes:\n"
            "> another quote\n\n"
            "Acked-by: Charlie <c@kernel.org>\n"
        )
        self.assertEqual(strip_quoted_reply(wrapped_reply), "Please add a null check.\n\nAcked-by: Charlie <c@kernel.org>")

        svc = MailingListService(max_email_cache=8, max_thread_cache=8, max_search_cache=8)
        mock_client = MagicMock()
        mock_client.get_email_details_batch.return_value = {
            "c@k.org": {"num": 1, "message_id": "c@k.org", "is_patch": False, "is_cover": True,
                        "body": "On cover:\n> keep this quote on cover\nCover prose.", "diff": None},
            "r@k.org": {"num": 2, "message_id": "r@k.org", "is_patch": False, "is_cover": False,
                        "body": wrapped_reply, "diff": None},
            "p1@k.org": {"num": 3, "message_id": "p1@k.org", "is_patch": True, "is_cover": False,
                         "body": "Patch msg\n> kept in patch", "diff": "+" * 300},
        }
        svc._client = mock_client
        msgs = [
            {"num": 1, "message_id": "c@k.org", "subject": "[PATCH 0/1] cover", "is_cover": True},
            {"num": 2, "message_id": "r@k.org", "subject": "Re: [PATCH 1/1] change", "is_cover": False},
            {"num": 3, "message_id": "p1@k.org", "subject": "[PATCH 1/1] change", "is_cover": False},
        ]
        budget: dict[str, object] = {}
        out = svc.enrich_thread_messages(
            msgs,
            include_body=True,
            include_diff=True,
            max_bytes=1024,
            strip_quotes=True,
            max_total_bytes=200,
            budget_info=budget,
        )
        self.assertTrue(budget["truncated"])
        self.assertLessEqual(int(budget["total_bytes"]), 200)
        self.assertIn("> keep this quote on cover", out[0]["body"])
        self.assertEqual(out[1]["body"], "Please add a null check.\n\nAcked-by: Charlie <c@kernel.org>")
        self.assertTrue(out[2].get("diff_truncated") or out[2].get("body_truncated"))

    def test_subthread_sid_scoping_on_mega_thread(self) -> None:
        svc = MailingListService(max_email_cache=8, max_thread_cache=8, max_search_cache=8)
        mock_client = MagicMock()
        mock_client.resolve_tid.return_value = 1143961
        mock_client.get_thread.return_value = {
            "tid": 1143961,
            "total": 4,
            "messages": [
                {"num": 1, "tid": 1143961, "sid": 6577000, "message_id": "cover@brauner", "subject": "[GIT PULL 00/19] vfs", "author": "Brauner", "is_cover": True, "is_pull": True},
                {"num": 2, "tid": 1143961, "sid": 6577001, "message_id": "pr1@brauner", "subject": "[GIT PULL 01/19] other", "author": "Brauner", "references": ["cover@brauner"], "is_pull": True},
                {"num": 3, "tid": 1143961, "sid": 6577450, "message_id": "pr19@brauner", "subject": "[GIT PULL 19/19 for v7.4] sync_close", "author": "Brauner", "references": ["cover@brauner"], "is_pull": True},
                {"num": 4, "tid": 1143961, "sid": 6577450, "message_id": "bot@kernel.org", "subject": "Re: [GIT PULL 19/19 for v7.4] sync_close", "author": "pr-tracker-bot@kernel.org", "references": ["cover@brauner", "pr19@brauner"]},
            ],
        }
        svc._client = mock_client

        full = svc.get_thread(0, mid_hint="pr19@brauner")
        self.assertEqual(full["total"], 4)
        scoped = svc.get_thread(0, mid_hint="pr19@brauner", subthread=True)
        self.assertTrue(scoped["subthread"])
        self.assertEqual(scoped["sid"], 6577450)
        self.assertEqual(scoped["thread_total"], 4)
        self.assertEqual([m["message_id"] for m in scoped["messages"]], ["pr19@brauner", "bot@kernel.org"])

    def test_pr_merged_commits_tiers_and_mid_to_tid(self) -> None:
        from db_engine import MockDB
        from tests.db_fixtures import patch_reader
        from webapp.backend.services import commit_relations
        from webapp.backend.services import merged_service as ms

        merge_sha = "f47d223627f80cb7a1eb14c585fe6cb35de5e984"
        head_sha = "02de8d0c3512108620cae8db0c71fe227f1da5bd"
        pr_mid = "20261016-vfs-7.4-rc1.sync_close-2e203cb16139@brauner"
        bot_mid = "179248035174.pr-tracker-bot@kernel.org"

        db = MockDB(use_global=False)
        db.insert_rows("m_commit", ["commit_id", "network_id", "commit_hash", "author_id", "author_date", "committer_id", "committer_date", "subject", "message"], [
            (10, 4, bytes.fromhex(head_sha), 0, 0, 0, 0, "head", ""),
            (11, 4, bytes.fromhex(merge_sha), 0, 0, 0, 0, "Merge tag 'vfs-7.4-rc1.sync_close' of git://...", ""),
        ])
        db.insert_rows("m_commit_parent", ["commit_id", "parent_commit_id", "parent_idx"], [(11, 9, 0), (11, 10, 1)])

        badges = {merge_sha: {"released": True, "first_tag": "v7.4-rc1", "first_release": "v7.4"}}
        fake_svc = MailingListService()
        fake_client = MagicMock()
        fake_client.resolve_tid.return_value = 1143961
        fake_client.get_thread.return_value = {
            "tid": 1143961,
            "total": 2,
            "messages": [
                {"num": 1, "tid": 1143961, "sid": 6577450, "message_id": pr_mid, "subject": "[GIT PULL 19/19 for v7.4] sync_close", "author": "Brauner", "is_pull": True},
                {"num": 2, "tid": 1143961, "sid": 6577450, "message_id": bot_mid, "subject": "Re: [GIT PULL 19/19 for v7.4] sync_close", "author": "pr-tracker-bot@kernel.org"},
            ],
        }
        pr_detail = {
            "num": 1, "tid": 1143961, "sid": 6577450, "message_id": pr_mid,
            "subject": "[GIT PULL 19/19 for v7.4] sync_close", "author": "Brauner", "is_pull": True, "is_patch": False,
            "pull_request": {"tag": "vfs-7.4-rc1.sync_close", "head_commit": head_sha},
        }
        bot_detail = {
            "num": 2, "tid": 1143961, "sid": 6577450, "message_id": bot_mid,
            "author": "pr-tracker-bot@kernel.org",
            "body": f"has been merged into torvalds/linux.git:\nhttps://git.kernel.org/torvalds/c/{merge_sha}\n",
        }
        fake_client.get_email_detail.side_effect = lambda k: bot_detail if k == bot_mid else pr_detail
        fake_svc._client = fake_client

        with patch_reader(db), patch.object(ms, "get_active_network_id", return_value=4), \
                patch.object(ms, "indexes_present", return_value=True), \
                patch.object(commit_relations, "db_commits_for_mids", return_value={}), \
                patch("webapp.backend.services.mailing_list_service.mailing_list_service", fake_svc), \
                patch("webapp.backend.services.commit_facts.release_badges", return_value=badges):
            # Tier 1: pr-tracker-bot
            out_bot = ms.merged_commits(mid=pr_mid)
            self.assertEqual(out_bot["tid"], 1143961)
            self.assertEqual(out_bot["source"], "pr_tracker_bot")
            self.assertEqual(out_bot["commits"][0]["hash"], merge_sha)
            self.assertEqual(out_bot["commits"][0]["match_tier"], 7)

            # Tier 2: PR head_commit == parent 2 (when no bot reply in thread)
            fake_svc._thread_cache.clear()
            fake_svc._email_cache.clear()
            fake_client.get_thread.return_value = {"tid": 1143961, "total": 1, "messages": [fake_client.get_thread.return_value["messages"][0]]}
            out_head = ms.merged_commits(mid=pr_mid)
            self.assertEqual(out_head["source"], "pr_head_commit")
            self.assertEqual(out_head["commits"][0]["hash"], merge_sha)
            self.assertEqual(out_head["commits"][0]["match_tier"], 8)

            # Tier 3: Unambiguous merge tag (when head_commit is absent)
            fake_svc._thread_cache.clear()
            fake_svc._email_cache.clear()
            pr_detail["pull_request"] = {"tag": "vfs-7.4-rc1.sync_close"}
            out_tag = ms.merged_commits(mid=pr_mid)
            self.assertEqual(out_tag["source"], "pr_merge_tag")
            self.assertEqual(out_tag["commits"][0]["hash"], merge_sha)
            self.assertEqual(out_tag["commits"][0]["match_tier"], 9)

    def test_per_patch_commit_attribution_across_db_and_trailers(self) -> None:
        from db_engine import MockDB
        from tests.db_fixtures import patch_reader
        from webapp.backend.services import commit_relations
        from webapp.backend.services import merged_service as ms

        c1_sha = "11" * 20
        c2_sha = "22" * 20
        c3_sha = "33" * 20
        db = MockDB(use_global=False)
        db.insert_rows(
            "m_commit",
            ["commit_id", "network_id", "commit_hash", "author_id", "author_date", "committer_id", "committer_date", "subject", "message"],
            [
                (1, 4, bytes.fromhex(c1_sha), 0, 0, 0, 0, "patch one", ""),
                (2, 4, bytes.fromhex(c2_sha), 0, 0, 0, 0, "patch two", ""),
                (3, 4, bytes.fromhex(c3_sha), 0, 0, 0, 0, "cover-only commit", ""),
            ],
        )
        # m_commit_email has CoverLetter rows (patch_idx=0) for all 3 commits and Patch row only for commit 1;
        # m_commit_link has direct Link: trailer for commit 2 -> p2@x and commit 3 -> cover@x.
        db.insert_rows(
            "m_commit_email",
            ["commit_id", "message_id", "thread_id", "relation_type", "match_tier", "patch_version", "patch_idx", "patch_total"],
            [
                (1, "cover@x", 50, 2, 1, 2, 0, 3),
                (1, "p1@x", 50, 1, 1, 2, 1, 3),
                (2, "cover@x", 50, 2, 1, 2, 0, 3),
                (3, "cover@x", 50, 2, 1, 2, 0, 3),
            ],
        )
        db.insert_rows(
            "m_commit_link",
            ["commit_id", "message_id"],
            [
                (2, "cover@x"),
                (2, "p2@x"),
                (3, "cover@x"),
            ],
        )
        fake_svc = MailingListService()
        fake_client = MagicMock()
        fake_client.resolve_tid.return_value = 50
        fake_client.get_thread.return_value = {
            "tid": 50,
            "total": 4,
            "messages": [
                {"num": 1, "tid": 50, "message_id": "cover@x", "subject": "[PATCH v2 0/3] series", "is_cover": True, "is_patch": True, "patch_version": 2, "patch_idx": 0, "patch_total": 3},
                {"num": 2, "tid": 50, "message_id": "p1@x", "subject": "[PATCH v2 1/3] one", "is_cover": False, "is_patch": True, "patch_version": 2, "patch_idx": 1, "patch_total": 3},
                {"num": 3, "tid": 50, "message_id": "p2@x", "subject": "[PATCH v2 2/3] two", "is_cover": False, "is_patch": True, "patch_version": 2, "patch_idx": 2, "patch_total": 3},
                {"num": 4, "tid": 50, "message_id": "p3@x", "subject": "[PATCH v2 3/3] three", "is_cover": False, "is_patch": True, "patch_version": 2, "patch_idx": 3, "patch_total": 3},
            ],
        }
        fake_svc._client = fake_client

        with patch_reader(db), patch.object(ms, "get_active_network_id", return_value=4), \
                patch.object(commit_relations, "get_active_network_id", return_value=4), \
                patch.object(commit_relations, "db_ready", return_value=True), \
                patch("webapp.backend.services.mailing_list_service.mailing_list_service", fake_svc), \
                patch("webapp.backend.services.commit_facts.release_badges", return_value={}), \
                patch("webapp.backend.services.commit_facts.git_facts", return_value={
                    c2_sha: {"subject": "patch two"},
                    c3_sha: {"subject": "cover-only commit"},
                }):
            # 1. Querying by cover@x without tid resolves tid and attributes patches 1 & 2 to relation="patch"
            out_db = ms.merged_commits(mid="cover@x")
            by_hash = {c["hash"]: c for c in out_db["commits"]}
            self.assertEqual((by_hash[c1_sha]["relation"], by_hash[c1_sha]["patch_idx"], by_hash[c1_sha]["message_id"]), ("patch", 1, "p1@x"))
            self.assertEqual((by_hash[c2_sha]["relation"], by_hash[c2_sha]["patch_idx"], by_hash[c2_sha]["message_id"]), ("patch", 2, "p2@x"))
            self.assertEqual((by_hash[c3_sha]["relation"], by_hash[c3_sha]["patch_idx"], by_hash[c3_sha]["message_id"]), ("cover", 0, "cover@x"))

            # 2. Pure trailer fallback (without m_commit_email indexes) also maps per-patch Link: trailers to patch_idx=2
            with patch.object(ms, "indexes_present", return_value=False):
                out_tr = ms.merged_commits(mid="cover@x")
            tr_by_hash = {c["hash"]: c for c in out_tr["commits"]}
            self.assertEqual(out_tr["source"], "trailers")
            self.assertEqual((tr_by_hash[c2_sha]["relation"], tr_by_hash[c2_sha]["patch_idx"], tr_by_hash[c2_sha]["message_id"]), ("patch", 2, "p2@x"))
            self.assertEqual((tr_by_hash[c3_sha]["relation"], tr_by_hash[c3_sha]["patch_idx"], tr_by_hash[c3_sha]["message_id"]), ("cover", 0, "cover@x"))

            # 3. scope_to_mid=True restricts DB results strictly to p1@x even when tid=50 is passed
            out_scoped = ms.merged_commits(mid="p1@x", tid=50, scope_to_mid=True)
            self.assertEqual([c["hash"] for c in out_scoped["commits"]], [c1_sha])
            # Cover letters still expand to the series when scope_to_mid=True
            out_cover_scoped = ms.merged_commits(mid="cover@x", tid=50, scope_to_mid=True)
            self.assertEqual({c["hash"] for c in out_cover_scoped["commits"]}, {c1_sha, c2_sha, c3_sha})
