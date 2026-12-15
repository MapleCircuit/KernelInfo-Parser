"""tests/test_tree_resolver.py - Unit Tests for the Dual-Path TreeResolver, Git tree resolver & arch-aware definition ranking."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from core.globalstuff import SymbolLinkage
from db_engine import MockDB
from tests.db_fixtures import make_db, patch_reader
from webapp.backend.services.tree_resolver import (
    ArchScope,
    GitTreeResolver,
    TreeResolverService,
    arch_bits,
    best_path,
    definition_rank,
    path_arch_group,
)


class TestTreeResolverService(unittest.TestCase):
    """Test suite for TreeResolverService (Path B full-tree resolution)."""

    def setUp(self) -> None:
        self.resolver = TreeResolverService(max_cache_size=4)
        self.db = MockDB(use_global=False)

    def test_path_b_full_tree_assembly_and_lru_caching(self) -> None:
        """Verify Path B constructs full tree by applying deltas to checkpoint and caches result."""
        # Checkpoint 10: {1: 101, 2: 102, 3: 103}
        # Commit 11 (parent 10): modifies 2 -> 202, deletes 3, adds 4 -> 404
        db = self.db
        db.insert_rows("m_bridge_checkpoint", ["commit_id", "fnid", "blob_id"], [(10, 1, 101), (10, 2, 102), (10, 3, 103)])
        db.insert_rows("m_commit_parent", ["commit_id", "parent_commit_id", "parent_idx"], [(11, 10, 0)])
        db.insert_rows(
            "m_commit_file",
            ["commit_id", "fnid", "blob_id", "old_fnid", "old_blob_id", "change_type"],
            [(11, 2, 202, 2, 102, "M"), (11, 3, 0, 3, 103, "D"), (11, 4, 404, 0, 0, "A")],
        )

        with db.reader() as reader:
            tree = self.resolver.resolve_tree(commit_id=11, reader=reader)
            self.assertEqual(tree, {1: 101, 2: 202, 4: 404})
            self.assertNotIn(3, tree)

            # LRU cache verification: subsequent call hits the cache without reading the database
            db.delete_rows("m_commit_file", None, all_rows=True)
            db.delete_rows("m_bridge_checkpoint", None, all_rows=True)
            self.assertEqual(self.resolver.resolve_tree(commit_id=11, reader=reader), {1: 101, 2: 202, 4: 404})

    def test_checkpoint_itself_and_unindexed_commit(self) -> None:
        self.db.insert_rows("m_bridge_checkpoint", ["commit_id", "fnid", "blob_id"], [(10, 1, 101), (10, 2, 0)])
        with self.db.reader() as reader:
            self.assertEqual(self.resolver.resolve_tree(10, reader), {1: 101})
            self.assertEqual(self.resolver.resolve_tree(99, reader), {})


class TestGitTreeBlobPaths(unittest.TestCase):
    """GitTreeResolver.blob_paths and the commit-scoped symbol search built on it."""

    SHA = "a" * 40
    TREE = {"init/main.c": "1" * 40, "mm/slab.c": "2" * 40, "copy/main.c": "1" * 40, "new.c": "3" * 40}

    def _resolver(self) -> GitTreeResolver:
        resolver = GitTreeResolver(repo_dir="/nonexistent")
        resolver.resolve_commit_sha = MagicMock(return_value=self.SHA)
        resolver.list_tree = MagicMock(return_value=self.TREE)
        # new.c ("3"*40) was never parsed, so it has no blob_id
        resolver.map_blob_hashes = MagicMock(return_value={"1" * 40: (10, 1), "2" * 40: (20, 1)})
        return resolver

    def test_blob_paths_groups_paths_and_caches(self) -> None:
        resolver = self._resolver()
        paths = resolver.blob_paths(MagicMock(), "deadbeef")
        self.assertEqual(paths, {10: ["copy/main.c", "init/main.c"], 20: ["mm/slab.c"]})
        resolver.blob_paths(MagicMock(), "deadbeef")
        resolver.map_blob_hashes.assert_called_once()

    def test_blob_paths_unknown_revision(self) -> None:
        resolver = self._resolver()
        resolver.resolve_commit_sha = MagicMock(return_value=None)
        self.assertIsNone(resolver.blob_paths(MagicMock(), "nope"))

    def test_symbol_search_scoped_to_commit_tree(self) -> None:
        from unittest.mock import patch
        from webapp.backend.services import symbol_service as ss

        # blob 99 belongs to another version and must be dropped
        db = make_db("mock", rows={
            "m_type_descriptor": [{"type_id": 1, "name": "C_function"}],
            "m_blob_symbol_def": [
                {"def_id": d, "blob_id": b, "tag_id": 1, "ast_id": 7, "name": "start_kernel", "type_id": 1, "linkage": 1,
                 "line_s": 5, "line_e": 9}
                for d, b in ((1, 99), (2, 10), (3, 20))
            ],
        })

        with patch_reader(db), \
             patch.object(ss, "get_version_info", return_value=(None, "")), \
             patch.object(ss.git_tree_resolver, "blob_paths", return_value={10: ["init/main.c"], 20: ["mm/slab.c"]}):
            results = ss.SymbolService().search_symbols("0123abcd", "start_kernel", limit=10)
        self.assertEqual([(r["def_id"], r["file_path"]) for r in results], [(2, "init/main.c"), (3, "mm/slab.c")])


class TestDefinitionRanking(unittest.TestCase):
    """Arch-aware ordering of a symbol's definitions (definition_rank / best_path)."""

    def _order(self, defs: list[tuple[str, int]], srcarch: str = "x86", bits: int | None = 64) -> list[str]:
        return [p for p, _ in sorted(defs, key=lambda d: definition_rank(d[0], d[1], 1, srcarch, bits))]

    def test_own_arch_before_generic_asm_generic_and_other_arches(self) -> None:
        defs = [
            ("arch/alpha/include/asm/ptrace.h", SymbolLinkage.ExternalDef),
            ("include/asm-generic/ptrace.h", SymbolLinkage.ExternalDef),
            ("kernel/ptrace.c", SymbolLinkage.ExternalDef),
            ("arch/x86/include/asm/ptrace.h", SymbolLinkage.ExternalDef),
        ]
        self.assertEqual(self._order(defs), [
            "arch/x86/include/asm/ptrace.h", "kernel/ptrace.c", "include/asm-generic/ptrace.h", "arch/alpha/include/asm/ptrace.h",
        ])
        self.assertEqual(self._order(defs, "alpha", 64)[0], "arch/alpha/include/asm/ptrace.h")

    def test_include_asm_arch_headers_of_2_6_trees(self) -> None:
        # v2.6.12: atomic_t per architecture in include/asm-<arch>/, ARCH=x86_64 builds from arch/x86_64/
        defs = [(f"include/asm-{a}/atomic.h", SymbolLinkage.ExternalDef) for a in ("alpha", "arm", "i386", "x86_64")]
        defs.append(("include/asm-generic/atomic.h", SymbolLinkage.ExternalDef))
        self.assertEqual(self._order(defs, "x86_64", 64)[0], "include/asm-x86_64/atomic.h")
        self.assertEqual(self._order(defs, "i386", 32)[0], "include/asm-i386/atomic.h")
        self.assertEqual(self._order(defs, "x86_64", 64)[1], "include/asm-generic/atomic.h")
        self.assertEqual(self._order(defs, "um", None)[0], "include/asm-x86_64/atomic.h")
        # 2.6.24-2.6.28: merged x86 headers in include/asm-x86/
        defs = [("include/asm-x86/atomic_32.h", SymbolLinkage.ExternalDef), ("include/asm-x86/atomic_64.h", SymbolLinkage.ExternalDef),
                ("include/asm-sparc/atomic.h", SymbolLinkage.ExternalDef)]
        self.assertEqual(self._order(defs, "x86", 64), ["include/asm-x86/atomic_64.h", "include/asm-x86/atomic_32.h", "include/asm-sparc/atomic.h"])

    def test_build_layout_scope(self) -> None:
        """An ArchScope from the build layout: its trees and the asm-generic headers its wrappers include."""
        from parser.arch_layout import ArchLayout

        layout = ArchLayout("x86_64", "x86", sources=["arch/x86/"], includes=["arch/x86/include/", "include/"],
                            wrappers={"arch/x86/include/generated/asm/bug.h": "include/asm-generic/bug.h"})
        scope = ArchScope.from_layout(layout)
        defs = [("include/linux/bug.h", SymbolLinkage.ExternalDef), ("include/asm-generic/bug.h", SymbolLinkage.ExternalDef),
                ("arch/arm/include/asm/bug.h", SymbolLinkage.ExternalDef)]
        # The wrapper's header is the architecture's own; another asm-generic header is not
        self.assertEqual(self._order(defs, scope, 64), ["include/asm-generic/bug.h", "include/linux/bug.h", "arch/arm/include/asm/bug.h"])
        self.assertEqual(path_arch_group("include/asm-generic/atomic.h", scope), 2)
        # m68knommu (2.6.29-2.6.37): headers from arch/m68k/ through hdr-arch
        nommu = ArchScope.from_layout(ArchLayout("m68knommu", "m68knommu", sources=["arch/m68knommu/"], includes=["include/", "arch/m68k/include/"]))
        self.assertEqual(path_arch_group("arch/m68k/include/asm/atomic.h", nommu), 0)
        self.assertEqual(path_arch_group("arch/m68k/include/asm/atomic.h", "m68knommu"), 3)  # the SRCARCH-only fallback

    def test_word_size_and_linkage(self) -> None:
        defs = [
            ("arch/x86/kernel/process_32.c", SymbolLinkage.ExternalDef),
            ("arch/x86/kernel/process_64.c", SymbolLinkage.ExternalDef),
        ]
        self.assertEqual(self._order(defs, bits=64)[0], "arch/x86/kernel/process_64.c")
        self.assertEqual(self._order(defs, bits=32)[0], "arch/x86/kernel/process_32.c")
        # A prototype never wins over a body, even in the own arch tree; weak definitions come after strong ones
        defs = [
            ("arch/x86/include/asm/setup.h", SymbolLinkage.PrototypeDecl),
            ("kernel/weak.c", SymbolLinkage.WeakOrAliasDef),
            ("lib/strong.c", SymbolLinkage.ExternalDef),
        ]
        self.assertEqual(self._order(defs), ["lib/strong.c", "kernel/weak.c", "arch/x86/include/asm/setup.h"])

    def test_best_path_and_arch_helpers(self) -> None:
        self.assertEqual(best_path(["arch/arm/x.h", "arch/x86/x.h", "include/x.h"], "x86", 64), "arch/x86/x.h")
        self.assertEqual(best_path(["arch/x86/x.h", "arch/um/x.h"], "um", None), "arch/um/x.h")
        self.assertIsNone(best_path([], "x86", 64))
        self.assertEqual((arch_bits("x86_64"), arch_bits("i386"), arch_bits("x86"), arch_bits("arm64")), (64, 32, None, 64))
        self.assertEqual(path_arch_group("arch/x86/kernel/setup.c", "um"), 0)

    def test_symbol_detail_picks_the_arch_definition(self) -> None:
        from unittest.mock import patch
        from webapp.backend.services import symbol_service as ss

        rows = [
            {"def_id": d, "ast_id": d, "name": "setup_arch", "type_id": 1, "type_name": "C_function", "fid": b,
             "line_s": 10 * d, "line_e": 10 * d + 5, "tag_id": d, "linkage": 0}
            for d, b in ((1, 10), (2, 20), (3, 30))
        ]
        reader = MagicMock()
        reader.select_rows.return_value = rows
        ctx = MagicMock()
        ctx.__enter__.return_value = reader
        blob_paths = {10: ["arch/alpha/kernel/setup.c"], 20: ["arch/x86/kernel/setup.c"], 30: ["arch/arm/kernel/setup.c"]}
        with patch.object(ss, "get_reader", return_value=ctx), \
             patch.object(ss.SymbolService, "_scope", return_value=(1, "v3.0", blob_paths)), \
             patch.object(ss, "definition_arch", side_effect=lambda v, a: (a, {"x86_64": "x86"}.get(a, a), 64)), \
             patch.object(ss.SymbolService, "get_symbol_xref", return_value={}):
            x86 = ss.SymbolService().get_symbol_detail("v3.0", "setup_arch", "x86_64")
            arm = ss.SymbolService().get_symbol_detail("v3.0", "setup_arch", "arm")
        self.assertEqual((x86["file_path"], x86["line_s"], x86["arch"]), ("arch/x86/kernel/setup.c", 20, "x86_64"))
        self.assertEqual([d["file"] for d in x86["definitions"]],
                         ["arch/x86/kernel/setup.c", "arch/alpha/kernel/setup.c", "arch/arm/kernel/setup.c"])
        self.assertEqual(arm["file_path"], "arch/arm/kernel/setup.c")

    def test_symbol_detail_fast_path_and_definition_over_prototype_ranking(self) -> None:
        from unittest.mock import patch
        from webapp.backend.services import symbol_service as ss

        # Prototype in include/linux/sched.h (sorts earlier alphabetically, linkage=0) vs real body in kernel/sched/core.c
        proto_row = {
            "def_id": 1, "ast_id": 101, "name": "schedule", "type_id": 21,
            "type_name": "C_functionprotodecl", "fid": 10, "line_s": 50, "line_e": 50, "tag_id": 1, "linkage": 0,
        }
        body_row = {
            "def_id": 2, "ast_id": 102, "name": "schedule", "type_id": 20,
            "type_name": "C_functionproto", "fid": 20, "line_s": 500, "line_e": 560, "tag_id": 2, "linkage": 0,
        }
        tables_queried: list[str] = []

        def _fake_select(source, *args, **kwargs):
            tbl = source[0] if isinstance(source, tuple) else source
            tables_queried.append(tbl)
            if tbl == "m_blob_symbol_def":
                return [proto_row, body_row]
            if tbl == "m_ast_attribute":
                return []
            raise AssertionError(f"Unexpected fallback query to {tbl}")

        reader = MagicMock()
        reader.select_rows.side_effect = _fake_select
        ctx = MagicMock()
        ctx.__enter__.return_value = reader
        blob_paths = {10: ["include/linux/sched.h"], 20: ["kernel/sched/core.c"]}
        with patch.object(ss, "get_reader", return_value=ctx), \
             patch.object(ss.SymbolService, "_scope", return_value=(1, "v3.0", blob_paths)), \
             patch.object(ss, "definition_arch", return_value=("x86_64", "x86", 64)):
            detail = ss.SymbolService().get_symbol_detail("v3.0", "schedule", "x86_64")
        self.assertEqual(detail["file_path"], "kernel/sched/core.c")
        self.assertEqual(detail["definition"]["ast_id"], 102)
        self.assertIn("m_blob_symbol_def", tables_queried)
        self.assertNotIn("m_symbol_def", tables_queried)

        # Fallback to m_symbol_def when m_blob_symbol_def only has a prototype
        tables_queried.clear()

        def _fallback_select(source, *args, **kwargs):
            tbl = source[0] if isinstance(source, tuple) else source
            tables_queried.append(tbl)
            if tbl == "m_blob_symbol_def":
                return [proto_row]
            if tbl == "m_symbol_def":
                return [proto_row, body_row]
            return []

        reader.select_rows.side_effect = _fallback_select
        with patch.object(ss, "get_reader", return_value=ctx), \
             patch.object(ss.SymbolService, "_scope", return_value=(1, "v3.0", blob_paths)), \
             patch.object(ss, "definition_arch", return_value=("x86_64", "x86", 64)):
            detail2 = ss.SymbolService().get_symbol_detail("v3.0", "schedule", "x86_64")
        self.assertEqual(detail2["file_path"], "kernel/sched/core.c")
        self.assertEqual(tables_queried[:2], ["m_blob_symbol_def", "m_symbol_def"])


if __name__ == "__main__":
    unittest.main()
