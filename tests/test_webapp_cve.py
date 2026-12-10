"""tests/test_webapp_cve.py - Linux kernel CVE records (H4, webapp/API.md section 4.11)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from db_engine import MockDB

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webapp.backend.services import cve_service as cs

INTRO, FIX, STABLE_FIX = "a" * 40, "b" * 40, "c" * 40


def cna_record(cve_id: str) -> dict:
    """The kernel CNA's shape: git ranges in one entry, versions per stable series in two entries."""
    return {
        "cveMetadata": {"cveId": cve_id, "state": "PUBLISHED", "assignerShortName": "Linux", "datePublished": "2024-05-01T00:00:00"},
        "containers": {"cna": {
            "title": "net: fix a leak", "descriptions": [{"lang": "en", "value": "In the Linux kernel, ..."}],
            "metrics": [{"cvssV3_1": {"baseScore": 7.8, "baseSeverity": "HIGH", "vectorString": "CVSS:3.1/AV:L"}}],
            "affected": [
                {"defaultStatus": "unaffected", "programFiles": ["net/core/x.c"], "versions": [
                    {"version": INTRO, "lessThan": FIX, "status": "affected", "versionType": "git"},
                    {"version": INTRO, "lessThan": STABLE_FIX, "status": "affected", "versionType": "git"},
                    {"version": "5.4.262", "lessThan": "5.4.269", "status": "affected", "versionType": "semver"},
                ]},
                {"defaultStatus": "affected", "versions": [
                    {"version": "6.5", "status": "affected"},
                    {"version": "0", "lessThan": "6.5", "status": "unaffected", "versionType": "semver"},
                    {"version": "5.4.269", "lessThanOrEqual": "5.4.*", "status": "unaffected", "versionType": "semver"},
                    {"version": "6.6.17", "lessThanOrEqual": "6.6.*", "status": "unaffected", "versionType": "semver"},
                    {"version": "6.8", "lessThanOrEqual": "*", "status": "unaffected", "versionType": "original_commit_for_fix"},
                    {"version": "4.7-rc1 through 4.13", "status": "affected"},
                ]},
            ],
            "references": [{"url": "https://git.kernel.org/stable/c/" + FIX}, {"url": "javascript:alert(1)"}],
        }},
    }


def other_record(cve_id: str, desc: str, urls: list[str], product: str = "n/a") -> dict:
    return {
        "cveMetadata": {"cveId": cve_id, "state": "PUBLISHED", "assignerShortName": "mitre", "datePublished": "2016-10-10"},
        "containers": {
            "cna": {"descriptions": [{"lang": "en", "value": desc}],
                    "affected": [{"vendor": "n/a", "product": product, "versions": [{"version": "n/a", "status": "affected"}]}],
                    "references": [{"url": u} for u in urls[:1]]},
            "adp": [{"title": "CVE Program Container", "references": [{"url": u} for u in urls[1:]]},
                    {"title": "CISA ADP Vulnrichment", "metrics": [{"other": {"type": "kev", "content": {"dateAdded": "2022-03-03"}}},
                                                                    {"cvssV3_1": {"baseScore": 7.0, "baseSeverity": "HIGH"}}]}],
        },
    }


class FakeContext(cs.Context):
    """Containment from a table: {sha: bool}, with optional backports and Fixes: targets."""

    def __init__(self, release: str, contained: dict, backports: dict | None = None, fixes: dict | None = None, released: set | None = None) -> None:
        # No release index here: every lookup below comes from the tables
        self.release = release
        self.p = cs.rs.parse_tag(release)
        self.version = release[1:]
        self.key = cs.rs.release_key(release)
        self.base_key = cs.rs.release_key(cs.rs.series_name(self.p["series"]))
        self._contained, self._bp, self._fx = contained, backports or {}, fixes or {}
        self._released = released if released is not None else set(contained)
        self._rel = None

    def tags(self, sha):
        return {"mainline": "v1.0", "stable": None} if sha in self._released else None

    def contains(self, sha):
        return bool(self._contained.get(sha))

    def applies(self, fix):
        return fix != STABLE_FIX

    def backports(self, sha):
        return self._bp.get(sha, [])

    def fixes_tags(self, sha):
        return self._fx.get(sha, [])


class TestCveParsing(unittest.TestCase):
    def test_kernel_cna_record(self) -> None:
        r = cs.parse_record(cna_record("CVE-2024-12345"))
        self.assertEqual(r["kind"], "cna")
        self.assertEqual(r["ranges"][0], {"introduced": INTRO, "fixed": FIX, "files": ["net/core/x.c"]})
        self.assertEqual(r["references"], ["https://git.kernel.org/stable/c/" + FIX])
        self.assertEqual(r["cvss"]["score"], 7.8)
        self.assertEqual([e["default"] for e in r["entries"]], ["unaffected", "affected"])
        # "4.7-rc1 through 4.13" is not a version: dropped
        self.assertFalse(any("through" in v["version"] for e in r["entries"] for v in e["versions"]))
        self.assertIsNone(cs.parse_record({"cveMetadata": {"cveId": "nope"}}))
        rejected = cna_record("CVE-2024-12346")
        rejected["cveMetadata"]["state"] = "REJECTED"
        self.assertIsNone(cs.parse_record(rejected))

    def test_commit_text_and_foreign_records(self) -> None:
        sha = "19be0eaffa3ac7d8eb6784ad9bdbc7d67ed8e619"
        r = cs.parse_record(other_record("CVE-2016-5195", "Race condition in mm/gup.c in the Linux kernel 2.x through 4.x before 4.8.3 allows ...",
                                         ["https://example.org/a", f"https://github.com/torvalds/linux/commit/{sha}",
                                          f"http://git.kernel.org/cgit/linux/kernel/git/torvalds/linux.git/commit/?id={sha}"]))
        self.assertEqual(r["kind"], "commit")
        self.assertEqual(r["ranges"], [{"introduced": None, "fixed": sha, "files": []}])
        self.assertEqual(r["kev"], "2022-03-03")
        self.assertEqual(r["entries"][0]["versions"], [{"version": "0", "lessThan": "4.8.3", "status": "affected"}])
        t = cs.parse_record(other_record("CVE-2014-3180", "In kernel/compat.c in the Linux kernel before 3.17, as used in Google Chrome OS ...", []))
        self.assertEqual(t["kind"], "text")
        self.assertEqual(t["entries"][0]["source"], "description")
        # Another git.kernel.org project, no kernel wording: not a kernel record
        self.assertIsNone(cs.parse_record(other_record(
            "CVE-2015-0247", "Heap-based buffer overflow in openfs.c in the libext2fs library in e2fsprogs before 1.42.12 ...",
            ["http://git.kernel.org/cgit/fs/ext2/e2fsprogs.git/commit/?id=" + "d" * 40])))

    def test_kernel_commit_urls(self) -> None:
        sha = "0123456789abcdef0123456789abcdef01234567"
        urls = [f"https://git.kernel.org/linus/{sha}", f"https://git.kernel.org/stable/c/{sha[:12]}",
                f"https://git.kernel.org/pub/scm/linux/kernel/git/davem/net.git/commit/?h=master&id={sha}",
                f"http://git.kernel.org/?p=linux/kernel/git/torvalds/linux-2.6.git;a=commit;h={sha}",
                f"https://github.com/torvalds/linux/commit/{sha}.patch",
                f"https://git.kernel.org/pub/scm/fs/ext2/e2fsprogs.git/commit/?id={'e' * 40}",
                f"https://github.com/someone/linux/commit/{'f' * 40}", "https://git.kernel.org/linus/abc123"]
        self.assertEqual(cs.kernel_commits(urls), [sha, sha[:12]])

    def test_description_bound(self) -> None:
        self.assertEqual(cs.description_bound("The Linux kernel through 6.0.6 has ..."),
                         {"version": "0", "lessThanOrEqual": "6.0.6", "status": "affected"})
        self.assertEqual(cs.description_bound("Linux kernel before 3.2.3, and 3.3.x before 3.3.1, allows ..."),
                         {"version": "0", "lessThan": "3.3.1", "status": "affected"})
        self.assertIsNone(cs.description_bound("Junos OS before 21.4 ..."))


class TestCveVersions(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = cs.parse_record(cna_record("CVE-2024-00001"))["entries"]

    def test_entries_answer_on_their_own(self) -> None:
        st = lambda v: cs.version_status(self.entries, v)
        self.assertEqual(st("3.0"), "unaffected")        # before the bug
        self.assertEqual(st("5.4.100"), "unaffected")    # the stable series before the backported bug
        self.assertEqual(st("5.4.265"), "affected")      # backported bug, not fixed yet
        self.assertEqual(st("5.4.270"), "fixed")         # same series, fixed
        self.assertEqual(st("6.5"), "affected")          # introduced
        self.assertEqual(st("6.6"), "affected")          # default of the second entry
        self.assertEqual(st("6.6.20"), "fixed")
        self.assertEqual(st("6.8"), "fixed")
        self.assertEqual(st("6.2.5"), "unaffected")      # a series that never had it


class TestCveAffects(unittest.TestCase):
    def test_cna_versions_then_git_ranges(self) -> None:
        rec = cs.parse_record(cna_record("CVE-2024-00001"))
        self.assertEqual(cs.affects(rec, "v6.6", FakeContext("v6.6", {})), ("affected", "record"))
        self.assertEqual(cs.affects(rec, "v5.4.270", FakeContext("v5.4.270", {})), ("fixed", "record"))
        # -rc tags: commit containment, the stable branch's fix ignored
        self.assertEqual(cs.affects(rec, "v6.8-rc3", FakeContext("v6.8-rc3", {INTRO: True, FIX: False})), ("affected", "record"))
        self.assertEqual(cs.affects(rec, "v6.8-rc5", FakeContext("v6.8-rc5", {INTRO: True, FIX: True})), ("fixed", "record"))
        self.assertEqual(cs.affects(rec, "v6.4-rc1", FakeContext("v6.4-rc1", {INTRO: False, FIX: False})), ("unaffected", "record"))
        # A fix in no release yet: affected unless a released range says fixed
        self.assertEqual(cs.affects(rec, "v6.8-rc3", FakeContext("v6.8-rc3", {INTRO: True}, released={INTRO})), ("affected", "record"))

    def test_commit_records(self) -> None:
        sha = "1" * 40
        rec = {"kind": "commit", "ranges": [{"introduced": None, "fixed": sha, "files": []}], "entries": []}
        self.assertEqual(cs.affects(rec, "v4.8", FakeContext("v4.8", {sha: False})), ("possibly", "reference"))
        self.assertEqual(cs.affects(rec, "v4.9", FakeContext("v4.9", {sha: True})), ("fixed", "reference"))
        # Its stable backport is in the release
        self.assertEqual(cs.affects(rec, "v4.8.3", FakeContext("v4.8.3", {sha: False, "2" * 40: True}, backports={sha: ["2" * 40]})), ("fixed", "reference"))
        # The Fixes: tag names the commit that introduced the bug
        self.assertEqual(cs.affects(rec, "v4.8", FakeContext("v4.8", {sha: False, "3" * 40: True}, fixes={sha: ["3" * 40]})), ("affected", "fixes-tag"))
        self.assertEqual(cs.affects(rec, "v3.0", FakeContext("v3.0", {sha: False, "3" * 40: False}, fixes={sha: ["3" * 40]})), ("unaffected", "fixes-tag"))

    def test_text_records(self) -> None:
        rec = {"kind": "text", "ranges": [], "entries": [{"default": None, "source": "description",
                                                          "versions": [{"version": "0", "lessThan": "3.17", "status": "affected"}]}]}
        self.assertEqual(cs.affects(rec, "v3.0", FakeContext("v3.0", {})), ("possibly", "description"))
        self.assertEqual(cs.affects(rec, "v4.0", FakeContext("v4.0", {})), ("unknown", ""))

    def test_ids_validated(self) -> None:
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            cs.record("../etc")


class TestCveFromDatabase(unittest.TestCase):
    """The webapp reads what the parser ingested (m_cve_source, m_cve, m_cve_commit)."""

    def setUp(self) -> None:
        import zlib
        rec = cs.parse_record(cna_record("CVE-2024-0001"))
        other = cs.parse_record(other_record("CVE-2016-5195", "Race in the Linux kernel before 4.8.3",
                                             ["https://github.com/torvalds/linux/commit/" + FIX[:12]]))
        self.db = MockDB(use_global=False)
        self.db.insert_rows("m_cve_source", ["name", "layout", "head", "format", "records", "built_at"],
                            [("cvelistV5", "cvelist", bytes.fromhex("e" * 40), cs.RECORD_FORMAT, 2, 1700000000)])
        self.db.insert_rows("m_cve", ["cve_id", "year", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
                            [(r["id"], cs.cve_year(r["id"]), 0, 0, 0, 0, 0, "", "", zlib.compress(json.dumps(r).encode())) for r in (rec, other)])
        self.db.insert_rows("m_cve_commit", ["commit_hash", "role", "cve_id"], [
            (FIX, cs.ROLE_FIX, "CVE-2024-0001"), (INTRO, cs.ROLE_INTRODUCED, "CVE-2024-0001"),
            (FIX[:12], cs.ROLE_FIX, "CVE-2016-5195"), (STABLE_FIX, cs.ROLE_FIX, "CVE-2024-0001")])
        self.reads = 0

        def reader():
            self.reads += 1
            return self.db.reader()

        self.patch = patch.object(cs, "get_reader", reader)
        self.patch.start()
        cs.clear_cache()

    def tearDown(self) -> None:
        self.patch.stop()
        cs.clear_cache()

    def test_status_and_records(self) -> None:
        st = cs.status()
        self.assertEqual((st["ingested"], st["layout"], st["records"], st["head"]), (True, "cvelist", 2, "e" * 40))
        recs = cs.records()
        self.assertEqual(sorted(recs), ["CVE-2016-5195", "CVE-2024-0001"])
        self.assertEqual(recs["CVE-2016-5195"]["kind"], "commit")
        self.assertEqual(cs.kinds(recs), {"cna": 1, "commit": 1, "text": 0})
        n = self.reads
        cs.records()
        self.assertEqual(self.reads, n, "loaded once per ingestion")

    def test_for_commit(self) -> None:
        self.assertEqual(cs.for_commit(FIX), {"fixes": ["CVE-2016-5195", "CVE-2024-0001"], "introduced": [], "fixes_upstream": []})
        self.assertEqual(cs.for_commit(INTRO)["introduced"], ["CVE-2024-0001"])
        self.assertEqual(cs.for_commit("d" * 40, upstream=[STABLE_FIX])["fixes_upstream"], ["CVE-2024-0001"])
        self.assertEqual(cs.for_commit("not a sha"), {"fixes": [], "introduced": [], "fixes_upstream": []})

    def test_cves_for_file(self) -> None:
        self.db.insert_rows("m_cve_file", ["cve_id", "file_path"], [("CVE-2024-0001", "fs/ext4/super.c")])
        # v6.6 is affected by CVE-2024-0001 -> included by default
        res_aff = cs.cves_for_file("v6.6", "fs/ext4/super.c")
        self.assertEqual(res_aff["total"], 1)
        self.assertEqual(res_aff["file_path"], "fs/ext4/super.c")
        self.assertEqual(res_aff["cves"][0]["cve_id"], "CVE-2024-0001")
        self.assertEqual(res_aff["cves"][0]["status"], "unfixed")

        # v6.1.55 predates 6.5 (and 5.4.262 is a 5.4 stable line) -> unaffected -> excluded by default, opt-in via include_unaffected
        res_def = cs.cves_for_file("v6.1.55", "fs/ext4/super.c")
        self.assertEqual(res_def["total"], 0)
        self.assertEqual(res_def["counts"]["unaffected"], 1)
        res_inc = cs.cves_for_file("v6.1.55", "fs/ext4/super.c", include_unaffected=True)
        self.assertEqual(res_inc["total"], 1)
        self.assertEqual(res_inc["cves"][0]["state"], "unaffected")
        self.assertEqual(res_inc["cves"][0]["status"], "unaffected")

    def test_affects_evaluates_stable_backport_fix(self) -> None:
        from unittest import mock
        # Range 1 is mainline fix (not in release), Range 2 is stable backport fix (contained in release)
        rec = {
            "kind": "cna",
            "ranges": [
                {"introduced": INTRO, "fixed": FIX},
                {"introduced": INTRO, "fixed": STABLE_FIX},
            ],
            "entries": [],
        }
        ctx = mock.MagicMock()
        ctx.p = {"pre": False, "stable": 55, "series": (6, 1)}
        ctx.version = "v6.1.55"
        ctx.tags.side_effect = lambda f: {"mainline": "v6.5"} if f == FIX else {"stable": "v6.1.50"}
        ctx.applies.return_value = True
        ctx.contains.side_effect = lambda f: f in (INTRO, STABLE_FIX)  # STABLE_FIX is in v6.1.55, but FIX is not
        state, _basis = cs.affects(rec, "v6.1.55", ctx)
        self.assertEqual(state, "fixed")

    def test_not_ingested(self) -> None:
        self.db.delete_rows("m_cve_source", None, all_rows=True)
        with patch("parser.cve.cve_ingest.repo_dir", lambda raw=None: None):
            self.assertEqual(cs.status(), {"configured": False, "ingested": False})
        with patch("parser.cve.cve_ingest.repo_dir", lambda raw=None: Path("/srv/cves")):
            self.assertEqual(cs.status(), {"configured": True, "ingested": False})
        self.assertEqual(cs.for_commit(FIX)["fixes"], [])


class TestStoredPrefixes(unittest.TestCase):
    def test_no_rev_parse_for_a_stored_prefix(self) -> None:
        from unittest import mock
        full = "ab" * 20
        with mock.patch.object(cs, "stored_prefixes", return_value={full[:12]: full}), \
                mock.patch.object(cs.rs, "release_lookup", return_value={}), \
                mock.patch.object(cs.rs, "resolve_sha") as rev_parse:
            ctx = cs.Context("v3.0")
            ctx.prefetch([full[:12], "cd" * 20])
            self.assertEqual(ctx.full(full[:12]), full)
        rev_parse.assert_not_called()


class TestSummarizeVersions(unittest.TestCase):
    def test_cna_mixed_entries(self) -> None:
        rec = cs.parse_record(cna_record("CVE-2024-12345"))
        s = cs.summarize_versions(rec)
        self.assertEqual(s["affected"], ["5.4.262–<5.4.269", "6.5–<6.8"])
        self.assertEqual(s["fixed"], ["5.4.269", "6.6.17", "6.8"])
        self.assertFalse(s["unfixed"])
        self.assertEqual(s["text"], "5.4.262–<5.4.269, 6.5–<6.8")

    def test_default_affected_unfixed_and_all_versions(self) -> None:
        rec_intro = {
            "entries": [{"default": "affected", "versions": [
                {"version": "0", "lessThan": "6.1", "status": "unaffected"},
                {"version": "6.1", "status": "affected"},
            ]}],
            "ranges": [],
        }
        s1 = cs.summarize_versions(rec_intro)
        self.assertEqual(s1, {"text": ">= 6.1", "affected": [">= 6.1"], "fixed": [], "unfixed": True})

        rec_all = {"entries": [{"default": "affected", "versions": []}], "ranges": []}
        s2 = cs.summarize_versions(rec_all)
        self.assertEqual(s2, {"text": "all versions", "affected": ["all versions"], "fixed": [], "unfixed": True})

        # Mainline fix in entries overrides ranges with fixed=None
        rec_mainline_fixed = {
            "entries": [{"default": "affected", "versions": [
                {"version": "6.4", "status": "affected"},
                {"version": "6.8", "lessThanOrEqual": "*", "status": "unaffected"},
            ]}],
            "ranges": [{"introduced": INTRO, "fixed": None}],
        }
        s3 = cs.summarize_versions(rec_mainline_fixed)
        self.assertFalse(s3["unfixed"])
        self.assertEqual(s3["affected"], ["6.4–<6.8"])
        self.assertEqual(s3["fixed"], ["6.8"])

    def test_non_default_affected_variants_and_truncation(self) -> None:
        rec = {
            "entries": [{"default": "unaffected", "versions": [
                {"version": "0", "lessThan": "4.8.3", "status": "affected"},
                {"version": "0", "lessThanOrEqual": "6.0.6", "status": "affected"},
                {"version": "5.10", "lessThanOrEqual": "5.10.*", "status": "affected"},
                {"version": "6.1", "status": "affected"},
                {"version": "6.5", "lessThanOrEqual": "*", "status": "affected"},
            ]}],
            "ranges": [],
        }
        s = cs.summarize_versions(rec)
        self.assertEqual(s["affected"], ["< 4.8.3", "<= 6.0.6", "5.10–5.10.*", "6.1", ">= 6.5"])
        self.assertEqual(s["fixed"], ["4.8.3"])
        self.assertTrue(s["unfixed"])
        self.assertEqual(s["text"], "< 4.8.3, <= 6.0.6, 5.10–5.10.*, 6.1 (+1 more)")

    def test_commit_text_and_ranges_only(self) -> None:
        # commit with description bound
        commit_rec = cs.parse_record(other_record(
            "CVE-2016-5195",
            "Race condition in the Linux kernel before 4.8.3",
            [f"https://github.com/torvalds/linux/commit/{FIX}"],
        ))
        self.assertEqual(cs.summarize_versions(commit_rec), {
            "text": "< 4.8.3", "affected": ["< 4.8.3"], "fixed": ["4.8.3"], "unfixed": False,
        })

        # text without bound -> unspecified
        text_rec = {"kind": "text", "entries": [], "ranges": []}
        self.assertEqual(cs.summarize_versions(text_rec), {
            "text": "unspecified", "affected": [], "fixed": [], "unfixed": False,
        })

        # ranges only: fixed vs unfixed
        self.assertEqual(cs.summarize_versions({"entries": [], "ranges": [{"introduced": INTRO, "fixed": FIX}]}), {
            "text": "1 commit range(s)", "affected": [], "fixed": [], "unfixed": False,
        })
        self.assertEqual(cs.summarize_versions({"entries": [], "ranges": [{"introduced": INTRO, "fixed": None}]}), {
            "text": "git range (unfixed)", "affected": [], "fixed": [], "unfixed": True,
        })


class TestCveCatalogAndEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        import zlib
        self.cna_fixed = cs.parse_record(cna_record("CVE-2024-0002"))
        self.cna_fixed["cwes"] = ["CWE-416"]
        self.cna_unfixed = {
            "id": "CVE-2025-0001", "kind": "cna", "title": "mm: unfixed bug",
            "description": "Unfixed issue", "published": "2025-01-01", "updated": "2025-01-01",
            "ranges": [{"introduced": INTRO, "fixed": None, "files": ["mm/slub.c"]}],
            "entries": [{"default": "affected", "versions": [
                {"version": "0", "lessThan": "6.10", "status": "unaffected"},
                {"version": "6.10", "status": "affected"},
            ]}],
            "files": ["mm/slub.c"], "references": [], "cvss": {"score": 5.5, "severity": "MEDIUM"},
            "kev": None, "exploitation": None, "cwes": ["CWE-476"],
        }
        self.cna_2025_second = {
            "id": "CVE-2025-0002", "kind": "commit", "title": "net: 2025 commit fix",
            "description": "Commit fix in 2025", "published": "2025-02-01", "updated": "2025-02-01",
            "ranges": [{"introduced": None, "fixed": FIX, "files": ["net/core/dev.c"]}],
            "entries": [],
            "files": ["net/core/dev.c"], "references": [], "cvss": {"score": 8.1, "severity": "HIGH"},
            "kev": "2025-03-01", "exploitation": None, "cwes": ["CWE-416"],
        }
        self.commit_rec = cs.parse_record(other_record(
            "CVE-2016-5195", "Dirty COW in the Linux kernel before 4.8.3",
            [f"https://github.com/torvalds/linux/commit/{FIX[:12]}"],
        ))
        self.text_rec = cs.parse_record(other_record(
            "CVE-2014-3180", "In kernel/compat.c in the Linux kernel before 3.17", [],
        ))

        self.db = MockDB(use_global=False)
        self.db.insert_rows("m_cve_source", ["name", "layout", "head", "format", "records", "built_at"],
                            [("cvelistV5", "cvelist", bytes.fromhex("e" * 40), cs.RECORD_FORMAT, 5, 1700000000)])
        self.db.insert_rows(
            "m_cve",
            ["cve_id", "year", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
            [(r["id"], cs.cve_year(r["id"]), 0, 0, 0, 0, 0, "", "", zlib.compress(json.dumps(r).encode()))
             for r in (self.cna_fixed, self.cna_unfixed, self.cna_2025_second, self.commit_rec, self.text_rec)],
        )
        self.patch = patch.object(cs, "get_reader", lambda: self.db.reader())
        self.patch.start()
        cs.clear_cache()

    def tearDown(self) -> None:
        self.patch.stop()
        cs.clear_cache()

    def test_catalog_ingested_filtering_and_pagination(self) -> None:
        # Omitting year defaults server-side to the newest year in DB (2025)
        res = cs.catalog()
        self.assertTrue(res["configured"])
        self.assertTrue(res["ingested"])
        self.assertEqual(res["year"], 2025)
        self.assertEqual(res["years"], [2025, 2024, 2016, 2014])
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["counts"], {
            "total": 2, "cna": 1, "commit": 1, "text": 0, "kev": 1, "high": 1, "fixed": 1, "unfixed": 1, "unaffected": 0,
        })
        self.assertEqual([c["id"] for c in res["cves"]], ["CVE-2025-0002", "CVE-2025-0001"])

        # Explicit year=2024 strictly scopes rows, counts, and filters to 2024
        res_2024 = cs.catalog(year=2024)
        self.assertEqual(res_2024["year"], 2024)
        self.assertEqual(res_2024["total"], 1)
        self.assertEqual(res_2024["counts"], {
            "total": 1, "cna": 1, "commit": 0, "text": 0, "kev": 0, "high": 1, "fixed": 1, "unfixed": 0, "unaffected": 0,
        })
        self.assertEqual([c["id"] for c in res_2024["cves"]], ["CVE-2024-0002"])
        self.assertEqual(res_2024["cves"][0]["versions"], "5.4.262–<5.4.269, 6.5–<6.8")
        self.assertEqual(res_2024["cves"][0]["cwes"], ["CWE-416"])
        self.assertEqual(res_2024["cves"][0]["files"], ["net/core/x.c"])

        # kind filter scoped to year
        self.assertEqual([c["id"] for c in cs.catalog(year=2025, kind="commit")["cves"]], ["CVE-2025-0002"])
        self.assertEqual([c["id"] for c in cs.catalog(year=2024, kind="commit")["cves"]], [])
        self.assertEqual([c["id"] for c in cs.catalog(year=2016, kind="commit")["cves"]], ["CVE-2016-5195"])
        # q filter (multi-word across fields: cwe + file) scoped to year
        self.assertEqual([c["id"] for c in cs.catalog(year=2025, q="cwe-476 slub.c")["cves"]], ["CVE-2025-0001"])
        self.assertEqual([c["id"] for c in cs.catalog(year=2024, q="cwe-476 slub.c")["cves"]], [])
        # version filter scoped to year (unaffected excluded by default, opt-in via include_unaffected)
        self.assertEqual([c["id"] for c in cs.catalog(year=2024, version="v6.6")["cves"]], ["CVE-2024-0002"])
        self.assertEqual(cs.catalog(year=2024, version="v6.6")["cves"][0]["status"], "unfixed")
        self.assertEqual([c["id"] for c in cs.catalog(year=2024, version="v6.8")["cves"]], ["CVE-2024-0002"])
        self.assertEqual(cs.catalog(year=2024, version="v6.8")["cves"][0]["status"], "fixed")

        cat_2025_v30 = cs.catalog(year=2025, version="v3.0")
        self.assertEqual(cat_2025_v30["cves"], [])
        self.assertEqual(cat_2025_v30["counts"]["unaffected"], 1)
        self.assertEqual(cat_2025_v30["counts"]["unfixed"], 0)
        cat_2025_v30_inc = cs.catalog(year=2025, version="v3.0", include_unaffected=True)
        self.assertEqual([c["id"] for c in cat_2025_v30_inc["cves"]], ["CVE-2025-0001"])
        self.assertEqual(cat_2025_v30_inc["cves"][0]["status"], "unaffected")
        self.assertFalse(cat_2025_v30_inc["cves"][0]["unfixed"])

        self.assertEqual([c["id"] for c in cs.catalog(year=2025, version="6.11")["cves"]], ["CVE-2025-0001"])
        self.assertEqual(cs.catalog(year=2025, version="not-a-version")["total"], 0)
        # pagination preserves single-year total and counts
        page = cs.catalog(year=2025, offset=1, limit=1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["counts"]["total"], 2)
        self.assertEqual([c["id"] for c in page["cves"]], ["CVE-2025-0001"])

        # Explicit CVE-YYYY-NNNN lookup resolves across years when year is omitted, but is excluded under mismatched year
        cross = cs.catalog(q="CVE-2016-5195")
        self.assertEqual(cross["year"], 2016)
        self.assertEqual([c["id"] for c in cross["cves"]], ["CVE-2016-5195"])
        self.assertEqual(cs.catalog(year=2025, q="CVE-2016-5195")["total"], 0)

    def test_catalog_uningested_and_empty_db(self) -> None:
        self.db.delete_rows("m_cve_source", None, all_rows=True)
        with patch("parser.cve.cve_ingest.repo_dir", lambda raw=None: Path("/srv/cves")):
            res = cs.catalog()
            yrs = cs.years_payload()
        self.assertEqual(res, {
            "configured": True, "ingested": False, "year": None, "years": [], "total": 0,
            "counts": {"total": 0, "cna": 0, "commit": 0, "text": 0, "kev": 0, "high": 0, "fixed": 0, "unfixed": 0, "unaffected": 0},
            "cves": [],
        })
        self.assertEqual(yrs, {"configured": True, "ingested": False, "years": [], "latest_year": None})

        # Source row exists, but m_cve table is empty
        self.db.delete_rows("m_cve", None, all_rows=True)
        self.db.insert_rows("m_cve_source", ["name", "layout", "head", "format", "records", "built_at"],
                            [("cvelistV5", "cvelist", bytes.fromhex("e" * 40), cs.RECORD_FORMAT, 0, 1700000001)])
        cs.clear_cache()
        empty_cat = cs.catalog()
        self.assertEqual(empty_cat["ingested"], True)
        self.assertIsNone(empty_cat["year"])
        self.assertEqual(empty_cat["years"], [])
        self.assertEqual(empty_cat["total"], 0)
        self.assertEqual(empty_cat["cves"], [])
        self.assertEqual(cs.years_payload()["years"], [])
        self.assertIsNone(cs.years_payload()["latest_year"])

    def test_invalid_year_rejected_and_cache_isolated_per_year(self) -> None:
        from fastapi import HTTPException
        for bad in ("abc", "all", "24", "20245", "0000", "1899", "-2024", " "):
            with self.assertRaises(HTTPException) as ctx:
                cs.catalog(year=bad)
            self.assertEqual(ctx.exception.status_code, 400)

        # Verify year cache isolation and that tab loads query only the single resolved year (never records())
        with patch.object(cs, "records", side_effect=AssertionError("catalog must not scan full m_cve")):
            y2025 = cs.catalog(year=2025)
            y2024 = cs.catalog(year=2024)
            y2016 = cs.catalog(year=2016)
        self.assertEqual([c["id"] for c in y2025["cves"]], ["CVE-2025-0002", "CVE-2025-0001"])
        self.assertEqual([c["id"] for c in y2024["cves"]], ["CVE-2024-0002"])
        self.assertEqual([c["id"] for c in y2016["cves"]], ["CVE-2016-5195"])

        # Re-read from per-year cache with DB reader blocked
        with patch.object(cs, "get_reader", side_effect=AssertionError("should hit per-year cache")):
            cached_2024 = cs.catalog(year=2024)
            self.assertEqual([c["id"] for c in cached_2024["cves"]], ["CVE-2024-0002"])

    def test_head_change_at_same_built_at_reloads(self) -> None:
        self.assertEqual(len(cs.records()), 5)
        self.db.delete_rows("m_cve", {"cve_id": "CVE-2014-3180"})
        self.db.delete_rows("m_cve_source", None, all_rows=True)
        self.db.insert_rows("m_cve_source", ["name", "layout", "head", "format", "records", "built_at"],
                            [("cvelistV5", "cvelist", bytes.fromhex("f" * 40), cs.RECORD_FORMAT, 4, 1700000000)])
        cs._SOURCE.update(checked=0.0, row=None)
        self.assertEqual(len(cs.records()), 4)
        self.assertNotIn(2014, cs.available_years())
        self.assertEqual(cs.catalog(year=2014)["total"], 0)

    def test_record_includes_version_summary_without_full_table_scan(self) -> None:
        with patch.object(cs, "records", side_effect=AssertionError("record() must not scan full m_cve")), \
                patch("webapp.backend.services.commit_facts.git_facts", return_value={}), \
                patch("webapp.backend.services.commit_facts.release_badges", return_value={}), \
                patch.object(cs.rs, "release_lookup", return_value={}):
            detail = cs.record("CVE-2024-0002")
            old_detail = cs.record("CVE-2014-3180")
            unaff_detail = cs.record("CVE-2025-0001", "v3.0")
            bare_unaff_detail = cs.record("CVE-2025-0001", "3.0")
        self.assertIn("version_summary", detail)
        self.assertEqual(detail["version_summary"]["affected"], ["5.4.262–<5.4.269", "6.5–<6.8"])
        self.assertEqual(old_detail["id"], "CVE-2014-3180")
        self.assertEqual(unaff_detail["status"], "unaffected")
        self.assertEqual(unaff_detail["release_state"]["state"], "unaffected")
        self.assertEqual(bare_unaff_detail["status"], "unaffected")

    def test_router_list_before_detail_and_feature_gate(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from webapp.backend.routers import cve as cve_router

        app = FastAPI()
        app.include_router(cve_router.router)
        client = TestClient(app)

        with patch("webapp.backend.config.repo_feature_enabled", return_value=True):
            r_years = client.get("/webapi/cve/years")
            self.assertEqual(r_years.status_code, 200)
            self.assertEqual(r_years.json()["years"], [2025, 2024, 2016, 2014])
            self.assertEqual(r_years.json()["latest_year"], 2025)

            r_default = client.get("/webapi/cve/list")
            self.assertEqual(r_default.status_code, 200)
            self.assertEqual(r_default.json()["year"], 2025)
            self.assertEqual(r_default.json()["years"], [2025, 2024, 2016, 2014])
            self.assertEqual(r_default.json()["total"], 2)

            r_list = client.get("/webapi/cve/list?year=2025&kind=cna&limit=1")
            self.assertEqual(r_list.status_code, 200)
            body = r_list.json()
            self.assertEqual(body["year"], 2025)
            self.assertEqual(body["total"], 1)
            self.assertEqual(len(body["cves"]), 1)

            r_cross = client.get("/webapi/cve/list?q=CVE-2016-5195")
            self.assertEqual(r_cross.status_code, 200)
            self.assertEqual(r_cross.json()["year"], 2016)
            self.assertEqual([c["id"] for c in r_cross.json()["cves"]], ["CVE-2016-5195"])

            r_bad_year = client.get("/webapi/cve/list?year=all")
            self.assertEqual(r_bad_year.status_code, 400)

            r_bad_id = client.get("/webapi/cve/not-a-cve")
            self.assertEqual(r_bad_id.status_code, 400)

            r_unaff_def = client.get("/webapi/cve/list?year=2025&version=v3.0")
            self.assertEqual(r_unaff_def.status_code, 200)
            self.assertEqual(r_unaff_def.json()["total"], 0)
            self.assertEqual(r_unaff_def.json()["counts"]["unaffected"], 1)

            r_unaff_inc = client.get("/webapi/cve/list?year=2025&version=v3.0&include_unaffected=true")
            self.assertEqual(r_unaff_inc.status_code, 200)
            self.assertEqual(r_unaff_inc.json()["total"], 1)
            self.assertEqual(r_unaff_inc.json()["cves"][0]["status"], "unaffected")

            with patch("webapp.backend.services.commit_facts.git_facts", return_value={}), \
                    patch("webapp.backend.services.commit_facts.release_badges", return_value={}), \
                    patch.object(cs.rs, "release_lookup", return_value={}):
                r_rec = client.get("/webapi/cve/CVE-2025-0001?version=v3.0")
                self.assertEqual(r_rec.status_code, 200)
                self.assertEqual(r_rec.json()["status"], "unaffected")

        with patch("webapp.backend.config.repo_feature_enabled", return_value=False):
            r_disabled = client.get("/webapi/cve/list")
            self.assertEqual(r_disabled.status_code, 403)
            self.assertEqual(client.get("/webapi/cve/years").status_code, 403)

    def test_release_report_includes_cwes(self) -> None:
        with patch.object(cs.rs, "parse_tag", return_value={"pre": False, "stable": 0, "series": (6, 6)}), \
                patch.object(cs.rs, "release_key", return_value=(6, 6)), \
                patch.object(cs.rs, "series_name", return_value="v6.6"), \
                patch.object(cs.rs, "release_token", return_value="tok"), \
                patch.object(cs.rs, "release_lookup", return_value={}), \
                patch.object(cs.rs, "db_covers_all", return_value=False):
            rep = cs.release_report("v6.6")
        by_id = {r["id"]: r for r in rep["cves"]}
        self.assertEqual(by_id["CVE-2024-0002"]["cwes"], ["CWE-416"])
        self.assertNotIn("CVE-2025-0001", by_id)

    def test_report_uses_preparsed_db_and_falls_back_when_stale(self) -> None:
        tag_sha = "1" * 40
        self.db.insert_rows("m_git_network", ["network_id", "project_id", "name", "root_commit_hash"],
                            [(1, 1, "linux", bytes.fromhex("0" * 40))])
        self.db.insert_rows("m_repository", ["repo_id", "network_id", "name", "git_url", "default_branch"],
                            [(1, 1, "linux", "", "master")])
        self.db.insert_rows(
            "m_release_segment",
            ["segment_id", "repo_id", "tag", "tag_hash", "chain", "base_tag", "base_hash", "commits", "merges",
             "diff_base_tag", "files_changed", "lines_added", "lines_removed", "format"],
            [(10, 1, "v6.6", bytes.fromhex(tag_sha), 1, "v6.5", bytes.fromhex("2" * 40), 1, 0, "v6.5", 0, 0, 0, 2)],
        )
        self.db.insert_rows(
            "m_cve_release_state",
            ["segment_id", "repo_id", "tag_hash", "cve_head", "cve_layout", "cve_format", "rel_format", "built_at", "max_segment_id"],
            [(10, 1, bytes.fromhex(tag_sha), bytes.fromhex("e" * 40), "cvelist", cs.RECORD_FORMAT, cs.CVE_RELEASE_FORMAT, 1700000001, 10)],
        )
        self.db.insert_rows(
            "m_cve_release",
            ["segment_id", "cve_id", "state", "basis", "fixed_here"],
            [(10, "CVE-2024-0002", 1, 1, 0)],
        )
        with patch("webapp.backend.database.helpers.get_active_repo_id", return_value=1), \
                patch.object(cs.rs, "tag_commits", return_value={"v6.6": tag_sha}), \
                patch.object(cs.rs, "ensure_release_index", side_effect=AssertionError("should not build release_index")):
            # Cold _MEM path (joins m_cve)
            cs._MEM.update(built_at=None, head=None, records={})
            res_cold = cs.report("v6.6")
            self.assertEqual(res_cold["state"], "done")
            self.assertEqual(res_cold["result"]["source"], "database")
            self.assertEqual([c["id"] for c in res_cold["result"]["cves"]], ["CVE-2024-0002"])
            self.assertEqual(
                res_cold["result"]["counts"],
                {"affected": 1, "possibly": 0, "fixed": 0, "unfixed": 1, "unaffected": 0, "fixed_here": 0},
            )
            self.assertEqual(res_cold["result"]["kinds"], {"cna": 2, "commit": 2, "text": 1})

            # Warm _MEM path
            cs.records()
            res_warm = cs.report("v6.6")
            self.assertEqual(res_warm, res_cold)

            # Stale cve_head falls back to release_report / ensure_release_index
            self.db.update_rows("m_cve_release_state", {"cve_head": bytes.fromhex("a" * 40)}, {"segment_id": 10})
            self.assertIsNone(cs.db_release_report("v6.6"))

    def test_source_cache_locking_under_concurrency(self) -> None:
        import threading

        cs._SOURCE.update(checked=0.0, row=None)
        results: list[dict | None] = []
        barrier = threading.Barrier(4)

        def call() -> None:
            barrier.wait()
            results.append(cs.source(fresh=True))

        with patch("webapp.backend.services.cve_service.get_reader", side_effect=RuntimeError("no db")):
            threads = [threading.Thread(target=call) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(results, [None, None, None, None])

    def test_cve_id_numeric_sorting_across_digit_widths(self) -> None:
        import zlib
        from parser.cve.cve_records import cve_id_sort_key

        ids = ["CVE-2026-9999", "CVE-2026-99270", "CVE-2026-99999", "CVE-2026-100070", "CVE-2025-99999"]
        self.assertEqual(
            sorted(ids, key=cve_id_sort_key, reverse=True),
            ["CVE-2026-100070", "CVE-2026-99999", "CVE-2026-99270", "CVE-2026-9999", "CVE-2025-99999"],
        )
        self.assertEqual(cve_id_sort_key("not-a-cve"), (-1, -1, "not-a-cve"))

        # Insert 4-, 5-, and 6-digit 2026 CVEs into DB and verify catalog, release reports, for_commit, and cves_for_file
        recs_to_add = []
        for cid in ("CVE-2026-9999", "CVE-2026-99270", "CVE-2026-99999", "CVE-2026-100070"):
            rec = cs.parse_record(cna_record(cid))
            recs_to_add.append(rec)
        self.db.insert_rows(
            "m_cve",
            ["cve_id", "year", "kind", "published", "updated", "score", "kev", "record_path", "title", "data"],
            [(r["id"], cs.cve_year(r["id"]), 1, 0, 0, 0, 0, "", "", zlib.compress(json.dumps(r).encode())) for r in recs_to_add],
        )
        for cid in ("CVE-2026-9999", "CVE-2026-99270", "CVE-2026-99999", "CVE-2026-100070"):
            self.db.insert_rows("m_cve_commit", ["commit_hash", "role", "cve_id"], [(FIX, cs.ROLE_FIX, cid)])
            self.db.insert_rows("m_cve_file", ["cve_id", "file_path"], [(cid, "net/core/x.c")])
        self.db.update_rows("m_cve_source", {"built_at": 1700000099, "records": 9}, {"name": "cvelistV5"})
        cs.clear_cache()

        expected_desc = ["CVE-2026-100070", "CVE-2026-99999", "CVE-2026-99270", "CVE-2026-9999"]
        cat_ids = [r["id"] for r in cs.catalog()["cves"]]
        self.assertEqual(cat_ids, expected_desc)

        with patch.object(cs.rs, "parse_tag", return_value={"pre": False, "stable": 0, "series": (6, 6)}), \
                patch.object(cs.rs, "release_key", return_value=(6, 6)), \
                patch.object(cs.rs, "series_name", return_value="v6.6"), \
                patch.object(cs.rs, "release_token", return_value="tok"), \
                patch.object(cs.rs, "release_lookup", return_value={}), \
                patch.object(cs.rs, "db_covers_all", return_value=False):
            rep = cs.release_report("v6.6")
        self.assertEqual([r["id"] for r in rep["cves"]][:4], expected_desc)

        # db_release_report() preserves numeric descending order even when rows were stored unsorted
        self.db.insert_rows("m_git_network", ["network_id", "project_id", "name", "root_commit_hash"],
                            [(1, 1, "linux", bytes.fromhex("0" * 40))])
        self.db.insert_rows("m_repository", ["repo_id", "network_id", "name", "git_url", "default_branch"],
                            [(1, 1, "linux", "", "master")])
        tag_sha = "1" * 40
        self.db.insert_rows(
            "m_release_segment",
            ["segment_id", "repo_id", "tag", "tag_hash", "chain", "base_tag", "base_hash", "commits", "merges",
             "diff_base_tag", "files_changed", "lines_added", "lines_removed", "format"],
            [(10, 1, "v6.6", bytes.fromhex(tag_sha), 1, "v6.5", bytes.fromhex("2" * 40), 1, 0, "v6.5", 0, 0, 0, 2)],
        )
        self.db.insert_rows(
            "m_cve_release_state",
            ["segment_id", "repo_id", "tag_hash", "cve_head", "cve_layout", "cve_format", "rel_format", "built_at", "max_segment_id"],
            [(10, 1, bytes.fromhex(tag_sha), bytes.fromhex("e" * 40), "cvelist", cs.RECORD_FORMAT, cs.CVE_RELEASE_FORMAT, 1700000099, 10)],
        )
        for cid in ("CVE-2026-9999", "CVE-2026-99270", "CVE-2026-99999", "CVE-2026-100070"):
            self.db.insert_rows("m_cve_release", ["segment_id", "cve_id", "state", "basis", "fixed_here"], [(10, cid, 1, 1, 0)])
        with patch("webapp.backend.database.helpers.get_active_repo_id", return_value=1), \
                patch.object(cs.rs, "tag_commits", return_value={"v6.6": tag_sha}):
            db_rep = cs.db_release_report("v6.6")
        self.assertEqual([r["id"] for r in db_rep["cves"]], expected_desc)

        fc = cs.for_commit(FIX)
        self.assertEqual(
            fc["fixes"],
            ["CVE-2026-9999", "CVE-2026-99270", "CVE-2026-99999", "CVE-2026-100070"],
        )

        f_cves = cs.cves_for_file("v6.6", "net/core/x.c")
        self.assertEqual([r["cve_id"] for r in f_cves["cves"]][:4], expected_desc)


if __name__ == "__main__":
    unittest.main()
