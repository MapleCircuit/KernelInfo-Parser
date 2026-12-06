"""tests/test_te_db_integrity.py - TableEngine and Database Backend Integrity Test Suite.

Rigorously verifies the integrity, data contracts, state management, and interaction
between the Database Engine (db_engine) and Table Engine (TEDirectDB / TECachedDB).
Uses strictly isolated fake tables (_test_fake_*) to ensure zero interference with
existing production databases.
"""
from __future__ import annotations

import os
import sys
import argparse
import unittest
from typing import Any

# Ensure project root is in sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.globalstuff import G, COLOR, SafeDataType, JoinsType
from core.TableHandling import Table
from table_engine import TEDirectDB, TECachedDB, get_table_engine
from table_engine.te_direct_db import compute_ast_hash
from db_engine import MockDB, MariaDB, get_db_engine


# =============================================================================
# Isolated Synthetic / Fake Table Definitions
# =============================================================================

FAKE_TBL_SIMPLE_ID = 100
FAKE_TBL_NODUP_ID = 101
FAKE_TBL_PARENT_ID = 102
FAKE_TBL_CHILD_ID = 103
FAKE_TBL_CACHED_ID = 104
FAKE_TBL_CACHED_NODUP_ID = 105
FAKE_TBL_HROOT_ID = 106
FAKE_TBL_HASH_ID = 107

# 1. Simple auto-increment table (no_duplicate=False, te_cached=False)
fake_tbl_simple = Table(
    table_id=FAKE_TBL_SIMPLE_ID,
    table_name="_test_fake_simple",
    columns=(
        ("id", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("name", "VARCHAR(64)", "NOT NULL"),
        ("value", "INT", "NOT NULL"),
    ),
    primary=("id",),
    foreign=None,
    initial_insert=None,
    no_duplicate=False,
    te_cached=False,
    hashing_table=False,
)

# 2. In-memory deduplication table (no_duplicate=True, te_cached=False)
fake_tbl_nodup = Table(
    table_id=FAKE_TBL_NODUP_ID,
    table_name="_test_fake_nodup",
    columns=(
        ("nid", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("symbol", "VARCHAR(128)", "NOT NULL"),
    ),
    primary=("nid",),
    foreign=None,
    initial_insert=None,
    no_duplicate=True,
    te_cached=False,
    hashing_table=False,
)

# 3. Relational parent table for view tests
fake_tbl_parent = Table(
    table_id=FAKE_TBL_PARENT_ID,
    table_name="_test_fake_parent",
    columns=(
        ("pid", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("title", "VARCHAR(64)", "NOT NULL"),
    ),
    primary=("pid",),
    foreign=None,
    initial_insert=None,
    no_duplicate=False,
    te_cached=False,
    hashing_table=False,
)

# 4. Relational child table referencing parent for view tests
fake_tbl_child = Table(
    table_id=FAKE_TBL_CHILD_ID,
    table_name="_test_fake_child",
    columns=(
        ("cid", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("pid", "INT", "NOT NULL"),
        ("tag", "VARCHAR(32)", "NOT NULL"),
    ),
    primary=("cid",),
    foreign=(("pid", "_test_fake_parent", "pid"),),
    initial_insert=None,
    no_duplicate=False,
    te_cached=False,
    hashing_table=False,
)

# 5. In-Memory Cached table (no_duplicate=False, te_cached=True)
fake_tbl_cached = Table(
    table_id=FAKE_TBL_CACHED_ID,
    table_name="_test_fake_cached",
    columns=(
        ("cid", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("key_name", "VARCHAR(64)", "NOT NULL"),
        ("val", "INT", "NOT NULL"),
    ),
    primary=("cid",),
    foreign=None,
    initial_insert=None,
    no_duplicate=False,
    te_cached=True,
    hashing_table=False,
)

# 6. In-Memory Cached deduplicated table (no_duplicate=True, te_cached=True)
fake_tbl_cached_nodup = Table(
    table_id=FAKE_TBL_CACHED_NODUP_ID,
    table_name="_test_fake_cached_nodup",
    columns=(
        ("nid", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("name", "VARCHAR(64)", "NOT NULL"),
    ),
    primary=("nid",),
    foreign=None,
    initial_insert=None,
    no_duplicate=True,
    te_cached=True,
    hashing_table=False,
)

# 7. Relational root table with hashing_table configured
fake_tbl_hroot = Table(
    table_id=FAKE_TBL_HROOT_ID,
    table_name="_test_fake_hroot",
    columns=(
        ("hid", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("name", "VARCHAR(64)", "NOT NULL"),
        ("val", "INT", "NOT NULL"),
    ),
    primary=("hid",),
    foreign=None,
    initial_insert=None,
    no_duplicate=False,
    te_cached=False,
    hashing_table="_test_fake_hash",
)

# 8. Structural hash table associated with fake_tbl_hroot
fake_tbl_hash = Table(
    table_id=FAKE_TBL_HASH_ID,
    table_name="_test_fake_hash",
    columns=(
        ("hash", "BINARY(32)", "NOT NULL"),
        ("ast_id", "INT", "NOT NULL"),
    ),
    primary=("hash",),
    foreign=(("ast_id", "_test_fake_hroot", "hid"),),
    initial_insert=None,
    no_duplicate=False,
    te_cached=True,
    hashing_table=False,
)

# 9. In-Memory Cached bridge table (vid, fnid) -> fid
FAKE_TBL_CACHED_BRIDGE_ID = 108
fake_tbl_cached_bridge = Table(
    table_id=FAKE_TBL_CACHED_BRIDGE_ID,
    table_name="_test_fake_cached_bridge",
    columns=(
        ("vid", "INT", "NOT NULL"),
        ("fnid", "INT", "NOT NULL"),
        ("fid", "INT", "NOT NULL"),
    ),
    primary=("vid", "fnid"),
    foreign=None,
    initial_insert=None,
    no_duplicate=False,
    te_cached=True,
    version_scoped=True,
    hashing_table=False,
)

# 10. In-Memory Partial Cached table (only column "hash" / index 0 cached)
FAKE_TBL_PARTIAL_CACHED_ID = 109
fake_tbl_partial_cached = Table(
    table_id=FAKE_TBL_PARTIAL_CACHED_ID,
    table_name="_test_fake_partial_cached",
    columns=(
        ("hash", "BINARY(32)", "NOT NULL"),
        ("code", "LONGTEXT", "NOT NULL"),
    ),
    primary=("hash",),
    foreign=None,
    initial_insert=((b"\x00" * 32, ""),),
    no_duplicate=False,
    te_cached=("hash",),
    hashing_table=False,
)

# 11. Staging Secondary Index table (mimics m_ast secondary indexing on (name, value))
FAKE_TBL_SEC_IDX_ID = 110
fake_tbl_sec_idx = Table(
    table_id=FAKE_TBL_SEC_IDX_ID,
    table_name="_test_fake_sec_idx",
    columns=(
        ("id", "INT", "NOT NULL", "AUTO_INCREMENT"),
        ("name", "VARCHAR(64)", "NOT NULL"),
        ("value", "INT", "NOT NULL"),
    ),
    primary=("id",),
    foreign=None,
    initial_insert=None,
    no_duplicate=False,
    te_cached=False,
    hashing_table=False,
    indexes=(("sec_name_val_idx", ("name", "value")),),
)

ALL_FAKE_TABLES = (
    fake_tbl_simple,
    fake_tbl_nodup,
    fake_tbl_parent,
    fake_tbl_child,
    fake_tbl_cached,
    fake_tbl_cached_nodup,
    fake_tbl_hroot,
    fake_tbl_hash,
    fake_tbl_cached_bridge,
    fake_tbl_partial_cached,
    fake_tbl_sec_idx,
)
FAKE_TABLES_DICT = {tbl.table_id: tbl for tbl in ALL_FAKE_TABLES}

# Global test configuration configured via CLI or defaults
CONFIGURED_DB_ENGINE_CLS = MockDB
CONFIGURED_TE_ENGINE_CLS = TECachedDB


# =============================================================================
# Test Suite 1: Database Engine Driver Integrity
# =============================================================================

class TestDBEngineIntegrity(unittest.TestCase):
    """Test lower-level database backend driver DDL, DML, joins, and transaction operations."""

    def setUp(self) -> None:
        """Create fresh DB instance and create fake tables."""
        if hasattr(CONFIGURED_DB_ENGINE_CLS, "reset"):
            CONFIGURED_DB_ENGINE_CLS.reset()
        self.db = CONFIGURED_DB_ENGINE_CLS()
        self.addCleanup(self._cleanup_db)
        self.db.drop_table(ALL_FAKE_TABLES)
        self.db.create_table(ALL_FAKE_TABLES)

    def _cleanup_db(self) -> None:
        """Safely drop fake tables and close DB connection."""
        try:
            self.db.drop_table(ALL_FAKE_TABLES)
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass

    def test_ddl_create_test_drop_tables(self) -> None:
        """Verify create_table, test_tables, and drop_table lifecycle."""
        missing = self.db.test_tables(ALL_FAKE_TABLES)
        self.assertIsNone(missing, f"Expected all fake tables to exist, but missing: {missing}")

        self.db.drop_table(ALL_FAKE_TABLES)
        missing_after = self.db.test_tables(ALL_FAKE_TABLES)
        self.assertIsNotNone(missing_after)
        self.assertEqual(len(missing_after), len(ALL_FAKE_TABLES))

        self.db.create_table(ALL_FAKE_TABLES)

    def test_index_lifecycle(self) -> None:
        """Verify dynamic create_index, index_exists, and remove_index operations."""
        index_name = "idx_test_simple_name"

        self.db.create_index(index_name, fake_tbl_simple, ((fake_tbl_simple.table_id, 1),))

        if not isinstance(self.db, MockDB):
            self.assertTrue(self.db.index_exists(index_name, fake_tbl_simple))
            self.db.remove_index(index_name, fake_tbl_simple)
            self.assertFalse(self.db.index_exists(index_name, fake_tbl_simple))
        else:
            self.db.remove_index(index_name, fake_tbl_simple)

    def test_parallel_index_lifecycle(self) -> None:
        """Verify concurrent create_indexes and remove_indexes operations."""
        idx_specs = (
            ("idx_par_simple_1", fake_tbl_simple, ((fake_tbl_simple.table_id, 1),)),
            ("idx_par_simple_2", fake_tbl_simple, ((fake_tbl_simple.table_id, 2),)),
            ("idx_par_parent", fake_tbl_parent, ((fake_tbl_parent.table_id, 1),)),
        )
        remove_specs = (
            ("idx_par_simple_1", fake_tbl_simple),
            ("idx_par_simple_2", fake_tbl_simple),
            ("idx_par_parent", fake_tbl_parent),
        )

        self.db.create_indexes(idx_specs)

        if not isinstance(self.db, MockDB):
            for name, tbl, _ in idx_specs:
                self.assertTrue(self.db.index_exists(name, tbl))

            self.db.remove_indexes(remove_specs)

            for name, tbl in remove_specs:
                self.assertFalse(self.db.index_exists(name, tbl))
        else:
            self.db.remove_indexes(remove_specs)

    def test_get_next_id_empty_and_populated(self) -> None:
        """Verify get_next_id returns 1 on empty table and MAX(pk) + 1 on populated table."""
        next_id = self.db.get_next_id(fake_tbl_simple)
        self.assertEqual(next_id, 1)

        self.db.insert(fake_tbl_simple, ((1, "row_1", 100), (5, "row_5", 500)))
        next_id_after = self.db.get_next_id(fake_tbl_simple)
        self.assertEqual(next_id_after, 6)

    def test_insert_and_select_with_wildcards(self) -> None:
        """Verify batch insert and single-row select with exact match and wildcard None."""
        rows = (
            (1, "alpha", 10),
            (2, "beta", 20),
            (3, "gamma", 30),
        )
        self.db.insert(fake_tbl_simple, rows)

        result = self.db.select(fake_tbl_simple, (2, "beta", 20))
        self.assertEqual(result, (2, "beta", 20))

        result_wildcard = self.db.select(fake_tbl_simple, (None, "gamma", None))
        self.assertEqual(result_wildcard, (3, "gamma", 30))

        result_val = self.db.select(fake_tbl_simple, (None, None, 10))
        self.assertEqual(result_val, (1, "alpha", 10))

        result_none = self.db.select(fake_tbl_simple, (None, "non_existent", None))
        self.assertIsNone(result_none)

    def test_update_upsert(self) -> None:
        """Verify update/upsert executes ON DUPLICATE KEY UPDATE behavior."""
        self.db.insert(fake_tbl_simple, ((1, "initial", 10),))

        self.db.update(fake_tbl_simple, ((1, "modified", 999),))
        updated = self.db.select(fake_tbl_simple, (1, None, None))
        self.assertEqual(updated, (1, "modified", 999))

    def test_view_select_single_and_multiple(self) -> None:
        """Verify joined view queries across parent and child fake tables."""
        self.db.insert(fake_tbl_parent, ((1, "ParentAlpha"), (2, "ParentBeta")))
        self.db.insert(fake_tbl_child, (
            (10, 1, "ChildAlpha1"),
            (11, 1, "ChildAlpha2"),
            (12, 2, "ChildBeta1"),
        ))

        joins: JoinsType = (
            (fake_tbl_parent.pid, fake_tbl_child.pid, 1),
        )

        res_single = self.db.view_select(
            FAKE_TABLES_DICT,
            joins,
            (None, "ParentAlpha", None, None, "ChildAlpha2"),
        )
        self.assertEqual(res_single, (1, "ParentAlpha", 11, 1, "ChildAlpha2"))

        res_multi = self.db.view_select_multiple(
            FAKE_TABLES_DICT,
            joins,
            (1, None, None, None, None),
        )
        self.assertEqual(len(res_multi), 2)
        self.assertIn((1, "ParentAlpha", 10, 1, "ChildAlpha1"), res_multi)
        self.assertIn((1, "ParentAlpha", 11, 1, "ChildAlpha2"), res_multi)

    def test_commit_tables_parallel(self) -> None:
        """Verify commit_tables_parallel concurrently flushes inserts and updates."""
        tables_data = [
            (
                fake_tbl_simple,
                [(1, "p_simple", 100), (2, "p_simple2", 200)],
                [(1, "p_simple_upd", 150)],
            ),
            (
                fake_tbl_parent,
                [(10, "p_parent10"), (20, "p_parent20")],
                [],
            ),
        ]
        self.db.commit_tables_parallel(tables_data)

        row1 = self.db.select(fake_tbl_simple, (1, None, None))
        self.assertEqual(row1, (1, "p_simple_upd", 150))
        row2 = self.db.select(fake_tbl_simple, (2, None, None))
        self.assertEqual(row2, (2, "p_simple2", 200))

        p1 = self.db.select(fake_tbl_parent, (10, None))
        self.assertEqual(p1, (10, "p_parent10"))

    def test_verify_relational_integrity(self) -> None:
        """Verify verify_relational_integrity accurately detects valid and orphaned foreign keys."""
        # Clean state: insert valid parent and child
        self.db.insert(fake_tbl_parent, ((1, "Parent_1"),))
        self.db.insert(fake_tbl_child, ((1, 1, "Child_1"),))

        violations = self.db.verify_relational_integrity([fake_tbl_parent, fake_tbl_child])
        self.assertEqual(len(violations), 0)

        # Inject orphan child (referencing parent_id 999 which does not exist)
        self.db.insert(fake_tbl_child, ((2, 999, "Child_Orphan"),))
        violations_orphan = self.db.verify_relational_integrity([fake_tbl_parent, fake_tbl_child])
        self.assertGreater(len(violations_orphan), 0)
        self.assertIn("_test_fake_child.pid -> _test_fake_parent.pid", violations_orphan)
        self.assertEqual(violations_orphan["_test_fake_child.pid -> _test_fake_parent.pid"], 1)

    def test_select_preload_selective_columns(self) -> None:
        """Verify select_preload queries only requested columns and excludes un-cached columns."""
        import hashlib
        h1 = hashlib.sha256(b"code_1").digest()
        h2 = hashlib.sha256(b"code_2").digest()
        self.db.insert(fake_tbl_partial_cached, (
            (h1, "long_code_payload_1"),
            (h2, "long_code_payload_2"),
        ))

        # Query only column 0 (hash)
        rows_hash_only = self.db.select_preload(fake_tbl_partial_cached, cached_columns=(0,))
        self.assertEqual(len(rows_hash_only), 3)  # 1 initial_insert seed + 2 inserted
        # Each row should only contain 1 element (the hash), not the code payload
        for row in rows_hash_only:
            self.assertEqual(len(row), 1)
        self.assertIn((h1,), rows_hash_only)
        self.assertIn((h2,), rows_hash_only)

        # Query all columns (None or full range)
        rows_full = self.db.select_preload(fake_tbl_partial_cached, cached_columns=None)
        self.assertEqual(len(rows_full), 3)
        for row in rows_full:
            self.assertEqual(len(row), 2)
        self.assertIn((h1, "long_code_payload_1"), rows_full)
        self.assertIn((h2, "long_code_payload_2"), rows_full)


    def test_select_preload_version_filtering(self) -> None:
        """Verify select_preload filters out historical rows when min_vid is specified."""
        self.db.insert(fake_tbl_cached_bridge, (
            (1, 100, 10),
            (2, 100, 20),
            (3, 100, 30),
        ))

        # Without min_vid, returns all rows
        rows_all = self.db.select_preload(fake_tbl_cached_bridge, min_vid=None)
        self.assertEqual(len(rows_all), 3)

        # With min_vid=2, returns only rows with vid >= 2
        rows_v2 = self.db.select_preload(fake_tbl_cached_bridge, min_vid=2)
        self.assertEqual(len(rows_v2), 2)
        vids = [r[0] for r in rows_v2]
        self.assertNotIn(1, vids)
        self.assertIn(2, vids)
        self.assertIn(3, vids)




# =============================================================================
# Test Suite 2: Table Engine Base Integrity (TEDirectDB / Common)
# =============================================================================

class TestTableEngineIntegrity(unittest.TestCase):
    """Test TableEngine staging buffers, deduplication, sequences, and commit."""

    def setUp(self) -> None:
        """Set up fresh database and start TableEngine with fake tables."""
        if hasattr(CONFIGURED_DB_ENGINE_CLS, "reset"):
            CONFIGURED_DB_ENGINE_CLS.reset()
        self.db = CONFIGURED_DB_ENGINE_CLS()
        self.db.drop_table(ALL_FAKE_TABLES)
        self.db.create_table(ALL_FAKE_TABLES)
        self.te = CONFIGURED_TE_ENGINE_CLS()
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        """Clean up TableEngine and database resources."""
        try:
            self.te.close()
        except Exception:
            pass
        try:
            self.db.drop_table(ALL_FAKE_TABLES)
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass

    def test_engine_lifecycle_and_start(self) -> None:
        """Verify TableEngine initialization and table registration."""
        self.assertEqual(len(self.te.tables), len(ALL_FAKE_TABLES))
        for tbl in ALL_FAKE_TABLES:
            self.assertIn(tbl.table_id, self.te.tables)
            self.assertIn(tbl.table_id, self.te.queued_set)
            self.assertIn(tbl.table_id, self.te.queued_update)
            self.assertEqual(self.te.next_id[tbl.table_id], 1)

    def test_set_auto_increment_and_explicit_pk(self) -> None:
        """Verify set() auto-assigns monotonic IDs for None PK and preserves explicit PK."""
        row1 = self.te.set(fake_tbl_simple.table_id, (None, "alpha", 100))
        self.assertEqual(row1, (1, "alpha", 100))
        self.assertEqual(self.te.next_id[fake_tbl_simple.table_id], 2)
        self.assertIn(1, self.te.queued_set[fake_tbl_simple.table_id])

        row2 = self.te.set(fake_tbl_simple.table_id, (None, "beta", 200))
        self.assertEqual(row2, (2, "beta", 200))
        self.assertEqual(self.te.next_id[fake_tbl_simple.table_id], 3)
        self.assertIn(2, self.te.queued_set[fake_tbl_simple.table_id])

        row3 = self.te.set(fake_tbl_simple.table_id, (50, "custom_pk", 500))
        self.assertEqual(row3, (50, "custom_pk", 500))
        self.assertIn(50, self.te.queued_set[fake_tbl_simple.table_id])
        self.assertEqual(self.te.queued_set[fake_tbl_simple.table_id][50], (50, "custom_pk", 500))

    def test_set_no_duplicate_deduplication(self) -> None:
        """Verify no_duplicate=True tables deduplicate rows in memory."""
        res1 = self.te.set(fake_tbl_nodup.table_id, (None, "unique_symbol_A"))
        self.assertEqual(res1, (1, "unique_symbol_A"))
        self.assertEqual(self.te.next_id[fake_tbl_nodup.table_id], 2)

        res1_dup = self.te.set(fake_tbl_nodup.table_id, (None, "unique_symbol_A"))
        self.assertEqual(res1_dup, (1, "unique_symbol_A"))
        self.assertEqual(self.te.next_id[fake_tbl_nodup.table_id], 2)

        res2 = self.te.set(fake_tbl_nodup.table_id, (None, "unique_symbol_B"))
        self.assertEqual(res2, (2, "unique_symbol_B"))
        self.assertEqual(self.te.next_id[fake_tbl_nodup.table_id], 3)

    def test_get_emptiness_guard_and_fallback(self) -> None:
        """Verify get() emptiness guard avoids unnecessary DB queries and queries DB when populated."""
        res_empty = self.te.get(fake_tbl_simple.table_id, (None, "not_there", None))
        self.assertIsNone(res_empty)

        self.te.set(fake_tbl_simple.table_id, (None, "committed_item", 42))
        self.te.commit(fake_tbl_simple.table_id)

        res_found = self.te.get(fake_tbl_simple.table_id, (None, "committed_item", None))
        self.assertEqual(res_found, (1, "committed_item", 42))

    def test_get_staged_wildcard_lookups_before_commit(self) -> None:
        """Verify get() resolves partial/wildcard queries against uncommitted staged rows in queued_set."""
        # 1. Staged row in non-no_duplicate table
        self.te.set(fake_tbl_simple.table_id, (None, "staged_wildcard_target", 999))
        # Query by column 1 with wildcard on column 0 and column 2
        res_simple = self.te.get(fake_tbl_simple.table_id, (None, "staged_wildcard_target", None))
        self.assertIsNotNone(res_simple)
        self.assertEqual(res_simple, (1, "staged_wildcard_target", 999))

        # 2. Staged row in no_duplicate table
        self.te.set(fake_tbl_nodup.table_id, (None, "staged_nodup_target"))
        res_nodup = self.te.get(fake_tbl_nodup.table_id, (None, "staged_nodup_target"))
        self.assertIsNotNone(res_nodup)
        self.assertEqual(res_nodup, (1, "staged_nodup_target"))

    def test_get_staged_secondary_index_lookups(self) -> None:
        """Verify get() uses O(1) secondary queue indexes before commit and clears them after commit."""
        # 1. Verify precompiled index structures
        self.assertIn((1, 2), self.te._table_sec_indexes[fake_tbl_sec_idx.table_id])
        self.assertIn(1, self.te._table_single_col_indexes[fake_tbl_sec_idx.table_id])
        self.assertIn(2, self.te._table_single_col_indexes[fake_tbl_sec_idx.table_id])

        # 2. Stage rows via set()
        r1 = self.te.set(fake_tbl_sec_idx.table_id, (None, "sym_foo", 100))
        r2 = self.te.set(fake_tbl_sec_idx.table_id, (None, "sym_bar", 200))
        self.assertEqual(r1, (1, "sym_foo", 100))
        self.assertEqual(r2, (2, "sym_bar", 200))

        # Check secondary index dictionary contains the keys
        sec_map = self.te._queued_sec_indexes[fake_tbl_sec_idx.table_id][(1, 2)]
        self.assertIn(("sym_foo", 100), sec_map)
        self.assertIn(("sym_bar", 200), sec_map)

        # 3. Exact composite match via get() with None PK (columns[0] is None)
        res_foo = self.te.get(fake_tbl_sec_idx.table_id, (None, "sym_foo", 100))
        self.assertEqual(res_foo, (1, "sym_foo", 100))

        # 4. Immediate miss on composite index (key absent in staging)
        res_missing = self.te.get(fake_tbl_sec_idx.table_id, (None, "sym_unknown", 100))
        self.assertIsNone(res_missing)

        # 5. Single-column match via get() where value is None (columns[2] is None)
        res_single = self.te.get(fake_tbl_sec_idx.table_id, (None, "sym_bar", None))
        self.assertEqual(res_single, (2, "sym_bar", 200))

        # 6. Immediate miss on single-column index
        res_single_missing = self.te.get(fake_tbl_sec_idx.table_id, (None, "non_existent_sym", None))
        self.assertIsNone(res_single_missing)

        # 7. Commit flushes staged rows and purges secondary staging indexes
        self.te.commit(fake_tbl_sec_idx.table_id)
        self.assertEqual(len(self.te.queued_set[fake_tbl_sec_idx.table_id]), 0)
        self.assertEqual(len(self.te._queued_sec_indexes[fake_tbl_sec_idx.table_id][(1, 2)]), 0)
        self.assertEqual(len(self.te._queued_single_col_indexes[fake_tbl_sec_idx.table_id][1]), 0)

        # 8. Post-commit query retrieves row directly from DB backend
        res_post_commit = self.te.get(fake_tbl_sec_idx.table_id, (None, "sym_foo", 100))
        self.assertEqual(res_post_commit, (1, "sym_foo", 100))

    def test_update_staging(self) -> None:
        """Verify update() stages rows in queued_update buffer."""
        self.te.update(fake_tbl_simple.table_id, (1, "staged_update", 99))
        self.assertEqual(len(self.te.queued_update[fake_tbl_simple.table_id]), 1)
        self.assertEqual(
            self.te.queued_update[fake_tbl_simple.table_id][0],
            (1, "staged_update", 99),
        )

    def test_view_set_and_decomposition(self) -> None:
        """Verify view_set decomposes flat tuples across constituent tables into queued_set."""
        joins: JoinsType = (
            (fake_tbl_parent.pid, fake_tbl_child.pid, 1),
        )

        view_row = self.te.view_set(joins, (None, "P1", None, None, "C1"))
        self.assertEqual(view_row, (1, "P1", 1, 1, "C1"))

        self.assertIn(1, self.te.queued_set[fake_tbl_parent.table_id])
        self.assertEqual(self.te.queued_set[fake_tbl_parent.table_id][1], (1, "P1"))

        self.assertIn(1, self.te.queued_set[fake_tbl_child.table_id])
        self.assertEqual(self.te.queued_set[fake_tbl_child.table_id][1], (1, 1, "C1"))

        view_row_cached = self.te.view_set(joins, (None, "P1", None, None, "C1"))
        self.assertEqual(view_row_cached, (1, "P1", 1, 1, "C1"))

    def test_view_set_and_get_with_hashing_table(self) -> None:
        """Verify view_set automatically hashes into hashing_table and view_get uses hash lookup."""
        joins: JoinsType = ((fake_tbl_hroot.hid,),)

        # 1. view_set generates hash and stages into fake_tbl_hash
        view_row = self.te.view_set(joins, (None, "HashedASTNode", 42))
        self.assertEqual(view_row, (1, "HashedASTNode", 42))

        # Expected hash
        h = compute_ast_hash(joins, ("HashedASTNode", 42))
        self.assertIn(h, self.te.queued_set[fake_tbl_hash.table_id])
        self.assertEqual(self.te.queued_set[fake_tbl_hash.table_id][h], (h, 1))

        # 2. view_get retrieves matching row using the hash
        got_row = self.te.view_get(joins, (None, "HashedASTNode", 42))
        self.assertEqual(got_row, (1, "HashedASTNode", 42))

        # 3. view_get on non-existent hash returns None
        none_row = self.te.view_get(joins, (None, "NonExistentNode", 999))
        self.assertIsNone(none_row)

    def test_commit_single_table_with_nodup_transform(self) -> None:
        """Verify commit() reconstructs rows for no_duplicate tables before writing to DB."""
        self.te.set(fake_tbl_nodup.table_id, (None, "sym_1"))
        self.te.set(fake_tbl_nodup.table_id, (None, "sym_2"))

        self.te.commit(fake_tbl_nodup.table_id)

        self.assertEqual(len(self.te.queued_set[fake_tbl_nodup.table_id]), 0)

        row1 = self.db.select(fake_tbl_nodup, (1, None))
        row2 = self.db.select(fake_tbl_nodup, (2, None))
        self.assertEqual(row1, (1, "sym_1"))
        self.assertEqual(row2, (2, "sym_2"))

    def test_commit_batch_presorting_by_primary_key(self) -> None:
        """Verify commit() delivers insert payloads sorted strictly ascending by Primary Key."""
        import hashlib

        raw_keys = [f"key_{i}".encode("latin-1") for i in [9, 3, 7, 1, 5, 2, 8, 0, 4, 6]]
        hashes = [hashlib.sha256(k).digest() for k in raw_keys]

        inserted_batches = []
        orig_insert = self.db.insert

        def capture_insert(table, data):
            inserted_batches.append((table, data))
            return orig_insert(table, data)

        self.db.insert = capture_insert

        for h in hashes:
            self.te.set(fake_tbl_partial_cached.table_id, (h, f"code_{h.hex()[:8]}"))

        self.te.commit(fake_tbl_partial_cached.table_id)

        self.assertTrue(len(inserted_batches) > 0)
        table, payload = inserted_batches[0]
        self.assertEqual(table.table_id, fake_tbl_partial_cached.table_id)

        # Verify rows in payload are strictly sorted by PK (column 0)
        extracted_keys = [row[0] for row in payload]
        sorted_keys = sorted(hashes)
        self.assertEqual(extracted_keys, sorted_keys, "Payload rows were not pre-sorted by primary key!")


    def test_commit_all_parallel_flush(self) -> None:
        """Verify commit_all flushes all staged sets and updates across all tables."""
        self.te.set(fake_tbl_simple.table_id, (None, "init_simple", 10))
        self.te.update(fake_tbl_simple.table_id, (1, "init_simple_mod", 20))

        self.te.set(fake_tbl_nodup.table_id, (None, "nodup_sym"))

        self.te.set(fake_tbl_parent.table_id, (None, "parent_title"))

        self.te.commit_all()

        for tbl in ALL_FAKE_TABLES:
            self.assertEqual(len(self.te.queued_set[tbl.table_id]), 0)
            self.assertEqual(len(self.te.queued_update[tbl.table_id]), 0)

        s_row = self.db.select(fake_tbl_simple, (1, None, None))
        self.assertEqual(s_row, (1, "init_simple_mod", 20))

        n_row = self.db.select(fake_tbl_nodup, (1, None))
        self.assertEqual(n_row, (1, "nodup_sym"))

        p_row = self.db.select(fake_tbl_parent, (1, None))
        self.assertEqual(p_row, (1, "parent_title"))


# =============================================================================
# Test Suite 3: In-Memory Cached Table Engine Integrity (TECachedDB)
# =============================================================================

class TestTECachedDBIntegrity(unittest.TestCase):
    """Test TECachedDB preloading, in-memory multi-indexing, and real-time cache synchronization."""

    def setUp(self) -> None:
        """Initialize DB and TECachedDB with clean fake tables."""
        MockDB.reset()
        self.db = MockDB()
        self.db.drop_table(ALL_FAKE_TABLES)
        self.db.create_table(ALL_FAKE_TABLES)
        self.te = TECachedDB()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        """Tear down resources."""
        try:
            self.te.close()
        except Exception:
            pass
        try:
            self.db.drop_table(ALL_FAKE_TABLES)
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass

    def test_new_key_missed_after_cache_purge_is_still_committed(self) -> None:
        """A database miss memoized for a no-duplicate key must not make commit skip the row staged for it."""
        self.db.insert(fake_tbl_cached_nodup, ((1, "old"),))
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)
        t_id = fake_tbl_cached_nodup.table_id
        self.te.clear_cache()
        self.assertIsNone(self.te.get(t_id, (None, "new")))
        row = self.te.set(t_id, (None, "new"))
        self.te.commit_all()
        self.assertEqual(self.db.select(fake_tbl_cached_nodup, (None, "new")), row)
        # The committed key now resolves to the same id instead of a second one
        self.assertEqual(self.te.set(t_id, (None, "new")), row)

    def test_preload_existing_records_on_start(self) -> None:
        """Verify start() preloads all existing rows for tables with te_cached=True."""
        self.db.insert(fake_tbl_cached, (
            (1, "preloaded_alpha", 100),
            (2, "preloaded_beta", 200),
        ))
        self.db.insert(fake_tbl_cached_nodup, (
            (1, "cached_sym_1"),
            (2, "cached_sym_2"),
        ))

        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        self.assertEqual(len(self.te._cached_rows[fake_tbl_cached.table_id]), 2)
        self.assertEqual(len(self.te._cached_rows[fake_tbl_cached_nodup.table_id]), 2)

        self.assertEqual(self.te._pk_index[fake_tbl_cached.table_id][1], (1, "preloaded_alpha", 100))
        self.assertEqual(self.te._nodup_index[fake_tbl_cached_nodup.table_id][("cached_sym_1",)], 1)

    def test_in_memory_get_primary_key_and_column_index(self) -> None:
        """Verify get() resolves queries via in-memory indices without querying DB."""
        self.db.insert(fake_tbl_cached, (
            (1, "item_one", 10),
            (2, "item_two", 20),
        ))
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        res_pk = self.te.get(fake_tbl_cached.table_id, (2, None, None))
        self.assertEqual(res_pk, (2, "item_two", 20))

        res_col = self.te.get(fake_tbl_cached.table_id, (None, "item_one", None))
        self.assertEqual(res_col, (1, "item_one", 10))

        res_val = self.te.get(fake_tbl_cached.table_id, (None, None, 20))
        self.assertEqual(res_val, (2, "item_two", 20))

        res_none = self.te.get(fake_tbl_cached.table_id, (None, "non_existent", None))
        self.assertIsNone(res_none)

    def test_in_memory_deduplication_set(self) -> None:
        """Verify set() for cached no_duplicate tables deduplicates in-memory."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        r1 = self.te.set(fake_tbl_cached_nodup.table_id, (None, "symbol_A"))
        self.assertEqual(r1, (1, "symbol_A"))
        self.assertEqual(self.te.next_id[fake_tbl_cached_nodup.table_id], 2)

        r1_dup = self.te.set(fake_tbl_cached_nodup.table_id, (None, "symbol_A"))
        self.assertEqual(r1_dup, (1, "symbol_A"))
        self.assertEqual(self.te.next_id[fake_tbl_cached_nodup.table_id], 2)

        res = self.te.get(fake_tbl_cached_nodup.table_id, (None, "symbol_A"))
        self.assertEqual(res, (1, "symbol_A"))

    def test_realtime_cache_sync_on_set_and_update(self) -> None:
        """Verify set() and update() immediately update in-memory caches and indices."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        self.te.set(fake_tbl_cached.table_id, (None, "sync_test", 50))
        self.assertEqual(self.te.get(fake_tbl_cached.table_id, (1, None, None)), (1, "sync_test", 50))

        self.te.update(fake_tbl_cached.table_id, (1, "sync_test_mod", 99))
        self.assertEqual(self.te.get(fake_tbl_cached.table_id, (1, None, None)), (1, "sync_test_mod", 99))
        self.assertEqual(self.te.get(fake_tbl_cached.table_id, (None, "sync_test_mod", None)), (1, "sync_test_mod", 99))

        self.assertIsNone(self.te.get(fake_tbl_cached.table_id, (None, "sync_test", None)))

    def test_automatic_view_hashing_in_cached_engine(self) -> None:
        """Verify automatic view hashing in TECachedDB synchronizes cached hash table."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)
        joins: JoinsType = ((fake_tbl_hroot.hid,),)

        # Stage view with hash
        v_row = self.te.view_set(joins, (None, "CachedHNode", 100))
        self.assertEqual(v_row, (1, "CachedHNode", 100))

        # Hash is immediately indexed in-memory in fake_tbl_hash
        h = compute_ast_hash(joins, ("CachedHNode", 100))
        self.assertIn(h, self.te._pk_index[fake_tbl_hash.table_id])
        self.assertEqual(self.te._pk_index[fake_tbl_hash.table_id][h], (h, 1))

        # view_get resolves via in-memory hash index with ZERO DB queries
        got = self.te.view_get(joins, (None, "CachedHNode", 100))
        self.assertEqual(got, (1, "CachedHNode", 100))

    def test_cache_persistence_across_commits(self) -> None:
        """Verify commit() flushes to DB while in-memory caches and indices remain active."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        self.te.set(fake_tbl_cached.table_id, (None, "persist_key", 777))
        self.te.commit(fake_tbl_cached.table_id)

        self.assertEqual(len(self.te.queued_set[fake_tbl_cached.table_id]), 0)

        db_row = self.db.select(fake_tbl_cached, (1, None, None))
        self.assertEqual(db_row, (1, "persist_key", 777))

        cached_row = self.te.get(fake_tbl_cached.table_id, (1, None, None))
        self.assertEqual(cached_row, (1, "persist_key", 777))

    def test_column_level_caching_preload_and_existence(self) -> None:
        """Verify column-level te_cached preloads only cached columns and strips un-cached payloads."""
        import hashlib
        h1 = hashlib.sha256(b"code_block_1").digest()
        h2 = hashlib.sha256(b"code_block_2").digest()

        self.db.insert(fake_tbl_partial_cached, (
            (h1, "int main() { return 0; }"),
            (h2, "static void foo(void) {}"),
        ))

        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        # Preloaded row should project un-cached column (index 1 code) to None
        self.assertIn(h1, self.te._pk_index[fake_tbl_partial_cached.table_id])
        self.assertEqual(
            self.te._pk_index[fake_tbl_partial_cached.table_id][h1],
            (h1, None),
        )

        # get() with (hash, code) matches via PK fast-path and returns projected row
        res_full = self.te.get(fake_tbl_partial_cached.table_id, (h1, "int main() { return 0; }"))
        self.assertEqual(res_full, (h1, None))

        # get() with (hash, None) also matches
        res_partial = self.te.get(fake_tbl_partial_cached.table_id, (h1, None))
        self.assertEqual(res_partial, (h1, None))

        # get() with un-cached column alone cannot match from partial cache
        res_uncached_only = self.te.get(fake_tbl_partial_cached.table_id, (None, "int main() { return 0; }"))
        self.assertIsNone(res_uncached_only)

        # Non-existent hash
        h_nonexistent = hashlib.sha256(b"unknown").digest()
        self.assertIsNone(self.te.get(fake_tbl_partial_cached.table_id, (h_nonexistent, None)))

    def test_column_level_caching_set_and_commit(self) -> None:
        """Verify set() preserves full row in queued_set while caching projected row in-memory."""
        import hashlib
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        h_new = hashlib.sha256(b"new_function()").digest()
        code_str = "void new_function() { printf(\"hello\"); }"

        # Stage insert
        res = self.te.set(fake_tbl_partial_cached.table_id, (h_new, code_str))
        self.assertEqual(res, (h_new, code_str))

        # In queued_set, full row is preserved for SQL flush
        self.assertEqual(
            self.te.queued_set[fake_tbl_partial_cached.table_id][h_new],
            (h_new, code_str),
        )

        # In in-memory cache, projected row (h_new, None) is stored
        self.assertEqual(
            self.te._pk_index[fake_tbl_partial_cached.table_id][h_new],
            (h_new, None),
        )

        # Querying existence returns projected row in O(1)
        self.assertEqual(
            self.te.get(fake_tbl_partial_cached.table_id, (h_new, code_str)),
            (h_new, None),
        )

        # Commit flushes full row to DB
        self.te.commit(fake_tbl_partial_cached.table_id)
        self.assertEqual(len(self.te.queued_set[fake_tbl_partial_cached.table_id]), 0)

        db_row = self.db.select(fake_tbl_partial_cached, (h_new, None))
        self.assertEqual(db_row, (h_new, code_str))

    def test_commit_all_skip_in_mem_indexes(self) -> None:
        """Verify commit_all(update_in_mem_indexes=False) flushes to DB and clears in-memory caches."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        self.te.set(fake_tbl_cached.table_id, (None, "teardown_key", 12345))
        self.te.set(fake_tbl_cached_nodup.table_id, (None, "teardown_sym"))

        # Verify cached structures contain the data prior to commit
        self.assertIn(1, self.te._pk_index[fake_tbl_cached.table_id])
        self.assertIn(("teardown_sym",), self.te._nodup_index[fake_tbl_cached_nodup.table_id])

        # Commit without updating in-mem indexes (clears caches for shutdown)
        self.te.commit_all(update_in_mem_indexes=False)

        # Queued buffers must be empty
        self.assertEqual(len(self.te.queued_set[fake_tbl_cached.table_id]), 0)
        self.assertEqual(len(self.te.queued_set[fake_tbl_cached_nodup.table_id]), 0)

        # Database must have committed records
        db_cached = self.db.select(fake_tbl_cached, (1, None, None))
        self.assertEqual(db_cached, (1, "teardown_key", 12345))
        db_nodup = self.db.select(fake_tbl_cached_nodup, (1, None))
        self.assertEqual(db_nodup, (1, "teardown_sym"))

        # In-memory structures must be cleared
        self.assertEqual(len(self.te._cached_rows), 0)
        self.assertEqual(len(self.te._cached_rows_pos), 0)
        self.assertEqual(len(self.te._pk_index), 0)
        self.assertEqual(len(self.te._nodup_index), 0)
        self.assertEqual(len(self.te._col_indices), 0)

    def test_commit_single_table_skip_in_mem_indexes(self) -> None:
        """Verify commit(table_id, update_in_mem_indexes=False) flushes and purges target table cache."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        self.te.set(fake_tbl_cached.table_id, (None, "single_k", 555))
        self.te.set(fake_tbl_cached_nodup.table_id, (None, "nodup_retain"))

        # Commit only fake_tbl_cached with update_in_mem_indexes=False
        self.te.commit(fake_tbl_cached.table_id, update_in_mem_indexes=False)

        # Database must have the committed row
        db_cached = self.db.select(fake_tbl_cached, (1, None, None))
        self.assertEqual(db_cached, (1, "single_k", 555))

        # fake_tbl_cached must be purged from cache structures
        self.assertNotIn(fake_tbl_cached.table_id, self.te._cached_rows)
        self.assertNotIn(fake_tbl_cached.table_id, self.te._pk_index)

        # fake_tbl_cached_nodup must retain its in-memory cache
        self.assertIn(fake_tbl_cached_nodup.table_id, self.te._nodup_index)
        self.assertEqual(self.te._nodup_index[fake_tbl_cached_nodup.table_id][("nodup_retain",)], 1)

    def test_write_heavy_eviction_after_clear_cache(self) -> None:
        """Verify commit_all() after a cache-clearing commit_all(update_in_mem_indexes=False) keeps set() working
        on write-heavy tables (eviction used to recreate only part of their cache structures)."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)
        self.te.WRITE_HEAVY_TABLES = frozenset({fake_tbl_cached_bridge.table_name})
        t_id = fake_tbl_cached_bridge.table_id

        self.te.set(t_id, (1, 10, 100))
        self.te.commit_all(update_in_mem_indexes=False)
        self.te.commit_all()

        self.te.set(t_id, (1, 11, 101))
        self.assertEqual(self.te.get(t_id, (1, 11, None)), (1, 11, 101))

    def test_nodup_reuses_committed_id_after_cache_purge(self) -> None:
        """Verify set() on a no_duplicate table resolves a key the database already holds after the caches
        were purged (a cleared cache used to mint a second id for the same content)."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)
        t_id = fake_tbl_cached_nodup.table_id

        first = self.te.set(t_id, (None, "purge_sym"))
        self.te.commit_all(update_in_mem_indexes=False)
        self.assertNotIn(t_id, self.te._nodup_index)

        # Staged with indexing back on (Step 6.1) and with it off (Step 6.5 onwards)
        self.assertEqual(self.te.set(t_id, (None, "purge_sym")), first)
        self.assertEqual(self.te.get(t_id, (None, "purge_sym")), first)
        self.te.update_in_mem_indexes = False
        self.assertEqual(self.te.set(t_id, (None, "purge_sym")), first)
        self.te.update_in_mem_indexes = True

        # No second id was minted for the key and nothing new was staged for it
        self.assertEqual(self.te.next_id[t_id], first[0] + 1)
        self.assertEqual(self.te.queued_set[t_id], {})
        self.assertEqual(self.db.select(fake_tbl_cached_nodup, (None, "purge_sym")), first)

    def test_dynamic_update_in_mem_indexes_toggle(self) -> None:
        """Verify disabling update_in_mem_indexes skips in-memory index updates on set and update."""
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        self.te.update_in_mem_indexes = False

        # Staging a row when update_in_mem_indexes is False
        res = self.te.set(fake_tbl_cached.table_id, (None, "bypass_index", 888))
        self.assertEqual(res, (1, "bypass_index", 888))

        # Row is staged in queued_set for DB
        self.assertIn(1, self.te.queued_set[fake_tbl_cached.table_id])

        # Row was NOT indexed in _pk_index or _cached_rows
        self.assertNotIn(1, self.te._pk_index.get(fake_tbl_cached.table_id, {}))

    def test_schema_table_ordering_and_backward_foreign_keys(self) -> None:
        """Verify m_tag is table_id=10 and all foreign keys point strictly backward."""
        from core.DBLayout import TABLES, m_tag

        self.assertEqual(len(TABLES), 80)
        self.assertEqual(m_tag.table_id, 10)

        # Verify TABLES order matches table_id
        for idx, tbl in enumerate(TABLES):
            self.assertEqual(tbl.table_id, idx, f"Table {tbl.table_name} table_id mismatch")

        # Verify all foreign keys point to lower table_ids
        tbl_id_map = {tbl.table_name: tbl.table_id for tbl in TABLES}
        for tbl in TABLES:
            if tbl.init_foreign:
                for fk in tbl.init_foreign:
                    foreign_tbl_name = fk[1]
                    foreign_tbl_id = tbl_id_map[foreign_tbl_name]
                    self.assertLess(
                        foreign_tbl_id,
                        tbl.table_id,
                        f"Forward FK constraint detected: {tbl.table_name} (id={tbl.table_id}) -> {foreign_tbl_name} (id={foreign_tbl_id})",
                    )

    def test_high_volume_duplicate_pk_set_performance(self) -> None:
        """Verify set() maintains O(1) sub-millisecond execution when re-setting existing PKs in large cache."""
        import hashlib
        import time

        fake_tbl_perf = Table(
            table_id=89,
            table_name="m_fake_perf",
            columns=(
                ("hash", "BINARY(32)", "NOT NULL"),
                ("code", "LONGTEXT", "NOT NULL"),
            ),
            primary=("hash",),
            te_cached=("hash",),
        )
        self.te.start([fake_tbl_perf], MockDB)

        # Seed 10,000 items in cache
        base_hashes = [hashlib.sha256(f"seed_{i}".encode()).digest() for i in range(10000)]
        for h in base_hashes:
            self.te.set(fake_tbl_perf.table_id, (h, "sample_code"))

        self.assertEqual(len(self.te._cached_rows[fake_tbl_perf.table_id]), 10000)

        # Re-set 20,000 duplicate keys and verify speed
        t0 = time.perf_counter()
        for i in range(20000):
            h = base_hashes[i % len(base_hashes)]
            res = self.te.set(fake_tbl_perf.table_id, (h, "sample_code"))
            self.assertEqual(res[0], h)
        elapsed = time.perf_counter() - t0

        # Should execute 20,000 duplicate checks in < 0.1s (well over 200,000 ops/sec)
        self.assertLess(elapsed, 0.1, f"High volume duplicate set took too long: {elapsed:.4f}s")

    def test_bytearray_preloading_and_indexing(self) -> None:
        """Verify bytearray and memoryview instances returned by DB driver are converted to immutable bytes without error."""
        import hashlib

        fake_tbl_binary = Table(
            table_id=90,
            table_name="_test_fake_binary_cache",
            columns=(
                ("hash", "BINARY(32)", "NOT NULL"),
                ("code", "LONGTEXT", "NOT NULL"),
            ),
            primary=("hash",),
            te_cached=("hash",),
        )

        class MockDBReturningBytearray(MockDB):
            def view_select_multiple(self, tables, joins, columns):
                # Return rows with raw bytearray objects as mysql-connector does for BINARY columns
                h = bytearray(hashlib.sha256(b"code_test").digest())
                return [(h, "code_test_content")]

            def select_preload(self, table, cached_columns=None, min_vid=None):
                h = bytearray(hashlib.sha256(b"code_test").digest())
                if cached_columns is not None and len(cached_columns) < table.length:
                    return [(h,)]
                return [(h, "code_test_content")]


        self.te.start([fake_tbl_binary], MockDBReturningBytearray)

        # Verify row is indexed without unhashable bytearray error
        self.assertEqual(len(self.te._cached_rows[fake_tbl_binary.table_id]), 1)
        cached_row = self.te._cached_rows[fake_tbl_binary.table_id][0]
        self.assertIsInstance(cached_row[0], bytes)

        # Query using bytes
        expected_h = hashlib.sha256(b"code_test").digest()
        got_row = self.te.get(fake_tbl_binary.table_id, (expected_h, None))
        self.assertIsNotNone(got_row)
        self.assertEqual(got_row[0], expected_h)

        # Query using bytearray
        got_row_ba = self.te.get(fake_tbl_binary.table_id, (bytearray(expected_h), None))
        self.assertIsNotNone(got_row_ba)
        self.assertEqual(got_row_ba[0], expected_h)

    def test_update_in_mem_indexes_lifecycle_and_explicit_pk_guard(self) -> None:
        """Verify update_in_mem_indexes resets across lifecycles and explicit PK tables prevent duplicate staging."""
        import hashlib
        from core.DBLayout import Table

        fake_tbl = Table(
            table_id=892,
            table_name="m_fake_lifecycle_pk",
            columns=(
                ("hash", "BINARY(32)", "NOT NULL"),
                ("code", "LONGTEXT", "NOT NULL"),
            ),
            primary=("hash",),
            te_cached=("hash",),
        )

        h1 = hashlib.sha256(b"code_content_1").digest()
        h2 = hashlib.sha256(b"code_content_2").digest()

        class MockDBWithData(MockDB):
            def select_preload(self, table, cached_columns=None, min_vid=None):
                # Drivers hand binary values over as bytes; a mutable buffer is frozen by the engine
                return [
                    (h1,),
                    (bytearray(h2),),
                ]

        self.te.start([fake_tbl], MockDBWithData)
        self.assertTrue(self.te.update_in_mem_indexes)

        # Verify both hashes are in _pk_index as bytes
        self.assertIn(h1, self.te._pk_index[fake_tbl.table_id])
        self.assertIn(h2, self.te._pk_index[fake_tbl.table_id])

        # 1. Normal set with update_in_mem_indexes=True does not stage existing PK
        self.te.set(fake_tbl.table_id, (h1, "code_content_1"))
        self.assertNotIn(h1, self.te.queued_set[fake_tbl.table_id])

        # 2. Set with update_in_mem_indexes=False also does NOT stage existing PK
        self.te.update_in_mem_indexes = False
        self.te.set(fake_tbl.table_id, (h2, "code_content_2"))
        self.assertNotIn(h2, self.te.queued_set[fake_tbl.table_id])

        # 3. New unseen PK IS staged
        h3 = hashlib.sha256(b"code_content_3").digest()
        self.te.set(fake_tbl.table_id, (h3, "code_content_3"))
        self.assertIn(h3, self.te.queued_set[fake_tbl.table_id])

        # 4. start_new_db resets update_in_mem_indexes to True
        self.te.start_new_db(MockDBWithData)
        self.assertTrue(self.te.update_in_mem_indexes)

        # 5. close() resets update_in_mem_indexes to True
        self.te.update_in_mem_indexes = False
        self.te.close()
        self.assertTrue(self.te.update_in_mem_indexes)

    def test_version_scoped_table_schema_configuration(self) -> None:
        """Verify Table supports version_scoped across bool, dict, and tuple te_cached configurations."""
        # 1. Standalone keyword
        tbl_kw = Table(
            table_id=881,
            table_name="_test_v_scoped_kw",
            columns=(("vid", "INT", "NOT NULL"), ("fnid", "INT", "NOT NULL")),
            primary=("vid", "fnid"),
            te_cached=True,
            version_scoped=True,
        )
        self.assertTrue(tbl_kw.version_scoped)
        self.assertEqual(tbl_kw.cached_columns, (0, 1))

        # 2. Combined with column projection
        tbl_proj = Table(
            table_id=882,
            table_name="_test_v_scoped_proj",
            columns=(("vid", "INT", "NOT NULL"), ("fnid", "INT", "NOT NULL"), ("data", "TEXT", "NOT NULL")),
            primary=("vid", "fnid"),
            te_cached=("vid", "fnid"),
            version_scoped=True,
        )
        self.assertTrue(tbl_proj.version_scoped)
        self.assertEqual(tbl_proj.cached_columns, (0, 1))

        # 3. Dict configuration
        tbl_dict = Table(
            table_id=883,
            table_name="_test_v_scoped_dict",
            columns=(("vid", "INT", "NOT NULL"), ("fnid", "INT", "NOT NULL")),
            primary=("vid", "fnid"),
            te_cached={"columns": ("vid", "fnid"), "version_scoped": True},
        )
        self.assertTrue(tbl_dict.version_scoped)
        self.assertEqual(tbl_dict.cached_columns, (0, 1))

    def test_version_scoped_working_window_preloading_and_eviction(self) -> None:
        """Verify version_scoped tables only preload active window (vid >= Old_VID) and fallback to DB for out-of-window."""
        import sys
        main_mod = sys.modules.get("__main__")
        orig_gp = getattr(main_mod, "gp", None) if main_mod is not None else None

        class DummyGP:
            Old_VID = 2
            VID = 3

        try:
            if main_mod is not None:
                main_mod.gp = DummyGP()

            # Seed database directly with rows for VID=1, VID=2, VID=3
            self.db.insert(fake_tbl_cached_bridge, (1, 100, 10))
            self.db.insert(fake_tbl_cached_bridge, (2, 100, 20))
            self.db.insert(fake_tbl_cached_bridge, (3, 100, 30))

            # Start TECachedDB with Old_VID = 2
            v_te = TECachedDB()
            v_te.start(ALL_FAKE_TABLES, lambda: self.db)
            try:
                # Assert that in-memory _cached_rows ONLY contains rows for VID >= 2 (VID=1 is evicted/not preloaded)
                cached = v_te._cached_rows[fake_tbl_cached_bridge.table_id]
                cached_vids = [r[0] for r in cached]
                self.assertNotIn(1, cached_vids, "Historical VID=1 rows should not be preloaded into in-memory cache")
                self.assertIn(2, cached_vids, "Active Old_VID=2 row must be preloaded in cache")
                self.assertIn(3, cached_vids, "Active VID=3 row must be preloaded in cache")

                # In-window lookups resolve from _pk_index in O(1)
                r2 = v_te.get(fake_tbl_cached_bridge.table_id, (2, 100, None))
                self.assertEqual(r2, (2, 100, 20))

                r3 = v_te.get(fake_tbl_cached_bridge.table_id, (3, 100, None))
                self.assertEqual(r3, (3, 100, 30))

                # Out-of-window lookup (VID=1) is not in _pk_index, but safely falls back to DB query
                r1 = v_te.get(fake_tbl_cached_bridge.table_id, (1, 100, None))
                self.assertEqual(r1, (1, 100, 10))
            finally:
                v_te.close()
        finally:
            if main_mod is not None:
                main_mod.gp = orig_gp

    def test_selective_inverted_column_indexing_pk_exemption(self) -> None:
        """Verify _col_indices does not create redundant inverted index buckets for primary key columns."""
        te = TECachedDB()
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            # For fake_tbl_hash (primary=("hash",)), column 0 should be exempt from _col_indices
            self.assertNotIn(
                0,
                te._col_indices[fake_tbl_hash.table_id],
                "Primary key column 0 should be exempt from _col_indices",
            )

            # For fake_tbl_cached_bridge (primary=("vid", "fnid")), columns 0 and 1 should be exempt
            self.assertNotIn(
                0,
                te._col_indices[fake_tbl_cached_bridge.table_id],
                "Primary key column 'vid' should be exempt from _col_indices",
            )
            self.assertNotIn(
                1,
                te._col_indices[fake_tbl_cached_bridge.table_id],
                "Primary key column 'fnid' should be exempt from _col_indices",
            )
            self.assertIn(
                2,
                te._col_indices[fake_tbl_cached_bridge.table_id],
                "Non-primary column 'fid' should be present in _col_indices",
            )
        finally:
            te.close()

    def test_start_new_db_selective_preload_reconstruction(self) -> None:
        """Verify start_new_db preloads partial column queries and accurately reconstructs canonical rows."""
        import hashlib
        h1 = hashlib.sha256(b"code_partial_1").digest()
        h2 = hashlib.sha256(b"code_partial_2").digest()

        self.db.insert(fake_tbl_partial_cached, (
            (h1, "long_text_content_1"),
            (h2, "long_text_content_2"),
        ))

        te = TECachedDB()
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            # Check that _cached_rows and _pk_index have canonical row (h, None)
            self.assertEqual(len(te._cached_rows[fake_tbl_partial_cached.table_id]), 3)  # 1 initial_insert seed + 2 inserted
            self.assertEqual(te._pk_index[fake_tbl_partial_cached.table_id][h1], (h1, None))
            self.assertEqual(te._pk_index[fake_tbl_partial_cached.table_id][h2], (h2, None))

            # Query via get
            res1 = te.get(fake_tbl_partial_cached.table_id, (h1, None))
            self.assertEqual(res1, (h1, None))
        finally:
            te.close()

    def test_hugepage_shared_buffer_preload_and_query(self) -> None:
        """Verify that TECachedDB creates a structured shared buffer with huge pages and resolves O(1) queries."""
        self.db.insert(fake_tbl_cached, (
            (1, "cached_alpha", 100),
            (2, "cached_beta", 200),
        ))
        te = TECachedDB(hugepages="auto")
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            self.assertIsNotNone(te._shared_buffer)
            self.assertGreaterEqual(te._shared_buffer.page_size, 4096)
            self.assertIn(fake_tbl_cached.table_id, te._shared_buffer.tables)

            # Query row from preloaded table through te.get
            row = te.get(fake_tbl_cached.table_id, (1, None, None))
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 1)
            self.assertEqual(row[1], "cached_alpha")
            self.assertEqual(row[2], 100)
        finally:
            te.close()

    def test_hugepage_shared_buffer_worker_inheritance(self) -> None:
        """Verify that worker processes retain inherited shared buffer without re-querying preload."""
        self.db.insert(fake_tbl_cached, (
            (1, "cached_alpha", 100),
        ))
        te = TECachedDB(hugepages="auto")
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            buf = te._shared_buffer
            self.assertIsNotNone(buf)

            # Simulate worker startup with is_worker=True
            te.start_new_db(lambda: self.db, is_worker=True)
            self.assertIs(te._shared_buffer, buf)

            # Query should succeed through shared buffer
            row = te.get(fake_tbl_cached.table_id, (1, None, None))
            self.assertIsNotNone(row)
            self.assertEqual(row[1], "cached_alpha")
        finally:
            te.close()

    def test_direct_db_worker_startup(self) -> None:
        """Verify that TEDirectDB supports start_new_db(..., is_worker=True) and resets worker state."""
        te = TEDirectDB()
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        te.async_commits = True
        try:
            te.start_new_db(lambda: self.db, is_worker=True)
            self.assertFalse(te.async_commits)
            self.assertIsNone(te._pending)
            self.assertIsNotNone(te.db)
        finally:
            te.close()

    def test_hugepage_shared_buffer_local_overlay_precedence(self) -> None:
        """Verify that local mutations in queued_set / _pk_index overlay take precedence over shared buffer."""
        self.db.insert(fake_tbl_cached, (
            (1, "cached_alpha", 100),
        ))
        te = TECachedDB(hugepages="auto")
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            # Baseline in shared buffer is 'cached_alpha'
            old_row = te.get(fake_tbl_cached.table_id, (1, None, None))
            self.assertEqual(old_row[1], "cached_alpha")

            # Update row 1 locally
            updated = te.update(fake_tbl_cached.table_id, (1, "cached_alpha_mutated", 999))
            self.assertEqual(updated[1], "cached_alpha_mutated")

            # te.get must return the local overlay, not the frozen baseline in shared buffer
            curr_row = te.get(fake_tbl_cached.table_id, (1, None, None))
            self.assertEqual(curr_row[1], "cached_alpha_mutated")
            self.assertEqual(curr_row[2], 999)
        finally:
            te.close()

    def test_hugepage_shared_buffer_off_mode(self) -> None:
        """Verify that TECachedDB operates purely on standard Python heap when hugepages='off'."""
        self.db.insert(fake_tbl_cached, (
            (1, "cached_alpha", 100),
        ))
        te = TECachedDB(hugepages="off")
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            self.assertIsNone(te._shared_buffer)
            row = te.get(fake_tbl_cached.table_id, (1, None, None))
            self.assertIsNotNone(row)
            self.assertEqual(row[1], "cached_alpha")
        finally:
            te.close()

    def test_preload_packs_batches_into_separate_segments(self) -> None:
        """Verify the preload byte budget packs tables into separate segments that still answer every query."""
        self.db.insert(fake_tbl_cached, (
            (1, "cached_alpha", 100),
            (2, "cached_beta", 200),
        ))
        self.db.insert(fake_tbl_cached_nodup, (
            (1, "cached_sym_1"),
            (2, "cached_sym_2"),
        ))
        te = TECachedDB(hugepages="auto")
        # One byte of budget: every table is packed and dropped from the heap as soon as it is read
        te.preload_flush_bytes = 1
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            self.assertIsNotNone(te._shared_buffer)
            self.assertGreaterEqual(len(te._shared_buffer), 2, "Each table read should have become its own segment")
            self.assertIsNot(
                te._shared_buffer.reader_for(fake_tbl_cached.table_id),
                te._shared_buffer.reader_for(fake_tbl_cached_nodup.table_id),
                "Tables of separate batches must live in separate segments",
            )

            # Queries resolve against the segment holding the table
            self.assertEqual(te.get(fake_tbl_cached.table_id, (1, None, None)), (1, "cached_alpha", 100))
            self.assertEqual(te.get(fake_tbl_cached.table_id, (2, None, None)), (2, "cached_beta", 200))
            self.assertEqual(te._cached_rows[fake_tbl_cached.table_id][1], (2, "cached_beta", 200))
            self.assertEqual(len(te._cached_rows[fake_tbl_cached.table_id]), 2)

            # The deduplication index survives packing (no index inside a segment is keyed by columns[1:])
            self.assertEqual(te._nodup_index[fake_tbl_cached_nodup.table_id][("cached_sym_1",)], 1)
            self.assertEqual(te.get(fake_tbl_cached_nodup.table_id, (None, "cached_sym_2")), (2, "cached_sym_2"))

            # The heap structures that packing discards are never built for a packed table
            self.assertEqual(te._col_indices[fake_tbl_cached.table_id], {})
            self.assertEqual(te._cached_rows_pos[fake_tbl_cached.table_id], {})

            # Rows staged after packing take precedence over the segment
            te.update(fake_tbl_cached.table_id, (1, "cached_alpha_mutated", 999))
            self.assertEqual(te.get(fake_tbl_cached.table_id, (1, None, None)), (1, "cached_alpha_mutated", 999))
        finally:
            te.close()

    def test_single_table_splits_across_multiple_segments_with_views_and_eviction(self) -> None:
        """Verify a single large table exceeding preload_flush_bytes splits into multiple segments transparently."""
        rows_cached = tuple((i, f"cached_row_{i:03d}_payload", i * 10) for i in range(1, 25))
        rows_nodup = tuple((i, f"nodup_sym_{i:03d}_name") for i in range(1, 17))
        self.db.insert(fake_tbl_cached, rows_cached)
        self.db.insert(fake_tbl_cached_nodup, rows_nodup)

        te = TECachedDB(hugepages="auto")
        # Small byte budget forces each table to split into multiple segments
        te.preload_flush_bytes = 512
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            self.assertIsNotNone(te._shared_buffer)
            cached_segs = te._shared_buffer.segments_for(fake_tbl_cached.table_id)
            nodup_segs = te._shared_buffer.segments_for(fake_tbl_cached_nodup.table_id)
            self.assertGreater(len(cached_segs), 1, "Single table exceeding budget must split across segments")
            self.assertGreater(len(nodup_segs), 1)
            self.assertEqual(te._shared_buffer.tables[fake_tbl_cached.table_id]["row_count"], len(rows_cached))
            self.assertEqual(te._shared_buffer.tables[fake_tbl_cached.table_id]["segment_count"], len(cached_segs))

            # PK hits across all segments and misses
            for row in rows_cached:
                self.assertEqual(te.get(fake_tbl_cached.table_id, (row[0], None, None)), row)
            self.assertIsNone(te.get(fake_tbl_cached.table_id, (0, None, None)))
            self.assertIsNone(te.get(fake_tbl_cached.table_id, (999, None, None)))

            # Non-PK scan_matching across segments and no_duplicate lookup
            self.assertEqual(
                te.get(fake_tbl_cached.table_id, (None, "cached_row_024_payload", None)),
                (24, "cached_row_024_payload", 240),
            )
            self.assertEqual(
                te.get(fake_tbl_cached_nodup.table_id, (None, "nodup_sym_016_name")),
                (16, "nodup_sym_016_name"),
            )

            # Row sequence view indexing, slicing, iteration across segment boundaries
            seq = te._cached_rows[fake_tbl_cached.table_id]
            self.assertEqual(len(seq), len(rows_cached))
            self.assertEqual(seq[0], rows_cached[0])
            self.assertEqual(seq[-1], rows_cached[-1])
            self.assertEqual(seq[5:12], list(rows_cached[5:12]))
            self.assertEqual(list(seq), list(rows_cached))

            # Stage new row + update existing row, then exercise write-heavy eviction
            te.set(fake_tbl_cached.table_id, (25, "staged_new", 250))
            te.update(fake_tbl_cached.table_id, (1, "cached_row_001_updated", 999))
            self.assertEqual(te.get(fake_tbl_cached.table_id, (25, None, None)), (25, "staged_new", 250))
            self.assertEqual(te.get(fake_tbl_cached.table_id, (1, None, None)), (1, "cached_row_001_updated", 999))

            te.commit(fake_tbl_cached.table_id)
            te._evict_committed_rows(fake_tbl_cached.table_id)
            # Multi-segment snapshot stays reachable after eviction while committed new PK is recorded
            self.assertIn(25, te._committed_pks[fake_tbl_cached.table_id])
            self.assertEqual(te.get(fake_tbl_cached.table_id, (24, None, None)), rows_cached[-1])
        finally:
            te.close()

    def test_carried_table_multi_segment_preload_reuse_rebuild_and_worker_fork(self) -> None:
        """Verify CARRIED_TABLES multi-segment preload, reuse, chunked overlay rebuild, and worker inheritance."""
        from core.DBLayout import m_ast_hash

        class CountingMockDB(MockDB):
            preload_log: list[str] = []

            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                CountingMockDB.preload_log.append(table.table_name)
                return super().select_preload_chunks(
                    table, cached_columns=cached_columns, min_vid=min_vid, chunk_size=chunk_size
                )

        CountingMockDB.reset()
        CountingMockDB.preload_log = []
        db = CountingMockDB()
        db.create_table((m_ast_hash, fake_tbl_cached))

        initial_hashes = tuple((bytes([i]) * 16, 1000 + i) for i in range(1, 13))
        db.insert(m_ast_hash, initial_hashes)
        db.insert(fake_tbl_cached, tuple((i, f"w_row_{i}", i) for i in range(1, 13)))
        base_hash_count = len(db.select_preload(m_ast_hash))

        te = TECachedDB(hugepages="auto")
        te.preload_flush_bytes = 256  # split both m_ast_hash and fake_tbl_cached across multiple segments
        te.start((m_ast_hash, fake_tbl_cached), lambda: db)
        try:
            self.assertIsNotNone(te._carried_reader)
            self.assertIsNotNone(te._shared_buffer)
            self.assertGreater(len(te._carried_reader.segments_for(m_ast_hash.table_id)), 1)
            self.assertGreater(len(te._shared_buffer.segments_for(fake_tbl_cached.table_id)), 1)
            self.assertEqual(te._carried_reader.tables[m_ast_hash.table_id]["row_count"], base_hash_count)
            for h, aid in initial_hashes:
                self.assertEqual(te.get(m_ast_hash.table_id, (h, None)), (h, aid))

            # Forked worker retains BOTH multi-segment _shared_buffer and _carried_reader by identity
            shared_buf = te._shared_buffer
            carried_buf = te._carried_reader
            te.start_new_db(lambda: db, is_worker=True)
            self.assertIs(te._shared_buffer, shared_buf)
            self.assertIs(te._carried_reader, carried_buf)
            self.assertEqual(te.get(m_ast_hash.table_id, (initial_hashes[-1][0], None)), initial_hashes[-1])
            self.assertEqual(te.get(fake_tbl_cached.table_id, (12, None, None)), (12, "w_row_12", 12))

            # Stage 2 committed rows + 1 uncommitted row (<= 0.5 * base_hash_count) -> next start REUSES snapshot
            h_new1 = bytes([20]) * 16
            h_new2 = bytes([21]) * 16
            h_uncomm = bytes([99]) * 16
            te.set(m_ast_hash.table_id, (h_new1, 2020))
            te.set(m_ast_hash.table_id, (h_new2, 2021))
            te.commit_all()
            te.set(m_ast_hash.table_id, (h_uncomm, 9999))
            te.close()

            CountingMockDB.preload_log.clear()
            te.start_new_db(lambda: db)
            self.assertNotIn("m_ast_hash", CountingMockDB.preload_log)
            self.assertEqual(te.get(m_ast_hash.table_id, (h_new1, None)), (h_new1, 2020))
            self.assertEqual(te.get(m_ast_hash.table_id, (h_new2, None)), (h_new2, 2021))
            self.assertIsNone(te.get(m_ast_hash.table_id, (h_uncomm, None)))

            # Grow overlay beyond CARRY_RELOAD_RATIO (0.5 * base_hash_count), including a replaced existing key
            old_segs = te._carried_reader.segments_for(m_ast_hash.table_id)
            replaced_h = initial_hashes[0][0]
            te._carried_overlays[m_ast_hash.table_id][replaced_h] = (replaced_h, 7777)
            for idx in range(22, 28):
                te.set(m_ast_hash.table_id, (bytes([idx]) * 16, 2000 + idx))
            te.commit_all()
            te.set(m_ast_hash.table_id, (bytes([98]) * 16, 9998))  # uncommitted, must not survive rebuild
            te.close()

            CountingMockDB.preload_log.clear()
            te.start_new_db(lambda: db)
            # Rebuilt chunk-by-chunk from memory without reading m_ast_hash from DB
            self.assertNotIn("m_ast_hash", CountingMockDB.preload_log)
            # Old segments were closed during chunked rebuild
            self.assertTrue(all(seg.mm is None for seg in old_segs))
            # base_hash_count + 2 earlier + 6 new (replaced key did not duplicate)
            self.assertEqual(te._carried_reader.tables[m_ast_hash.table_id]["row_count"], base_hash_count + 8)
            self.assertGreater(len(te._carried_reader.segments_for(m_ast_hash.table_id)), 1)
            self.assertEqual(len(te._carried_overlays[m_ast_hash.table_id]), 0)
            self.assertEqual(te.get(m_ast_hash.table_id, (replaced_h, None)), (replaced_h, 7777))
            self.assertEqual(te.get(m_ast_hash.table_id, (bytes([27]) * 16, None)), (bytes([27]) * 16, 2027))
            self.assertEqual(te.get(m_ast_hash.table_id, (initial_hashes[-1][0], None)), initial_hashes[-1])
            self.assertIsNone(te.get(m_ast_hash.table_id, (bytes([98]) * 16, None)))
        finally:
            te.close()
            CountingMockDB.reset()

    def test_preload_row_handover_preserves_order(self) -> None:
        """Verify draining the driver's row list while projecting keeps the preloaded rows in order."""
        self.db.insert(fake_tbl_cached, tuple((i, f"row_{i}", i * 10) for i in range(1, 6)))
        te = TECachedDB(hugepages="off")
        te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            cached = te._cached_rows[fake_tbl_cached.table_id]
            self.assertEqual([row[0] for row in cached], [1, 2, 3, 4, 5])
            self.assertEqual([row[1] for row in cached], [f"row_{i}" for i in range(1, 6)])
        finally:
            te.close()






# =============================================================================
# Test Suite 4: End-to-End Integration & Monotonic Integrity
# =============================================================================

class TestDBAndTEIntegration(unittest.TestCase):
    """Test full multi-transaction lifecycles and sequence monotonicity between TE and DB."""

    def setUp(self) -> None:
        """Initialize DB and TE with clean fake tables."""
        if hasattr(CONFIGURED_DB_ENGINE_CLS, "reset"):
            CONFIGURED_DB_ENGINE_CLS.reset()
        self.db = CONFIGURED_DB_ENGINE_CLS()
        self.db.drop_table(ALL_FAKE_TABLES)
        self.db.create_table(ALL_FAKE_TABLES)
        self.te = CONFIGURED_TE_ENGINE_CLS()
        self.te.start(ALL_FAKE_TABLES, lambda: self.db)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        """Tear down resources."""
        try:
            self.te.close()
        except Exception:
            pass
        try:
            self.db.drop_table(ALL_FAKE_TABLES)
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass

    def test_end_to_end_view_insert_commit_query_lifecycle(self) -> None:
        """Verify full lifecycle: view_set -> commit_all -> view_get -> view_get_multiple."""
        joins: JoinsType = (
            (fake_tbl_parent.pid, fake_tbl_child.pid, 1),
        )

        v1 = self.te.view_set(joins, (None, "ProjectRoot", None, None, "ModuleA"))
        v2 = self.te.view_set(joins, (None, "ProjectRoot", None, None, "ModuleB"))

        self.assertEqual(v1, (1, "ProjectRoot", 1, 1, "ModuleA"))
        self.assertEqual(v2, (2, "ProjectRoot", 2, 2, "ModuleB"))

        self.te.commit_all()

        self.te.start(ALL_FAKE_TABLES, lambda: self.db)

        res_v1 = self.te.view_get(joins, (None, "ProjectRoot", None, None, "ModuleA"))
        self.assertEqual(res_v1, (1, "ProjectRoot", 1, 1, "ModuleA"))

        res_all = self.te.view_get_multiple(joins, (None, "ProjectRoot", None, None, None))
        self.assertEqual(len(res_all), 2)

    def test_monotonic_sequence_integrity_across_transactions(self) -> None:
        """Verify next_id never regresses or reuses IDs across multiple commit passes and restarts."""
        for i in range(1, 4):
            self.te.set(fake_tbl_simple.table_id, (None, f"item_{i}", i * 10))
        self.te.commit(fake_tbl_simple.table_id)

        r4 = self.te.set(fake_tbl_simple.table_id, (None, "item_4", 40))
        r5 = self.te.set(fake_tbl_simple.table_id, (None, "item_5", 50))
        self.assertEqual(r4[0], 4)
        self.assertEqual(r5[0], 5)
        self.te.commit(fake_tbl_simple.table_id)

        new_te = CONFIGURED_TE_ENGINE_CLS()
        new_te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            self.assertEqual(new_te.next_id[fake_tbl_simple.table_id], 6)
            r6 = new_te.set(fake_tbl_simple.table_id, (None, "item_6", 60))
            self.assertEqual(r6[0], 6)
        finally:
            new_te.close()

    def test_hash_deduplication_across_reconnect_and_commits(self) -> None:
        """Verify that AST hashes committed in cycle 1 are recognized in cycle 2 without recreation or duplicate inserts."""
        joins: JoinsType = ((fake_tbl_hroot.hid,),)

        # Cycle 1: Insert AST node with hash
        v1_row = self.te.view_set(joins, (None, "PersistentNode", 999))
        self.assertEqual(v1_row, (1, "PersistentNode", 999))
        self.te.commit_all()

        h = compute_ast_hash(joins, ("PersistentNode", 999))

        # Simulate Cycle 2: Start fresh Table Engine connection against the populated database
        cycle2_te = CONFIGURED_TE_ENGINE_CLS()
        cycle2_te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            # view_get should find the existing node
            got_row = cycle2_te.view_get(joins, (None, "PersistentNode", 999))
            self.assertEqual(got_row, (1, "PersistentNode", 999))

            # view_set should reuse existing ast_id=1 and NOT stage a new row
            v2_row = cycle2_te.view_set(joins, (None, "PersistentNode", 999))
            self.assertEqual(v2_row, (1, "PersistentNode", 999))

            # Queued set for hash table should be empty (not re-staged)
            self.assertEqual(len(cycle2_te.queued_set[fake_tbl_hash.table_id]), 0)

            # Commit should succeed cleanly without duplicate key error
            cycle2_te.commit_all()
        finally:
            cycle2_te.close()

    def test_multi_version_bridge_propagation(self) -> None:
        """Verify that unchanged bridge records propagate across versions without loss."""
        # Cycle 1: VID=1
        fnid = 1
        fid = 10
        self.te.set(fake_tbl_cached_bridge.table_id, (1, fnid, fid))
        self.te.commit_all()

        # Verify DB has VID=1
        db_row = self.db.select(fake_tbl_cached_bridge, (1, fnid, None))
        self.assertEqual(db_row, (1, fnid, fid))

        # Cycle 2: VID=2 (Simulate next version update)
        cycle2_te = CONFIGURED_TE_ENGINE_CLS()
        cycle2_te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            # Query Old_VID=1 bridge record (like processing_dirs does)
            old_bf = cycle2_te.get(fake_tbl_cached_bridge.table_id, (1, fnid, None))
            self.assertIsNotNone(old_bf)
            self.assertEqual(old_bf, (1, fnid, fid))

            # Propagate unchanged directory/file bridge to VID=2
            cycle2_te.set(fake_tbl_cached_bridge.table_id, (2, fnid, old_bf[2]))
            cycle2_te.commit_all()
        finally:
            cycle2_te.close()

        # Cycle 3: VID=3 (Simulate next version update)
        cycle3_te = CONFIGURED_TE_ENGINE_CLS()
        cycle3_te.start(ALL_FAKE_TABLES, lambda: self.db)
        try:
            # Query Old_VID=2 bridge record
            old_bf = cycle3_te.get(fake_tbl_cached_bridge.table_id, (2, fnid, None))
            self.assertIsNotNone(old_bf)
            self.assertEqual(old_bf, (2, fnid, fid))

            # Propagate unchanged directory/file bridge to VID=3
            cycle3_te.set(fake_tbl_cached_bridge.table_id, (3, fnid, old_bf[2]))
            cycle3_te.commit_all()
        finally:
            cycle3_te.close()

        # Verify all 3 versions exist in DB
        for v in (1, 2, 3):
            row = self.db.select(fake_tbl_cached_bridge, (v, fnid, None))
            self.assertEqual(row, (v, fnid, fid))

    def test_tablehandling_astt_sanitization(self) -> None:
        """Verify TableHandling strictly sanitizes ASTT enums to SafeDataType before reaching TE/DB."""
        from core.globalstuff import ASTT, REF_FILE
        from core.TableHandling import to_safe_data, normalize_data_tuple, ChangeSet
        from core.DBLayout import m_ast

        # 1. to_safe_data unwrap test
        self.assertIs(type(to_safe_data(ASTT.C_struct)), int)
        self.assertEqual(to_safe_data(ASTT.C_struct), int(ASTT.C_struct))
        self.assertIs(type(to_safe_data(ASTT.C_structnotbind)), int)

        # 2. normalize_data_tuple test
        tup = (None, "task_struct", ASTT.C_struct)
        normalized = normalize_data_tuple(tup)
        self.assertIs(type(normalized[2]), int)
        self.assertEqual(normalized[2], int(ASTT.C_struct))

        # 3. ChangeSet resolve_ref fast-path with REF_FILE & ASTT
        old_te = G.TE
        G.TE = self.te
        try:
            if m_ast.table_id not in self.te.tables:
                self.te.tables[m_ast.table_id] = m_ast
                self.te.queued_set[m_ast.table_id] = {}
                self.te.next_id[m_ast.table_id] = 1

            cs = ChangeSet("A\ttest.c")
            route = (REF_FILE, "include/linux/sched.h", "task_struct", ASTT.C_struct)
            resolved = cs.resolve_ref((m_ast.table_id, 0), route)
            self.assertIsNotNone(resolved)
            self.assertIs(type(resolved), int)

            # Verify that any staged row in TE has SafeDataType (int, not ASTT)
            staged = self.te.queued_set[m_ast.table_id]
            for val in staged.values():
                if isinstance(val, tuple):
                    for col in val:
                        self.assertNotIsInstance(col, ASTT)
        finally:
            G.TE = old_te

    def test_order_changed_files_dag(self) -> None:
        """Verify order_changed_files prioritizes headers and resolves include dependencies."""
        from pipeline.source_order import order_changed_files
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            # Create files: a.h includes b.h; c.c includes a.h; d.h has circular include with e.h
            inc_dir = os.path.join(tmpdir, "include")
            os.makedirs(inc_dir, exist_ok=True)
            src_dir = os.path.join(tmpdir, "kernel")
            os.makedirs(src_dir, exist_ok=True)

            with open(os.path.join(inc_dir, "b.h"), "w") as f:
                f.write("// Base header b.h\nstruct B { int b; };\n")
            with open(os.path.join(inc_dir, "a.h"), "w") as f:
                f.write('#include "b.h"\nstruct A { struct B b; };\n')
            with open(os.path.join(inc_dir, "d.h"), "w") as f:
                f.write('#include "e.h"\n')
            with open(os.path.join(inc_dir, "e.h"), "w") as f:
                f.write('#include "d.h"\n')
            with open(os.path.join(src_dir, "main.c"), "w") as f:
                f.write('#include "a.h"\nint main() { return 0; }\n')

            files = [
                "M\tkernel/main.c",
                "M\tinclude/a.h",
                "M\tinclude/d.h",
                "M\tinclude/e.h",
                "M\tinclude/b.h",
            ]
            ordered = order_changed_files(files, tmpdir)
            ordered_paths = [x.split("\t")[-1] for x in ordered]

            # All headers must come before main.c
            self.assertEqual(ordered_paths[-1], "kernel/main.c")
            # b.h must come before a.h
            self.assertLess(ordered_paths.index("include/b.h"), ordered_paths.index("include/a.h"))
            # Both cyclic headers must be included
            self.assertIn("include/d.h", ordered_paths)
            self.assertIn("include/e.h", ordered_paths)

    def test_tablehandling_out_of_order_execution(self) -> None:
        """Verify ChangeSet executes resolvable operations out-of-order past deferred references."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_ast, m_file_name
        from core.globalstuff import ASTT, REF_FILE, REF_POS
        from core.GreatProcessor import GreatProcessor

        old_te = G.TE
        from core.DBLayout import m_ast, m_ast_hash, m_ast_container, m_file_name
        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_ast, m_ast_hash, m_ast_container, m_file_name):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()

            # Create foreign ChangeSet that is active but not processed
            foreign_cs = ChangeSet("A\tforeign.h")
            foreign_cs.gp = mock_gp
            mock_gp.ChangeSet_Dict["foreign.h"] = foreign_cs

            # Create consumer ChangeSet
            consumer_cs = ChangeSet("A\tconsumer.c")
            consumer_cs.gp = mock_gp

            # Op 0: Resolvable m_file_name insert
            consumer_cs.store(m_file_name.set(None, "consumer.c"))
            # Op 1: Unresolvable REF_FILE pointing to symbol in incomplete foreign.h
            with consumer_cs("op1"):
                ref_tuple = consumer_cs.ref(m_ast.ast_id, REF_FILE, "foreign.h", "unresolved_struct", int(ASTT.C_struct))
                consumer_cs.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "local_alias", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref_tuple))
            # Op 2: Resolvable independent m_ast insert defining a published symbol
            with consumer_cs("op2"):
                consumer_cs.store(m_ast.view(((m_ast.ast_id,),), None, "independent_func", int(ASTT.C_functionproto)))
            consumer_cs.symbol_dict[("independent_func", int(ASTT.C_functionproto))] = 2

            # Execute: should return False (since op 1 is unresolvable), but op 0 and op 2 must execute!
            success = consumer_cs.execute()
            self.assertFalse(success)
            self.assertEqual(consumer_cs.blocked_on, "foreign.h")
            self.assertEqual(consumer_cs.unresolved_indices, {1})

            # Verify op 0 and op 2 produced results in cs_result
            self.assertIsNotNone(consumer_cs.cs_result[0])
            self.assertIsNone(consumer_cs.cs_result[1])
            self.assertIsNotNone(consumer_cs.cs_result[2])

            # Verify op 2 is queryable via symbol_dict
            val = consumer_cs._get_value_at((m_ast.table_id, 0), 2)
            self.assertIsNotNone(val)
        finally:
            G.TE = old_te

    def test_tablehandling_cycle_breaking(self) -> None:
        """Verify force_stubs=True breaks circular dependency deadlocks by force-staging notbind stubs."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_ast, m_ast_hash, m_ast_container
        from core.globalstuff import ASTT, REF_FILE
        from core.GreatProcessor import GreatProcessor

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_ast, m_ast_hash, m_ast_container):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()

            # cs_a needs struct_b from file_b
            cs_a = ChangeSet("A\tfile_a.h")
            cs_a.gp = mock_gp
            mock_gp.ChangeSet_Dict["file_a.h"] = cs_a

            # cs_b needs struct_a from file_a
            cs_b = ChangeSet("A\tfile_b.h")
            cs_b.gp = mock_gp
            mock_gp.ChangeSet_Dict["file_b.h"] = cs_b

            ref_b = cs_a.ref(m_ast.ast_id, REF_FILE, "file_b.h", "struct_b", int(ASTT.C_struct))
            cs_a.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_b", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref_b))

            ref_a = cs_b.ref(m_ast.ast_id, REF_FILE, "file_a.h", "struct_a", int(ASTT.C_struct))
            cs_b.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_a", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref_a))

            # Without force_stubs, both cannot execute
            self.assertFalse(cs_a.execute())
            self.assertFalse(cs_b.execute())

            # Deadlock breaker: call execute(force_stubs=True) on cs_a
            success_a = cs_a.execute(force_stubs=True)
            self.assertTrue(success_a)
            self.assertTrue(cs_a.cs_processed)

            # Now cs_b can execute and complete
            success_b = cs_b.execute(force_stubs=True)
            self.assertTrue(success_b)
            self.assertTrue(cs_b.cs_processed)
        finally:
            G.TE = old_te

    def test_dependency_scheduler_streaming_and_evacuation(self) -> None:
        """Verify DependencyScheduler streams batches, executes ready CSs, and preserves symbols across evacuation."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag
        from core.globalstuff import ASTT, REF_FILE
        from core.GreatProcessor import GreatProcessor
        from pipeline.scheduler import DependencyScheduler

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.queued_update[tbl.table_id] = []
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()

            scheduler = DependencyScheduler(mock_gp)

            # Batch 1: Header defining a struct
            cs_header = ChangeSet("A\tmy_header.h")
            cs_header.gp = mock_gp
            with cs_header("def"):
                cs_header.store(m_ast.view(((m_ast.ast_id,),), None, "my_struct", int(ASTT.C_struct)))
            cs_header.symbol_dict[("my_struct", int(ASTT.C_struct))] = 0

            # Ingest Batch 1
            scheduler.ingest_batch({"my_header.h": cs_header})

            # my_header.h should be completed and evacuated in ChangeSet_Dict
            self.assertIn("my_header.h", scheduler.completed)
            evacuated_header = mock_gp.ChangeSet_Dict["my_header.h"]
            self.assertEqual(len(evacuated_header.cs), 0)  # Evacuated
            self.assertIn(("my_struct", int(ASTT.C_struct)), getattr(evacuated_header, "resolved_symbols", {}))

            # Batch 2: Consumer referencing my_struct from my_header.h
            cs_consumer = ChangeSet("A\tconsumer.c")
            cs_consumer.gp = mock_gp
            ref_struct = cs_consumer.ref(m_ast.ast_id, REF_FILE, "my_header.h", "my_struct", int(ASTT.C_struct))
            cs_consumer.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "consumer_alias", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref_struct))

            # Ingest Batch 2
            scheduler.ingest_batch({"consumer.c": cs_consumer})

            # consumer.c should execute and resolve my_struct from my_header.h's preserved resolved_symbols
            self.assertIn("consumer.c", scheduler.completed)
            self.assertEqual(scheduler.executed_count, 2)
            scheduler.finalize()
        finally:
            G.TE = old_te

    def test_dependency_scheduler_cycle_breaking(self) -> None:
        """Verify DependencyScheduler breaks circular deadlocks during finalize()."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag
        from core.globalstuff import ASTT, REF_FILE
        from core.GreatProcessor import GreatProcessor
        from pipeline.scheduler import DependencyScheduler

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.queued_update[tbl.table_id] = []
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()
            scheduler = DependencyScheduler(mock_gp)

            cs_a = ChangeSet("A\tcycle_a.h")
            cs_a.gp = mock_gp
            mock_gp.ChangeSet_Dict["cycle_a.h"] = cs_a

            cs_b = ChangeSet("A\tcycle_b.h")
            cs_b.gp = mock_gp
            mock_gp.ChangeSet_Dict["cycle_b.h"] = cs_b

            ref_b = cs_a.ref(m_ast.ast_id, REF_FILE, "cycle_b.h", "struct_b", int(ASTT.C_struct))
            cs_a.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_b", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref_b))

            ref_a = cs_b.ref(m_ast.ast_id, REF_FILE, "cycle_a.h", "struct_a", int(ASTT.C_struct))
            cs_b.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_a", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref_a))

            # Ingest both into scheduler
            scheduler.ingest_batch({"cycle_a.h": cs_a, "cycle_b.h": cs_b})

            # Both are mutually waiting so neither is completed yet
            self.assertNotIn("cycle_a.h", scheduler.completed)
            self.assertNotIn("cycle_b.h", scheduler.completed)

            # Finalize breaks the cycle
            scheduler.finalize()
            self.assertIn("cycle_a.h", scheduler.completed)
            self.assertIn("cycle_b.h", scheduler.completed)
        finally:
            G.TE = old_te

    def test_phase2_parallel_wave_dispatch(self) -> None:
        """Verify Phase 2 wave resolution executes multi-stage dependency DAG in waves."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag
        from core.globalstuff import ASTT, REF_FILE
        from core.GreatProcessor import GreatProcessor
        from pipeline.scheduler import execute_phase2_parallel_waves

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.queued_update[tbl.table_id] = []
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()

            # Create 5 files forming a 2-wave DAG
            # Wave 1: Two independent headers defining structs
            cs_h1 = ChangeSet("A\th1.h")
            cs_h1.gp = mock_gp
            cs_h1.store(m_ast.view(((m_ast.ast_id,),), None, "struct_1", int(ASTT.C_struct)))
            cs_h1.symbol_dict[("struct_1", int(ASTT.C_struct))] = 0
            mock_gp.ChangeSet_Dict["h1.h"] = cs_h1

            cs_h2 = ChangeSet("A\th2.h")
            cs_h2.gp = mock_gp
            cs_h2.store(m_ast.view(((m_ast.ast_id,),), None, "struct_2", int(ASTT.C_struct)))
            cs_h2.symbol_dict[("struct_2", int(ASTT.C_struct))] = 0
            mock_gp.ChangeSet_Dict["h2.h"] = cs_h2

            # Wave 2: Three consumers depending on h1.h and h2.h
            cs_c1 = ChangeSet("A\tc1.c")
            cs_c1.gp = mock_gp
            ref1 = cs_c1.ref(m_ast.ast_id, REF_FILE, "h1.h", "struct_1", int(ASTT.C_struct))
            cs_c1.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_c1", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref1))
            mock_gp.ChangeSet_Dict["c1.c"] = cs_c1

            cs_c2 = ChangeSet("A\tc2.c")
            cs_c2.gp = mock_gp
            ref2 = cs_c2.ref(m_ast.ast_id, REF_FILE, "h1.h", "struct_1", int(ASTT.C_struct))
            cs_c2.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_c2", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref2))
            mock_gp.ChangeSet_Dict["c2.c"] = cs_c2

            cs_c3 = ChangeSet("A\tc3.c")
            cs_c3.gp = mock_gp
            ref3 = cs_c3.ref(m_ast.ast_id, REF_FILE, "h2.h", "struct_2", int(ASTT.C_struct))
            cs_c3.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "alias_c3", int(ASTT.C_TypeRef), None, 0, int(ASTT.C_TypeRef), ref3))
            mock_gp.ChangeSet_Dict["c3.c"] = cs_c3

            # Execute Phase 2
            execute_phase2_parallel_waves(mock_gp)

            # All 5 files must be fully processed and completed
            for path in ("h1.h", "h2.h", "c1.c", "c2.c", "c3.c"):
                cs = mock_gp.ChangeSet_Dict[path]
                self.assertTrue(cs.cs_processed, f"{path} was not marked processed")
                self.assertEqual(len(cs.cs), 0, f"{path} buffers were not evacuated")
        finally:
            G.TE = old_te

    def test_phase2_wave_never_drops_blocked_operations(self) -> None:
        """Verify a wave file still blocked after its dependencies executed is stub-resolved, not evacuated.

        Regression: a reference to a changed file that never publishes the symbol (e.g. a Clang implicit
        declaration attributed to a changed header) kept execute() returning False; the wave evacuated the
        ChangeSet anyway and silently dropped every operation depending on it (tags, definitions, refs).
        """
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag
        from core.globalstuff import ASTT, REF_FILE
        from core.GreatProcessor import GreatProcessor
        from pipeline.scheduler import execute_phase2_parallel_waves

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_file_name, m_bridge_file, m_ast, m_ast_hash, m_ast_container, m_bridge_tag, m_tag):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.queued_update[tbl.table_id] = []
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()
            # The changed header is part of this update but never yields a ChangeSet publishing the symbol
            mock_gp._changed_paths_set = {"include/linux/changed.h", "kernel/user.c"}

            cs_c = ChangeSet("M\tkernel/user.c")
            cs_c.gp = mock_gp
            ref = cs_c.ref(m_ast.ast_id, REF_FILE, "include/linux/changed.h", "implicit_fn", int(ASTT.C_functionproto))
            cs_c.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, "user_fn", int(ASTT.C_functionproto), None, 0, int(ASTT.C_CallExpr), ref))
            mock_gp.ChangeSet_Dict["kernel/user.c"] = cs_c

            self.assertFalse(cs_c.execute(), "the reference must block while the header is in flight")
            execute_phase2_parallel_waves(mock_gp)

            self.assertTrue(cs_c.cs_processed)
            row = self.te.get(m_ast.table_id, (None, "user_fn", int(ASTT.C_functionproto)))
            self.assertIsNotNone(row, "the blocked definition was dropped instead of resolved with a stub")
            stub = self.te.get(m_ast.table_id, (None, "implicit_fn", int(ASTT.C_functionprotnotbind)))
            self.assertIsNotNone(stub)
        finally:
            G.TE = old_te

    def test_db_backed_unchanged_file_symbol_resolution(self) -> None:
        """Verify resolve_ref fetches symbols from DB for unchanged files without calling safe_get_cs."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_file_name, m_bridge_file, m_bridge_tag, m_tag, m_ast, m_ast_hash
        from core.globalstuff import ASTT, REF_FILE
        from core.GreatProcessor import GreatProcessor

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_file_name, m_bridge_file, m_bridge_tag, m_tag, m_ast, m_ast_hash):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.queued_update[tbl.table_id] = []
                    self.te.next_id[tbl.table_id] = 1

            # Seed an "unchanged" header in the DB / TE
            # 1. m_file_name
            fn_row = self.te.set(m_file_name.table_id, (None, "include/linux/unchanged.h"))
            fnid = fn_row[0]
            # 2. m_bridge_file for Old_VID=1
            self.te.set(m_bridge_file.table_id, (1, fnid, 50))  # vid=1, fnid, fid=50
            # 3. m_ast symbol
            ast_row = self.te.set(m_ast.table_id, (None, "unchanged_type", int(ASTT.C_struct)))
            assigned_ast_id = ast_row[0]
            # 4. m_tag
            self.te.set(m_tag.table_id, (100, b"h" * 32, assigned_ast_id, 0, 0))
            # 5. m_bridge_tag linking fid=50 -> tag_id=100
            self.te.set(m_bridge_tag.table_id, (50, 100, 1, 10, 1, 20))
            self.te.commit_all()

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()
            mock_gp.VID = 2
            mock_gp.Old_VID = 1

            # Test get_file_symbols_from_db directly
            syms = mock_gp.get_file_symbols_from_db("include/linux/unchanged.h")
            self.assertIsNotNone(syms)
            self.assertEqual(syms.get(("unchanged_type", int(ASTT.C_struct))), assigned_ast_id)

            # Test ChangeSet.resolve_ref uses get_file_symbols_from_db
            cs = ChangeSet("A\tconsumer.c")
            cs.gp = mock_gp
            ref_val = cs.resolve_ref((m_ast.table_id, 0), [REF_FILE, "include/linux/unchanged.h", "unchanged_type", int(ASTT.C_struct)])
            self.assertEqual(ref_val, assigned_ast_id)

            # The same file changed in this update and not yet executed: its previous version must not answer
            changed_gp = GreatProcessor()
            changed_gp.init_cs_dict()
            changed_gp.VID = 2
            changed_gp.Old_VID = 1
            changed_gp._changed_paths_set = {"include/linux/unchanged.h"}
            self.assertIsNone(changed_gp.get_file_symbols_from_db("include/linux/unchanged.h"))
            self.assertNotIn("include/linux/unchanged.h", changed_gp.unchanged_symbol_cache)
        finally:
            G.TE = old_te

    def test_changeset_preprocess_ref_views(self) -> None:
        """Verify ChangeSet.preprocess_ref_views pre-unpacks intra-file OP_REF_VIEW into OP_VIEW_SET."""
        from core.TableHandling import ChangeSet
        from core.DBLayout import m_ast, m_ast_hash, m_ast_container
        from core.globalstuff import ASTT, OP_REF_VIEW, OP_VIEW_SET, REF_MULTI, REF_POS
        from core.GreatProcessor import GreatProcessor

        old_te = G.TE
        G.TE = self.te
        try:
            for tbl in (m_ast, m_ast_hash, m_ast_container):
                if tbl.table_id not in self.te.tables:
                    self.te.tables[tbl.table_id] = tbl
                    self.te.queued_set[tbl.table_id] = {}
                    self.te.queued_update[tbl.table_id] = []
                    self.te.next_id[tbl.table_id] = 1

            mock_gp = GreatProcessor()
            mock_gp.init_cs_dict()

            cs = ChangeSet("A\ttest.c")
            cs.gp = mock_gp

            # Store an AST node inside REF_MULTI / REF_POS context
            with cs(REF_MULTI):
                with cs(REF_POS):
                    cs.store(m_ast.view(((m_ast.ast_id,),), None, "param_x", int(ASTT.C_DeclRefExpr)))
                link = tuple(cs.route[-2:])

            # Store ref_view with dynamic schema pointing to intra-file link
            ref_view_op = m_ast.ref_view(
                ((m_ast.ast_id,),),
                None,
                "func_decl",
                int(ASTT.C_functionproto),
                (
                    ((m_ast.ast_id, None),),
                    (
                        (
                            ((m_ast.ast_id, m_ast_container.ast_id, 1),),
                            (None, ("rank",), m_ast.type_id, m_ast.ast_id),
                        ),
                    ),
                    tuple(link),
                ),
            )
            cs.store(ref_view_op)

            # Before preprocessing, op 1 is OP_REF_VIEW
            self.assertEqual(cs.cs[1][1], OP_REF_VIEW)

            # Preprocess ref views
            cs.preprocess_ref_views()

            # After preprocessing, op 1 is OP_VIEW_SET!
            self.assertEqual(cs.cs[1][1], OP_VIEW_SET)

            # And it executes successfully
            self.assertTrue(cs.execute())
            self.assertTrue(cs.cs_processed)
            self.assertEqual(cs.cs_result[0][1], "param_x")
            self.assertEqual(cs.cs_result[1][1], "func_decl")
        finally:
            G.TE = old_te


# =============================================================================
# CLI & Programmatic Test Runner
# =============================================================================

def run_integrity_tests(db_engine_name: str = "mock", te_engine_name: str = "cached") -> int:
    """Execute the integrity test suite with the specified DB and TableEngine backends.

    Args:
        db_engine_name: Target database backend ('mock', 'mariadb').
        te_engine_name: Target TableEngine backend ('cached', 'direct', 'tecacheddb', 'tedirectdb').

    Returns:
        0 if all tests pass, 1 if any tests fail.
    """
    global CONFIGURED_DB_ENGINE_CLS, CONFIGURED_TE_ENGINE_CLS

    # Resolve DB engine class
    CONFIGURED_DB_ENGINE_CLS = get_db_engine(db_engine_name)

    # Resolve TableEngine class
    CONFIGURED_TE_ENGINE_CLS = get_table_engine(te_engine_name)

    print(COLOR.cyan("=========================================================================================="))
    print(COLOR.cyan(f"[*] Running TableEngine & Database Integrity Test Suite"))
    print(COLOR.cyan(f"    - Database Engine    : {CONFIGURED_DB_ENGINE_CLS.__name__} ({db_engine_name})"))
    print(COLOR.cyan(f"    - Table Engine       : {CONFIGURED_TE_ENGINE_CLS.__name__} ({te_engine_name})"))
    print(COLOR.cyan(f"    - Fake Tables Prefix : _test_fake_* (Production DB is completely isolated)"))
    print(COLOR.cyan("=========================================================================================="))

    # Build and run unittest test suite
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(TestDBEngineIntegrity))
    suite.addTests(loader.loadTestsFromTestCase(TestTableEngineIntegrity))
    suite.addTests(loader.loadTestsFromTestCase(TestTECachedDBIntegrity))
    suite.addTests(loader.loadTestsFromTestCase(TestDBAndTEIntegration))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    if result.wasSuccessful():
        print(COLOR.green(f"\n[+] ALL {result.testsRun} INTEGRITY TESTS PASSED SUCCESSFULLY!"))
        print(COLOR.cyan("==========================================================================================\n"))
        return 0
    else:
        print(COLOR.red(f"\n[-] INTEGRITY TEST FAILURES: {len(result.failures)} failures, {len(result.errors)} errors."))
        print(COLOR.cyan("==========================================================================================\n"))
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TableEngine & Database Integrity Test Suite")
    parser.add_argument(
        "--db", "--db-engine",
        dest="db_engine",
        default="mock",
        choices=["mock", "mariadb"],
        help="Select Database backend engine for integrity testing (default: mock)",
    )
    parser.add_argument(
        "--te", "--table-engine",
        dest="table_engine",
        default="cached",
        choices=["cached", "tecacheddb", "direct", "tedirectdb"],
        help="Select Table Engine architecture backend (default: cached)",
    )
    args = parser.parse_args()
    sys.exit(run_integrity_tests(db_engine_name=args.db_engine, te_engine_name=args.table_engine))
