"""tests/test_merge_lines.py - First-parent merge lines (parser/git_ast/merge_lines.py).

Pure cases on hand-made parent maps, and a temporary git repository (nested merges, an octopus merge, a
fast-forward) checked against git itself: the members of each line merge M are `git rev-list M^1..M` minus M.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parser.git_ast import merge_lines as ml

ENV = {**os.environ, "GIT_AUTHOR_NAME": "Ann", "GIT_AUTHOR_EMAIL": "ann@x.org", "GIT_COMMITTER_NAME": "Ann",
       "GIT_COMMITTER_EMAIL": "ann@x.org", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=ENV).stdout


class TestPure(unittest.TestCase):
    # a - b - M1 - c - M2 (head); M1 merges x1 <- x2 (x2 merges y), M2 merges z, z's parent is x1 (claimed by M1)
    PARENTS = {
        "a": [],
        "b": ["a"],
        "x1": ["a"],
        "y": ["a"],
        "x2": ["x1", "y"],
        "M1": ["b", "x2"],
        "c": ["M1"],
        "z": ["x1"],
        "M2": ["c", "z"],
    }

    def test_line_and_members(self) -> None:
        out = ml.first_parent_merges(self.PARENTS, "M2")
        self.assertEqual(ml.first_parent_line(self.PARENTS, "M2"), ["M2", "c", "M1", "b", "a"])
        for line_commit in ("a", "b", "M1", "c", "M2"):
            self.assertEqual(out[line_commit], line_commit)
        self.assertEqual({k: v for k, v in out.items() if k != v}, {"x2": "M1", "x1": "M1", "y": "M1", "z": "M2"})

    def test_storage_order(self) -> None:
        keys = list(ml.first_parent_merges(self.PARENTS, "M2"))
        self.assertEqual(keys[-1], "M2")
        for merge in ("M1", "M2"):
            members = [k for k, v in ml.first_parent_merges(self.PARENTS, "M2").items() if v == merge and k != merge]
            self.assertTrue(all(keys.index(m) < keys.index(merge) for m in members))
        self.assertLess(keys.index("a"), keys.index("b"))

    def test_excluded_range_gives_the_same_answer(self) -> None:
        full = ml.first_parent_merges(self.PARENTS, "M2")
        # rev-list M2 --not M1: everything reachable from M1 is left out of the map
        reach_m1 = {"a", "b", "x1", "y", "x2", "M1"}
        part = ml.first_parent_merges({k: v for k, v in self.PARENTS.items() if k not in reach_m1}, "M2")
        self.assertEqual(part, {k: v for k, v in full.items() if k not in reach_m1})

    def test_octopus_and_integer_keys(self) -> None:
        parents = {1: [], 2: [1], 3: [1], 4: [1], 5: [2, 3, 4]}
        self.assertEqual(ml.first_parent_merges(parents, 5), {1: 1, 2: 2, 3: 5, 4: 5, 5: 5})

    def test_head_outside_map(self) -> None:
        self.assertEqual(ml.first_parent_merges({"a": []}, "zz"), {})

    def test_parse_rev_list_parents(self) -> None:
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        text = f"{c} {a} {b}\n{b} {a}\n{a}\nwarning: junk\n"
        self.assertEqual(ml.parse_rev_list_parents(text), {c: [a, b], b: [a], a: []})

    def test_chain_for_ref(self) -> None:
        self.assertEqual(ml.chain_for_ref("v3.0"), ml.CHAIN_MAINLINE)
        self.assertEqual(ml.chain_for_ref("v3.1-rc2"), ml.CHAIN_MAINLINE)
        self.assertEqual(ml.chain_for_ref("refs/tags/v2.6.39"), ml.CHAIN_MAINLINE)
        self.assertEqual(ml.chain_for_ref("v3.0.4"), ml.CHAIN_STABLE)
        self.assertEqual(ml.chain_for_ref("v2.6.39.1"), ml.CHAIN_STABLE)
        self.assertEqual(ml.chain_for_ref("next-20240102"), ml.CHAIN_NEXT)
        self.assertEqual(ml.chain_for_ref("master", "master"), ml.CHAIN_MAINLINE)
        self.assertEqual(ml.chain_for_ref("origin/master", "master"), ml.CHAIN_MAINLINE)
        self.assertEqual(ml.chain_for_ref("refs/remotes/origin/master", "master"), ml.CHAIN_MAINLINE)
        self.assertIsNone(ml.chain_for_ref("topic", "master"))
        self.assertIsNone(ml.chain_for_ref("master"))
        self.assertIsNone(ml.chain_for_ref(""))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class TestOnRepository(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        repo = cls.repo = Path(cls.tmp.name)
        git(repo, "init", "-q", "-b", "master")
        n = [0]

        def commit(msg: str) -> str:
            n[0] += 1
            (repo / f"f{n[0]}").write_text(msg)
            git(repo, "add", ".")
            git(repo, "commit", "-q", "-m", msg)
            return git(repo, "rev-parse", "HEAD").strip()

        commit("root")
        git(repo, "tag", "v1.0")
        git(repo, "checkout", "-q", "-b", "sub")
        commit("sub 1")
        git(repo, "checkout", "-q", "-b", "subsub")
        commit("subsub 1")
        git(repo, "checkout", "-q", "sub")
        commit("sub 2")
        git(repo, "merge", "-q", "--no-ff", "-m", "merge subsub into sub", "subsub")
        git(repo, "checkout", "-q", "master")
        commit("direct 1")
        git(repo, "merge", "-q", "--no-ff", "-m", "Merge sub", "sub")
        for b in ("o1", "o2"):
            git(repo, "checkout", "-q", "-b", b, "v1.0")
            commit(f"{b} work")
        git(repo, "checkout", "-q", "master")
        git(repo, "merge", "-q", "--no-ff", "-m", "octopus", "o1", "o2")
        git(repo, "checkout", "-q", "-b", "ff")
        commit("fast-forwarded")
        git(repo, "checkout", "-q", "master")
        git(repo, "merge", "-q", "--ff-only", "ff")
        # sub again (its old commits are already merged), then a second merge
        git(repo, "checkout", "-q", "sub")
        commit("sub 3")
        git(repo, "checkout", "-q", "master")
        git(repo, "merge", "-q", "--no-ff", "-m", "Merge sub again", "sub")
        git(repo, "tag", "v1.1")
        cls.head = git(repo, "rev-parse", "HEAD").strip()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_matches_git(self) -> None:
        parents = ml.rev_list_parents(str(self.repo), self.head)
        out = ml.first_parent_merges(parents, self.head)
        self.assertEqual(set(out), set(git(self.repo, "rev-list", self.head).split()))
        line = git(self.repo, "rev-list", "--first-parent", self.head).split()
        self.assertEqual({c for c, m in out.items() if c == m}, set(line))
        for merge in line:
            if len(parents[merge]) < 2:
                continue
            expected = set(git(self.repo, "rev-list", f"{merge}^1..{merge}").split()) - {merge}
            self.assertEqual({c for c, m in out.items() if m == merge and c != merge}, expected, merge)

    def test_excluding_covered_head(self) -> None:
        full = ml.first_parent_merges(ml.rev_list_parents(str(self.repo), self.head), self.head)
        v10 = git(self.repo, "rev-parse", "v1.0").strip()
        part = ml.first_parent_merges(ml.rev_list_parents(str(self.repo), self.head, [v10]), self.head)
        self.assertNotIn(v10, part)
        self.assertEqual(part, {c: m for c, m in full.items() if c != v10})

    def test_bad_head_raises(self) -> None:
        with self.assertRaises(RuntimeError):
            ml.rev_list_parents(str(self.repo), "0" * 40)


if __name__ == "__main__":
    unittest.main()
