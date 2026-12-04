"""unit_test/test_table_engine.py - Generic Contract Verification Suite for Table Engines.

Validates all functions, caching strategies, deduplication behaviors, and architectural invariants
specified in table_engine/TE_API.md across both TEDirectDB and TECachedDB.

Test Architecture:
- Uses an isolated in-memory RecordingDriver (Spy) to intercept and assert outbound database payloads
  without connecting to a real database socket.
- Automatically discovers all TableEngine backends (TECachedDB, TEDirectDB) and synthesizes TestCase classes.
- Tests broken view construction, duplicate key deduplication, cross-chunk commit tracking,
  cryptographic hash pre-sorting, and extended cache capabilities.
- Every test uses granular `test_step` contexts with explicit diagnostic notes.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
import os
import sys
from types import TracebackType
from typing import Any, Callable, Sequence, Type
import unittest

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import core
from core.globalstuff import JoinsType, PointerType, SafeDataType
from core.TableHandling import Table
from db_engine.base import BaseDBEngine
from table_engine import TABLE_ENGINE_MAP, TEDirectDB, TECachedDB
from unit_test.harness import (
    TestTableCollection,
    test_feature,
    test_step,
    FeatureRegistry,
)


class RecordingDriver(BaseDBEngine):
    """In-memory recording spy driver that captures all outbound DB operations from TableEngine."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.inserts: list[tuple[str, tuple[tuple[Any, ...], ...]]] = []
        self.updates: list[tuple[str, tuple[tuple[Any, ...], ...]]] = []
        self.parallel_commits: list[list[tuple[str, tuple, tuple]]] = []
        self.select_calls: list[tuple[str, tuple[SafeDataType, ...]]] = []
        self.preload_calls: list[tuple[str, tuple[int, ...] | None, int | None]] = []
        self.next_ids: dict[str, int] = defaultdict(lambda: 1)
        self.select_returns: dict[tuple[str, tuple], tuple | None] = {}
        self.preload_returns: dict[str, list[tuple]] = defaultdict(list)
        self.table_sizes: dict[str, int] = {}
        self.size_calls: list[tuple[str, tuple[int, ...] | None, int | None]] = []
        self.view_select_returns: dict[tuple, tuple | None] = {}
        self.view_select_multiple_returns: dict[tuple, list[tuple]] = defaultdict(list)
        self.select_in_calls: list[tuple[str, int, tuple]] = []
        # Rows select_in() answers from (rows written by other nodes, not preloaded)
        self.db_rows: dict[str, list[tuple]] = defaultdict(list)
        # (table names, exception) select_preload() raises for those tables
        self.preload_error: tuple[set[str], BaseException] | None = None
        self.is_closed: bool = False

    def __enter__(self) -> RecordingDriver:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception_value: BaseException | None,
        exception_traceback: TracebackType | None,
    ) -> None:
        pass

    def close(self) -> None:
        self.is_closed = True
        self.calls.append(("close", (), {}))

    def get_next_id(self, table: Table) -> int:
        self.calls.append(("get_next_id", (table.table_name,), {}))
        return self.next_ids[table.table_name]

    def select(self, table: Table, data: tuple[SafeDataType, ...]) -> tuple[SafeDataType, ...] | None:
        self.calls.append(("select", (table.table_name, data), {}))
        self.select_calls.append((table.table_name, data))
        return self.select_returns.get((table.table_name, data))

    def select_in(self, table: Table, col_idx: int, values: Sequence[SafeDataType]) -> list[tuple[SafeDataType, ...]]:
        self.calls.append(("select_in", (table.table_name, col_idx, tuple(values)), {}))
        self.select_in_calls.append((table.table_name, col_idx, tuple(values)))
        wanted = set(values)
        return [row for row in self.db_rows.get(table.table_name, []) if row[col_idx] in wanted]

    def select_preload(
        self,
        table: Table,
        cached_columns: tuple[int, ...] | None = None,
        min_vid: int | None = None,
    ) -> list[tuple[SafeDataType, ...]]:
        self.calls.append(("select_preload", (table.table_name, cached_columns, min_vid), {}))
        self.preload_calls.append((table.table_name, cached_columns, min_vid))
        if self.preload_error is not None and table.table_name in self.preload_error[0]:
            raise self.preload_error[1]
        return list(self.preload_returns.get(table.table_name, []))

    def table_size(
        self,
        table: Table,
        cached_columns: tuple[int, ...] | None = None,
        min_vid: int | None = None,
    ) -> int:
        self.calls.append(("table_size", (table.table_name, cached_columns, min_vid), {}))
        self.size_calls.append((table.table_name, cached_columns, min_vid))
        return self.table_sizes.get(table.table_name, 0)

    def view_select(
        self,
        tables: Sequence[Table] | dict[int, Table],
        joins: JoinsType,
        columns: tuple[SafeDataType, ...],
    ) -> tuple[SafeDataType, ...] | None:
        self.calls.append(("view_select", (joins, columns), {}))
        return self.view_select_returns.get((joins, columns))

    def view_select_multiple(
        self,
        tables: Sequence[Table] | dict[int, Table],
        joins: JoinsType,
        columns: tuple[SafeDataType, ...],
    ) -> list[tuple[SafeDataType, ...]]:
        self.calls.append(("view_select_multiple", (joins, columns), {}))
        return list(self.view_select_multiple_returns.get((joins, columns), []))

    def insert(
        self,
        table: Table,
        data: tuple[tuple[SafeDataType, ...], ...] | tuple[SafeDataType, ...],
    ) -> None:
        if not data:
            return
        rows = (data,) if not isinstance(data[0], (tuple, list)) else tuple(data)
        self.calls.append(("insert", (table.table_name, rows), {}))
        self.inserts.append((table.table_name, rows))

    def update(
        self,
        table: Table,
        data: tuple[tuple[SafeDataType, ...], ...] | tuple[SafeDataType, ...],
    ) -> None:
        if not data:
            return
        rows = (data,) if not isinstance(data[0], (tuple, list)) else tuple(data)
        self.calls.append(("update", (table.table_name, rows), {}))
        self.updates.append((table.table_name, rows))

    def commit_tables_parallel(
        self,
        tables_data: Sequence[tuple[Table, Sequence[tuple], Sequence[tuple]]],
        max_workers: int | None = None,
    ) -> None:
        summary = [(t.table_name, tuple(ins), tuple(upd)) for t, ins, upd in tables_data]
        self.calls.append(("commit_tables_parallel", (summary, max_workers), {}))
        self.parallel_commits.append(summary)

    def create_table(self, tables: Sequence[Table] | Table) -> None:
        pass

    def drop_table(self, tables: Sequence[Table] | Table) -> None:
        pass

    def test_tables(self, tables: Sequence[Table] | Table) -> list[str] | None:
        return None

    def index_exists(self, index_name: str, table: Table) -> bool:
        return False

    def create_index(self, index_name: str, table: Table, rows: tuple[PointerType, ...]) -> None:
        pass

    def remove_index(self, index_name: str, table: Table) -> None:
        pass

    def create_indexes(
        self,
        indexes: Sequence[tuple[str, Table, tuple[PointerType, ...]]],
        max_workers: int | None = None,
    ) -> None:
        pass

    def remove_indexes(
        self,
        indexes: Sequence[tuple[str, Table]],
        max_workers: int | None = None,
    ) -> None:
        pass

    def verify_relational_integrity(self, tables: Sequence[Table]) -> dict[str, int]:
        return {}

    def query(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        dictionary: bool = True,
    ) -> list[dict[str, Any] | tuple[SafeDataType, ...]]:
        self.calls.append(("query", (sql, params, dictionary), {}))
        return []

    def query_one(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        dictionary: bool = True,
    ) -> dict[str, Any] | tuple[SafeDataType, ...] | None:
        self.calls.append(("query_one", (sql, params, dictionary), {}))
        return None

    def query_iter(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        dictionary: bool = True,
        chunk_size: int = 2000,
    ) -> Iterator[dict[str, Any] | tuple[SafeDataType, ...]]:
        self.calls.append(("query_iter", (sql, params, dictionary, chunk_size), {}))
        return iter(())

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> int:
        self.calls.append(("execute", (sql, params), {}))
        return 0

    def executemany(self, sql: str, params_seq: Sequence[Sequence[Any]]) -> int:
        self.calls.append(("executemany", (sql, params_seq), {}))
        return len(params_seq)


class GenericTableEngineTestCase:
    """Base generic contract test suite for any TableEngine implementation (TEDirectDB, TECachedDB)."""

    te_class: Type[TEDirectDB | TECachedDB]
    engine_name: str
    feature_registry: FeatureRegistry
    test_tables: TestTableCollection
    te: Any
    driver: RecordingDriver

    # Capability flags
    is_cached_engine: bool = False

    @classmethod
    def setUpClass(cls) -> None:
        """Initialize class-level feature registry and capability introspections."""
        cls.feature_registry = FeatureRegistry()
        cls.is_cached_engine = issubclass(cls.te_class, TECachedDB)

    def setUp(self) -> None:
        """Create fresh isolated TableEngine instance, RecordingDriver, and schema tables."""
        self.test_tables = TestTableCollection(prefix="t_")
        self.driver = RecordingDriver()

        # Initialize TableEngine
        self.te = self.te_class()
        self.te.start(self.test_tables.tables_list, lambda: self.driver)

    def tearDown(self) -> None:
        """Safely close engine."""
        if hasattr(self, "te") and self.te is not None:
            self.te.close()

    def reload_test_db(self) -> None:
        """Reset TableEngine and driver state on error to prevent cascading test pollution."""
        try:
            if hasattr(self, "te") and self.te is not None:
                self.te.close()
            self.driver = RecordingDriver()
            self.te = self.te_class()
            self.te.start(self.test_tables.tables_list, lambda: self.driver)
        except Exception as e:
            print(f"[!] TableEngine reload encountered an error on {self.engine_name}: {e}")

    # =========================================================================
    # 1. Lifecycle & Initialization
    # =========================================================================

    @test_feature("lifecycle_and_init")
    def test_01_lifecycle_and_start(self) -> None:
        """Verify TableEngine initialization, start(), start_new_db(), and close()."""
        with test_step("Instantiating isolated TableEngine and verifying empty state"):
            fresh_te = self.te_class()
            self.assertEqual(len(fresh_te.tables), 0)
            self.assertIsNone(fresh_te.db)

        with test_step("Calling start() with test schema and RecordingDriver factory"):
            fresh_driver = RecordingDriver()
            fresh_te.start(self.test_tables.tables_list, lambda: fresh_driver)
            self.assertEqual(len(fresh_te.tables), len(self.test_tables))
            self.assertIs(fresh_te.db, fresh_driver)

        with test_step("Calling start_new_db() to rotate DB connection handle"):
            second_driver = RecordingDriver()
            fresh_te.start_new_db(lambda: second_driver)
            self.assertIs(fresh_te.db, second_driver)
            self.assertTrue(fresh_driver.is_closed, "Expected first driver handle to be closed cleanly")

        with test_step("Calling start_new_db(is_worker=True) to simulate worker DB rotation"):
            worker_driver = RecordingDriver()
            fresh_te.start_new_db(lambda: worker_driver, is_worker=True)
            self.assertIs(fresh_te.db, worker_driver)
            self.assertFalse(fresh_te.async_commits)
            self.assertIsNone(fresh_te._pending)
            self.assertTrue(second_driver.is_closed, "Expected second driver handle to be closed cleanly")

        with test_step("Calling close() to release DB handle"):
            fresh_te.close()
            self.assertTrue(worker_driver.is_closed)
            self.assertIsNone(fresh_te.db)

    # =========================================================================
    # 2. Single-Table Operations & Deduplication
    # =========================================================================

    @test_feature("set_and_get_staged", depends_on=["lifecycle_and_init"])
    def test_02_set_and_get_staged(self) -> None:
        """Verify set() stages row in memory and get() resolves it without DB queries."""
        t_fn = self.test_tables.t_file_name

        with test_step("Calling set() with auto-increment generation (None at PK position)"):
            row = self.te.set(t_fn.table_id, (None, "kernel/sched.c"))
            self.assertEqual(row, (1, "kernel/sched.c"))

        with test_step(
            "Calling get() to query staged row by primary key",
            diagnostic="TableEngine must resolve newly staged rows from memory without issuing a DB select query.",
        ):
            queried = self.te.get(t_fn.table_id, (1, None))
            self.assertEqual(queried, (1, "kernel/sched.c"))
            self.assertEqual(
                len(self.driver.select_calls),
                0,
                "Expected 0 DB select calls when querying staged in-memory row",
            )

        with test_step(
            "Verifying emptiness guard on non-existent query",
            diagnostic="Empty table with auto-increment and next_id <= 1 must return None without querying DB.",
        ):
            t_cred = self.test_tables.t_credits_entry
            res_none = self.te.get(t_cred.table_id, (None, "Nobody", "nobody@kernel.org", None, None, None, None, None))
            self.assertIsNone(res_none)

    @test_feature("no_duplicate_deduplication", depends_on=["set_and_get_staged"])
    def test_03_no_duplicate_deduplication(self) -> None:
        """Verify no_duplicate=True tables deduplicate rows and reuse assigned IDs."""
        t_fn = self.test_tables.t_file_name
        self.assertTrue(t_fn.no_duplicate, "t_file_name must have no_duplicate=True")

        with test_step("First set() for unique file path"):
            row1 = self.te.set(t_fn.table_id, (None, "kernel/sched/core.c"))
            self.assertEqual(row1, (1, "kernel/sched/core.c"))
            self.assertEqual(self.te.next_id[t_fn.table_id], 2)

        with test_step(
            "Second set() with identical file path asserts assigned_id is reused without incrementing next_id",
            diagnostic=(
                "Failure indicates no_duplicate key lookup in staged/cached memory failed, "
                "allocating a duplicate ID instead of returning existing assigned_id."
            ),
        ):
            row2 = self.te.set(t_fn.table_id, (None, "kernel/sched/core.c"))
            self.assertEqual(row2, (1, "kernel/sched/core.c"))
            self.assertEqual(
                self.te.next_id[t_fn.table_id],
                2,
                "next_id should NOT increment when setting an existing duplicate key",
            )

        with test_step(
            "Calling commit() and verifying payload row format reconstruction (assigned_id, *data_key)",
            diagnostic="On commit, no_duplicate rows must be reconstructed as (assigned_id, *data_key) for db.insert().",
        ):
            self.te.commit(t_fn.table_id)
            self.assertEqual(len(self.driver.inserts), 1)
            tbl_name, payload = self.driver.inserts[0]
            self.assertEqual(tbl_name, t_fn.table_name)
            self.assertEqual(payload, ((1, "kernel/sched/core.c"),))

    @test_feature("duplicate_primary_key_rejection", depends_on=["set_and_get_staged"])
    def test_04_duplicate_primary_key_rejection(self) -> None:
        """Verify set() rejects duplicate primary keys with ValueError; update() must be used instead."""
        t_bridge = self.test_tables.t_bridge_file

        with test_step("Setting initial row with explicit multi-column primary key"):
            row1 = self.te.set(t_bridge.table_id, (1, 10, 100))
            self.assertEqual(row1, (1, 10, 100))

        with test_step(
            "Asserting duplicate set() with identical primary key raises ValueError",
            diagnostic=(
                "TableEngine must enforce database primary key uniqueness rules and raise ValueError "
                "when set() is called on an existing primary key. Callers must use update() to modify existing records."
            ),
        ):
            with self.assertRaises(ValueError) as ctx:
                self.te.set(t_bridge.table_id, (1, 10, 200))
            self.assertIn("duplicate", str(ctx.exception).lower())

        with test_step("Modifying existing record via update() succeeds"):
            upd_row = self.te.update(t_bridge.table_id, (1, 10, 200))
            self.assertEqual(upd_row, (1, 10, 200))

        with test_step("Calling commit() and verifying exactly 1 insert and 1 update dispatched"):
            self.te.commit(t_bridge.table_id)
            self.assertEqual(len(self.driver.inserts), 1)
            tbl_name, payload = self.driver.inserts[0]
            self.assertEqual(tbl_name, t_bridge.table_name)
            self.assertEqual(payload[0], (1, 10, 100))

            self.assertEqual(len(self.driver.updates), 1)
            upd_tbl, upd_payload = self.driver.updates[0]
            self.assertEqual(upd_tbl, t_bridge.table_name)
            self.assertEqual(upd_payload[0], (1, 10, 200))

    @test_feature("update_and_staging", depends_on=["set_and_get_staged"])
    def test_05_update_and_staging(self) -> None:
        """Verify update() stages modifications and commit() flushes to db.update()."""
        t_fn = self.test_tables.t_file_name

        with test_step("Staging row update via update()"):
            self.te.update(t_fn.table_id, (1, "kernel/sched_modified.c"))
            self.assertEqual(len(self.te.queued_update[t_fn.table_id]), 1)

        with test_step("Flushing update via commit()"):
            self.te.commit(t_fn.table_id)
            self.assertEqual(len(self.driver.updates), 1)
            tbl_name, payload = self.driver.updates[0]
            self.assertEqual(tbl_name, t_fn.table_name)
            self.assertEqual(payload, ((1, "kernel/sched_modified.c"),))
            self.assertEqual(len(self.te.queued_update[t_fn.table_id]), 0)

    @test_feature("cross_chunk_deduplication", depends_on=["no_duplicate_deduplication"])
    def test_06_cross_chunk_deduplication(self) -> None:
        """Verify cross-chunk deduplication tracking (_committed_nodup_keys and _committed_pks)."""
        t_fn = self.test_tables.t_file_name

        with test_step("Cycle 1: Set and commit a unique path in first chunk"):
            self.te.set(t_fn.table_id, (None, "fs/inode.c"))
            self.te.commit(t_fn.table_id)
            self.assertEqual(len(self.driver.inserts), 1)

        with test_step(
            "Cycle 2: Set identical path in subsequent chunk and verify no duplicate insert occurs",
            diagnostic=(
                "TableEngine must maintain _committed_nodup_keys across intermediate commits, "
                "filtering out previously committed keys so duplicate INSERT INTO statements are not sent."
            ),
        ):
            res_cycle2 = self.te.set(t_fn.table_id, (None, "fs/inode.c"))
            self.assertEqual(res_cycle2[0], 1, "Should reuse committed ID 1")

            self.te.commit(t_fn.table_id)
            # Inserts count should still be 1 (filtered out)
            self.assertEqual(
                len(self.driver.inserts),
                1,
                "Expected no additional db.insert call for previously committed key",
            )

    # =========================================================================
    # 3. Relational Views & Broken View Construction
    # =========================================================================

    @test_feature("view_set_decomposition", depends_on=["set_and_get_staged"])
    def test_07_view_set_decomposition(self) -> None:
        """Verify multi-table view_set decomposes rows across constituent tables and caches view IDs."""
        t_file = self.test_tables.t_file
        t_bridge = self.test_tables.t_bridge_file

        joins: JoinsType = (
            ((t_file.table_id, 0), (t_bridge.table_id, 2), 1),
        )

        with test_step("Executing view_set with concatenated multi-table columns"):
            # Columns: 3 columns for t_file + 3 columns for t_bridge = 6 columns
            # t_file: (blob_id (None), blob_hash, ftype)
            # t_bridge: (commit_id, fnid, blob_id (None))
            file_cols = [None, b"\xaa" * 20, 1]
            bridge_cols = [1, 10, None]
            joined_cols = tuple(file_cols + bridge_cols)

            result = self.te.view_set(joins, joined_cols)
            self.assertIsNotNone(result)
            self.assertEqual(result[0], 1, "Expected view_id 1 assigned to t_file PK")
            self.assertEqual(result[5], 1, "Expected view_id 1 decomposed into t_bridge blob_id position")

        with test_step("Verifying constituent rows were decomposed and staged in queued_set"):
            self.assertIn((b"\xaa" * 20, 1), self.te.queued_set[t_file.table_id])
            self.assertEqual(self.te.queued_set[t_file.table_id][(b"\xaa" * 20, 1)], 1)
            self.assertIn((1, 10), self.te.queued_set[t_bridge.table_id])
            self.assertEqual(self.te.queued_set[t_bridge.table_id][(1, 10)], (1, 10, 1))

        with test_step("Executing duplicate view_set asserts view_id is returned from queued_view cache"):
            result_dup = self.te.view_set(joins, joined_cols)
            self.assertEqual(result_dup[0], 1)
            self.assertEqual(self.te.next_id[t_file.table_id], 2, "next_id must not increment for cached view")

    @test_feature("ast_view_hash_deduplication", depends_on=["view_set_decomposition"])
    def test_08_ast_view_hash_deduplication(self) -> None:
        """Verify AST node views rooted at tables with hashing_table reuse ast_id via SHA-256 hash match."""
        t_ast = self.test_tables.t_ast
        t_hash = self.test_tables.t_ast_hash

        joins: JoinsType = (((t_ast.table_id, 0),),)

        with test_step("Executing initial view_set for AST node"):
            ast_cols = (None, "my_func", 1)  # ast_id, name, type_id
            res1 = self.te.view_set(joins, ast_cols)
            self.assertEqual(res1[0], 1)

        with test_step(
            "Executing duplicate structural view_set asserts SHA-256 hash match reuses ast_id",
            diagnostic="TableEngine must compute compute_ast_hash and reuse existing ast_id for identical AST views.",
        ):
            res2 = self.te.view_set(joins, ast_cols)
            self.assertEqual(res2[0], 1, "Expected duplicate structural AST view to reuse ast_id 1")
            self.assertEqual(self.te.next_id[t_ast.table_id], 2)

    @test_feature("broken_view_construction", depends_on=["view_set_decomposition"])
    def test_09_broken_view_construction(self) -> None:
        """Verify constructing broken views raises explicit exceptions identifying malformed components."""
        t_sec = self.test_tables.t_maintainer_section
        t_pat = self.test_tables.t_maintainer_pattern

        with test_step(
            "Asserting join graph with unregistered table ID raises KeyError",
            diagnostic="TableEngine must reject joins referencing table IDs not in self.tables with KeyError.",
        ):
            broken_joins: JoinsType = (((99999, 0), (t_pat.table_id, 0), 1),)
            valid_cols = (None,) * (t_sec.length + t_pat.length)
            with self.assertRaises(KeyError) as ctx:
                self.te.view_set(broken_joins, valid_cols)
            self.assertIn("99999", str(ctx.exception))

        with test_step(
            "Asserting empty join graph raises IndexError",
            diagnostic="TableEngine must reject empty join tuples joins=() with IndexError.",
        ):
            with self.assertRaises(IndexError):
                self.te.view_set((), (None, "data"))

        with test_step(
            "Asserting column count mismatch (columns length < required join length) raises IndexError",
            diagnostic="Passing fewer columns than required across the join graph must fail during decomposition.",
        ):
            valid_joins: JoinsType = (((t_sec.table_id, 0), (t_pat.table_id, 0), 1),)
            short_cols = (None, 1, "too_few_columns")
            with self.assertRaises(IndexError):
                self.te.view_set(valid_joins, short_cols)

    # =========================================================================
    # 4. Commit Protocol & Batch Transformation
    # =========================================================================

    @test_feature("commit_all_parallel_dispatch", depends_on=["set_and_get_staged"])
    def test_10_commit_all_parallel_dispatch(self) -> None:
        """Verify commit_all() flushes multi-table staged buffers via db.commit_tables_parallel()."""
        t_fn = self.test_tables.t_file_name
        t_blob = self.test_tables.t_file_blob

        with test_step("Staging operations across multiple tables"):
            self.te.set(t_fn.table_id, (None, "lib/string.c"))
            self.te.set(t_blob.table_id, (None, b"\x11" * 20, 1))
            self.te.update(t_fn.table_id, (10, "lib/string_opt.c"))

        with test_step("Calling commit_all() and asserting dispatch to commit_tables_parallel"):
            self.te.commit_all(max_workers=2)
            self.assertEqual(len(self.driver.parallel_commits), 1)
            commit_summary = self.driver.parallel_commits[0]
            comm_tbl_names = [item[0] for item in commit_summary]
            self.assertIn(t_fn.table_name, comm_tbl_names)
            self.assertIn(t_blob.table_name, comm_tbl_names)

        with test_step("Verifying all queued buffers are empty after commit_all()"):
            self.assertEqual(len(self.te.queued_set[t_fn.table_id]), 0)
            self.assertEqual(len(self.te.queued_set[t_blob.table_id]), 0)
            self.assertEqual(len(self.te.queued_update[t_fn.table_id]), 0)

    @test_feature("cryptographic_hash_presorting", depends_on=["duplicate_primary_key_rejection"])
    def test_11_cryptographic_hash_presorting(self) -> None:
        """Verify batch insert payloads on tables with hash primary keys are pre-sorted in ascending order."""
        t_hash = self.test_tables.t_ast_hash

        with test_step("Staging rows with pseudo-random unsorted binary hashes"):
            hashes = [
                b"\xff" * 32,
                b"\x11" * 32,
                b"\x88" * 32,
                b"\x05" * 32,
            ]
            for h in hashes:
                self.te.set(t_hash.table_id, (h, 1))

        with test_step(
            "Calling commit() and verifying payload rows are sorted by primary key",
            diagnostic="TableEngine must pre-sort cryptographic hash batch payloads to optimize B+Tree leaf insertion.",
        ):
            self.te.commit(t_hash.table_id)
            self.assertEqual(len(self.driver.inserts), 1)
            _, payload = self.driver.inserts[0]
            pks = [row[0] for row in payload]
            self.assertEqual(pks, sorted(hashes), "Payload rows must be ordered in ascending primary key order")

    # =========================================================================
    # 5. Extended Cache Capabilities (TECachedDB specific)
    # =========================================================================

    @test_feature("cache_preload_startup", depends_on=["lifecycle_and_init"])
    def test_12_cache_preload_startup(self) -> None:
        """Verify TECachedDB preloading pushes selective column projection and version window predicates."""
        if not self.is_cached_engine:
            raise unittest.SkipTest(f"SKIPPED: Extended in-memory caching is not applicable to '{self.engine_name}'.")

        t_fn = self.test_tables.t_file_name
        t_hash = self.test_tables.t_ast_hash

        with test_step("Configuring mock preloaded rows in RecordingDriver"):
            fresh_driver = RecordingDriver()
            fresh_driver.preload_returns[t_fn.table_name] = [(1, "fs/ext4/super.c"), (2, "fs/ext4/inode.c")]
            fresh_driver.preload_returns[t_hash.table_name] = [(b"\x12" * 32, 1)]

        with test_step("Starting TECachedDB and asserting select_preload calls"):
            fresh_te = self.te_class()
            fresh_te.start(self.test_tables.tables_list, lambda: fresh_driver)

            # Assert select_preload was called for cached tables
            preload_tables = [item[0] for item in fresh_driver.preload_calls]
            self.assertIn(t_fn.table_name, preload_tables)
            self.assertIn(t_hash.table_name, preload_tables)

        with test_step("Verifying preloaded rows were populated in in-memory cache and indices"):
            cached_row = fresh_te.get(t_fn.table_id, (1, None))
            self.assertEqual(cached_row, (1, "fs/ext4/super.c"))
            fresh_te.close()

    @test_feature("zero_db_queries_on_cache_hits", depends_on=["cache_preload_startup"])
    def test_13_zero_db_queries_on_cache_hits(self) -> None:
        """Verify Primary Key, deduplication, and column index lookups hit in-memory without querying DB."""
        if not self.is_cached_engine:
            raise unittest.SkipTest(f"SKIPPED: Extended in-memory caching is not applicable to '{self.engine_name}'.")

        t_fn = self.test_tables.t_file_name

        with test_step("Preloading row into TECachedDB"):
            fresh_driver = RecordingDriver()
            fresh_driver.preload_returns[t_fn.table_name] = [(10, "init/main.c"), (11, "init/version.c")]
            fresh_te = self.te_class()
            fresh_te.start(self.test_tables.tables_list, lambda: fresh_driver)

        with test_step(
            "Querying by Primary Key asserts 0 DB select calls",
            diagnostic="Cached row lookup by primary key must hit _pk_index in O(1) without touching DB.",
        ):
            row_pk = fresh_te.get(t_fn.table_id, (10, None))
            self.assertEqual(row_pk, (10, "init/main.c"))
            self.assertEqual(len(fresh_driver.select_calls), 0)

        with test_step(
            "Querying by deduplication key (columns[1:]) asserts 0 DB select calls",
            diagnostic="Cached row lookup by unique data key must hit _nodup_index without touching DB.",
        ):
            row_nodup = fresh_te.get(t_fn.table_id, (None, "init/version.c"))
            self.assertEqual(row_nodup, (11, "init/version.c"))
            self.assertEqual(len(fresh_driver.select_calls), 0)

        fresh_te.close()

    @test_feature("cache_mutation_sync", depends_on=["zero_db_queries_on_cache_hits"])
    def test_14_cache_mutation_sync(self) -> None:
        """Verify set() and update() keep in-memory row storage and indices strictly synchronized."""
        if not self.is_cached_engine:
            raise unittest.SkipTest(f"SKIPPED: Extended in-memory caching is not applicable to '{self.engine_name}'.")

        t_fn = self.test_tables.t_file_name

        with test_step("Calling set() asserts immediate availability in cache and indices"):
            self.te.set(t_fn.table_id, (None, "kernel/panic.c"))
            self.assertIn(1, self.te._pk_index[t_fn.table_id])
            cached = self.te.get(t_fn.table_id, (1, None))
            self.assertEqual(cached, (1, "kernel/panic.c"))

        with test_step(
            "Calling update() asserts old index values are purged and new values re-indexed",
            diagnostic="update() must call _unindex_row and _index_row to maintain index consistency.",
        ):
            self.te.update(t_fn.table_id, (1, "kernel/panic_modified.c"))
            updated_row = self.te.get(t_fn.table_id, (1, None))
            self.assertEqual(updated_row, (1, "kernel/panic_modified.c"))
            self.assertIn(("kernel/panic_modified.c",), self.te._nodup_index[t_fn.table_id])

    @test_feature("cache_purge_and_teardown", depends_on=["zero_db_queries_on_cache_hits"])
    def test_15_cache_purge_and_teardown(self) -> None:
        """Verify clear_cache() and commit_all(update_in_mem_indexes=False) purge in-memory indices."""
        if not self.is_cached_engine:
            raise unittest.SkipTest(f"SKIPPED: Extended in-memory caching is not applicable to '{self.engine_name}'.")

        t_fn = self.test_tables.t_file_name

        with test_step("Populating cache and calling clear_cache()"):
            self.te.set(t_fn.table_id, (None, "ipc/mqueue.c"))
            self.assertGreater(len(self.te._cached_rows[t_fn.table_id]), 0)
            self.te.clear_cache()
            self.assertEqual(len(self.te._cached_rows), 0)
            self.assertEqual(len(self.te._pk_index), 0)

        with test_step(
            "Calling commit_all(update_in_mem_indexes=False) asserts immediate cache evacuation",
            diagnostic="When update_in_mem_indexes=False, TableEngine must clear in-memory caches on teardown.",
        ):
            self.te.set(t_fn.table_id, (None, "ipc/msg.c"))
            self.te.commit_all(update_in_mem_indexes=False)
            self.assertEqual(len(self.te._cached_rows), 0)

    @test_feature("cache_size_ceiling", depends_on=["cache_preload_startup"])
    def test_16_cache_size_ceiling(self) -> None:
        """Verify a cached table measured above `cache_max_bytes` is neither preloaded nor cached."""
        if not self.is_cached_engine:
            raise unittest.SkipTest(f"SKIPPED: Extended in-memory caching is not applicable to '{self.engine_name}'.")

        t_fn = self.test_tables.t_file_name
        t_hash = self.test_tables.t_ast_hash

        with test_step("Reporting one cached table above and one below the 1MB ceiling"):
            fresh_driver = RecordingDriver()
            fresh_driver.table_sizes[t_fn.table_name] = 4 * 1024 * 1024
            fresh_driver.table_sizes[t_hash.table_name] = 64 * 1024
            fresh_driver.preload_returns[t_fn.table_name] = [(1, "fs/ext4/super.c")]
            fresh_driver.preload_returns[t_hash.table_name] = [(b"\x12" * 32, 1)]
            fresh_te = self.te_class(cache_max_table_mb=1)
            fresh_te.start(self.test_tables.tables_list, lambda: fresh_driver)

        with test_step(
            "Asserting the oversized table is excluded and never preloaded",
            diagnostic="A table above the ceiling must report as uncached so every read takes the TEDirectDB path.",
        ):
            self.assertIn(t_fn.table_id, fresh_te._oversized)
            self.assertFalse(fresh_te._is_cached(t_fn))
            preload_tables = [item[0] for item in fresh_driver.preload_calls]
            self.assertNotIn(t_fn.table_name, preload_tables)

        with test_step(
            "Asserting each table was measured as it would be cached",
            diagnostic="The ceiling must be compared against the cached column projection, not the whole row.",
        ):
            measured = {name: cols for name, cols, _vid in fresh_driver.size_calls}
            self.assertEqual(measured.get(t_hash.table_name), t_hash.cached_columns)
            self.assertEqual(measured.get(t_fn.table_name), t_fn.cached_columns)

        with test_step("Asserting the table below the ceiling is still preloaded and cached"):
            self.assertNotIn(t_hash.table_id, fresh_te._oversized)
            self.assertTrue(fresh_te._is_cached(t_hash))
            self.assertIn(t_hash.table_name, [item[0] for item in fresh_driver.preload_calls])

        with test_step(
            "Asserting a read of the excluded table reaches the database",
            diagnostic="Without preloaded rows the engine must query the driver instead of answering None.",
        ):
            fresh_driver.select_returns[(t_fn.table_name, (1, None))] = (1, "fs/ext4/super.c")
            row = fresh_te.get(t_fn.table_id, (1, None))
            self.assertEqual(row, (1, "fs/ext4/super.c"))
            self.assertIn((t_fn.table_name, (1, None)), fresh_driver.select_calls)
            fresh_te.close()

        with test_step(
            "Asserting the ceiling is measured per start and lifts when the table fits again",
            diagnostic="A table back under the ceiling must be cached again on the next start_new_db().",
        ):
            small_driver = RecordingDriver()
            small_driver.table_sizes[t_fn.table_name] = 32 * 1024
            small_driver.preload_returns[t_fn.table_name] = [(1, "fs/ext4/super.c")]
            lifted_te = self.te_class(cache_max_table_mb=1)
            lifted_te.start(self.test_tables.tables_list, lambda: small_driver)
            self.assertEqual(lifted_te._oversized, {})
            self.assertTrue(lifted_te._is_cached(t_fn))
            self.assertEqual(lifted_te.get(t_fn.table_id, (1, None)), (1, "fs/ext4/super.c"))
            self.assertEqual(len(small_driver.select_calls), 0)
            lifted_te.close()

        with test_step(
            "Asserting no ceiling (0) never measures a table",
            diagnostic="cache_max_table_mb=0 must keep the previous behaviour: no table_size() calls at all.",
        ):
            off_driver = RecordingDriver()
            off_driver.table_sizes[t_fn.table_name] = 4 * 1024 * 1024
            off_te = self.te_class(cache_max_table_mb=0)
            off_te.start(self.test_tables.tables_list, lambda: off_driver)
            self.assertEqual(off_driver.size_calls, [])
            self.assertTrue(off_te._is_cached(t_fn))
            off_te.close()


class _CachedEngineCase(unittest.TestCase):
    """TECachedDB behaviour tested directly against a RecordingDriver (no generic engine dispatch)."""

    def setUp(self) -> None:
        self.tt = TestTableCollection(prefix="t_")
        self.driver = RecordingDriver()
        self.te = TECachedDB(hugepages="off")
        self.te.start(self.tt.tables_list, lambda: self.driver)

    def tearDown(self) -> None:
        self.te.close()


class TestNodupPrefetch(_CachedEngineCase):
    """Distributed lookups of new no-duplicate keys cost one database read each before prefetch_nodup()."""

    def setUp(self) -> None:
        super().setUp()
        self.te.distributed = True
        self.fn = self.tt.t_file_name
        self.blob = self.tt.t_file_blob

    def _reads(self) -> int:
        return len(self.driver.select_in_calls) + len(self.driver.select_calls)

    def test_prefetch_reads_in_chunks_and_lookups_need_no_read(self) -> None:
        self.te.NODUP_PREFETCH_CHUNK = 4
        paths = [f"drivers/f{i}.c" for i in range(10)]
        self.driver.db_rows[self.fn.table_name] = [(500 + i, p) for i, p in enumerate(paths[:3])]
        before = self.te.db_reads
        self.te.prefetch_nodup(self.fn.table_id, [(None, p) for p in paths])
        self.assertEqual(len(self.driver.select_in_calls), 3, "10 keys in chunks of 4: 3 reads")
        self.assertEqual(self.te.db_reads - before, 3, "prefetch reads are counted in db_reads")
        found = [self.te.get(self.fn.table_id, (None, p)) for p in paths]
        self.assertEqual(found[:3], [(500, paths[0]), (501, paths[1]), (502, paths[2])])
        self.assertEqual(found[3:], [None] * 7)
        self.assertEqual(self._reads(), 3, "every lookup was answered by the prefetch")
        self.te.prefetch_nodup(self.fn.table_id, [(None, p) for p in paths])
        self.assertEqual(self._reads(), 3, "keys already answered are not read again")

    def test_remaining_key_columns_are_matched(self) -> None:
        self.driver.db_rows[self.blob.table_name] = [(7, b"h" * 20, 1)]
        self.te.prefetch_nodup(self.blob.table_id, [(None, b"h" * 20, 1), (None, b"h" * 20, 2)])
        self.assertEqual(len(self.driver.select_in_calls), 1)
        self.assertEqual(self.te.get(self.blob.table_id, (None, b"h" * 20, 1)), (7, b"h" * 20, 1))
        self.assertIsNone(self.te.get(self.blob.table_id, (None, b"h" * 20, 2)))
        self.assertEqual(self._reads(), 1)

    def test_misses_last_until_the_tables_next_commit(self) -> None:
        self.te.prefetch_nodup(self.fn.table_id, [(None, "a.c"), (None, "b.c")])
        self.assertIsNone(self.te.get(self.fn.table_id, (None, "a.c")))
        self.assertEqual(self._reads(), 1)
        # A peer inserts a.c; our own commit of the table ends the remembered misses
        self.driver.select_returns[(self.fn.table_name, (None, "a.c"))] = (900, "a.c")
        self.te.set(self.fn.table_id, (None, "c.c"))
        self.te.commit_all()
        self.assertEqual(self.te.get(self.fn.table_id, (None, "a.c")), (900, "a.c"))
        a_reads = [c for c in self.driver.select_calls if c == (self.fn.table_name, (None, "a.c"))]
        self.assertEqual(len(a_reads), 1, "the miss was read again after the commit")

    def test_staged_key_is_found_and_leaves_the_misses(self) -> None:
        self.te.prefetch_nodup(self.fn.table_id, [(None, "new.c")])
        row = self.te.set(self.fn.table_id, (None, "new.c"))
        self.assertNotIn(("new.c",), self.te._nodup_neg.get(self.fn.table_id, set()))
        self.assertEqual(self.te.get(self.fn.table_id, (None, "new.c")), row)
        self.assertEqual(self.te.set(self.fn.table_id, (None, "new.c")), row)

    def test_not_distributed_is_a_no_op(self) -> None:
        self.te.distributed = False
        self.te.prefetch_nodup(self.fn.table_id, [(None, "x.c"), (None, "y.c")])
        self.assertEqual(self._reads(), 0)
        self.assertIsNone(self.te.get(self.fn.table_id, (None, "x.c")))
        self.assertEqual(self._reads(), 0, "a complete preloaded table answers misses itself")

    def test_direct_engine_prefetch_is_a_no_op(self) -> None:
        te = TEDirectDB()
        te.start(self.tt.tables_list, lambda: self.driver)
        te.distributed = True
        te.prefetch_nodup(self.fn.table_id, [(None, "x.c")])
        self.assertEqual(self.driver.select_in_calls, [])
        te.close()


class TestDistributedMissIsFinal(_CachedEngineCase):
    """Peers write the versions between the base and this node's own after the preload."""

    def test_only_own_and_base_versions_are_final(self) -> None:
        cp = self.tt.t_bridge_checkpoint
        self.te._preload_window[cp.table_id] = (0, 10)
        self.te.current_commit_id = 14
        final = {v: self.te._miss_is_final(cp.table_id, (v, 1, None), (v, 1)) for v in (9, 10, 12, 14, 15)}
        self.assertEqual(final, {9: False, 10: True, 12: True, 14: True, 15: True})
        self.te.distributed = True
        final = {v: self.te._miss_is_final(cp.table_id, (v, 1, None), (v, 1)) for v in (9, 10, 12, 14, 15)}
        self.assertEqual(final, {9: False, 10: True, 12: False, 14: True, 15: False})


class TestPreloadFailure(unittest.TestCase):
    """A failed preload became an empty cache with no database fallback (silently disabling deduplication)."""

    def setUp(self) -> None:
        self.tt = TestTableCollection(prefix="t_")
        self.driver = RecordingDriver()

    def test_hash_keyed_table_fails_the_start(self) -> None:
        t_hash = self.tt.t_ast_hash
        self.driver.preload_error = ({t_hash.table_name}, RuntimeError("lost connection"))
        te = TECachedDB(hugepages="off")
        with self.assertRaises(RuntimeError):
            te.start(self.tt.tables_list, lambda: self.driver)

    def test_other_table_is_read_from_the_database(self) -> None:
        fn = self.tt.t_file_name
        self.driver.preload_error = ({fn.table_name}, RuntimeError("timeout"))
        te = TECachedDB(hugepages="off")
        with self.assertLogs("table_engine.te_cached_db", "WARNING"):
            te.start(self.tt.tables_list, lambda: self.driver)
        self.assertFalse(te._is_cached(fn))
        self.driver.select_returns[(fn.table_name, (None, "mm/slab.c"))] = (77, "mm/slab.c")
        self.assertEqual(te.get(fn.table_id, (None, "mm/slab.c")), (77, "mm/slab.c"))
        self.assertIn((fn.table_name, (None, "mm/slab.c")), self.driver.select_calls)
        # The next start that preloads it caches it again
        self.driver.preload_error = None
        te.start_new_db(lambda: self.driver)
        self.assertTrue(te._is_cached(fn))
        te.close()


class TestResyncNextId(unittest.TestCase):
    def test_drops_the_leased_block_and_rereads_next_id(self) -> None:
        tt = TestTableCollection(prefix="t_")
        driver = RecordingDriver()
        te = TEDirectDB()
        te.start(tt.tables_list, lambda: driver)
        fn = tt.t_file_name
        te._id_cursor[fn.table_id], te._id_limit[fn.table_id] = 5, 9
        driver.next_ids[fn.table_name] = 40
        te.resync_next_id(fn)
        self.assertNotIn(fn.table_id, te._id_cursor)
        self.assertNotIn(fn.table_id, te._id_limit)
        self.assertEqual(te.set(fn.table_id, (None, "a.c"))[0], 40)
        te.distributed = True
        driver.next_ids[fn.table_name] = 99
        te._id_cursor[fn.table_id], te._id_limit[fn.table_id] = 50, 60
        te.resync_next_id(fn)
        self.assertNotIn(fn.table_id, te._id_cursor)
        self.assertEqual(te.next_id[fn.table_id], 41, "distributed mode leases a new block instead of re-reading")
        te.close()


class TestMultiSegmentSharedBuffer(unittest.TestCase):
    """Verify multi-segment SharedTableSegments, PK-range routing, and view operations."""

    @staticmethod
    def _build_segment(table_id: int, col_count: int, primary: tuple[int, ...], rows: list[tuple]) -> Any:
        from table_engine.shared_buffer import SharedTableBuilder

        b = SharedTableBuilder(mode="off")
        b.add_table(table_id, col_count, primary, rows)
        reader = b.build()
        assert reader is not None
        return reader

    def test_multi_segment_pk_range_routing_and_views(self) -> None:
        from table_engine.shared_buffer import (
            SharedTableMultiReader,
            SharedTablePKView,
            SharedTableRowSequenceView,
            SharedTableSegments,
        )

        t_id = 42
        # Three disjoint ordered segments with gaps between them: [10..12], [20..22], [30..32]
        seg1 = self._build_segment(t_id, 3, (0,), [(10, "a", 1), (11, "b", 2), (12, "c", 3)])
        seg2 = self._build_segment(t_id, 3, (0,), [(20, "d", 4), (21, "e", 5), (22, "f", 6)])
        seg3 = self._build_segment(t_id, 3, (0,), [(30, "g", 7), (31, "h", 8), (32, "i", 9)])

        segs = SharedTableSegments()
        self.addCleanup(segs.close)
        segs.add_segment(seg1)
        segs.add_segment(seg2)
        segs.add_segment(seg3)

        self.assertEqual(len(segs), 3)
        self.assertEqual(len(segs.segments_for(t_id)), 3)
        self.assertEqual(segs.tables[t_id]["row_count"], 9)
        self.assertEqual(segs.tables[t_id]["segment_count"], 3)
        self.assertEqual(segs.total_size, seg1.total_size + seg2.total_size + seg3.total_size)
        self.assertGreaterEqual(segs.page_size, 4096)

        multi = segs.reader_for(t_id)
        self.assertIsInstance(multi, SharedTableMultiReader)
        self.assertTrue(multi._ordered_disjoint)

        # Wrap get_row_by_pk on each segment to verify PK-range routing probe counts
        probe_counts = [0, 0, 0]
        for idx, seg in enumerate((seg1, seg2, seg3)):
            orig = seg.get_row_by_pk

            def _make_probe(i: int, fn: Any) -> Any:
                def _wrapped(tid: int, pk: Any) -> Any:
                    probe_counts[i] += 1
                    return fn(tid, pk)

                return _wrapped

            seg.get_row_by_pk = _make_probe(idx, orig)

        # Out-of-range and inter-segment gap misses perform ZERO segment probes
        self.assertIsNone(segs.get_row_by_pk(t_id, 5))
        self.assertIsNone(segs.get_row_by_pk(t_id, 15))
        self.assertIsNone(segs.get_row_by_pk(t_id, 25))
        self.assertIsNone(segs.get_row_by_pk(t_id, 99))
        self.assertEqual(probe_counts, [0, 0, 0])

        # Hits route directly to their single owning segment
        self.assertEqual(segs.get_row_by_pk(t_id, 11), (11, "b", 2))
        self.assertEqual(probe_counts, [1, 0, 0])
        self.assertEqual(segs.get_row_by_pk(t_id, 22), (22, "f", 6))
        self.assertEqual(probe_counts, [1, 1, 0])
        self.assertEqual(segs.get_row_by_pk(t_id, 30), (30, "g", 7))
        self.assertEqual(probe_counts, [1, 1, 1])

        # scan_matching spans all segments
        self.assertEqual(segs.scan_matching(t_id, (None, "i", None)), (32, "i", 9))
        self.assertIsNone(segs.scan_matching(t_id, (None, "missing", None)))

        # SharedTableRowSequenceView across segments
        row_view = SharedTableRowSequenceView(multi, t_id)
        self.assertEqual(len(row_view), 9)
        self.assertEqual(row_view[0], (10, "a", 1))
        self.assertEqual(row_view[3], (20, "d", 4))
        self.assertEqual(row_view[-1], (32, "i", 9))
        self.assertEqual(row_view[2:5], [(12, "c", 3), (20, "d", 4), (21, "e", 5)])
        with self.assertRaises(IndexError):
            _ = row_view[9]
        row_view[4] = (21, "e_mod", 55)
        self.assertEqual(row_view[4], (21, "e_mod", 55))
        row_view.append((40, "j", 10))
        self.assertEqual(len(row_view), 10)
        row_view.remove((31, "h", 8))
        iterated = list(row_view)
        self.assertNotIn((31, "h", 8), iterated)
        self.assertIn((21, "e_mod", 55), iterated)
        self.assertIn((40, "j", 10), iterated)
        row_view.drop_appended()
        self.assertEqual(len(row_view), 9)
        row_view.clear()
        self.assertEqual(len(row_view), 0)
        self.assertEqual(list(row_view), [])

        # SharedTablePKView across segments
        pk_view = SharedTablePKView(multi, t_id)
        self.assertEqual(len(pk_view), 9)
        self.assertIn(10, pk_view)
        self.assertIn(32, pk_view)
        self.assertNotIn(15, pk_view)
        self.assertEqual(pk_view[21], (21, "e", 5))
        # Override an existing snapshot key and add a new key
        pk_view[21] = (21, "e_new", 500)
        pk_view[40] = (40, "j", 10)
        self.assertEqual(len(pk_view), 10)
        self.assertEqual(pk_view[21], (21, "e_new", 500))
        self.assertEqual(dict(pk_view.items())[21], (21, "e_new", 500))
        self.assertIn((40, "j", 10), list(pk_view.values()))
        # Popping an overridden key must NOT resurrect the old snapshot row
        self.assertEqual(pk_view.pop(21), (21, "e_new", 500))
        self.assertNotIn(21, pk_view)
        self.assertIsNone(pk_view.get(21))
        self.assertEqual(len(pk_view), 9)
        # Popping a snapshot-only key and draining local
        self.assertEqual(pk_view.pop(10), (10, "a", 1))
        self.assertNotIn(10, pk_view)
        self.assertEqual(pk_view.drain_local(), [40])
        self.assertNotIn(40, pk_view)
        # O(1) clear + post-clear insertion
        pk_view.clear()
        self.assertEqual(len(pk_view), 0)
        self.assertNotIn(32, pk_view)
        pk_view[99] = (99, "z", 0)
        self.assertEqual(len(pk_view), 1)
        self.assertEqual(pk_view.keys(), {99})

    def test_overlapping_and_unbounded_segments_fallback_without_false_negatives(self) -> None:
        from table_engine.shared_buffer import SharedTableMultiReader, SharedTableSegments

        t_id = 43
        # Overlapping PK ranges: [1, 10] and [5, 15]
        seg1 = self._build_segment(t_id, 2, (0,), [(1, "a"), (10, "b")])
        seg2 = self._build_segment(t_id, 2, (0,), [(5, "c"), (15, "d")])
        segs = SharedTableSegments()
        self.addCleanup(segs.close)
        segs.add_segment(seg1)
        segs.add_segment(seg2)

        multi = segs.reader_for(t_id)
        self.assertIsInstance(multi, SharedTableMultiReader)
        self.assertFalse(multi._ordered_disjoint)
        self.assertEqual(segs.get_row_by_pk(t_id, 5), (5, "c"))
        self.assertEqual(segs.get_row_by_pk(t_id, 10), (10, "b"))
        self.assertIsNone(segs.get_row_by_pk(t_id, 7))

        # Unbounded fallback (clear _pk_bounds on one segment)
        seg1._pk_bounds.clear()
        multi_unbounded = SharedTableMultiReader(t_id, [seg1, seg2])
        self.assertIsNone(multi_unbounded._seg_bounds)
        self.assertEqual(multi_unbounded.get_row_by_pk(t_id, 10), (10, "b"))
        self.assertEqual(multi_unbounded.get_row_by_pk(t_id, 5), (5, "c"))
        self.assertIsNone(multi_unbounded.get_row_by_pk(t_id, 999))

    def test_empty_segments_negative_oob_row_at_and_pkless_pk_view(self) -> None:
        from table_engine.shared_buffer import (
            SharedTableMultiReader,
            SharedTablePKView,
            SharedTableSegments,
        )

        t_id = 44
        seg_empty = self._build_segment(t_id, 2, (0,), [])
        seg_data = self._build_segment(t_id, 2, (0,), [(b"\x01" * 16, 10), (b"\x02" * 16, 20)])
        segs = SharedTableSegments()
        self.addCleanup(segs.close)
        segs.add_segment(seg_empty)
        segs.add_segment(seg_data)

        multi = segs.reader_for(t_id)
        self.assertIsInstance(multi, SharedTableMultiReader)
        self.assertEqual(multi.row_at(t_id, 0), (b"\x01" * 16, 10))
        self.assertEqual(multi.row_at(t_id, 1), (b"\x02" * 16, 20))
        # Negative and OOB indices must raise IndexError on both reader types
        for idx in (-1, 2, 99):
            with self.assertRaises(IndexError):
                multi.row_at(t_id, idx)
            with self.assertRaises(IndexError):
                seg_data.row_at(t_id, idx)
        # Binary PK lookup accepts bytearray / memoryview, and incomparable key type returns None safely
        self.assertEqual(segs.get_row_by_pk(t_id, bytearray(b"\x02" * 16)), (b"\x02" * 16, 20))
        self.assertEqual(segs.get_row_by_pk(t_id, memoryview(b"\x01" * 16)), (b"\x01" * 16, 10))
        self.assertIsNone(segs.get_row_by_pk(t_id, 12345))

        # PK-less table: SharedTablePKView.__len__ reports 0 snapshot keys
        seg_nopk = self._build_segment(45, 2, (), [(1, "x"), (2, "y")])
        self.addCleanup(seg_nopk.close)
        pk_view_nopk = SharedTablePKView(seg_nopk, 45)
        self.assertEqual(len(pk_view_nopk), 0)
        self.assertEqual(pk_view_nopk.keys(), set())

    def test_drop_table_preserves_shared_segments_and_closes_orphans(self) -> None:
        from table_engine.shared_buffer import SharedTableBuilder, SharedTableSegments

        b_shared = SharedTableBuilder(mode="off")
        b_shared.add_table(1, 2, (0,), [(1, "keep")])
        b_shared.add_table(2, 2, (0,), [(1, "drop_1")])
        seg_shared = b_shared.build()
        seg_orphan = self._build_segment(2, 2, (0,), [(2, "drop_2")])
        assert seg_shared is not None

        segs = SharedTableSegments()
        self.addCleanup(segs.close)
        segs.add_segment(seg_shared)
        segs.add_segment(seg_orphan)
        self.assertEqual(len(segs), 2)

        removed = segs.drop_table(2, close=True)
        self.assertEqual(len(removed), 1)
        self.assertIs(removed[0], seg_orphan)
        self.assertIsNone(seg_orphan.mm)
        self.assertIsNotNone(seg_shared.mm)
        self.assertEqual(len(segs), 1)
        self.assertFalse(segs.contains_table(2))
        self.assertTrue(segs.contains_table(1))
        self.assertEqual(segs.get_row_by_pk(1, 1), (1, "keep"))
        self.assertEqual(segs.total_size, seg_shared.total_size)


class TestMidTablePreloadFailureAndFallback(unittest.TestCase):
    """Verify mid-stream preload rollback and SharedTableBuilder.build() mid-table fallback."""

    def test_mid_table_stream_failure_rolls_back_partial_segments_and_indices(self) -> None:
        tt = TestTableCollection(prefix="t_")
        fn = tt.t_file_name
        cp = tt.t_bridge_checkpoint

        class StreamingFailDriver(RecordingDriver):
            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                if table.table_name == cp.table_name:
                    yield [(1, 1, 10), (1, 2, 11)]
                    return
                if table.table_name == fn.table_name:
                    yield [(1, "ok_chunk_1.c")]
                    yield [(2, "ok_chunk_2.c")]
                    raise RuntimeError("mid-stream SSH drop")
                return

        driver = StreamingFailDriver()
        te = TECachedDB(hugepages="auto")
        te.preload_flush_bytes = 1  # flush every single chunk into its own segment
        with self.assertLogs("table_engine.te_cached_db", "WARNING"):
            te.start(tt.tables_list, lambda: driver)
        try:
            self.assertFalse(te._is_cached(fn))
            self.assertIn(fn.table_id, te._preload_failed)
            # Partial segments, nodup_index, nodup_complete, and preload_window must be rolled back
            self.assertEqual(te._nodup_index.get(fn.table_id, {}), {})
            self.assertNotIn(fn.table_id, te._nodup_complete)
            self.assertNotIn(fn.table_id, te._preload_window)
            if te._shared_buffer is not None:
                self.assertFalse(te._shared_buffer.contains_table(fn.table_id))
                # Earlier table (cp) remains packed and readable
                self.assertTrue(te._shared_buffer.contains_table(cp.table_id))
            self.assertEqual(te.get(cp.table_id, (1, 2, None)), (1, 2, 11))
            # Failed table is served directly from DB
            driver.select_returns[(fn.table_name, (1, None))] = (1, "from_db.c")
            self.assertEqual(te.get(fn.table_id, (1, None)), (1, "from_db.c"))
        finally:
            te.close()

    def test_mid_table_stream_failure_on_hash_keyed_table_raises(self) -> None:
        tt = TestTableCollection(prefix="t_")
        t_hash = tt.t_ast_hash

        class HashFailDriver(RecordingDriver):
            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                if table.table_name == t_hash.table_name:
                    yield [(b"\x01" * 32, 1)]
                    raise RuntimeError("hash stream failed")

        te = TECachedDB(hugepages="auto")
        te.preload_flush_bytes = 1
        with self.assertRaises(RuntimeError):
            te.start(tt.tables_list, lambda: HashFailDriver())

    def test_builder_failure_mid_table_falls_back_cleanly(self) -> None:
        from unittest.mock import patch

        from table_engine.shared_buffer import SharedTableBuilder

        tt = TestTableCollection(prefix="t_")
        fn = tt.t_file_name

        class MultiChunkDriver(RecordingDriver):
            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                if table.table_name == fn.table_name:
                    yield [(1, "chunk1.c")]
                    yield [(2, "chunk2.c")]
                    yield [(3, "chunk3.c")]

        orig_build = SharedTableBuilder.build
        build_calls = 0

        def flaky_build(self_builder: SharedTableBuilder) -> Any:
            nonlocal build_calls
            build_calls += 1
            if build_calls == 2:
                raise OSError("simulated mmap exhaustion")
            return orig_build(self_builder)

        te = TECachedDB(hugepages="auto")
        te.preload_flush_bytes = 1
        with patch.object(SharedTableBuilder, "build", flaky_build), \
                self.assertLogs("table_engine.te_cached_db", "WARNING"):
            te.start(tt.tables_list, lambda: MultiChunkDriver())
        try:
            # Chunk 1 is in segment; chunks 2 and 3 fell back to view overlay/heap — all 3 must be intact
            self.assertEqual(te.get(fn.table_id, (1, None)), (1, "chunk1.c"))
            self.assertEqual(te.get(fn.table_id, (2, None)), (2, "chunk2.c"))
            self.assertEqual(te.get(fn.table_id, (3, None)), (3, "chunk3.c"))
            self.assertEqual(te.get(fn.table_id, (None, "chunk2.c")), (2, "chunk2.c"))
            self.assertEqual(len(te._cached_rows[fn.table_id]), 3)
        finally:
            te.close()

    def test_builder_failure_mid_carried_table_transfers_segments_and_falls_back(self) -> None:
        from unittest.mock import patch

        from core.DBLayout import m_ast_hash
        from table_engine.shared_buffer import SharedTableBuilder

        h1, h2, h3 = b"\x01" * 16, b"\x02" * 16, b"\x03" * 16
        preload_calls: list[str] = []

        class CarriedChunkDriver(RecordingDriver):
            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                preload_calls.append(table.table_name)
                if table.table_name == m_ast_hash.table_name:
                    yield [(h1, 101)]
                    yield [(h2, 102)]
                    yield [(h3, 103)]

        orig_build = SharedTableBuilder.build
        build_calls = 0

        def flaky_build(self_builder: SharedTableBuilder) -> Any:
            nonlocal build_calls
            build_calls += 1
            if build_calls == 2:
                raise OSError("simulated carried mmap failure")
            return orig_build(self_builder)

        driver = CarriedChunkDriver()
        te = TECachedDB(hugepages="auto")
        te.preload_flush_bytes = 1
        with patch.object(SharedTableBuilder, "build", flaky_build), \
                self.assertLogs("table_engine.te_cached_db", "WARNING"):
            te.start((m_ast_hash,), lambda: driver)
        try:
            # All 3 rows are readable (chunk 1 transferred to _shared_buffer; chunks 2-3 in overlay)
            self.assertEqual(te.get(m_ast_hash.table_id, (h1, None)), (h1, 101))
            self.assertEqual(te.get(m_ast_hash.table_id, (h2, None)), (h2, 102))
            self.assertEqual(te.get(m_ast_hash.table_id, (h3, None)), (h3, 103))
            # Carried snapshot was NOT registered, so the next start reloads cleanly from DB
            self.assertNotIn(m_ast_hash.table_id, te._carried_overlays)
            self.assertIsNone(te._carried_reader)
            preload_calls.clear()
            te.start_new_db(lambda: driver)
            self.assertIn(m_ast_hash.table_name, preload_calls)
            self.assertIn(m_ast_hash.table_id, te._carried_overlays)
        finally:
            te.close()


class TestDeferredAstHashAndCarriedThreshold(unittest.TestCase):
    """Verify single-storage deferred `m_ast_hash` staging and `CARRY_RELOAD_MAX_ROWS` compaction."""

    def test_deferred_ast_hash_carried_single_storage_and_commit(self) -> None:
        from core.DBLayout import m_ast_hash

        h_seed = b"\x01" * 16
        h2 = b"\x02" * 16
        h3 = b"\x03" * 16
        driver = RecordingDriver()
        driver.preload_returns[m_ast_hash.table_name] = [(h_seed, 101)]

        te = TECachedDB(hugepages="auto")
        te.start((m_ast_hash,), lambda: driver)
        try:
            t_id = m_ast_hash.table_id
            if t_id not in te._carried_overlays:
                self.skipTest("shared buffer unavailable")

            te.defer_ast_hash = True
            te.set(t_id, (h2, 202))
            te.set(t_id, (h3, 203))

            # Staged count reflects deferred rows, while committable count stays 0
            self.assertEqual(te.staged_rows, 2)
            self.assertEqual(te.committable_staged_rows, 0)
            # Single-storage: deferred rows live only in queued_set, not duplicated in _pk_index / _carried_overlays
            self.assertNotIn(h2, te._carried_overlays[t_id])
            self.assertNotIn(h3, te._carried_overlays[t_id])
            self.assertIsNone(te._pk_index[t_id].get(h2))
            self.assertIn(t_id, te._deferred_unindexed)
            self.assertIn(t_id, te._carried_unindexed)

            # Lookups and deduplication still resolve deferred rows cleanly
            self.assertEqual(te.get(t_id, (h2, None)), (h2, 202))
            self.assertEqual(te.get(t_id, (None, 203)), (h3, 203))
            self.assertEqual(te.set(t_id, (h2, 999)), (h2, 202))
            self.assertNotIn(h2, te._carried_overlays[t_id])

            # Intermediate commits skip deferred m_ast_hash rows
            te.commit_all()
            self.assertEqual(driver.parallel_commits, [])
            self.assertEqual(driver.inserts, [])
            self.assertEqual(te.staged_rows, 2)
            self.assertEqual(te.committable_staged_rows, 0)

            # Clearing defer_ast_hash flushes the rows and populates _carried_overlays once
            te.defer_ast_hash = False
            self.assertEqual(te.committable_staged_rows, 2)
            te.commit_all()

            self.assertEqual(te.staged_rows, 0)
            self.assertEqual(te.committable_staged_rows, 0)
            self.assertNotIn(t_id, te._deferred_unindexed)
            self.assertNotIn(t_id, te._carried_unindexed)
            self.assertEqual(te._carried_overlays[t_id][h2], (h2, 202))
            self.assertEqual(te._carried_overlays[t_id][h3], (h3, 203))
            self.assertEqual(te.get(t_id, (h2, None)), (h2, 202))
            self.assertEqual(len(driver.parallel_commits), 1)
            self.assertEqual(driver.parallel_commits[0][0][0], m_ast_hash.table_name)
            self.assertEqual(set(driver.parallel_commits[0][0][1]), {(h2, 202), (h3, 203)})
        finally:
            te.close()

    def test_deferred_ast_hash_heap_single_storage_and_restore(self) -> None:
        from core.DBLayout import m_ast_hash

        h1 = b"\x11" * 16
        h2 = b"\x12" * 16
        driver = RecordingDriver()
        te = TECachedDB(hugepages="off")
        te.start((m_ast_hash,), lambda: driver)
        try:
            t_id = m_ast_hash.table_id
            te.defer_ast_hash = True
            te.set(t_id, (h1, 301))
            self.assertEqual(te.staged_rows, 1)
            self.assertEqual(te.committable_staged_rows, 0)
            self.assertNotIn(h1, te._pk_index[t_id])
            # Only the initial seed row ((0..0, 0)) is cached; deferred h1 is NOT duplicated in _cached_rows/_col_indices
            self.assertEqual(te._cached_rows[t_id], [(b"\x00" * 16, 0)])
            self.assertNotIn(301, te._col_indices[t_id].get(1, {}))
            self.assertEqual(te.get(t_id, (h1, None)), (h1, 301))
            self.assertEqual(te.get(t_id, (None, 301)), (h1, 301))

            te.defer_ast_hash = False
            te.set(t_id, (h2, 302))
            self.assertEqual(te.committable_staged_rows, 2)
            te.commit_all()
            self.assertNotIn(t_id, te._deferred_unindexed)
            self.assertIn(h1, te._committed_pks[t_id])
            self.assertIn(h2, te._committed_pks[t_id])

            # Restoring a batch when unindexed keeps queued_set searchable via _deferred_unindexed
            h3 = b"\x13" * 16
            te.update_in_mem_indexes = False
            te.set(t_id, (h3, 303))
            batch = te._take_staged((t_id,))
            self.assertIsNotNone(batch)
            te._restore_batch(batch)
            self.assertIn(t_id, te._deferred_unindexed)
            self.assertEqual(te.get(t_id, (h3, None)), (h3, 303))
        finally:
            te.close()

    def test_carried_overlay_rebuilds_above_carry_reload_max_rows(self) -> None:
        from core.DBLayout import m_ast_hash

        snapshot_rows = [(i.to_bytes(16, "big"), i) for i in range(1, 21)]
        driver = RecordingDriver()
        driver.preload_returns[m_ast_hash.table_name] = snapshot_rows

        te = TECachedDB(hugepages="auto")
        te.start((m_ast_hash,), lambda: driver)
        try:
            t_id = m_ast_hash.table_id
            if t_id not in te._carried_overlays:
                self.skipTest("shared buffer unavailable")

            te.CARRY_RELOAD_MAX_ROWS = 4
            for i in range(100, 105):
                te.set(t_id, (i.to_bytes(16, "big"), i))
            te.commit_all()

            overlay_len = len(te._carried_overlays[t_id])
            self.assertEqual(overlay_len, 5)
            # Below CARRY_RELOAD_RATIO (0.5 * 20 = 10), yet above CARRY_RELOAD_MAX_ROWS (4)
            self.assertLessEqual(overlay_len, te.CARRY_RELOAD_RATIO * 20)
            self.assertFalse(te._carry_reusable({t_id}))

            driver.preload_calls.clear()
            te.start_new_db(lambda: driver)

            self.assertNotIn(m_ast_hash.table_name, [c[0] for c in driver.preload_calls])
            self.assertEqual(te._carried_overlays[t_id], {})
            self.assertEqual(te._carried_reader.tables[t_id]["row_count"], 25)
            self.assertEqual(te.get(t_id, ((1).to_bytes(16, "big"), None)), ((1).to_bytes(16, "big"), 1))
            self.assertEqual(te.get(t_id, ((104).to_bytes(16, "big"), None)), ((104).to_bytes(16, "big"), 104))
        finally:
            te.close()

    def test_preload_chunk_rows_scales_with_flush_budget_and_normalized_fast_path(self) -> None:
        from core.DBLayout import m_ast_hash

        te_big = TECachedDB(hugepages="auto", preload_flush_mb=2048)
        te_big.tables = {m_ast_hash.table_id: m_ast_hash}
        self.assertEqual(te_big._preload_chunk_rows(m_ast_hash), te_big.PRELOAD_CHUNK_ROWS)

        te_small = TECachedDB(hugepages="auto", preload_flush_mb=1)
        te_small.tables = {m_ast_hash.table_id: m_ast_hash}
        self.assertLess(te_small._preload_chunk_rows(m_ast_hash), te_big.PRELOAD_CHUNK_ROWS)
        self.assertGreater(te_small._preload_chunk_rows(m_ast_hash), 0)

        # Custom driver without _preload_rows_normalized freezes mutable bytearray values;
        # normalized driver passes immutable row tuples through directly.
        h1, h2 = b"\x11" * 16, b"\x22" * 16

        class RawDriver:
            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                yield [(bytearray(h1), 1), (h2, 2)]

        te_raw = TECachedDB(hugepages="off")
        te_raw.tables = {m_ast_hash.table_id: m_ast_hash}
        te_raw.db = RawDriver()
        chunks_raw = list(te_raw._iter_preload_chunks(m_ast_hash, 0, 100))
        self.assertEqual(chunks_raw, [[(h1, 1), (h2, 2)]])
        self.assertIs(type(chunks_raw[0][0][0]), bytes)

        class NormalizedDriver:
            _preload_rows_normalized = True

            def select_preload_chunks(self, table, cached_columns=None, min_vid=None, chunk_size=100_000):
                yield [(h1, 1), (h2, 2)]

        te_raw.db = NormalizedDriver()
        chunks_norm = list(te_raw._iter_preload_chunks(m_ast_hash, 0, 100))
        self.assertEqual(chunks_norm, [[(h1, 1), (h2, 2)]])

    def test_shared_table_builder_memfd_and_file_roundtrip(self) -> None:
        from pathlib import Path
        import tempfile
        from table_engine.shared_buffer import SharedTableBuilder, SharedTableReader

        rows = [(i.to_bytes(16, "big"), i) for i in range(1, 20)]
        b1 = SharedTableBuilder(mode="off")
        b1.add_table(14, 2, (0,), rows)
        memfd_res = b1.build_to_memfd()
        self.assertIsNotNone(memfd_res)
        fd, pk_bounds, aligned_sz = memfd_res
        self.assertGreater(aligned_sz, 0)
        r_mem = SharedTableReader.from_memfd(fd, pk_bounds=pk_bounds)
        try:
            self.assertEqual(r_mem.tables[14]["row_count"], 19)
            self.assertEqual(r_mem.get_row_by_pk(14, (7).to_bytes(16, "big")), ((7).to_bytes(16, "big"), 7))
            self.assertEqual(r_mem._pk_bounds, pk_bounds)
        finally:
            r_mem.close()

        with tempfile.TemporaryDirectory() as tmpdir:
            seg_path = Path(tmpdir) / "seg_test.tehp"
            b2 = SharedTableBuilder(mode="off")
            b2.add_table(14, 2, (0,), rows)
            file_res = b2.build_to_file(seg_path)
            self.assertIsNotNone(file_res)
            pk_b2, nbytes = file_res
            self.assertEqual(seg_path.stat().st_size, nbytes)
            r_file = SharedTableReader.from_file(seg_path, pk_bounds=pk_b2)
            try:
                self.assertEqual(list(r_file.iter_rows(14)), rows)
                self.assertEqual(r_file.get_row_by_pk(14, (19).to_bytes(16, "big")), ((19).to_bytes(16, "big"), 19))
            finally:
                r_file.close()

    def test_persisted_carried_cache_delta_sync_and_parallel_preload(self) -> None:
        from pathlib import Path
        import tempfile
        from core.DBLayout import m_ast, m_ast_hash, m_db_instance, m_file_blob, m_file_name
        from db_engine import SQLiteDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.sqlite"
            cache_dir = Path(tmpdir) / "carried_cache"
            tables = (m_db_instance, m_file_name, m_file_blob, m_ast, m_ast_hash)

            with SQLiteDB(db_path) as db:
                db.create_table((m_db_instance, m_file_name, m_file_blob, m_ast))
                db.create_table((m_ast_hash,))
                db.insert(m_db_instance, (("inst-abc-123", 1000),))
                db.insert(m_ast, tuple((i, f"sym_{i}", 1) for i in range(1, 31)))
                db.insert(m_ast_hash, tuple((i.to_bytes(16, "big"), i) for i in range(1, 21)))
                db.insert(m_file_name, tuple((i, f"file_{i}.c") for i in range(1, 21)))
                db.insert(m_file_blob, tuple((i, i.to_bytes(20, "big"), 1) for i in range(1, 15)))
                db.create_index("ast_hash_ast_idx", m_ast_hash, (m_ast_hash.ast_id,))

            def db_factory() -> SQLiteDB:
                return SQLiteDB(db_path)

            # 1) Cold load + parallel preload for all tables above threshold
            class ParallelTestTE(TECachedDB):
                PARALLEL_PRELOAD_MIN_BYTES = 1

            te1 = ParallelTestTE(hugepages="auto", preload_workers=2, carried_cache_dir=cache_dir)
            te1.start(tables, db_factory)
            try:
                self.assertIsNotNone(te1._carried_reader)
                self.assertIsNotNone(te1._shared_buffer)
                self.assertEqual(te1._carried_reader.tables[m_ast_hash.table_id]["row_count"], 21)  # 20 + seed 0
                self.assertEqual(te1.get(m_ast_hash.table_id, ((15).to_bytes(16, "big"), None)), ((15).to_bytes(16, "big"), 15))
                self.assertEqual(te1.get(m_file_name.table_id, (None, "file_12.c")), (12, "file_12.c"))
                self.assertEqual(te1.get(m_file_blob.table_id, (None, (10).to_bytes(20, "big"), 1)), (10, (10).to_bytes(20, "big"), 1))
                # Carried manifest written on disk
                inst_dir = cache_dir / "inst-abc-123" / "m_ast_hash"
                self.assertTrue((inst_dir / "manifest.json").is_file())
            finally:
                te1.close()

            # 2) Append new rows in DB, then restart TECachedDB -> mmaps disk cache + delta syncs only > 20
            with SQLiteDB(db_path) as db:
                db.insert(m_ast_hash, tuple((i.to_bytes(16, "big"), i) for i in range(21, 31)))

            te2 = ParallelTestTE(hugepages="auto", preload_workers=2, carried_cache_dir=cache_dir)
            te2.start(tables, db_factory)
            try:
                self.assertEqual(te2._carried_reader.tables[m_ast_hash.table_id]["row_count"], 31)
                self.assertEqual(te2.get(m_ast_hash.table_id, ((25).to_bytes(16, "big"), None)), ((25).to_bytes(16, "big"), 25))
                self.assertEqual(te2.get(m_ast_hash.table_id, ((1).to_bytes(16, "big"), None)), ((1).to_bytes(16, "big"), 1))
                # discard_carried() removes persisted cache files for active instance
                te2.discard_carried()
                self.assertFalse((cache_dir / "inst-abc-123" / "m_ast_hash" / "manifest.json").exists())
            finally:
                te2.close()


# =============================================================================
# Dynamic Test Class Generation for all Detected TableEngine Backends
# =============================================================================

def _generate_table_engine_test_classes() -> None:
    """Discover all unique TableEngine classes in TABLE_ENGINE_MAP and synthesize TestCase classes."""
    unique_engines: dict[str, Type[TEDirectDB | TECachedDB]] = {}
    for alias, cls in TABLE_ENGINE_MAP.items():
        cls_name = cls.__name__
        if cls_name not in unique_engines:
            unique_engines[cls_name] = cls

    current_module = sys.modules[__name__]
    for engine_name, engine_cls in sorted(unique_engines.items()):
        test_class_name = f"Test_{engine_name}Engine"
        class_attrs = {
            "te_class": engine_cls,
            "engine_name": engine_name,
            "__doc__": f"Automated contract verification test suite for TableEngine backend '{engine_name}'.",
        }
        test_class = type(test_class_name, (GenericTableEngineTestCase, unittest.TestCase), class_attrs)
        setattr(current_module, test_class_name, test_class)


# Execute auto-generation upon module load
_generate_table_engine_test_classes()


if __name__ == "__main__":
    unittest.main(verbosity=2)
