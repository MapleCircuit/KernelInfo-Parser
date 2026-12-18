"""tests/test_maintainer_ast.py - Unit & Integration Test Suite for Maintainer & Credits Subsystem.

Validates MAINTAINERS & CREDITS syntax parsing, RFC name/email extraction, pattern matching engine,
unified person deduplication, ChangeSet relational mapping, and MockDB pipeline execution.
"""
from __future__ import annotations
import os
import sys
import unittest
from unittest import mock
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.globalstuff import G, ASTT, REF_ROOT, REF_C_AST
from core.GreatProcessor import GreatProcessor
from core.TableHandling import ChangeSet
from core.DBLayout import (
    init_db_layout,
    m_file_name,
    m_file,
    m_bridge_file,
    m_moved_file,
    m_ast,
    m_ast_container,
    m_tag,
    m_bridge_tag,
    m_map_ast,
    m_bridge_map,
    m_file_reference,
    m_maintainer_person,
    m_maintainer_section,
    m_maintainer_member,
    m_maintainer_pattern,
    m_maintainer_file,
    m_credits_entry,
)
from db_engine import MockDB
from table_engine import TECachedDB
from parser.maintainer_ast.maintainer_types import (
    MaintainerRole,
    PatternType,
    MaintainerPerson,
    PatternRule,
    MaintainerSection,
    CreditsEntry,
)
from parser.maintainer_ast.maintainer_parser import (
    MaintainerParser,
    parse_person_string,
)
from parser.maintainer_ast.credits_parser import CreditsParser
from parser.maintainer_ast.maintainer_matcher import MaintainerMatcher
from parser.maintainer_ast.maintainer_ast import (
    maintainer_ast_parse,
    credits_ast_parse,
    query_maintainers_for_file,
    query_credits,
)

SAMPLE_MAINTAINERS = """
        List of maintainers and how to submit kernel changes

Descriptions of section entries:
        M: Mail patches to: FullName <address@domain>
        R: Reviewer: FullName <address@domain>
        L: Mailing list that is relevant to this area
        W: Web-page with status/info
        S: Status
        F: Files and directories with wildcard patterns.
        X: Files and directories that are NOT maintained

Maintainers List (try to look for most precise areas first)

-----------------------------------

3C505 NETWORK DRIVER
M:      Philip Blundell <philb@gnu.org>
L:      netdev@vger.kernel.org
S:      Maintained
F:      drivers/net/3c505*

EXT4 FILE SYSTEM
M:      "Theodore Ts'o" <tytso@mit.edu>
M:      Andreas Dilger <adilger.kernel@dilger.ca>
R:      Jan Kara <jack@suse.cz>
L:      linux-ext4@vger.kernel.org
W:      http://ext4.wiki.kernel.org
T:      git git://git.kernel.org/pub/scm/linux/kernel/git/tytso/ext4.git
S:      Maintained
F:      fs/ext4/
F:      Documentation/filesystems/ext4.txt

NETWORKING [GENERAL]
M:      "David S. Miller" <davem@davemloft.net>
R:      Eric Dumazet <edumazet@google.com>
L:      netdev@vger.kernel.org
S:      Maintained
F:      net/
X:      net/ipv6/
X:      net/bluetooth/

IPV6 NETWORKING
M:      Hideaki YOSHIFUJI <yoshfuji@linux-ipv6.org>
L:      netdev@vger.kernel.org
S:      Maintained
F:      net/ipv6/
"""

SAMPLE_CREDITS = """
        This is at least a partial credits-file of people that have
        contributed to the Linux project.

----------

N: Linus Torvalds
E: torvalds@linux-foundation.org
D: Original author of the Linux kernel
S: Santa Clara, California
S: USA

N: Alan Cox
E: alan@lxorguk.ukuu.org.uk
W: http://www.linux.org.uk/
P: 1024/8A6A4E45
D: Linux Networking, TTY, Z80, Sound, IDE, and general fixes
S: Swansea, Wales
S: UK

N: Theodore Ts'o
E: tytso@mit.edu
W: http://thunk.org/tytso/
D: Random number generator, Ext4, serial driver, POSIX job control
S: Cambridge, Massachusetts
S: USA
"""


class TestMaintainerParser(unittest.TestCase):
    """Test MAINTAINERS file text parsing and section extraction."""

    def test_parse_person_string(self) -> None:
        p1 = parse_person_string("Linus Torvalds <torvalds@linux-foundation.org>", MaintainerRole.MAINTAINER)
        self.assertEqual(len(p1), 1)
        self.assertEqual(p1[0].name, "Linus Torvalds")
        self.assertEqual(p1[0].email, "torvalds@linux-foundation.org")
        self.assertEqual(p1[0].role, MaintainerRole.MAINTAINER)

        p2 = parse_person_string('"Theodore Ts\'o" <tytso@mit.edu>', MaintainerRole.MAINTAINER)
        self.assertEqual(len(p2), 1)
        self.assertEqual(p2[0].name, "Theodore Ts'o")
        self.assertEqual(p2[0].email, "tytso@mit.edu")

        p3 = parse_person_string("<someone@kernel.org>", MaintainerRole.REVIEWER)
        self.assertEqual(len(p3), 1)
        self.assertEqual(p3[0].name, "")
        self.assertEqual(p3[0].email, "someone@kernel.org")
        self.assertEqual(p3[0].role, MaintainerRole.REVIEWER)

        p4 = parse_person_string("Alice <alice@test.org>, Bob <bob@test.org>", MaintainerRole.MAINTAINER)
        self.assertEqual(len(p4), 2)
        self.assertEqual(p4[0].name, "Alice")
        self.assertEqual(p4[0].email, "alice@test.org")
        self.assertEqual(p4[1].name, "Bob")
        self.assertEqual(p4[1].email, "bob@test.org")

    def test_parse_sample_sections(self) -> None:
        parser = MaintainerParser(SAMPLE_MAINTAINERS)
        sections = parser.parse()
        self.assertEqual(len(sections), 4)

        sec0 = sections[0]
        self.assertEqual(sec0.name, "3C505 NETWORK DRIVER")
        self.assertEqual(sec0.status, "Maintained")
        self.assertEqual(sec0.mailing_list, "netdev@vger.kernel.org")
        self.assertEqual(len(sec0.members), 1)
        self.assertEqual(sec0.members[0].name, "Philip Blundell")
        self.assertEqual(sec0.members[0].email, "philb@gnu.org")
        self.assertEqual(len(sec0.patterns), 1)
        self.assertEqual(sec0.patterns[0].pat_type, PatternType.FILE)
        self.assertEqual(sec0.patterns[0].pattern, "drivers/net/3c505*")

        sec1 = sections[1]
        self.assertEqual(sec1.name, "EXT4 FILE SYSTEM")
        self.assertEqual(sec1.web_page, "http://ext4.wiki.kernel.org")
        self.assertEqual(sec1.scm_tree, "git git://git.kernel.org/pub/scm/linux/kernel/git/tytso/ext4.git")
        self.assertEqual(len(sec1.get_maintainers()), 2)
        self.assertEqual(len(sec1.get_reviewers()), 1)
        self.assertEqual(sec1.get_reviewers()[0].name, "Jan Kara")
        self.assertEqual(len([p for p in sec1.patterns if p.pat_type == PatternType.FILE]), 2)

        sec2 = sections[2]
        self.assertEqual(sec2.name, "NETWORKING [GENERAL]")
        self.assertEqual(len([p for p in sec2.patterns if p.pat_type == PatternType.FILE]), 1)
        sec2_excludes = [p.pattern for p in sec2.patterns if p.pat_type == PatternType.EXCLUDE]
        self.assertEqual(len(sec2_excludes), 2)
        self.assertIn("net/ipv6/", sec2_excludes)

    def test_parse_extended_tags(self) -> None:
        raw = """FOO SUBSYSTEM
M: Alice <alice@foo.org>
S: Maintained
Q: https://patchwork.kernel.org/project/foo/
B: https://bugzilla.kernel.org/
C: #foo:matrix.org
F: drivers/foo/
"""
        sections = MaintainerParser(raw).parse()
        self.assertEqual(len(sections), 1)
        sec = sections[0]
        self.assertEqual(sec.name, "FOO SUBSYSTEM")
        self.assertEqual(sec.patchwork, "https://patchwork.kernel.org/project/foo/")
        self.assertEqual(sec.bug_url, "https://bugzilla.kernel.org/")
        self.assertEqual(sec.chat_channel, "#foo:matrix.org")


class TestCreditsParser(unittest.TestCase):
    """Test CREDITS file text parsing and contributor profile extraction."""

    def test_parse_sample_credits(self) -> None:
        parser = CreditsParser(SAMPLE_CREDITS)
        entries = parser.parse()
        self.assertEqual(len(entries), 3)

        e0 = entries[0]
        self.assertEqual(e0.name, "Linus Torvalds")
        self.assertEqual(e0.email, "torvalds@linux-foundation.org")
        self.assertIn("Original author", e0.description)
        self.assertIn("Santa Clara, California\nUSA", e0.snail_mail)

        e1 = entries[1]
        self.assertEqual(e1.name, "Alan Cox")
        self.assertEqual(e1.email, "alan@lxorguk.ukuu.org.uk")
        self.assertEqual(e1.web_page, "http://www.linux.org.uk/")
        self.assertEqual(e1.pgp_key, "1024/8A6A4E45")
        self.assertIn("Networking, TTY", e1.description)
        self.assertIn("Swansea, Wales", e1.snail_mail)

        e2 = entries[2]
        self.assertEqual(e2.name, "Theodore Ts'o")
        self.assertEqual(e2.email, "tytso@mit.edu")
        self.assertEqual(e2.web_page, "http://thunk.org/tytso/")
        self.assertIn("Ext4", e2.description)

    def test_query_credits_helper(self) -> None:
        res = query_credits(raw_credits_content=SAMPLE_CREDITS)
        self.assertEqual(len(res), 3)
        names = [r["name"] for r in res]
        self.assertIn("Linus Torvalds", names)
        self.assertIn("Alan Cox", names)
        self.assertIn("Theodore Ts'o", names)


class TestMaintainerMatcher(unittest.TestCase):
    """Test pattern matching engine for file-to-maintainer resolution."""

    def setUp(self) -> None:
        parser = MaintainerParser(SAMPLE_MAINTAINERS)
        self.sections = parser.parse()
        self.matcher = MaintainerMatcher(self.sections)

    def test_wildcard_matching(self) -> None:
        matches = self.matcher.match_file("drivers/net/3c505.c")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].name, "3C505 NETWORK DRIVER")

        matches_h = self.matcher.match_file("drivers/net/3c505.h")
        self.assertEqual(len(matches_h), 1)
        self.assertEqual(matches_h[0].name, "3C505 NETWORK DRIVER")

        matches_other = self.matcher.match_file("drivers/net/e1000.c")
        self.assertEqual(len(matches_other), 0)

    def test_wildcard_does_not_reach_into_subdirectories(self) -> None:
        """`F: dir/*` covers the files of dir only, `*/net/*` one level under any top directory (get_maintainer.pl)."""
        section = MaintainerSection(
            name="NET DIR FILES",
            patterns=[PatternRule(PatternType.FILE, "drivers/net/*"), PatternRule(PatternType.FILE, "*/fw/*")],
        )
        matcher = MaintainerMatcher([section])
        self.assertEqual([s.name for s in matcher.match_file("drivers/net/loopback.c")], ["NET DIR FILES"])
        self.assertEqual(matcher.match_file("drivers/net/ethernet/intel/e1000.c"), [])
        self.assertEqual([s.name for s in matcher.match_file("lib/fw/x.c")], ["NET DIR FILES"])
        self.assertEqual(matcher.match_file("lib/sub/fw/x.c"), [])

    def test_directory_recursive_matching(self) -> None:
        matches = self.matcher.match_file("fs/ext4/super.c")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].name, "EXT4 FILE SYSTEM")

        matches_nested = self.matcher.match_file("fs/ext4/crypto/keyinfo.c")
        self.assertEqual(len(matches_nested), 1)
        self.assertEqual(matches_nested[0].name, "EXT4 FILE SYSTEM")

        matches_doc = self.matcher.match_file("Documentation/filesystems/ext4.txt")
        self.assertEqual(len(matches_doc), 1)
        self.assertEqual(matches_doc[0].name, "EXT4 FILE SYSTEM")

    def test_exclusion_overrides(self) -> None:
        matches_net = self.matcher.match_file("net/core/dev.c")
        self.assertEqual(len(matches_net), 1)
        self.assertEqual(matches_net[0].name, "NETWORKING [GENERAL]")

        matches_ipv6 = self.matcher.match_file("net/ipv6/ip6_output.c")
        self.assertEqual(len(matches_ipv6), 1)
        self.assertEqual(matches_ipv6[0].name, "IPV6 NETWORKING")

    def test_query_maintainers_helper(self) -> None:
        res = query_maintainers_for_file("fs/ext4/inode.c", sections=self.sections)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["section"], "EXT4 FILE SYSTEM")
        maintainer_emails = [m["email"] for m in res[0]["maintainers"]]
        self.assertIn("tytso@mit.edu", maintainer_emails)
        self.assertIn("adilger.kernel@dilger.ca", maintainer_emails)
        reviewer_emails = [r["email"] for r in res[0]["reviewers"]]
        self.assertIn("jack@suse.cz", reviewer_emails)

    def test_regex_pattern_matching(self) -> None:
        """Verify N: pattern rules match regexes against candidate paths."""
        sec = MaintainerSection(
            name="JSON PARSER",
            patterns=[PatternRule(PatternType.REGEX, r"\.json$")],
        )
        matcher = MaintainerMatcher([sec])
        self.assertEqual([s.name for s in matcher.match_file("schema/config.json")], ["JSON PARSER"])
        self.assertEqual(matcher.match_file("schema/config.json.bak"), [])
        self.assertEqual(matcher.match_file("src/main.c"), [])


class TestMaintainerAndCreditsIntegration(unittest.TestCase):
    """Test AST generation, ChangeSet emission, and database ingestion with MockDB."""

    def setUp(self) -> None:
        MockDB.reset()
        G.DB = MockDB
        G.TE = TECachedDB()
        self.gp = GreatProcessor()
        self.gp.VID = 1
        self.gp.Old_VID = 0
        self.gp.Version_Name = "v3.0"
        init_db_layout(self.gp)
        G.TE.start(self.gp.Table_Array, G.DB)

    def test_maintainers_and_credits_deduplication(self) -> None:
        # 1. Process MAINTAINERS
        cs_maint = ChangeSet("MAINTAINERS")
        cs_maint.file_operation = "A"
        cs_maint.current_vid = 1
        cs_maint.gp = self.gp
        cs_maint.raw_content = SAMPLE_MAINTAINERS
        cs_maint.store(m_file_name.get_set(None, "MAINTAINERS"))
        cs_maint.store(m_file.set(None, b"\x01" * 20, 5))
        cs_maint.store(m_bridge_file.set(1, cs_maint.ref(m_file_name.fnid), cs_maint.ref(m_file.fid)))
        maintainer_ast_parse(cs_maint)

        # 2. Process CREDITS
        cs_cred = ChangeSet("CREDITS")
        cs_cred.file_operation = "A"
        cs_cred.current_vid = 1
        cs_cred.gp = self.gp
        cs_cred.raw_content = SAMPLE_CREDITS
        cs_cred.store(m_file_name.get_set(None, "CREDITS"))
        cs_cred.store(m_file.set(None, b"\x02" * 20, 6))
        cs_cred.store(m_bridge_file.set(1, cs_cred.ref(m_file_name.fnid), cs_cred.ref(m_file.fid)))
        credits_ast_parse(cs_cred)

        # Execute both ChangeSets
        self.assertTrue(cs_maint.execute())
        self.assertTrue(cs_cred.execute())
        G.TE.commit_all()

        # Validate Maintainer Section rows committed to DB
        sec_rows = MockDB.store.get(m_maintainer_section.table_name, {})
        self.assertEqual(len(sec_rows), 4)

        # Validate Credits Entry rows committed to DB
        cred_rows = MockDB.store.get(m_credits_entry.table_name, {})
        self.assertEqual(len(cred_rows), 3)

        # Validate Person Deduplication
        # Theodore Ts'o is in both MAINTAINERS and CREDITS with email tytso@mit.edu
        person_rows = list(MockDB.store.get(m_maintainer_person.table_name, {}).values())
        tytso_entries = [r for r in person_rows if r[2] == "tytso@mit.edu"]
        self.assertEqual(len(tytso_entries), 1, "Theodore Ts'o must be deduplicated to a single person row")

    def test_moved_file_r100_and_r_modify(self) -> None:
        """Test default_processing() for R100 exact rename and R modify rename."""
        from main import gp as main_gp
        from pipeline.file_processing import default_processing
        from pipeline.changesets import file_fid_cache

        G.DB = MockDB
        G.TE = TECachedDB()
        file_fid_cache.clear()
        main_gp.Table_Array = list(self.gp.Table_Array)
        G.TE.start(main_gp.Table_Array, MockDB)

        # Set up version context
        main_gp.Old_VID = 1
        main_gp.VID = 2
        self.gp.Old_VID = 1
        self.gp.VID = 2

        # 1. Seed Old Version (VID=1) files in TE
        # old_file_1: drivers/old_foo.c (fid=10)
        fn1 = G.TE.set(m_file_name.table_id, (None, "drivers/old_foo.c"))[0]
        G.TE.set(m_file.table_id, (10, b"\x01" * 20, 1))
        G.TE.set(m_bridge_file.table_id, (1, fn1, 10))

        # old_file_2: fs/old_bar.c (fid=20)
        fn2 = G.TE.set(m_file_name.table_id, (None, "fs/old_bar.c"))[0]
        G.TE.set(m_file.table_id, (20, b"\x02" * 20, 1))
        G.TE.set(m_bridge_file.table_id, (1, fn2, 20))

        # Commit initial seed rows into MockDB so view_select can join them
        G.TE.commit_all()

        # 2. Process R100 exact rename: drivers/old_foo.c -> drivers/new_foo.c
        cs_r100 = ChangeSet("R100\tdrivers/old_foo.c\tdrivers/new_foo.c")
        cs_r100.gp = main_gp
        default_processing(cs_r100)
        self.assertTrue(cs_r100.execute())

        # Verify R100 behavior:
        # - m_bridge_file has (2, new_fnid, 10) pointing to original fid=10
        bf_rows = G.TE.queued_set.get(m_bridge_file.table_id, {})
        new_foo_bf = [row for row in bf_rows.values() if row[0] == 2 and row[2] == 10]
        self.assertEqual(len(new_foo_bf), 1)

        # 3. Process R090 modify rename: fs/old_bar.c -> fs/new_bar.c
        cs_r90 = ChangeSet("R090\tfs/old_bar.c\tfs/new_bar.c")
        cs_r90.gp = main_gp
        default_processing(cs_r90)
        self.assertTrue(cs_r90.execute())

        # Verify R<100 behavior:
        # - New m_file created for modified blob
        new_file_rows = G.TE.queued_set.get(m_file.table_id, {})
        new_bar_files = [
            (v, *k) if isinstance(k, tuple) else (v, k)
            for k, v in new_file_rows.items()
            if isinstance(k, tuple) and k[1] == 1
        ]
        self.assertGreaterEqual(len(new_bar_files), 1)
        new_fid = new_bar_files[0][0]

        # - m_moved_file has (20, new_fid)
        moved_rows = G.TE.queued_set.get(m_moved_file.table_id, {})
        self.assertIn((20, new_fid), moved_rows)

    def test_r100_c_ast_pipeline_no_unresolved_refs(self) -> None:
        """Verify R100 exact rename (e.g. linux/fs/xfs/kmem.c) completes parse() and execute() without unresolved references."""
        from main import gp as main_gp
        from pipeline.file_processing import default_processing
        from pipeline.changesets import file_fid_cache

        G.DB = MockDB
        G.TE = TECachedDB()
        file_fid_cache.clear()
        main_gp.Table_Array = list(self.gp.Table_Array)
        G.TE.start(main_gp.Table_Array, MockDB)

        main_gp.Old_VID = 1
        main_gp.VID = 2
        self.gp.Old_VID = 1
        self.gp.VID = 2

        # 1. Seed old version file fs/xfs/linux-2.6/kmem.c (fid=55)
        fn_old = G.TE.set(m_file_name.table_id, (None, "fs/xfs/linux-2.6/kmem.c"))[0]
        G.TE.set(m_file.table_id, (55, b"\x03" * 20, 1))
        G.TE.set(m_bridge_file.table_id, (1, fn_old, 55))
        G.TE.commit_all()

        # 2. Process R100 exact rename
        cs_r100 = ChangeSet("R100\tfs/xfs/linux-2.6/kmem.c\tfs/xfs/kmem.c")
        cs_r100.gp = main_gp
        default_processing(cs_r100)
        cs_r100.parse()

        # 3. Ensure ChangeSet executes cleanly on first attempt with NO unresolvable tuples or infinite loops
        executed = cs_r100.execute()
        self.assertTrue(executed, "R100 changeset execute() must return True on first attempt")

        # 4. Verify both m_file_name records exist
        fn_old_row = G.TE.get(m_file_name.table_id, (None, "fs/xfs/linux-2.6/kmem.c"))
        fn_new_row = G.TE.get(m_file_name.table_id, (None, "fs/xfs/kmem.c"))
        self.assertIsNotNone(fn_old_row)
        self.assertIsNotNone(fn_new_row)

        # 5. Verify m_bridge_file links new fnid to old fid=55
        bf_rows = G.TE.queued_set.get(m_bridge_file.table_id, {})
        new_kmem_bf = [row for row in bf_rows.values() if row[0] == 2 and row[1] == fn_new_row[0] and row[2] == 55]
        self.assertEqual(len(new_kmem_bf), 1)

        # 6. Verify m_moved_file is empty for R100 (same fid maintained)
        moved_rows = G.TE.queued_set.get(m_moved_file.table_id, {})
        self.assertEqual(len(moved_rows), 0)

    def test_processing_maintainer_files_and_kbuild(self) -> None:
        """Test processing_maintainer_files and processing_kbuild helper routines."""
        from main import gp as main_gp
        from pipeline.maintainers import processing_maintainer_files
        from pipeline.file_references import processing_kbuild
        from pipeline.changesets import file_fid_cache

        G.DB = MockDB
        G.TE = TECachedDB()
        file_fid_cache.clear()
        main_gp.Table_Array = list(self.gp.Table_Array)
        G.TE.start(main_gp.Table_Array, MockDB)

        main_gp.VID = 1
        main_gp.Version_Name = "v3.0"

        # Mock MasterFile responses
        class FakeMF:
            def get_file(self, path: str, version: str) -> str:
                if path == "MAINTAINERS":
                    return SAMPLE_MAINTAINERS
                if path == "fs/ext4/Makefile":
                    return "obj-$(CONFIG_EXT4_FS) += ext4.o\next4-y := balloc.o inode.o\nobj-y += core.o\n"
                return ""

            def git_file_list(self, version: str) -> str:
                return "MAINTAINERS\nfs/ext4/Makefile\nfs/ext4/balloc.c\nfs/ext4/inode.c\nfs/ext4/core.c\nnet/ipv6/ip6_output.c\n"

        import main
        import pipeline.file_references
        import pipeline.maintainers
        steps = (pipeline.maintainers, pipeline.file_references)  # the modules that look `MF` up
        orig_mf = pipeline.maintainers.MF
        orig_g_mf = getattr(main.G, "MF", None)
        try:
            for step in steps:
                step.MF = FakeMF()
            main.G.MF = FakeMF()

            # Seed section and symbol
            sec_ext4 = G.TE.set(m_maintainer_section.table_id, (None, 1, "EXT4 FILE SYSTEM", "Maintained", "", "", "linux-ext4@vger.kernel.org", 1, None, None, None, None))
            sec_ext4_id = sec_ext4[0]
            sec_ipv6 = G.TE.set(m_maintainer_section.table_id, (None, 1, "IPV6 NETWORKING", "Maintained", "", "", "netdev@vger.kernel.org", 2, None, None, None, None))
            sec_ipv6_id = sec_ipv6[0]

            # Seed files
            fn_ids = {}
            for fid, path in [
                (9, "fs/ext4/Makefile"),
                (10, "fs/ext4/balloc.c"),
                (11, "fs/ext4/inode.c"),
                (12, "fs/ext4/core.c"),
                (13, "net/ipv6/ip6_output.c"),
            ]:
                fn_res = G.TE.set(m_file_name.table_id, (None, path))
                fnid = fn_res[0]
                fn_ids[path] = fnid
                G.TE.set(m_file.table_id, (fid, b"\x00" * 20, 1))
                G.TE.set(m_bridge_file.table_id, (1, fnid, fid))
            # The version's MAINTAINERS file is blob 1, the blob the seeded sections belong to
            maintainers_fnid = G.TE.set(m_file_name.table_id, (None, "MAINTAINERS"))[0]
            G.TE.set(m_bridge_file.table_id, (1, maintainers_fnid, 1))

            # 1. Run processing_maintainer_files; the sections are only staged in the TableEngine, so the database
            # read yields nothing usable and the step falls back to the TableEngine lookup
            with mock.patch("parser.maintainer_ast.maintainer_store.blob_section_ids", side_effect=RuntimeError("unreadable")):
                processing_maintainer_files("v3.0")

            # Verify m_maintainer_file staging:
            # balloc.c and inode.c and core.c matched EXT4 FILE SYSTEM
            sec_ext4_row = m_maintainer_section.get(None, None, "EXT4 FILE SYSTEM", None, None, None, None, None, None, None, None, None)
            self.assertIsNotNone(sec_ext4_row)
            sec_ext4_id = sec_ext4_row[2][0]

            sec_ipv6_row = m_maintainer_section.get(None, None, "IPV6 NETWORKING", None, None, None, None, None, None, None, None, None)
            self.assertIsNotNone(sec_ipv6_row)
            sec_ipv6_id = sec_ipv6_row[2][0]

            maint_file_rows = G.TE.queued_set.get(m_maintainer_file.table_id, {})
            self.assertIn((sec_ext4_id, fn_ids["fs/ext4/balloc.c"]), maint_file_rows)
            self.assertIn((sec_ext4_id, fn_ids["fs/ext4/inode.c"]), maint_file_rows)
            self.assertIn((sec_ext4_id, fn_ids["fs/ext4/core.c"]), maint_file_rows)
            self.assertIn((sec_ipv6_id, fn_ids["net/ipv6/ip6_output.c"]), maint_file_rows)

            # 2. Run processing_kbuild
            processing_kbuild("v3.0")

            # Verify the Makefile's rules (m_kbuild_symbol): ext4.o's members balloc.c / inode.c and core.o,
            # all keyed by the Makefile's (blob 9, path), with the symbol of their rule; no m_file_reference row
            from core.DBLayout import m_kbuild_symbol
            rules = {(row[0], row[1], row[10], row[3]) for row in G.TE.queued_set.get(m_kbuild_symbol.table_id, {}).values()}
            mk = fn_ids["fs/ext4/Makefile"]
            self.assertIn((9, mk, fn_ids["fs/ext4/balloc.c"], "EXT4_FS"), rules)
            self.assertIn((9, mk, fn_ids["fs/ext4/inode.c"], "EXT4_FS"), rules)
            self.assertIn((9, mk, fn_ids["fs/ext4/core.c"], "y"), rules)
            kbuild_refs = [row for row in G.TE.queued_set.get(m_file_reference.table_id, {}).values() if row[4] in (3, 4)]
            self.assertEqual(kbuild_refs, [])
        finally:
            for step in steps:
                step.MF = orig_mf
            if orig_g_mf is not None:
                main.G.MF = orig_g_mf


class TestMaintainerDiff(unittest.TestCase):
    """Test pure semantic MAINTAINERS diffing (`parser.maintainer_ast.maintainer_diff.diff_maintainers`)."""

    def test_removed_added_renamed_consolidated_and_changed(self) -> None:
        from parser.maintainer_ast.maintainer_diff import diff_maintainers

        raw_a = """CRYPTO LIBRARY
M: Herbert Xu <herbert@gondor.apana.org.au>
S: Maintained
F: lib/crypto/

GOOGLE FIRMWARE DRIVERS
M: Julius Werner <jwerner@chromium.org>
S: Supported
T: git https://chromium.googlesource.com/chromiumos/third_party/kernel
F: drivers/firmware/google/

KEYS-TRUSTED-PLPKS
M: Nayna Jain <nayna@linux.ibm.com>
S: Supported
F: security/keys/trusted-keys/trusted_plpks.c

LEGACY FOOBAR DRIVER
M: Old Dev <old@example.org>
S: Maintained
F: drivers/misc/legacy_foobar/

SIPHASH PRF ROUTINES
M: Jason Donenfeld <Jason@zx2c4.com>
S: Maintained
F: lib/siphash.c
F: include/linux/siphash.h

USB GADGET SUBSYSTEM
M: Greg KH <gregkh@linuxfoundation.org>
S: Maintained
F: drivers/usb/gadget/
F: drivers/usb/gadget/udc/legacy_udc.c

THE REST
M: Linus Torvalds <torvalds@linux-foundation.org>
S: Maintained
F: *
F: */
"""

        raw_b = """CRYPTO LIBRARY
M: Herbert Xu <herbert@gondor.apana.org.au>
S: Maintained
F: lib/crypto/
F: lib/siphash.c
F: include/linux/siphash.h

COREBOOT FIRMWARE DRIVERS
M: Julius Werner <jwerner@chromium.org>
S: Supported
T: git https://chromium.googlesource.com/chromiumos/third_party/kernel
F: drivers/firmware/google/

KEYS-TRUSTED-PKWM
M: Nayna Jain <nayna@linux.ibm.com>
S: Supported
F: security/keys/trusted-keys/trusted_pkwm.c

NEW BAZ DRIVER
M: New Dev <new@example.org>
S: Maintained
F: drivers/misc/new_baz.c

USB GADGET SUBSYSTEM
M: Greg KH <gregkh@linuxfoundation.org>
M: New CoMaint <comaint@example.org>
S: Supported
F: drivers/usb/gadget/
F: drivers/usb/gadget/function/u_new.c

THE REST
M: Linus Torvalds <torvalds@linux-foundation.org>
S: Maintained
F: *
F: */
"""
        secs_a = MaintainerParser(raw_a).parse()
        secs_b = MaintainerParser(raw_b).parse()

        files_a = {
            "lib/crypto/sha256.c",
            "drivers/firmware/google/coreboot_table.c",
            "security/keys/trusted-keys/trusted_plpks.c",
            "drivers/misc/legacy_foobar/main.c",
            "lib/siphash.c",
            "include/linux/siphash.h",
            "drivers/usb/gadget/udc/core.c",
            "drivers/usb/gadget/udc/legacy_udc.c",
        }
        files_b = {
            "lib/crypto/sha256.c",
            "drivers/firmware/google/coreboot_table.c",
            "security/keys/trusted-keys/trusted_pkwm.c",
            "drivers/misc/new_baz.c",
            "lib/siphash.c",
            "include/linux/siphash.h",
            "drivers/usb/gadget/udc/core.c",
            "drivers/usb/gadget/function/u_new.c",
        }
        renamed_files = {
            "security/keys/trusted-keys/trusted_plpks.c": "security/keys/trusted-keys/trusted_pkwm.c",
        }
        deleted_files = {
            "drivers/misc/legacy_foobar/main.c",
            "drivers/usb/gadget/udc/legacy_udc.c",
        }

        res = diff_maintainers(
            secs_a,
            secs_b,
            renamed_files=renamed_files,
            deleted_files=deleted_files,
            files_a=files_a,
            files_b=files_b,
        )
        self.assertEqual([r["name"] for r in res["removed"]], ["LEGACY FOOBAR DRIVER"])
        self.assertEqual([a["name"] for a in res["added"]], ["NEW BAZ DRIVER"])

        renamed_pairs = {(r["kind"], r["old_name"], r["new_name"]) for r in res["renamed"]}
        self.assertIn(("renamed", "GOOGLE FIRMWARE DRIVERS", "COREBOOT FIRMWARE DRIVERS"), renamed_pairs)
        self.assertIn(("renamed", "KEYS-TRUSTED-PLPKS", "KEYS-TRUSTED-PKWM"), renamed_pairs)
        self.assertIn(("consolidated", "SIPHASH PRF ROUTINES", "CRYPTO LIBRARY"), renamed_pairs)

        changed_by_name = {c["name"]: c for c in res["changed"]}
        usb = changed_by_name["USB GADGET SUBSYSTEM"]
        self.assertEqual(usb["files_removed"], ["drivers/usb/gadget/udc/legacy_udc.c"])
        self.assertEqual(usb["files_added"], ["drivers/usb/gadget/function/u_new.c"])
        self.assertEqual(usb["status_changed"], {"before": "Maintained", "after": "Supported"})
        self.assertEqual(usb["maintainers_changed"]["added"], ["New CoMaint <comaint@example.org>"])
        self.assertEqual(res["summary"]["removed"], 1)
        self.assertEqual(res["summary"]["added"], 1)
        self.assertEqual(res["summary"]["renamed"], 3)


if __name__ == "__main__":
    unittest.main()
