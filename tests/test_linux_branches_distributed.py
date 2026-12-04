"""tests/test_linux_branches_distributed.py - Unit tests for Linux history, mainline, and linux-next branch sequencing and distributed parsing."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from core import config, distributed, ingest_state
from parser.git_ast import release_order
from pipeline.scheduler import DistributedTaskScheduler, claim_master_with_fallback
from pipeline.step_tasks import STATUS_OK, StepResult
from tests.test_distributed_parsing import DistDB


class TestLinuxBranchesAndDistributed(unittest.TestCase):
    """Verify branch discovery, topological ordering, tag parsing, and distributed task generation."""

    def test_topological_branch_ordering(self):
        """Verify find_repository_branches sorts branches into the 4 topological tiers."""
        raw_branches = [
            "linux-next/akpm",
            "stable/linux-3.0.y",
            "history/0.10-fix-RCS",
            "master",
            "linux-next/master",
            "stable/linux-2.6.11.y",
            "history/master",
            "stable/linux-7.3.y",
            "history/2.4-stable",
            "linux-next/pending-fixes",
            "stable/linux-6.6.y",
        ]

        with patch("core.config._git_out") as mock_git:
            # Build simulated for-each-ref output
            lines = [f"refs/remotes/{b} {b}" for b in raw_branches]
            mock_git.return_value = "\n".join(lines)

            sorted_branches = config.find_repository_branches(Path("repos/linux"))

        expected_order = [
            "history/master",
            "history/0.10-fix-RCS",
            "history/2.4-stable",
            "master",
            "stable/linux-2.6.11.y",
            "stable/linux-3.0.y",
            "stable/linux-6.6.y",
            "stable/linux-7.3.y",
            "linux-next/master",
            "linux-next/akpm",
            "linux-next/pending-fixes",
        ]
        self.assertEqual(sorted_branches, expected_order)

    def test_release_order_history_and_next_tags(self):
        """Verify release_order parses and sequences historical tags, mainline tags, and daily next tags."""
        # Historical tag without 'v'
        p_hist = release_order.parse_tag("2.4.0")
        self.assertIsNotNone(p_hist)
        self.assertEqual(p_hist["series"], (2, 4, 0))
        self.assertEqual(p_hist["kind"], "mainline")
        self.assertTrue(p_hist["final"])

        p_hist_stable = release_order.parse_tag("2.4.1")
        self.assertIsNotNone(p_hist_stable)
        self.assertEqual(p_hist_stable["series"], (2, 4, 0))
        self.assertEqual(p_hist_stable["stable"], 1)
        self.assertEqual(p_hist_stable["kind"], "stable")

        # Linux-Next daily tag
        p_next = release_order.parse_tag("next-20260810")
        self.assertIsNotNone(p_next)
        self.assertEqual(p_next["kind"], "next")
        self.assertEqual(p_next["series"], (999, 2026, 8))
        self.assertEqual(p_next["stable"], 10)

        # Chronological sort key order
        tags = [
            "next-20260811",
            "v3.0",
            "2.4.0",
            "next-20260810",
            "2.4.1",
            "v2.6.12",
            "v2.6.12-rc1",
        ]
        sorted_tags = sorted(tags, key=release_order.release_key)
        expected_tags = [
            "2.4.0",
            "2.4.1",
            "v2.6.12-rc1",
            "v2.6.12",
            "v3.0",
            "next-20260810",
            "next-20260811",
        ]
        self.assertEqual(sorted_tags, expected_tags)

    def test_release_ranges_with_next_tags(self):
        """Verify release_ranges creates sequential base ranges for daily next tags."""
        tags = ["v3.0", "next-20260810", "next-20260811"]
        ranges = release_order.release_ranges(tags)

        self.assertEqual(len(ranges), 3)
        self.assertEqual(ranges[0]["tag"], "v3.0")
        self.assertEqual(ranges[0]["kind"], "mainline")

        self.assertEqual(ranges[1]["tag"], "next-20260810")
        self.assertEqual(ranges[1]["kind"], "next")
        self.assertEqual(ranges[1]["segment_base"], "v3.0")

        self.assertEqual(ranges[2]["tag"], "next-20260811")
        self.assertEqual(ranges[2]["kind"], "next")
        self.assertEqual(ranges[2]["segment_base"], "next-20260810")

    def test_resolve_branch_base_dependency(self):
        """Verify automated merge-base dependency resolution against repos/linux."""
        # linux-next/master forks from master
        base_ref, base_cid = distributed.resolve_branch_base_dependency("repos/linux", "linux-next/master")
        self.assertEqual(base_ref, "master")

        # stable/linux-3.0.y forks from v3.0
        base_ref, base_cid = distributed.resolve_branch_base_dependency("repos/linux", "stable/linux-3.0.y")
        self.assertEqual(base_ref, "v3.0")

        # history/2.4-stable forks from 2.4.15 in history
        base_ref, base_cid = distributed.resolve_branch_base_dependency("repos/linux", "history/2.4-stable")
        self.assertEqual(base_ref, "2.4.15")

    def test_publish_delegable_chains_with_branches(self):
        """Verify publish_delegable_chains populates tasks with merge-base dependencies."""
        db = DistDB()

        version_states = {
            "v3.0": (100, "done"),
            "master": (500, "done"),
        }

        enqueued = distributed.publish_delegable_chains(
            db,
            network_id=1,
            repo_id=1,
            all_tags=["v3.0", "v3.0.1", "next-20260810"],
            version_states=version_states,
            delegate_branches=["linux-next/master", "stable/linux-3.0.y"],
            repo_dir="repos/linux",
        )
        self.assertTrue(enqueued >= 2)

        tasks = {t["ref_name"]: t for t in db.tasks}
        self.assertIn("v3.0.1", tasks)
        self.assertIn("next-20260810", tasks)
        self.assertIn("linux-next/master", tasks)
        self.assertIn("stable/linux-3.0.y", tasks)

        # Status of linux-next/master: base is master (commit_id 500, state done) -> TASK_ELIGIBLE (1)
        self.assertEqual(tasks["linux-next/master"]["base_ref_name"], "master")
        self.assertEqual(tasks["linux-next/master"]["status"], distributed.TASK_ELIGIBLE)
        self.assertEqual(tasks["stable/linux-3.0.y"]["base_ref_name"], "v3.0")
        self.assertEqual(tasks["stable/linux-3.0.y"]["status"], distributed.TASK_ELIGIBLE)

    def test_publish_delegable_chains_reuses_unchanged_branch_bases(self):
        """Verify publish_delegable_chains skips git merge-base for done or unchanged branches."""
        db = DistDB()
        version_states = {
            "v3.0": (100, "done"),
            "master": (500, "done"),
            "linux-next/master": (600, "new"),
            "stable/linux-3.0.y": (700, "done"),
        }
        distributed.publish_delegable_chains(
            db,
            network_id=1,
            repo_id=1,
            all_tags=["v3.0"],
            version_states=version_states,
            delegate_branches=["linux-next/master", "stable/linux-3.0.y"],
            repo_dir="repos/linux",
        )
        with patch("core.distributed._resolve_branch_merge_base") as mock_mb:
            distributed.publish_delegable_chains(
                db,
                network_id=1,
                repo_id=1,
                all_tags=["v3.0"],
                version_states=version_states,
                delegate_branches=["linux-next/master", "stable/linux-3.0.y"],
                repo_dir="repos/linux",
            )
            mock_mb.assert_not_called()

    def test_load_tag_map_handles_peeled_and_lightweight_tags(self):
        """Verify _load_tag_map prefers peeled annotated targets and selects alphabetically."""
        fake_stdout = (
            "1111111111111111111111111111111111111111 refs/tags/v3.0-b\n"
            "2222222222222222222222222222222222222222 refs/tags/v3.0-b^{}\n"
            "2222222222222222222222222222222222222222 refs/tags/v3.0-a\n"
        )
        with patch("core.distributed.sp.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = fake_stdout
            tag_map = distributed._load_tag_map("repos/linux")
        self.assertEqual(tag_map, {"2222222222222222222222222222222222222222": "v3.0-a"})

    def test_claim_next_task_priority(self):
        """Verify claim_next_task hands out chains in the order history -> stable -> next -> other branches."""
        elig = distributed.TASK_ELIGIBLE
        db = DistDB().add_tasks(
            {"task_id": 1, "chain_name": "branch:topic/x", "chain_kind": "branch", "ref_name": "topic/x", "status": elig},
            {"task_id": 2, "chain_name": "next:next-20260810", "chain_kind": "next", "ref_name": "next-20260810", "status": elig},
            {"task_id": 3, "chain_name": "stable:v3.0", "chain_kind": "stable", "ref_name": "v3.0.1", "status": elig},
            {"task_id": 4, "chain_name": "branch:history/2.4-stable", "chain_kind": "history", "ref_name": "history/2.4-stable",
             "base_ref_name": "2.4.15", "base_commit_id": 10, "status": elig},
        )

        task = distributed.claim_next_task(db, network_id=1, worker_id="test-worker")
        self.assertIsNotNone(task)
        self.assertEqual(task["ref_name"], "history/2.4-stable")
        order = [task["ref_name"]]
        while (task := distributed.claim_next_task(db, network_id=1, worker_id="test-worker")) is not None:
            order.append(task["ref_name"])
        self.assertEqual(order, ["history/2.4-stable", "v3.0.1", "next-20260810", "topic/x"])

    def test_master_fallback_applies_worker_branch_and_repo_capability_filtering(self):
        """Master fallback claiming enforces the exact Worker repo/branch/track capability filters."""
        import main as main_mod

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "linux"
            subprocess.run(["git", "init", "--initial-branch=master", str(repo)], check=True, capture_output=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            (repo / "f.c").write_text("int f(void) { return 0; }\n")
            subprocess.run(["git", "-C", str(repo), "add", "f.c"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "v3.0"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "tag", "v3.0"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "stable/linux-3.0.y"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "topic/excluded"], check=True, env=env, capture_output=True)

            db = DistDB(full_schema=True)
            now = int(time.time())
            db.enqueue_distributed_tasks([
                (1, 1, "linux", "branch", "branch:stable/linux-3.0.y", "stable/linux-3.0.y", "a" * 40, 0, "", 0, 5, 1, "pending", now, now),
                (1, 1, "linux", "branch", "branch:topic/excluded", "topic/excluded", "b" * 40, 0, "", 0, 5, 2, "pending", now, now),
                (1, 1, "linux", "branch", "branch:remote/only", "remote/only", "c" * 40, 0, "", 0, 5, 3, "pending", now, now),
                (1, 2, "other-repo", "stable", "stable:v6.6", "v6.6.1", "d" * 40, 0, "", 0, 5, 1, "pending", now, now),
            ])

            repo_entries = [{
                "name": "linux",
                "path": str(repo),
                "enabled": True,
                "branch_filter": {"include": ["master", "stable/*"], "exclude": ["topic/*"]},
            }]
            main_mod._register_node_capabilities(
                db, "master-1", 1, distributed.ROLE_MASTER, repo_entries, str(repo), True,
                repo_meta_by_name={"linux": (str(repo), 1, 1)},
            )

            master_sched = DistributedTaskScheduler(
                lambda: db, 1, "master-1", distributed.ROLE_MASTER, repo_name="linux",
                min_priority=distributed.PRIORITY_MAIN, task_types=distributed.VERSION_TASK_TYPES,
            )
            fallback_sched = DistributedTaskScheduler(
                lambda: db, 1, "master-1", distributed.ROLE_MASTER,
                max_priority=distributed.PRIORITY_WORKER_MAX, task_types=distributed.VERSION_TASK_TYPES,
            )
            task, sched, is_reserved = claim_master_with_fallback(db, master_sched, [fallback_sched])
            self.assertIsNotNone(task)
            self.assertFalse(is_reserved)
            self.assertIs(sched, fallback_sched)
            self.assertEqual(task["ref_name"], "stable/linux-3.0.y")
            self.assertTrue(fallback_sched.complete(task["task_id"], 50, ref_name="stable/linux-3.0.y", db=db))

            # Excluded branch, missing local branch, and unconfigured repo remain unclaimable
            next_task, _, _ = claim_master_with_fallback(db, master_sched, [fallback_sched])
            self.assertIsNone(next_task)
            statuses = {t["ref_name"]: t["status"] for t in db.dist_tasks}
            self.assertEqual(statuses["topic/excluded"], "pending")
            self.assertEqual(statuses["remote/only"], "pending")
            self.assertEqual(statuses["v6.6.1"], "pending")

    def test_master_main_enforces_branch_filter_end_to_end(self):
        """End-to-end Master run parses reserved mainline, falls back to allowed branches, and skips excluded/foreign tasks."""
        from main import G, gp, main

        saved = (getattr(G, "distributed_role", None), getattr(G, "distributed", False), getattr(G, "node_id", None), G.DB,
                 getattr(gp, "VID", 0), getattr(gp, "Old_VID", 0), getattr(gp, "Old_Version_Name", None))

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "linux"
            lock_dir = Path(tmp) / "locks"
            subprocess.run(["git", "init", "--initial-branch=master", str(repo)], check=True, capture_output=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            (repo / "f.c").write_text("int f(void) { return 0; }\n")
            subprocess.run(["git", "-C", str(repo), "add", "f.c"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "v3.0"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "tag", "v3.0"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "stable/linux-3.0.y"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "topic/excluded"], check=True, env=env, capture_output=True)

            db = DistDB(full_schema=True)
            now = int(time.time())
            # Pre-seed an excluded branch task and a foreign-repo task that Master must never claim
            db.enqueue_distributed_tasks([
                (1, 1, "linux", "branch", "branch:topic/excluded", "topic/excluded", "b" * 40, 0, "", 0, 5, 1, "pending", now, now),
                (1, 2, "other-repo", "stable", "stable:v6.6", "v6.6.1", "d" * 40, 0, "", 0, 5, 1, "pending", now, now),
            ])

            seen_refs: list[str] = []

            def fake_update(ref_name: str, repo_path=None) -> bool:
                seen_refs.append(ref_name)
                cid = 400 + len(seen_refs)
                gp.VID = cid
                gp.Version_Name = ref_name
                ingest_state.set_status(db, 1, cid, ingest_state.INGEST_DONE)
                return True

            repo_entry = {
                "name": "linux",
                "path": str(repo),
                "start_ref": "v3.0",
                "project": "linux",
                "enabled": True,
                "branch_filter": {"include": ["master", "stable/*"], "exclude": ["topic/*"]},
            }
            mock_args = mock.MagicMock()
            mock_args.role = "master"
            mock_args.worker_id = "test-master-branch"
            mock_args.repo = str(repo)
            mock_args.ref = None
            mock_args.single_version = False
            mock_args.include_pre_releases = True
            mock_args.delegate_stable = True
            mock_args.delegate_branches = ["stable/linux-3.0.y"]
            mock_args.branches = False
            mock_args.mem_max = 0.0
            mock_args.lock_dir = str(lock_dir)
            mock_args.force_singleton = False
            mock_args.poll_interval = 60
            mock_args.git_update_interval = 300
            mock_args.no_git_update = True
            mock_args.git_auto_update = False
            mock_args.backfill = None
            for flag in ("reset", "Drop", "cve", "clean_temp", "resolve_ml", "detect_repos", "release_stats", "preparse", "no_cve", "no_release_stats", "repair", "dry_run"):
                setattr(mock_args, flag, False)

            import contextlib
            patches = [
                mock.patch("main.arg_handling", return_value=mock_args),
                mock.patch("main.get_repository", return_value=repo_entry),
                mock.patch("main.setup_memory_limit"),
                mock.patch("main._apply_db_server_tuning"),
                mock.patch("main._preflight_libclang"),
                mock.patch("main.ensure_db_instance"),
                mock.patch("main.ensure_db_views"),
                mock.patch("main.ensure_declared_indexes"),
                mock.patch("main.refresh_person_identities"),
                mock.patch("main.processing_cve_list"),
                mock.patch("main.processing_release_stats"),
                mock.patch("main.processing_cve_releases"),
                mock.patch("main.processing_unified_preparse", return_value={"state": "skipped", "errors": []}),
                mock.patch("pipeline.step_tasks.probe_step", return_value=(True, "")),
                mock.patch("pipeline.step_tasks.run_step_task", return_value=StepResult(STATUS_OK)),
                mock.patch("main._wait_for_poll", side_effect=lambda ev, _s: ev.set() or True),
                mock.patch("main.run_requested_backfills", return_value=False),
                mock.patch("main.run_automatic_backfills"),
                mock.patch("main.get_mailing_list_config", return_value={"enabled": False}),
                mock.patch("main.resolve_git_network_and_repo", return_value=(1, 1)),
                mock.patch("main.update", side_effect=fake_update),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                G.DB = lambda: mock.MagicMock(__enter__=lambda s: db, __exit__=lambda s, e, t, b: None)
                try:
                    with self.assertRaises(SystemExit) as ctx:
                        main()
                    self.assertEqual(ctx.exception.code, 0)
                finally:
                    G.distributed_role, G.distributed, G.node_id, G.DB, gp.VID, gp.Old_VID, gp.Old_Version_Name = saved

            self.assertEqual(seen_refs, ["v3.0", "stable/linux-3.0.y"])
            by_ref = {t["ref_name"]: t["status"] for t in db.dist_tasks}
            self.assertEqual(by_ref["v3.0"], "completed")
            self.assertEqual(by_ref["stable/linux-3.0.y"], "completed")
            self.assertEqual(by_ref["topic/excluded"], "pending")
            self.assertEqual(by_ref["v6.6.1"], "pending")


if __name__ == "__main__":
    unittest.main()

