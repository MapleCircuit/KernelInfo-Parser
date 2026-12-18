"""tests/test_commit_merges.py - Stored merge lines (m_commit_merge): writer, ingest step and read intents.

`core/commit_merges.py` (store / coverage), `pipeline/git_ingest.py` `_record_merge_line()` on a temporary git
repository, and the `ReadIntents` merge-line and pull-request mail reads on `SQLiteDB(":memory:")` and `MockDB`.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import DBLayout as D
from core import commit_merges as cm
from parser.git_ast.git_commit_parser import commit_fold_columns
from tests.db_fixtures import make_db

ENV = {**os.environ, "GIT_AUTHOR_NAME": "Ann", "GIT_AUTHOR_EMAIL": "ann@x.org", "GIT_COMMITTER_NAME": "Ann",
       "GIT_COMMITTER_EMAIL": "ann@x.org", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
TABLES = [D.m_maintainer_person, D.m_commit, D.m_commit_parent, D.m_repository, D.m_git_ref, D.m_commit_email,
          D.m_commit_merge]
COMMIT_COLUMNS = [c[0] for c in D.m_commit.init_columns]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=ENV).stdout


def build_repo(repo: Path) -> dict[str, str]:
    """master: root (v1.0) - direct - Merge sub (sub: s1, nested merge of subsub) - octopus (o1, o2) - Merge late (v1.1)."""
    git(repo, "init", "-q", "-b", "master")
    n = [0]

    def commit(msg: str) -> str:
        n[0] += 1
        (repo / f"f{n[0]}").write_text(msg)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", msg)
        return git(repo, "rev-parse", "HEAD").strip()

    names: dict[str, str] = {"root": commit("root")}
    git(repo, "tag", "v1.0")
    git(repo, "checkout", "-q", "-b", "sub")
    names["s1"] = commit("s1")
    git(repo, "checkout", "-q", "-b", "subsub")
    names["ss1"] = commit("ss1")
    git(repo, "checkout", "-q", "sub")
    git(repo, "merge", "-q", "--no-ff", "-m", "nested", "subsub")
    names["nested"] = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "master")
    names["direct"] = commit("direct")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge sub", "sub")
    names["merge_sub"] = git(repo, "rev-parse", "HEAD").strip()
    for b in ("o1", "o2"):
        git(repo, "checkout", "-q", "-b", b, "v1.0")
        names[b] = commit(b)
    git(repo, "checkout", "-q", "master")
    git(repo, "merge", "-q", "--no-ff", "-m", "octopus", "o1", "o2")
    names["octopus"] = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "tag", "v1.1-rc1")
    git(repo, "checkout", "-q", "-b", "late")
    names["late1"] = commit("late1")
    git(repo, "checkout", "-q", "master")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge late", "late")
    names["merge_late"] = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "tag", "v1.1")
    return names


def fill_db(db, repo: Path) -> dict[str, int]:
    """m_commit / m_commit_parent of every commit (oldest first ids), the repository and its refs."""
    db.insert_rows("m_maintainer_person", ["person_id", "name", "email"], [(1, "Ann", "ann@x.org")])
    db.insert_rows("m_repository", ["repo_id", "network_id", "name", "git_url", "default_branch"],
                   [(1, 1, "linux", "", "master")])
    out = git(repo, "log", "--all", "--topo-order", "--reverse", "--format=%H%x1f%P%x1f%at%x1f%ct%x1f%s")
    ids: dict[str, int] = {}
    parent_rows = []
    for i, line in enumerate(out.splitlines()):
        sha, parents, at, ct, subject = line.split("\x1f")
        ids[sha] = i + 1
        db.insert_rows("m_commit", COMMIT_COLUMNS, [(i + 1, 1, bytes.fromhex(sha), 1, int(at), 1, int(ct), subject,
                                                     subject, *commit_fold_columns(subject, subject))])
        parent_rows += [(i + 1, ids[p], idx) for idx, p in enumerate(parents.split())]
    db.insert_rows("m_commit_parent", ["commit_id", "parent_commit_id", "parent_idx"], parent_rows)
    for ref_id, tag in enumerate(("v1.0", "v1.1-rc1", "v1.1"), start=1):
        sha = git(repo, "rev-parse", f"{tag}^{{commit}}").strip()
        db.insert_rows("m_git_ref", ["ref_id", "repo_id", "ref_type", "ref_name", "commit_id"], [(ref_id, 1, 1, tag, ids[sha])])
    return ids


def record(db, repo: Path, ref: str, whole_history=None) -> int:
    from pipeline import git_ingest

    @contextlib.contextmanager
    def _db():
        yield db

    head = git(repo, "rev-parse", f"{ref}^{{commit}}").strip()
    head_id = db.select_value("m_commit", "commit_id", {"commit_hash": bytes.fromhex(head)})
    with mock.patch.object(git_ingest.G, "DB", _db), \
            mock.patch.object(git_ingest.gp, "commit_ids_by_hash", {}, create=True):
        return git_ingest._record_merge_line(ref, 1, 1, str(repo), head, head_id, whole_history)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class TestMergeLines(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.tmp.name)
        cls.names = build_repo(cls.repo)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self.db = make_db("sqlite", tables=TABLES)
        self.ids = fill_db(self.db, self.repo)

    def id_of(self, name: str) -> int:
        return self.ids[self.names[name]]

    def stored(self, db=None) -> dict[int, int]:
        return {int(c): int(m) for c, m in (db or self.db).select_rows("m_commit_merge", ["commit_id", "merge_commit_id"],
                                                                      {"chain": 1}, as_dict=False)}

    def expected_members(self, name: str) -> set[int]:
        sha = self.names[name]
        return {self.ids[h] for h in git(self.repo, "rev-list", f"{sha}^1..{sha}").split()} - {self.ids[sha]}

    # ---- ingest step ------------------------------------------------------------------------------------------
    def test_record_whole_line_then_skip_covered(self) -> None:
        n = record(self.db, self.repo, "v1.1")
        self.assertEqual(n, len(self.ids))
        rows = self.stored()
        self.assertEqual(set(rows), set(self.ids.values()))
        for merge in ("merge_sub", "octopus", "merge_late"):
            self.assertEqual({c for c, m in rows.items() if m == self.id_of(merge) and c != m}, self.expected_members(merge))
        self.assertEqual(rows[self.id_of("ss1")], self.id_of("merge_sub"))       # nested sub-merge members
        self.assertEqual(rows[self.id_of("direct")], self.id_of("direct"))
        self.assertEqual(record(self.db, self.repo, "v1.1"), 0)                    # head covered: nothing to do
        self.assertEqual(record(self.db, self.repo, "v1.0"), 0)                    # on the stored line

    def test_incremental_excludes_covered_heads(self) -> None:
        self.assertGreater(record(self.db, self.repo, "v1.1-rc1"), 0)
        self.assertEqual(set(cm.covered_heads(self.db, 1)), {self.names["octopus"], self.names["root"]})
        with mock.patch("pipeline.git_ingest.rev_list_parents", wraps=__import__(
                "parser.git_ast.merge_lines", fromlist=["x"]).rev_list_parents) as spy:
            n = record(self.db, self.repo, "v1.1")
        self.assertEqual(n, 2)                                                       # late1 and merge_late only
        self.assertIn(self.names["octopus"], list(spy.call_args.args[2]))
        rows = self.stored()
        self.assertEqual(rows[self.id_of("late1")], self.id_of("merge_late"))
        self.assertEqual(set(rows), set(self.ids.values()))

    def test_whole_history_reuse(self) -> None:
        out = git(self.repo, "log", "--format=%H %P", "v1.1")
        commits = [SimpleNamespace(commit_hash=line.split()[0], parents=line.split()[1:]) for line in out.splitlines()]
        with mock.patch("pipeline.git_ingest.rev_list_parents", side_effect=AssertionError("no rev-list")):
            self.assertEqual(record(self.db, self.repo, "v1.1", whole_history=commits), len(self.ids))
        ref = make_db("sqlite", tables=TABLES)
        fill_db(ref, self.repo)
        record(ref, self.repo, "v1.1")
        self.assertEqual(self.stored(), self.stored(ref))

    def test_non_mainline_refs_are_skipped(self) -> None:
        git(self.repo, "branch", "-f", "topic", "v1.1")
        try:
            self.assertEqual(record(self.db, self.repo, "topic"), 0)
        finally:
            git(self.repo, "branch", "-D", "topic")
        self.assertEqual(self.db.count_rows("m_commit_merge"), 0)

    def test_missing_commit_rows_store_nothing(self) -> None:
        self.db.delete_rows("m_commit_parent", {"commit_id": self.id_of("o1")})
        self.db.delete_rows("m_commit", {"commit_id": self.id_of("o1")})
        self.assertEqual(record(self.db, self.repo, "v1.1"), 0)
        self.assertEqual(self.db.count_rows("m_commit_merge"), 0)

    def test_failure_is_best_effort(self) -> None:
        with mock.patch("pipeline.git_ingest.rev_list_parents", side_effect=RuntimeError("boom")), \
                mock.patch("pipeline.git_ingest.logger") as log:
            self.assertEqual(record(self.db, self.repo, "v1.1"), 0)
        self.assertIn("boom", log.warning.call_args.args[0])
        self.assertEqual(self.db.count_rows("m_commit_merge"), 0)

    def test_missing_table_is_skipped(self) -> None:
        db = make_db("sqlite", tables=[t for t in TABLES if t is not D.m_commit_merge])
        fill_db(db, self.repo)
        with mock.patch("pipeline.git_ingest.rev_list_parents", side_effect=AssertionError("no rev-list")):
            self.assertEqual(record(db, self.repo, "v1.1"), 0)
        self.assertEqual(cm.covered_heads(db, 1), {})
        self.assertFalse(cm.line_covered(db, 1))

    # ---- writer -----------------------------------------------------------------------------------------------
    def test_store_is_idempotent_and_resumable(self) -> None:
        from parser.git_ast import merge_lines as ml
        parents = ml.rev_list_parents(str(self.repo), self.names["merge_late"])
        rows = {self.ids[c]: self.ids[m] for c, m in ml.first_parent_merges(parents, self.names["merge_late"]).items()}
        real = self.db.insert_rows
        calls = [0]

        def flaky(*a, **kw):
            calls[0] += 1
            if calls[0] == 3:
                raise RuntimeError("connection lost")
            return real(*a, **kw)

        with mock.patch.object(self.db, "insert_rows", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                cm.store_merge_line(self.db, rows, chunk=3)
        partial = self.stored()
        self.assertEqual(len(partial), 6)
        # A self row present means the merge's members are all present
        for merge in {m for c, m in partial.items() if c == m}:
            self.assertTrue({c for c, m in rows.items() if m == merge} <= set(partial))
        self.assertFalse(cm.line_covered(self.db, self.id_of("merge_late")))
        self.assertEqual(cm.store_merge_line(self.db, rows, chunk=3), len(rows))
        self.assertEqual(cm.store_merge_line(self.db, rows), len(rows))
        self.assertEqual(self.stored(), rows)
        self.assertTrue(cm.line_covered(self.db, self.id_of("merge_late")))

    # ---- read intents -----------------------------------------------------------------------------------------
    def _intents(self, kind: str) -> None:
        db = self.db
        if kind == "mock":
            db = make_db("mock")
            fill_db(db, self.repo)
        record(db, self.repo, "v1.1")
        msub, octo = self.id_of("merge_sub"), self.id_of("octopus")
        db.insert_rows("m_commit_email", ["commit_id", "message_id", "thread_id", "relation_type", "match_tier"], [
            (msub, "pull@x", 77, 4, 6),
            (self.id_of("s1"), "pull@x", 77, 4, 6),        # propagated to a member
            (msub, "bot@x", 77, 5, 7),
            (self.id_of("s1"), "patch@x", 78, 1, 1),
            (octo, "pull2@x", 79, 4, 6),
        ])
        with db.reader() as r:
            res = r.merge_members(msub, limit=2)
            self.assertTrue(res["covered"])
            self.assertEqual(res["total"], len(self.expected_members("merge_sub")))
            self.assertEqual(len(res["rows"]), 2)
            full = r.merge_members(msub, limit=100)["rows"]
            self.assertEqual({x["commit_id"] for x in full}, self.expected_members("merge_sub"))
            self.assertEqual([(x["committer_date"], x["commit_hash"]) for x in full],
                             sorted(((x["committer_date"], x["commit_hash"]) for x in full), key=lambda t: (-t[0], t[1])))
            self.assertEqual(full[:2], res["rows"])
            self.assertEqual(r.merge_members(msub, limit=100, offset=2)["rows"], full[2:])
            nested = next(x for x in full if x["commit_id"] == self.id_of("nested"))
            self.assertTrue(nested["is_merge"])
            self.assertIsInstance(nested["commit_hash"], bytes)
            self.assertEqual(nested["author_name"], "Ann")
            self.assertEqual(set(nested), {"commit_id", "commit_hash", "subject", "author_name", "author_email",
                                           "author_date", "committer_date", "is_merge"})
            nm = r.merge_members(msub, no_merges=True)
            self.assertEqual(nm["total"], res["total"] - 1)
            self.assertNotIn(self.id_of("nested"), {x["commit_id"] for x in nm["rows"]})
            self.assertEqual(r.merge_members(self.id_of("nested")), {"covered": False, "total": 0, "rows": []})
            self.assertEqual(r.merge_members(msub, chain=2)["covered"], False)

            by = r.merges_for_commits([self.id_of("ss1"), self.id_of("direct"), msub, 9999])
            self.assertEqual(set(by), {self.id_of("ss1"), self.id_of("direct"), msub})
            self.assertEqual(by[self.id_of("ss1")]["merge_commit_id"], msub)
            self.assertFalse(by[self.id_of("ss1")]["direct"])
            self.assertEqual(by[self.id_of("ss1")]["merge_hash"], bytes.fromhex(self.names["merge_sub"]))
            self.assertEqual(by[self.id_of("ss1")]["subject"], "Merge sub")
            self.assertTrue(by[self.id_of("direct")]["direct"])
            self.assertTrue(by[msub]["direct"])

            self.assertEqual(r.merge_member_counts([msub, octo, self.id_of("direct"), self.id_of("nested")]),
                             {msub: res["total"], octo: 2, self.id_of("direct"): 0})
            self.assertEqual(r.merge_commits_among([msub, octo, self.id_of("s1"), self.id_of("nested")]),
                             {msub, octo, self.id_of("nested")})

            mails = r.pull_mails_for_merges([msub, octo, self.id_of("direct")])
            self.assertEqual(set(mails), {msub, octo})
            self.assertEqual([m["message_id"] for m in mails[msub]], ["pull@x", "bot@x"])
            self.assertEqual(mails[octo][0], {"message_id": "pull2@x", "thread_id": 79, "relation_type": 4, "match_tier": 6})

            pm = r.pull_merges_for_mail(1, message_id="pull@x")
            self.assertEqual([(x["commit_id"], x["covered"]) for x in pm], [(msub, True)])
            self.assertEqual(pm[0]["commit_hash"], bytes.fromhex(self.names["merge_sub"]))
            self.assertEqual([x["commit_id"] for x in r.pull_merges_for_mail(1, thread_id=77)], [msub])
            self.assertEqual(r.pull_merges_for_mail(1), [])
            self.assertEqual(r.pull_merges_for_mail(2, message_id="pull@x"), [])

            links = r.mail_commit_links(1, message_id="pull@x", thread_id=77)
            self.assertEqual(sorted((x["commit_id"], x["relation_type"]) for x in links),
                             sorted([(msub, 4), (self.id_of("s1"), 4), (msub, 5)]))
            self.assertEqual([x["commit_id"] for x in r.mail_commit_links(1, thread_id=78, relation_types=(1,))],
                             [self.id_of("s1")])
            self.assertEqual(r.mail_commit_links(1, thread_id=78, relation_types=(4, 5)), [])
            self.assertEqual(r.mail_commit_links(1), [])
            self.assertEqual(set(links[0]), {"commit_id", "message_id", "thread_id", "relation_type", "match_tier",
                                             "patch_version", "patch_idx", "patch_total", "commit_hash", "subject"})

    def test_intents_sqlite(self) -> None:
        self._intents("sqlite")

    def test_intents_mock(self) -> None:
        self._intents("mock")


class TestIntentsWithoutTable(unittest.TestCase):
    def test_empty_when_table_missing(self) -> None:
        db = make_db("sqlite", tables=[D.m_maintainer_person, D.m_commit])
        with db.reader() as r:
            self.assertEqual(r.merge_members(1), {"covered": False, "total": 0, "rows": []})
            self.assertEqual(r.merges_for_commits([1, 2]), {})
            self.assertEqual(r.merge_member_counts([1]), {})
            self.assertEqual(r.merge_commits_among([1]), set())
            self.assertEqual(r.pull_mails_for_merges([1]), {})
            self.assertEqual(r.pull_merges_for_mail(1, message_id="x@y"), [])
            self.assertEqual(r.mail_commit_links(1, message_id="x@y"), [])
            self.assertEqual(r.merges_for_commits([]), {})


if __name__ == "__main__":
    unittest.main()
