"""tests/test_webapp_maintainer.py - Unit & Integration Test Suite for WebApp Maintainers & Credits API.

Validates the FastAPI web endpoints for the subsystems catalog, developer profiles with CREDITS
cross-referencing, and the credits overview.
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db_engine.spec import gt
from tests import require_indexed_ref
from tests.db_fixtures import requires_live_db
from webapp.backend.database.pool import get_reader
from webapp.backend.services.maintainer_service import (
    MaintainerService,
    _address_in_domain,
    _build_identity_index,
    _clean_name,
    _domain_query,
    _emails_in_domain,
    _identity_key,
)

maintainer_service = MaintainerService()
get_maintainers_overview = maintainer_service.get_overview
get_person_profile = maintainer_service.get_person_profile
get_credits_overview = maintainer_service.get_credits


@requires_live_db("maintainer endpoints read the live database")
class TestWebAppMaintainerEndpoints(unittest.TestCase):
    """Test web application backend endpoints for Maintainer and Credits subsystems."""

    @classmethod
    def setUpClass(cls) -> None:
        try:
            with get_reader() as reader:
                count = reader.count_rows("m_maintainer_section", {"sec_id": gt(0)})
                if count == 0:
                    raise unittest.SkipTest("m_maintainer_section is not populated in active database.")
        except unittest.SkipTest:
            raise
        except Exception as e:
            raise unittest.SkipTest(f"Database check failed: {e}") from e

    def test_maintainers_overview_and_search(self) -> None:
        require_indexed_ref("v3.0")
        # Search for ext4 subsystem
        res = get_maintainers_overview("v3.0", "ext4")
        self.assertIn("sections", res)
        self.assertGreaterEqual(len(res["sections"]), 1)

        ext4_sec = next((s for s in res["sections"] if "EXT4" in s["name"]), None)
        self.assertIsNotNone(ext4_sec)
        self.assertEqual(ext4_sec["name"], "EXT4 FILE SYSTEM")
        self.assertIn("maintainers", ext4_sec)
        self.assertGreaterEqual(len(ext4_sec["maintainers"]), 1)

    def test_person_profile_and_cross_referencing(self) -> None:
        require_indexed_ref("v3.0")
        # Profile lookup for Theodore Ts'o
        res = get_person_profile("v3.0", "tytso@mit.edu")
        self.assertIn("person", res)
        self.assertIn("credits", res)
        self.assertIn("subsystems", res)

        self.assertEqual(res["person"]["email"], "tytso@mit.edu")
        self.assertTrue(res["in_credits"])
        self.assertIsNotNone(res["credits"])
        self.assertIn("description", res["credits"])
        self.assertGreaterEqual(res["subsystems_count"], 1)

        subsystem_names = [s["name"] for s in res["subsystems"]]
        self.assertIn("EXT4 FILE SYSTEM", subsystem_names)

        # Test URL encoded email lookups (e.g. tytso%40mit.edu and tytso%2540mit.edu)
        res_enc1 = get_person_profile("v3.0", "tytso%40mit.edu")
        self.assertEqual(res_enc1["person"]["email"], "tytso@mit.edu")

        res_enc2 = get_person_profile("v3.0", "tytso%2540mit.edu")
        self.assertEqual(res_enc2["person"]["email"], "tytso@mit.edu")

        # Test lookup for Andrew Morton (akpm%2540linux-foundation.org)
        res_akpm = get_person_profile("v3.0", "akpm%2540linux-foundation.org")
        self.assertIn("Andrew", res_akpm["person"]["name"])

    def test_credits_overview_and_keyword_search(self) -> None:
        require_indexed_ref("v3.0")
        # Search credits for Linus
        res = get_credits_overview("v3.0", "Linus")
        self.assertIn("credits", res)
        self.assertGreaterEqual(res["total"], 1)

        linus = next((c for c in res["credits"] if "Linus" in c["name"]), None)
        self.assertIsNotNone(linus)
        self.assertIn("Torvalds", linus["name"])
        self.assertIn("Original", linus["description"])

    def test_identity_index_rules(self) -> None:
        # Pure grouping rules: name folding, name-less attach to dominant owner, no email chaining
        self.assertEqual(_clean_name('  "Ben  Dooks" '), "Ben Dooks")
        self.assertEqual(_clean_name("From: Greg Kroah-Hartman"), "Greg Kroah-Hartman")
        idx = _build_identity_index([
            (1, "Marcel Holtmann", "marcel@holtmann.org"),
            (2, "Marcel Holtmann", ""),
            (3, "Marcel Holtman", "marcel@holtmann.org"),
            (4, "", "marcel@holtmann.org"),
            (5, "Jeff Layton", "shared@example.org"),
            (6, "Cyrill Gorcunov", "shared@example.org"),
        ])
        self.assertEqual(idx[1], idx[2])
        self.assertEqual(idx[4], idx[1])  # dominant owner (larger identity) wins the name-less alias
        self.assertNotEqual(idx[3], idx[1])  # named identities never merge by email
        self.assertNotEqual(idx[5], idx[6])

    def test_domain_query_rules(self) -> None:
        self.assertEqual(_domain_query("@Intel.com"), "intel.com")
        self.assertEqual(_domain_query("  @intel.com. "), "intel.com")
        self.assertIsNone(_domain_query("intel.com"))
        self.assertIsNone(_domain_query("@"))
        self.assertIsNone(_domain_query("@a@intel.com"))
        self.assertIsNone(_domain_query("jdoe@intel.com"))

        self.assertTrue(_address_in_domain("jdoe@intel.com", "intel.com"))
        self.assertTrue(_address_in_domain("JDoe@Linux.Intel.COM", "intel.com"))
        self.assertTrue(_address_in_domain("[fenghua.yu@intel.com]", "intel.com"))
        self.assertTrue(_address_in_domain("<x@sc.intel.com>", "intel.com"))
        self.assertFalse(_address_in_domain("tony.luck@lintel.com", "intel.com"))
        self.assertFalse(_address_in_domain("x@intel.com.au", "intel.com"))
        self.assertFalse(_address_in_domain("x@intel.community", "intel.com"))
        self.assertFalse(_address_in_domain("x at intel.com", "intel.com"))
        self.assertFalse(_address_in_domain("@intel.com", "intel.com"))
        self.assertFalse(_address_in_domain("x@intel.com", "linux.intel.com"))

        self.assertEqual(
            _emails_in_domain("a@intel.com, b@yahoo.com, c@linux.intel.com", "intel.com"),
            ["a@intel.com", "c@linux.intel.com"],
        )

    def test_domain_search_across_sections(self) -> None:
        require_indexed_ref("v3.0")
        devs = maintainer_service.get_developers("v3.0", query="@intel.com")["developers"]
        self.assertGreater(len(devs), 0)
        for d in devs:
            self.assertTrue(d["matched_emails"], d)
            self.assertTrue(all(_address_in_domain(e, "intel.com") for e in d["matched_emails"]), d)
        # Subdomains are included; a subdomain filter is a subset of its parent domain
        sub = maintainer_service.get_developers("v3.0", query="@linux.intel.com")["developers"]
        self.assertGreater(len(sub), 0)
        self.assertTrue({d["person_id"] for d in sub} <= {d["person_id"] for d in devs})
        self.assertTrue(any(e.casefold().endswith("@linux.intel.com") for d in devs for e in d["matched_emails"]))
        # A plain search carries no matched_emails and is unchanged
        self.assertNotIn("matched_emails", maintainer_service.get_developers("v3.0", query="intel")["developers"][0])

        secs = get_maintainers_overview("v3.0", "@intel.com")["sections"]
        self.assertGreater(len(secs), 0)
        for sec in secs[:10]:
            detail = maintainer_service.get_section_detail("v3.0", str(sec["sec_id"]))
            self.assertTrue(
                any(_emails_in_domain(m["email"], "intel.com") for m in detail["members"]),
                sec["name"],
            )

        for c in get_credits_overview("v3.0", "@intel.com")["credits"]:
            self.assertTrue(any(_address_in_domain(e, "intel.com") for e in c["emails"]), c)

        self.assertEqual(maintainer_service.get_developers("v3.0", query="@no-such-domain.invalid")["developers"], [])
        self.assertEqual(get_maintainers_overview("v3.0", "@no-such-domain.invalid")["sections"], [])

    def test_developers_and_credits_have_no_duplicates(self) -> None:
        devs = maintainer_service.get_developers("v3.0")["developers"]
        keys = [_identity_key(d["name"], d["email"]) for d in devs]
        self.assertEqual(len(keys), len(set(keys)), "Developers directory lists an identity twice")
        self.assertEqual(len({d["person_id"] for d in devs}), len(devs))

        credits = maintainer_service.get_credits("v3.0")["credits"]
        c_keys = [_identity_key(c["name"], c["email"]) for c in credits]
        self.assertEqual(len(c_keys), len(set(c_keys)), "CREDITS lists an identity twice")

        # A merged card and its profile agree on aliases and subsystem count
        top = devs[0]
        prof = get_person_profile("v3.0", top["person_id"])
        self.assertEqual(prof["alias_person_ids"], top["alias_person_ids"])
        self.assertEqual(prof["subsystems_count"], top["subsystems_count"])


class TestMaintainerHardening(unittest.TestCase):
    """BE-012 & BE-024 regression: indexed=False on unparsed version, no empty cache poisoning, match path bounds."""

    def test_unindexed_version_not_poisoned_in_cache(self) -> None:
        from unittest.mock import patch

        from core.DBLayout import TABLES
        from tests.db_fixtures import make_db, patch_reader
        from webapp.backend.services.maintainer_service import (
            _MAINTAINER_CACHE,
            MaintainerService,
        )

        db = make_db("mock", tables=TABLES)
        _MAINTAINER_CACHE.clear()
        self.addCleanup(_MAINTAINER_CACHE.clear)
        svc = MaintainerService()

        with patch_reader(db), \
                patch("webapp.backend.services.maintainer_service.get_version_info", return_value=(1, "v-unindexed")), \
                patch("webapp.backend.services.tree_resolver.git_tree_resolver.blob_paths", return_value={}):
            overview = svc.get_overview("v-unindexed")
            self.assertFalse(overview["indexed"])
            sections, _matcher = svc.get_maintainer_data("v-unindexed")
        self.assertEqual(sections, [])
        self.assertIsNone(_MAINTAINER_CACHE.get("v-unindexed"))

    def test_match_router_rejects_traversal_and_oversized_patch(self) -> None:
        from fastapi import HTTPException

        from webapp.backend.routers.maintainers import match_maintainers

        with self.assertRaises(HTTPException) as bad_path:
            match_maintainers("v3.0", {"paths": ["../../etc/passwd"]})
        self.assertEqual(bad_path.exception.status_code, 400)

        with self.assertRaises(HTTPException) as too_big:
            match_maintainers("v3.0", {"patch_text": "x" * 5_000_001})
        self.assertEqual(too_big.exception.status_code, 413)

    def test_large_section_and_credit_scopes_with_limit_sqlite(self) -> None:
        from unittest.mock import patch

        from core.DBLayout import TABLES
        from tests.db_fixtures import make_db, patch_reader
        from webapp.backend.services.maintainer_service import MaintainerService

        db = make_db("sqlite", tables=TABLES)
        try:
            db.insert_rows("m_file_blob", ["blob_id", "blob_hash", "ftype"], [(1, b"\x01" * 20, 1)])
            db.insert_rows("m_maintainer_person", ["person_id", "name", "email"], [(10, "Jai Luthra", "jai@kernel.org")])
            db.insert_rows(
                "m_maintainer_section",
                ["sec_id", "blob_id", "name", "status", "scm_tree", "web_page", "mailing_list", "ast_id"],
                [(42, 1, "F2FS FILE SYSTEM", "Maintained", "", "", "", 0)],
            )
            db.insert_rows("m_maintainer_member", ["sec_id", "person_id", "role_type", "priority"], [(42, 10, 1, 0)])
            db.insert_rows(
                "m_credits_entry",
                ["credit_id", "blob_id", "person_id", "web_page", "pgp_key", "description", "snail_mail", "ast_id"],
                [(99, 1, 10, "https://example.org", "", "F2FS credits", "", 0)],
            )

            svc = MaintainerService()
            large_sec_ids = list(range(1, 1205))
            large_credit_ids = list(range(1, 705))
            with patch_reader(db), \
                    patch("webapp.backend.services.maintainer_service.get_version_info", return_value=(1, "v7.4-rc6")), \
                    patch.object(svc, "_version_scope", return_value=(large_sec_ids, large_credit_ids)), \
                    patch.object(svc, "_section_files", return_value=[]):
                sec = svc.get_section_detail("v7.4-rc6", "F2FS FILE SYSTEM")
                self.assertEqual(sec["sec_id"], 42)
                self.assertEqual(sec["name"], "F2FS FILE SYSTEM")
                person = svc.get_person_profile("v7.4-rc6", 10)
                self.assertTrue(person["in_credits"])
                self.assertEqual(person["credits"]["description"], "F2FS credits")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
