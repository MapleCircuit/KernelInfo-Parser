"""tests/test_webapp_merge_links.py - Merge <-> member links in the webapp (webapp/API.md section 2.22).

`webapp/backend/services/merge_links_service.py` on a temporary git repository with real merges (nested and octopus):
the git fallback (`merged_by` attribution, range cap, sibling cache, member order) and the database path
(`m_commit_merge` on `SQLiteDB(":memory:")`, filled by the ingest step) giving the same answers and pages; the
`/webapi/commits/.../merged_by|merge_members` routes, `/webapi/mail/merged` merge links and `mode=members`, and the
REST v1 / MCP entry points.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.db_fixtures import make_db, patch_reader
from tests.test_commit_merges import ENV, TABLES, build_repo, fill_db, git, record


def _commit(repo: Path, name: str) -> str:
    (repo / f"{name}.txt").write_text(name)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD").strip()


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class MergeLinksBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.tmp.name)
        cls.names = build_repo(cls.repo)
        git(cls.repo, "checkout", "-q", "-b", "topic", "v1.1")
        cls.names["topic1"] = _commit(cls.repo, "topic1")
        git(cls.repo, "checkout", "-q", "master")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        from webapp.backend.services import (
            git_service,
            merge_links_service,
            release_service,
        )
        self.mls = merge_links_service
        for target in ("webapp.backend.services.merge_links_service.get_repo_dir",
                       "webapp.backend.services.git_service.get_repo_dir",
                       "webapp.backend.services.release_service.get_repo_dir"):
            p = mock.patch(target, return_value=self.repo)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("latest_branch", "master"), ("release_lookup", {})):
            p = mock.patch.object(release_service, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(merge_links_service, "is_feature_enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        os.environ.setdefault("GIT_CONFIG_GLOBAL", ENV["GIT_CONFIG_GLOBAL"])

        def clear() -> None:
            merge_links_service.clear_caches()
            git_service.clear_cache()
            release_service.clear_caches()

        clear()
        self.addCleanup(clear)

    def sha(self, name: str) -> str:
        return self.names[name]

    def expected_members(self, name: str) -> list[str]:
        """`git rev-list M^1..M` minus M, ordered committer_date DESC, hash ASC."""
        m = self.sha(name)
        out = git(self.repo, "log", "--format=%H %ct", f"{m}^1..{m}")
        pairs = sorted((-int(ct), h) for h, ct in (line.split() for line in out.splitlines()) if h != m)
        return [h for _, h in pairs]


class TestGitFallback(MergeLinksBase):
    def setUp(self) -> None:
        super().setUp()
        self.db = make_db("mock")
        p = patch_reader(self.db)
        p.start()
        self.addCleanup(p.stop)

    def test_merged_by_attribution(self) -> None:
        cases = {"s1": "merge_sub", "ss1": "merge_sub", "nested": "merge_sub", "o1": "octopus", "o2": "octopus",
                 "late1": "merge_late"}
        for member, merge in cases.items():
            out = self.mls.merged_by(self.sha(member))
            self.assertEqual(out["state"], "merged", member)
            self.assertEqual(out["source"], "git")
            self.assertEqual(out["merge"]["commit_hash"], self.sha(merge), member)
            self.assertEqual(out["merge"]["members_total"], len(self.expected_members(merge)))
        self.assertEqual(self.mls.merged_by(self.sha("s1"))["tip"], "v1.1-rc1")
        self.assertEqual(self.mls.merged_by(self.sha("late1"))["tip"], "v1.1")
        for direct in ("root", "direct", "merge_sub", "octopus", "merge_late"):
            self.assertEqual(self.mls.merged_by(self.sha(direct))["state"], "direct", direct)
        self.assertEqual(self.mls.merged_by(self.sha("topic1"))["state"], "unmerged")
        self.assertEqual(self.mls.merged_by(self.sha("s1")[:12])["commit_hash"], self.sha("s1"))

    def test_siblings_cached_and_refs_change_clears(self) -> None:
        self.mls.merged_by(self.sha("s1"))
        cached = self.mls._MERGED_BY_CACHE.get(self.sha("ss1"))
        self.assertEqual(cached["merge"]["commit_hash"], self.sha("merge_sub"))
        with mock.patch.object(self.mls, "rev_list_parents", side_effect=AssertionError("no rev-list")):
            self.assertEqual(self.mls.merged_by(self.sha("ss1"))["state"], "merged")
        from webapp.backend.services import sync_service
        self.assertIn(self.mls.clear_caches, sync_service._REFS_CHANGED_HOOKS)

    def test_range_cap_and_budget(self) -> None:
        with mock.patch.object(self.mls, "RANGE_CAP", 2):
            out = self.mls.merged_by(self.sha("s1"))
        self.assertEqual((out["state"], out["skipped"]), ("unknown", "range_too_large"))
        self.mls.clear_caches()
        many = self.mls.merged_by_many([self.sha("o1"), self.sha("late1")], max_git=1)
        self.assertEqual(many[self.sha("o1")]["state"], "merged")
        self.assertEqual(many[self.sha("late1")].get("skipped"), "budget")
        with mock.patch.object(self.mls, "rev_list_parents", side_effect=subprocess.TimeoutExpired("git", 10)):
            self.mls.clear_caches()
            self.assertEqual(self.mls.merged_by(self.sha("s1"))["skipped"], "timeout")

    def test_unknown_commit(self) -> None:
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            self.mls.merged_by("ab" * 20)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_merge_members_order_and_pages(self) -> None:
        expected = self.expected_members("merge_sub")
        got: list[str] = []
        for offset in range(0, len(expected) + 1, 2):
            page = self.mls.merge_members(self.sha("merge_sub"), limit=2, offset=offset)
            self.assertEqual(page["source"], "git")
            self.assertEqual(page["total"], len(expected))
            got += [c["commit_hash"] for c in page["commits"]]
        self.assertEqual(got, expected)
        self.assertTrue(any(c["is_merge"] for c in self.mls.merge_members(self.sha("merge_sub"))["commits"]))
        self.assertEqual(self.mls.merge_members(self.sha("octopus"))["total"], 2)
        self.assertFalse(self.mls.merge_members(self.sha("direct"))["is_merge"])


class TestDatabasePath(MergeLinksBase):
    def setUp(self) -> None:
        super().setUp()
        self.db = make_db("sqlite", tables=TABLES)
        self.ids = fill_db(self.db, self.repo)
        p = patch_reader(self.db)
        p.start()
        self.addCleanup(p.stop)
        for mod in (self.mls, __import__("webapp.backend.services.merged_service", fromlist=["x"])):
            p = mock.patch.object(mod, "get_active_network_id", return_value=1)
            p.start()
            self.addCleanup(p.stop)

    def test_uncovered_database_falls_back_to_git(self) -> None:
        out = self.mls.merged_by(self.sha("s1"))
        self.assertEqual((out["state"], out["source"]), ("merged", "git"))
        self.assertEqual(self.mls.merge_members(self.sha("merge_sub"))["source"], "git")

    def test_db_answers_match_git(self) -> None:
        git_pages = [self.mls.merge_members(self.sha("merge_sub"), limit=2, offset=o) for o in (0, 2, 4)]
        git_answers = {n: self.mls.merged_by(self.sha(n)) for n in ("s1", "ss1", "o2", "direct")}
        self.assertGreater(record(self.db, self.repo, "v1.1"), 0)
        with mock.patch.object(self.mls, "_git_merged_by", side_effect=AssertionError("database answers")):
            for name, ans in git_answers.items():
                out = self.mls.merged_by(self.sha(name))
                self.assertEqual(out["source"], "db")
                self.assertEqual(out["state"], ans["state"], name)
                self.assertEqual((out["merge"] or {}).get("commit_hash"), (ans["merge"] or {}).get("commit_hash"))
                self.assertEqual((out["merge"] or {}).get("members_total"), (ans["merge"] or {}).get("members_total"))
        for g, offset in zip(git_pages, (0, 2, 4)):
            d = self.mls.merge_members(self.sha("merge_sub"), limit=2, offset=offset)
            self.assertEqual(d["source"], "db")
            self.assertEqual(d["total"], g["total"])
            self.assertEqual([c["commit_hash"] for c in d["commits"]], [c["commit_hash"] for c in g["commits"]])
            self.assertEqual(d["base_parent"], g["base_parent"])
        with_body = self.mls.db_merge_members(self.sha("merge_sub"), limit=2, include_body=True, with_summary=True)
        self.assertIn("summary", with_body["commits"][0])
        self.assertIn("body", with_body["commits"][0])
        self.assertEqual(with_body["body_max_bytes"], 2048)

    def test_routes_and_no_store(self) -> None:
        from fastapi.responses import JSONResponse

        from webapp.backend.routers import commits as r
        merged = r.get_merged_by_unversioned(self.sha("s1"))
        self.assertIsInstance(merged, dict)
        self.assertEqual(merged["merge"]["commit_hash"], self.sha("merge_sub"))
        unmerged = r.get_merged_by("v3.0", self.sha("topic1"))
        self.assertIsInstance(unmerged, JSONResponse)
        self.assertEqual(unmerged.headers.get("cache-control"), "no-store")
        page = r.get_merge_members_unversioned(self.sha("merge_sub"), limit=2, offset=0)
        self.assertEqual(len(page["commits"]), 2)
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            r.get_merged_by_unversioned("not-a-hash")

    def test_mail_pull_request_merges_and_members(self) -> None:
        from webapp.backend.services import merged_service as ms
        record(self.db, self.repo, "v1.1")
        merge_id, s1_id, late_id = self.ids[self.sha("merge_sub")], self.ids[self.sha("s1")], self.ids[self.sha("late1")]
        cols = ["commit_id", "message_id", "thread_id", "relation_type", "match_tier", "patch_version", "patch_idx", "patch_total"]
        self.db.insert_rows("m_commit_email", cols, [
            (merge_id, "pull@x", 70, 4, 6, 1, 0, 0), (s1_id, "pull@x", 70, 4, 6, 1, 0, 0),   # PR + propagated member
            (late_id, "late@x", 80, 1, 1, 1, 1, 1),                                           # a patch
        ])
        with mock.patch("webapp.backend.services.commit_facts.release_badges", return_value={}):
            pr = ms.merged_commits(mid="pull@x")
            self.assertEqual([c["hash"] for c in pr["commits"]], [self.sha("merge_sub")])
            self.assertEqual(pr["merges"][0]["hash"], self.sha("merge_sub"))
            self.assertEqual(pr["merges"][0]["members_total"], len(self.expected_members("merge_sub")))
            self.assertEqual((pr["merges"][0]["members_source"], pr["merges"][0]["pull_mid"]), ("db", "pull@x"))
            patch = ms.merged_commits(mid="late@x")
            self.assertEqual(patch["merges"], [])
            mb = patch["commits"][0]["merged_by"]
            self.assertEqual((mb["state"], mb["source"]), ("merged", "db"))
            self.assertEqual(mb["merge"]["commit_hash"], self.sha("merge_late"))
            members = ms.merged_members("pull@x", 0, limit=2, offset=0)
            self.assertEqual((members["mode"], members["merge"], members["source"]), ("members", self.sha("merge_sub"), "db"))
            self.assertEqual([c["commit_hash"] for c in members["commits"]], self.expected_members("merge_sub")[:2])
            from webapp.backend.routers import mail as mail_router
            routed = mail_router.get_merged_commits(mid="", tid=0, mode="members", merge=self.sha("octopus"), limit=50, offset=0)
            self.assertEqual(routed["total"], 2)
            self.assertEqual(ms.merged_members("nothing@x", 0)["commits"], [])


class TestApiEntryPoints(unittest.TestCase):
    def test_rest_v1_merged_commits_db_first_and_merged_by(self) -> None:
        from api.routers import history
        from webapp.backend.services import merge_links_service as mls
        payload = {"commit_hash": "a" * 40, "is_merge": True, "total": 1, "limit": 50, "offset": 0, "truncated": False,
                   "commits": [{"commit_hash": "b" * 40, "subject": "s", "summary": "x"}], "source": "db"}
        with mock.patch.object(mls, "db_merge_members", return_value=payload) as db, \
                mock.patch.object(history._git_service, "get_merged_commits", side_effect=AssertionError("db first")):
            out = history.get_commit_merged_commits("a" * 40, limit=50, offset=0, include_body=True)
        self.assertEqual(out["source"], "db")
        self.assertTrue(db.call_args.kwargs["include_body"])
        with mock.patch.object(mls, "db_merge_members", return_value=None), \
                mock.patch.object(history._git_service, "get_merged_commits", return_value={"commit_hash": "a" * 40, "commits": []}):
            self.assertEqual(history.get_commit_merged_commits("a" * 40, limit=50, offset=0, include_body=False)["source"], "git")
        with mock.patch.object(mls, "merged_by", return_value={"commit_hash": "c" * 40, "state": "direct", "merge": None, "source": "git"}):
            self.assertEqual(history.get_commit_merged_by("c" * 40)["state"], "direct")
        from api.routers import common
        self.assertIn("/api/v1/commits/{commit_hash}/merged_by", {e["path"] for e in common._ENDPOINT_CATALOG})

    def test_mcp_get_commit_merged_by_and_get_mail_members(self) -> None:
        from api import mcp_tools
        self.assertIn("get_commit_merged_by", mcp_tools.CONSOLIDATED_SUBSUMED_ROUTES)
        with mock.patch.object(mcp_tools.v1_module, "get_commit", return_value={"commit_hash": "c" * 40}), \
                mock.patch.object(mcp_tools.v1_module, "get_commit_merged_by",
                                  return_value={"state": "merged", "merge": {"commit_hash": "d" * 40}}) as mb:
            out = mcp_tools._handle_get_commit(commit_hash="c" * 40, include=["merged_by"])
        mb.assert_called_once_with(commit_hash="c" * 40)
        self.assertEqual(out["merged_by"]["merge"]["commit_hash"], "d" * 40)
        with mock.patch.object(mcp_tools.v1_module, "get_mail_merged_commits", return_value={"merges": []}) as gm:
            mcp_tools._handle_get_mail(mode="merged", mid="pull@x", include_members=True, limit=10, offset=0)
        gm.assert_called_once_with(mid="pull@x", tid=0, include_members=True, limit=10, offset=0)
        from api.routers import mail as v1_mail
        merged = {"commits": [], "merges": [{"hash": "e" * 40}]}
        page = {"total": 3, "limit": 10, "offset": 0, "truncated": False, "source": "git", "commits": [{"commit_hash": "f" * 40}]}
        with mock.patch.object(v1_mail, "merged_commits", return_value=merged), \
                mock.patch("webapp.backend.services.merge_links_service.merge_members", return_value=page):
            res = v1_mail.get_mail_merged_commits(mid="pull@x", tid=0, include_members=True, limit=10, offset=0)
        self.assertEqual(res["merges"][0]["members"]["total"], 3)


if __name__ == "__main__":
    unittest.main()
