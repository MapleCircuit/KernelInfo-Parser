"""tests/test_webapp_commit_query.py - Structured commit queries (H8, webapp/API.md section 4.6)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException

from webapp.backend.services import commit_query as cq


class TestArgumentBuilder(unittest.TestCase):
    def test_escaping_and_layout(self) -> None:
        self.assertEqual(cq.ere_escape("a.b(c)*[x]"), r"a\.b\(c\)\*\[x\]")
        args = cq.build_log_args(start=["a" * 40, "^" + "b" * 40], paths=["fs/ext4", "!*.h"], author="O'Brien (x)",
                                 roles=[("Reviewed-by", "Jan.Kara")], text="journal", since="2011-01-01",
                                 merges="none", skip=50, limit=50)
        self.assertIn("--author=O'Brien \\(x\\)", args)
        self.assertIn("--grep=^Reviewed-by:.*Jan\\.Kara", args)
        self.assertIn("--grep=journal", args)
        self.assertIn("--all-match", args)
        self.assertIn("--no-merges", args)
        self.assertIn("--skip=50", args)
        self.assertIn("-n51", args)
        sep = args.index("--")
        self.assertEqual(args[sep + 1:], [":(glob)fs/ext4", ":(exclude,glob)**/*.h"])
        self.assertLess(args.index("a" * 40), sep)

    def test_validation(self) -> None:
        for kwargs in ({"author": "x" * 101}, {"author": "a\nb"}, {"since": "2011-1-1"}, {"until": "2011-02-30"},
                       {"roles": ["boss:x"]}, {"paths": ["../etc"]}, {"range_": "--output=x..v1"}, {"range_": "v1"},
                       {"merges": "maybe"}):
            with self.assertRaises(HTTPException, msg=kwargs), patch.object(cq, "_resolve", return_value="a" * 40):
                cq.query_commits("v1.0", **kwargs)
        self.assertEqual(cq.parse_roles(["reviewer:Ann", "acked:"]), [("Reviewed-by", "Ann")])


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class TestQueryRepository(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        repo = Path(cls.tmp.name)
        cls.repo = repo
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_COMMITTER_NAME": "C",
               "GIT_COMMITTER_EMAIL": "c@x.org"}

        def commit(path, message, author, date):
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(message)
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message, f"--author={author}", f"--date={date}"],
                           check=True, env={**env, "GIT_COMMITTER_DATE": date})

        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "master"], check=True, env=env)
        commit("fs/ext4/a.c", "ext4: one\n\nReviewed-by: Jan Kara <jack@suse.cz>", "Ann <ann@x.org>", "2011-02-01T10:00:00")
        subprocess.run(["git", "-C", str(repo), "tag", "v1.0"], check=True, env=env)
        commit("fs/ext4/b.c", "ext4: two journal\n\nAcked-by: Jan Kara <jack@suse.cz>", "Bob <bob@x.org>", "2011-03-01T10:00:00")
        commit("mm/c.c", "mm: three journal", "Ann <ann@x.org>", "2011-04-01T10:00:00")
        subprocess.run(["git", "-C", str(repo), "tag", "v1.1"], check=True, env=env)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def run_query(self, **kwargs):
        from webapp.backend.services import release_service as rs
        with patch.object(cq, "get_repo_dir", lambda: self.repo), patch.object(rs, "get_repo_dir", lambda: self.repo), \
                patch("webapp.backend.services.commit_facts.commit_ids", return_value={}):
            rs._TAGS_CACHE.clear()
            return [c["subject"] for c in cq.query_commits("v1.1", **kwargs)["commits"]]

    def test_queries(self) -> None:
        self.assertEqual(self.run_query(paths=["fs/ext4"]), ["ext4: two journal", "ext4: one"])
        self.assertEqual(self.run_query(roles=["reviewer:Jan Kara"]), ["ext4: one"])
        self.assertEqual(self.run_query(roles=["acked:jan kara"], text="journal"), ["ext4: two journal"])
        self.assertEqual(self.run_query(author="ann@x.org"), ["mm: three journal", "ext4: one"])
        self.assertEqual(self.run_query(since="2011-02-15", until="2011-03-15"), ["ext4: two journal"])
        self.assertEqual(self.run_query(release="v1.1"), ["mm: three journal", "ext4: two journal"])
        self.assertEqual(self.run_query(range_="v1.0..v1.1", paths=["mm"]), ["mm: three journal"])
        self.assertEqual(self.run_query(text="a.c"), [])  # escaped: "." is not a wildcard

    def test_path_default_bounded_window(self) -> None:
        from webapp.backend.services import release_service as rs

        # Relative 30-day window from v1.1 (2011-04-01) includes 2011-03-01 but excludes 2011-02-01
        with patch.object(cq, "get_repo_dir", lambda: self.repo), patch.object(rs, "get_repo_dir", lambda: self.repo), \
                patch("webapp.backend.services.commit_facts.commit_ids", return_value={}), \
                patch.object(cq, "DEFAULT_PATH_WINDOW_DAYS", 40):
            rs._TAGS_CACHE.clear()
            bounded = cq.query_commits("v1.1", paths=["fs/ext4"])
            self.assertEqual([c["subject"] for c in bounded["commits"]], ["ext4: two journal"])
            self.assertIn("window_applied", bounded)
            # Explicit since overrides default bounded window
            unbounded = cq.query_commits("v1.1", paths=["fs/ext4"], since="2010-01-01")
            self.assertEqual([c["subject"] for c in unbounded["commits"]], ["ext4: two journal", "ext4: one"])
            self.assertNotIn("window_applied", unbounded)

    def test_token_boundary_ranking_and_files_count_fallback(self) -> None:
        from webapp.backend.services.commit_query import commit_text_match_rank
        from webapp.backend.services.git_service import GitService

        subjects = [
            "bpf: (zext32 (zext32 X)) -> (zext32 X) SCEV simplification rule",
            "Remove long-stale ext3 defconfig option",
            "Use CONFIG_EXT4_FS instead of CONFIG_EXT3_FS in all of the defconfigs",
            "bpf: Add missed var_off setting in set_sext32_default_val()",
            "scsi: lpfc: Define types in a union for generic void *context3 ptr",
            "Merge tag 'timers-conversion-next3' into timers/core",
            "ext3: Don't check quota format when there are no quota files",
        ]
        ranked = sorted(subjects, key=lambda s: commit_text_match_rank("ext3", s))
        self.assertEqual(
            ranked[:2],
            [
                "Remove long-stale ext3 defconfig option",
                "ext3: Don't check quota format when there are no quota files",
            ],
        )
        self.assertEqual(ranked[2], "Use CONFIG_EXT4_FS instead of CONFIG_EXT3_FS in all of the defconfigs")
        self.assertTrue(all(any(w in s for w in ("zext32", "sext32", "context3", "next3")) for s in ranked[3:]))
        # Explicit substring search still matches rank 0 for its own token
        self.assertEqual(commit_text_match_rank("zext32", subjects[0]), 0)

        sha = "a" * 40
        items = [{"commit_hash": sha, "files_count": 0}]
        with patch.object(GitService, "run_git", return_value=(f"\x1e{sha}\nkernel/bpf/scev.c\n", "", 0)):
            GitService.fill_missing_files_counts(items)
        self.assertEqual(items[0]["files_count"], 1)


class TestBackportFoldSQL(unittest.TestCase):
    """Text search folds stable backports into the mainline row in SQL (`list_network_commits(collapse_backports=True)`),
    over the ingest-time `m_commit.subject_key` / `backport` columns, at any offset."""

    MAIN, BP1, BP2 = 5, 700, 800  # one change: mainline 5 and two stable backports
    ONLY1, ONLY2 = 900, 950       # a change only stable backports carry (its mainline is not indexed)

    @staticmethod
    def _rows():
        from parser.git_ast.git_commit_parser import commit_fold_columns

        def row(cid, subject, message=""):
            key, bp = commit_fold_columns(subject, message)
            return (cid, 1, cid.to_bytes(20, "big"), 1, cid, 1, cid, subject, message, key, bp)

        rows = [row(i, f"ext2: filler {i}") for i in range(1, 651) if i not in (5, 10, 20)]
        rows += [
            row(5, "ext2: drain in-flight DIO"),
            row(700, "ext2:  Drain in-flight DIO", f"commit {'5' * 40} upstream."),
            row(800, "ext2: drain in-flight DIO", f"[ Upstream commit {'5' * 40} ]"),
            # distinct mainline commits sharing a generic subject: never folded
            row(10, "ext2: fix typo"), row(20, "ext2: fix typo"),
            row(900, "ext2: stable only", "(cherry picked from commit abcdef1)"),
            row(950, "ext2: stable only", "commit abcdef1 upstream."),
        ]
        return rows

    def _db(self, kind):
        from core.DBLayout import m_commit, m_commit_file, m_maintainer_person
        from tests.db_fixtures import make_db

        return make_db(kind, tables=[m_commit, m_maintainer_person, m_commit_file], rows={
            "m_maintainer_person": (["person_id", "name", "email"], [(1, "Ann", "ann@x.org")]),
            "m_commit": ([c for c, _ in m_commit.init_columns], self._rows()),
        })

    def _walk(self, db, limit, collapse=True):
        out, offset = [], 0
        while True:
            page = db.list_network_commits(1, text="ext2", limit=limit + 1, offset=offset, collapse_backports=collapse)
            out.extend(page[:limit])
            if len(page) <= limit:
                return out
            offset += limit

    def test_fold_is_exact_at_every_offset(self) -> None:
        for kind in ("mock", "sqlite"):
            with self.subTest(kind=kind), self._db(kind).reader() as db:
                every = self._walk(db, 50, collapse=False)
                self.assertEqual(len(every), 650 - 3 + 7, "backports=include lists every copy")
                self.assertTrue(all("backport_count" not in r for r in every))
                hidden = {self.BP1, self.BP2, self.ONLY2}
                expected = [r["commit_id"] for r in every if r["commit_id"] not in hidden]
                for limit in (50, 37, 200):
                    folded = self._walk(db, limit)
                    self.assertEqual([r["commit_id"] for r in folded], expected, f"limit {limit}")
                by_id = {r["commit_id"]: r for r in self._walk(db, 50)}
                # The mainline row sits past offset 500 and still carries its backports (newest first)
                self.assertGreater(expected.index(self.MAIN), 500)
                self.assertEqual(by_id[self.MAIN]["backport_count"], 2)
                self.assertEqual(by_id[self.MAIN]["backport_hashes"],
                                 [self.BP2.to_bytes(20, "big").hex(), self.BP1.to_bytes(20, "big").hex()])
                self.assertEqual(by_id[self.ONLY1]["backport_count"], 1, "no mainline: the oldest backport stands in")
                self.assertNotIn("backport_count", by_id[10])
                self.assertNotIn("backport_count", by_id[20])
                self.assertNotIn("subject_key", by_id[10])
                deep = db.list_network_commits(1, text="ext2", limit=5, offset=expected.index(self.MAIN) - 2,
                                               collapse_backports=True)
                self.assertEqual([r["commit_id"] for r in deep], expected[expected.index(self.MAIN) - 2:][:5])

    def test_router_pages_the_folded_listing(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.routers import history

        calls = []

        def fake(ver, *, offset=None, limit=50, text="", **kwargs):
            calls.append((ver, offset, limit, text))
            return {
                "version": ver,
                "has_more": True,
                "commits": [{"commit_hash": f"{i:040x}", "subject": "s"} for i in range(limit)],
            }

        app = FastAPI()
        app.include_router(history.router)
        with patch("api.routers.v1.run_commit_query", side_effect=fake):
            body = TestClient(app).get("/commits?q=ext2&limit=20&offset=740").json()
        self.assertEqual(calls, [("", 740, 20, "ext2")])
        self.assertEqual((len(body["commits"]), body["truncated"], body["offset"]), (20, True, 740))


class TestPunctuatedSearchAndIncludeBody(unittest.TestCase):
    """Punctuated commit search queries, include_body=True, and merge commit merged_commits."""

    def test_punctuated_queries_and_include_body_in_db(self) -> None:
        from core.DBLayout import (
            m_commit,
            m_commit_file,
            m_commit_parent,
            m_git_network,
            m_maintainer_person,
            m_repository,
        )
        from tests.db_fixtures import make_db, patch_reader
        from webapp.backend.services.git_service import GitService

        long_body = "Merge tag 'vfs-7.4-rc1.sync_close' of git://git.kernel.org/pub/scm/linux/kernel/git/vfs/vfs\n\n" + ("Detail line.\n" * 300)
        for kind in ("mock", "sqlite"):
            with self.subTest(kind=kind):
                db = make_db(kind, tables=[m_commit, m_commit_file, m_commit_parent, m_maintainer_person, m_git_network, m_repository])
                db.insert_rows("m_git_network", ["network_id", "project_id", "name", "root_commit_hash"], [(1, 1, "linux", b"\x01" * 20)])
                db.insert_rows("m_repository", ["repo_id", "network_id", "name", "git_url", "default_branch"], [(1, 1, "linux", "", "master")])
                db.insert_rows("m_maintainer_person", ["person_id", "name", "email"], [(1, "Linus Torvalds", "torvalds@linux-foundation.org")])
                db.insert_rows(
                    "m_commit",
                    ["commit_id", "network_id", "commit_hash", "author_id", "author_date", "committer_id", "committer_date", "subject", "message", "subject_key", "backport"],
                    [(1, 1, b"\xaa" * 20, 1, 1700000000, 1, 1700000000, "Merge tag 'vfs-7.4-rc1.sync_close' of git://...", long_body, b"\x00" * 8, 0)],
                )
                svc = GitService()
                with patch_reader(db):
                    for q in ("vfs-7.4-rc1.sync_close", "foo\"bar", "a:b/c", "OR AND NOT", "a*b^c", "(unbalanced", "%_\\", "-dash"):
                        res = svc.get_commits(query=q, collapse_backports=True)
                        self.assertIn("commits", res)
                    hit = svc.get_commits(query="vfs-7.4-rc1.sync_close", include_body=True)
                    self.assertEqual(len(hit["commits"]), 1)
                    c = hit["commits"][0]
                    self.assertTrue(c.get("body_truncated"))
                    self.assertLessEqual(len(c["body"].encode("utf-8")), 2048)
                    self.assertNotIn("body", svc.get_commits(query="vfs-7.4-rc1.sync_close")["commits"][0])

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_structured_include_body_and_merged_commits(self) -> None:
        from webapp.backend.services.git_service import GitService

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                **os.environ,
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_AUTHOR_NAME": "Dev",
                "GIT_AUTHOR_EMAIL": "dev@kernel.org",
                "GIT_COMMITTER_NAME": "Dev",
                "GIT_COMMITTER_EMAIL": "dev@kernel.org",
            }
            def git(*args: str, date: str = "2024-01-01T00:00:00Z") -> str:
                r = subprocess.run(
                    ["git", "-C", str(repo), *args],
                    env={**env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return r.stdout.strip()

            git("init", "-b", "main")
            (repo / "a.c").write_text("int a = 1;\n")
            git("add", "a.c")
            git("commit", "-m", "base commit\n\nBase body.")
            git("checkout", "-b", "feat")
            (repo / "b.c").write_text("int b = 2;\n")
            git("add", "b.c")
            git("commit", "-m", "feat: add b\n\nFirst paragraph rationale.\n\nSigned-off-by: Dev <dev@kernel.org>", date="2024-01-02T00:00:00Z")
            feat_sha = git("rev-parse", "HEAD")
            git("checkout", "main")
            (repo / "c.c").write_text("int c = 3;\n")
            git("add", "c.c")
            git("commit", "-m", "main: advance", date="2024-01-03T00:00:00Z")
            git("merge", "--no-ff", "feat", "-m", "Merge tag 'vfs-7.4-rc1.sync_close' of git://example.org/vfs\n\nMerge rationale.", date="2024-01-04T00:00:00Z")
            merge_sha = git("rev-parse", "HEAD")

            svc = GitService()
            with patch("webapp.backend.services.commit_query.get_repo_dir", return_value=repo), \
                 patch("webapp.backend.services.git_service.get_repo_dir", return_value=repo), \
                 patch("webapp.backend.services.commit_facts.commit_ids", return_value={}):
                q_res = cq.query_commits("main", text="vfs-7.4-rc1.sync_close", include_body=True)
                self.assertEqual(len(q_res["commits"]), 1)
                self.assertIn("Merge rationale.", q_res["commits"][0]["body"])

                mc = svc.get_merged_commits(merge_sha)
                self.assertTrue(mc["is_merge"])
                self.assertEqual(mc["total"], 1)
                self.assertEqual(mc["commits"][0]["commit_hash"], feat_sha)
                self.assertEqual(mc["commits"][0]["summary"], "First paragraph rationale.")
                self.assertNotIn("body", mc["commits"][0])
                self.assertFalse(mc["commits"][0]["is_merge"])

                mc_body = svc.get_merged_commits(merge_sha, include_body=True)
                self.assertEqual(mc_body["body_max_bytes"], 2048)
                self.assertEqual(mc_body["body_max_total_bytes"], 49152)
                self.assertIn("First paragraph rationale.", mc_body["commits"][0]["body"])
                self.assertIn("Signed-off-by: Dev <dev@kernel.org>", mc_body["commits"][0]["body"])

                # Large commit bodies on merged_commits respect both 2 KiB per-commit cap and 48 KiB cumulative cap
                git("checkout", "-b", "bigfeat", "main^")
                for idx in range(30):
                    (repo / f"big_{idx}.c").write_text(f"int x{idx} = {idx};\n")
                    git("add", f"big_{idx}.c")
                    git("commit", "-m", f"bigfeat: commit {idx}\n\n" + ("X" * 3000), date=f"2024-01-05T00:{idx:02d}:00Z")
                git("checkout", "main")
                git("merge", "--no-ff", "bigfeat", "-m", "Merge bigfeat", date="2024-01-06T00:00:00Z")
                big_merge = git("rev-parse", "HEAD")

                mc_capped = svc.get_merged_commits(big_merge, limit=50, include_body=True)
                self.assertTrue(mc_capped["truncated"])
                self.assertTrue(mc_capped["bodies_truncated"])
                self.assertLessEqual(mc_capped["body_total_bytes"], 49152)
                for item in mc_capped["commits"]:
                    if "body" in item:
                        self.assertLessEqual(len(item["body"].encode("utf-8")), 2048)

                non_merge = svc.get_merged_commits(feat_sha)
                self.assertFalse(non_merge["is_merge"])
                self.assertEqual(non_merge["commits"], [])


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class TestVersionlessTipAndMultiWordSearch(unittest.TestCase):
    """Multi-word subject+body `git log` queries, freshest `-rc`/`origin` tips, and 730d fallback."""

    def test_split_terms_and_multiword_args_and_ranking(self) -> None:
        self.assertEqual(cq.split_query_terms("  fallocate   cluster  "), ["fallocate", "cluster"])
        self.assertEqual(cq.split_query_terms('"fallocate cluster"'), ["fallocate cluster"])
        args = cq.build_log_args(start=["a" * 40], paths=[], text="fallocate cluster", limit=25, include_body=True)
        self.assertIn("--grep=fallocate", args)
        self.assertIn("--grep=cluster", args)
        self.assertIn("--all-match", args)
        self.assertEqual(cq.commit_text_match_rank("fallocate cluster", "fat: allocate cluster in fallocate"), 0)
        self.assertEqual(cq.commit_text_match_rank("fallocate cluster", "fat: preallocate", ""), 2)

    def test_versionless_rc_tip_body_search_and_old_fallback(self) -> None:
        from webapp.backend.services import release_service as rs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "local"
            env = {
                **os.environ,
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_AUTHOR_NAME": "Matheus Alves de Almeida",
                "GIT_AUTHOR_EMAIL": "matheus@example.org",
                "GIT_COMMITTER_NAME": "Linus Torvalds",
                "GIT_COMMITTER_EMAIL": "torvalds@example.org",
            }

            def git(cwd: Path, *args: str, date: str = "2026-11-02T10:00:00Z") -> str:
                r = subprocess.run(
                    ["git", "-C", str(cwd), *args],
                    env={**env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return r.stdout.strip()

            subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(origin)], check=True, env=env)
            git(root, "clone", "-q", str(origin), str(repo))
            git(repo, "checkout", "-q", "-b", "master")

            # Old commit outside 40-day window
            (repo / "fs/fat").mkdir(parents=True, exist_ok=True)
            (repo / "fs/fat/file.c").write_text("int old = 1;\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "fat: legacy FALLOC_FL_KEEP_SIZE tweak\n\nLegacy detail.", date="2024-01-01T10:00:00Z")
            git(repo, "tag", "v7.3")

            # v7.4-rc1 on local master
            (repo / "fs/fat/file.c").write_text("int rc1 = 1;\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "fat: allocate multiple clusters in fallocate\n\nSpeedup 265.4x in test.", date="2026-10-12T10:00:00Z")
            git(repo, "tag", "v7.4-rc1")
            git(repo, "push", "-q", "origin", "master", "v7.3", "v7.4-rc1")

            # Newer commits on origin/master + v7.4-rc2 while local master stays behind at v7.4-rc1
            (repo / "fs/fat/file.c").write_text("int rc2 = 1;\n")
            git(repo, "add", "-A")
            git(
                repo,
                "commit",
                "-q",
                "-m",
                "fat: preallocate space before expanding in fat_cont_expand()\n\n"
                "Move preallocation helper used by fat_fallocate(FALLOC_FL_KEEP_SIZE).\n"
                "Preallocate cluster space and measure 162.15x.",
                date="2026-11-02T10:00:00Z",
            )
            rc2_sha = git(repo, "rev-parse", "HEAD")
            git(repo, "tag", "v7.4-rc2")
            git(repo, "push", "-q", "origin", "master", "v7.4-rc2")
            git(repo, "reset", "--hard", "v7.4-rc1")

            # Also verify a fetched -rc tag ahead of origin/master is reached when local+origin are behind
            with (
                patch.object(cq, "get_repo_dir", lambda: repo),
                patch.object(rs, "get_repo_dir", lambda: repo),
                patch("webapp.backend.services.commit_facts.commit_ids", return_value={}),
                patch("webapp.backend.config.get_active_repository", lambda: {"name": "linux", "default_branch": "master"}),
            ):
                rs._TAGS_CACHE.clear()
                rs._LATEST_CACHE.clear()
                self.assertEqual(rs.latest_branch(), "origin/master")

                # Multi-word subject+body query matches rc2 commit when version is omitted
                res_multi = cq.query_commits("", text="fallocate cluster", include_body=True)
                self.assertIn(rc2_sha, [c["commit_hash"] for c in res_multi["commits"]])

                # Body-only numeric token matches rc1 commit
                res_num = cq.query_commits("", text="265.4", include_body=True)
                self.assertEqual(len(res_num["commits"]), 1)
                self.assertIn("265.4x", res_num["commits"][0]["body"])

                # Body-only symbol matches rc2 commit
                res_sym = cq.query_commits("", text="FALLOC_FL_KEEP_SIZE", include_body=True)
                self.assertEqual(res_sym["commits"][0]["commit_hash"], rc2_sha)

                # Non-path filter with 0 hits in narrow window falls back to full history
                with patch.object(cq, "DEFAULT_PATH_WINDOW_DAYS", 40):
                    res_old = cq.query_commits("", text="legacy", include_body=False)
                    self.assertEqual(len(res_old["commits"]), 1)
                    self.assertNotIn("window_applied", res_old)

    def test_diff_filter_merges_and_sort_by_lines_removed(self) -> None:
        from webapp.backend.services import release_service as rs

        # Invalid diff_filter or unbounded stats sort raises 400
        with self.assertRaises(HTTPException):
            cq.clean_diff_filter("Z")
        with self.assertRaises(HTTPException):
            cq.query_commits("v1.1", sort="lines_removed")
        with self.assertRaises(HTTPException):
            cq.query_commits("v1.1", min_lines_removed=10)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            env = {
                **os.environ,
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_COMMITTER_NAME": "C",
                "GIT_COMMITTER_EMAIL": "c@x.org",
            }

            def git(*args: str, date: str = "2025-01-01T10:00:00Z") -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                    env={**env, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date},
                ).stdout.strip()

            subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True, env=env)
            git("config", "user.name", "Ann")
            git("config", "user.email", "ann@x.org")
            (repo / "small.c").write_text("line1\nline2\n")
            (repo / "big.c").write_text("".join(f"line {i}\n" for i in range(40)))
            (repo / "keep.c").write_text("keep\n")
            git("add", "-A")
            git("commit", "-q", "-m", "init", date="2025-01-01T10:00:00Z")
            git("tag", "v1.0")

            # Branch with two non-merge deletion commits, merged into master
            git("checkout", "-q", "-b", "feat")
            (repo / "small.c").unlink()
            git("add", "-A")
            git("commit", "-q", "-m", "drop small", date="2025-01-02T10:00:00Z")
            small_sha = git("rev-parse", "HEAD")

            (repo / "big.c").unlink()
            git("add", "-A")
            git("commit", "-q", "-m", "drop big", date="2025-01-03T10:00:00Z")
            big_sha = git("rev-parse", "HEAD")

            git("checkout", "-q", "master")
            (repo / "keep.c").write_text("keep updated\n")
            git("add", "-A")
            git("commit", "-q", "-m", "modify keep", date="2025-01-04T10:00:00Z")
            git("merge", "--no-ff", "feat", "-m", "Merge branch 'feat'", date="2025-01-05T10:00:00Z")
            git("tag", "v1.1")

            with patch.object(cq, "get_repo_dir", lambda: repo), \
                    patch.object(rs, "get_repo_dir", lambda: repo), \
                    patch("webapp.backend.services.commit_facts.commit_ids", return_value={}):
                rs._TAGS_CACHE.clear()

                # diff_filter=D + merges=exclude excludes merge and modify commits
                d_only = cq.query_commits(
                    "v1.1", release="v1.1", diff_filter="D", merges="exclude", include_stats=True,
                )
                self.assertEqual([c["commit_hash"] for c in d_only["commits"]], [big_sha, small_sha])
                self.assertTrue(all(not c["is_merge"] for c in d_only["commits"]))
                self.assertEqual(d_only["commits"][0]["deleted_files"], ["big.c"])
                self.assertEqual(d_only["commits"][0]["lines_removed"], 40)

                # sort=lines_removed with min_lines_removed filters out small deletion
                sorted_rem = cq.query_commits(
                    "v1.1", range_="v1.0..v1.1", diff_filter="D", merges="none",
                    sort="lines_removed", min_lines_removed=10,
                )
                self.assertEqual([c["commit_hash"] for c in sorted_rem["commits"]], [big_sha])
                self.assertEqual(sorted_rem["total"], 1)


if __name__ == "__main__":
    unittest.main()
