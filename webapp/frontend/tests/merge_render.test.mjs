import { test } from "node:test";
import assert from "node:assert/strict";
import {
  mergedByChipHtml, memberRowsHtml, mergeMembersBodyHtml, mergeMembersCount, openAsListQuery, pageLabel, pagerHtml,
} from "../js/views/commits/merge_render.js";

const M = "4c171acc20794af16a27da25e11ec4e9cad5d9fa";
const C = "83e9502d8db142822f3302e6a46a45082d3a27b7";

test("merged-by chip: merged with [GIT PULL] link and from-Git tag", () => {
  const html = mergedByChipHtml({
    state: "merged", source: "git",
    merge: { commit_hash: M, subject: "Merge <infiniband>", members_total: 16 },
    pull_mail: { message_id: "pull@x\"", relation: "pull" },
  });
  assert.match(html, /Merged by/);
  assert.ok(html.includes(`data-inspect="${M}"`));
  assert.ok(html.includes(M.slice(0, 12)));
  assert.ok(html.includes("16 commits"));
  assert.ok(html.includes("Merge &lt;infiniband&gt;"));
  assert.ok(html.includes('data-mid="pull@x&quot;"'));
  assert.ok(html.includes("[GIT PULL]"));
  assert.ok(html.includes("from Git"));
  const noMail = mergedByChipHtml({ state: "merged", source: "db", merge: { commit_hash: M }, pull_mail: { message_id: "p@x" } }, { showMail: false });
  assert.ok(!noMail.includes("data-mid"));
  assert.ok(!noMail.includes("from Git"));
});

test("merged-by chip: direct, unmerged, unknown", () => {
  assert.match(mergedByChipHtml({ state: "direct", source: "db" }), /Direct on mainline/);
  assert.match(mergedByChipHtml({ state: "unmerged", tip: "master" }), /Not merged into mainline/);
  const unk = mergedByChipHtml({ state: "unknown", skipped: "range_too_large" });
  assert.match(unk, /Merged by: unknown/);
  assert.match(unk, /too large/);
  assert.equal(mergedByChipHtml(null), "");
});

test("members card: rows, pager, open as list", () => {
  const page = {
    commit_hash: M, base_parent: "20e0ec119b2c6cc412addefbe169f4f5e38701e8", is_merge: true, total: 120, limit: 50, offset: 50,
    source: "git", commits: [{ commit_hash: C, subject: "RDMA <cma>", author_name: "Ann", is_merge: false },
      { commit_hash: "8dc4abdf4c82d0e1c47f14b6615406d31975ea66", subject: "Merge branches", is_merge: true }],
  };
  const rows = memberRowsHtml(page.commits);
  assert.ok(rows.includes(`data-inspect="${C}"`));
  assert.ok(rows.includes(`data-commit="${C}"`));
  assert.ok(rows.includes("RDMA &lt;cma&gt;"));
  assert.ok(rows.includes("merge-member-merge"));
  assert.equal(pageLabel(page), "51–52 of 120");
  const pager = pagerHtml(page);
  assert.ok(pager.includes('data-merge-page="0"'));
  assert.ok(pager.includes('data-merge-page="100"'));
  assert.equal(pagerHtml({ total: 3, limit: 50, offset: 0, commits: [{}, {}, {}] }), "");
  assert.equal(openAsListQuery(page), `range:20e0ec119b2c6cc412addefbe169f4f5e38701e8..${M}`);
  assert.equal(openAsListQuery({ commit_hash: M }), `range:${M}^1..${M}`);
  const body = mergeMembersBodyHtml(page);
  assert.ok(body.includes("Open as list"));
  assert.ok(body.includes("from Git"));
  assert.equal(mergeMembersCount(page), "(120)");
  assert.match(mergeMembersBodyHtml({ is_merge: false, commits: [] }), /Not a merge commit/);
  assert.match(mergeMembersBodyHtml({ is_merge: true, total: 0, commits: [] }), /no commit/);
});
