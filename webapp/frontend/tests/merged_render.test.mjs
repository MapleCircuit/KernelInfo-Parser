import { test } from "node:test";
import assert from "node:assert/strict";
import { mergedListHtml, mergedSummary, viaLabel, viaTitle } from "../js/views/mail/merged_render.js";

test("merged badge", () => {
  assert.equal(mergedSummary({ commits: [], source: "db" }).label, "Not merged");
  const res = { source: "db", commits: [{ hash: "a".repeat(40), subject: "<x>", patch_idx: 1, patch_total: 5, released: { released: true, first_release: "v3.1" } }],
    series: { total: 5, merged: 4, first_release: "v3.1" } };
  assert.deepEqual(mergedSummary(res), { label: "Merged 4/5 · v3.1", cls: "partial", title: mergedSummary(res).title });
  const html = mergedListHtml(res);
  assert.ok(html.includes("&lt;x&gt;"));
  assert.ok(html.includes("[1/5]"));
  assert.ok(html.includes("v3.1"));

  const prRes = {
    source: "pr_tracker_bot",
    commits: [{
      hash: "f47d223627f80cb7a1eb14c585fe6cb35de5e984",
      subject: "Merge tag 'vfs-7.4-rc1.sync_close'",
      relation: "pull",
      match_tier_name: "PR Tracker Bot Match",
      released: { released: false },
    }],
    series: { total: 1, merged: 1, first_release: null },
  };
  const prSum = mergedSummary(prRes);
  assert.equal(prSum.cls, "merged");
  assert.match(prSum.title, /pr-tracker-bot confirmation/);
  const prHtml = mergedListHtml(prRes);
  assert.ok(prHtml.includes("[PULL]"));
  assert.ok(prHtml.includes("PR Tracker Bot Match"));
});

test("pull request merge summary, members toggle and via chips", () => {
  const merge = "f47d223627f80cb7a1eb14c585fe6cb35de5e984";
  const pr = {
    source: "db",
    commits: [{ hash: merge, subject: "Merge tag 'x'", relation: "pull", released: { released: false } }],
    series: { total: 1, merged: 1, first_release: null },
    merges: [{ hash: merge, subject: "Merge tag 'x'", members_total: 7, pull_mid: "pr@x" }],
  };
  const sum = mergedSummary(pr);
  assert.equal(sum.label, `Merged as ${merge.slice(0, 12)} · 7 commits · not released yet`);
  const html = mergedListHtml(pr);
  assert.ok(html.includes(`data-merge="${merge}"`));
  assert.ok(html.includes("Show 7 commits"));
  assert.ok(html.includes(`data-merge-members="${merge}"`));

  const patch = { hash: "a".repeat(40), subject: "fix", patch_idx: 1, patch_total: 1, released: { released: false },
    merged_by: { state: "merged", source: "git", merge: { commit_hash: "b".repeat(40), subject: "Merge <net>" } } };
  assert.equal(viaLabel(patch), `via ${"b".repeat(12)}`);
  assert.match(viaTitle(patch), /from Git/);
  const rows = mergedListHtml({ commits: [patch], series: { total: 1, merged: 1 } });
  assert.ok(rows.includes(`data-commit="${"b".repeat(40)}"`));
  assert.ok(rows.includes("Merge &lt;net&gt;"));
  assert.equal(viaLabel({ merged_by: { state: "direct", merge: null } }), "");
  // a cover-letter series keeps its k/N badge
  assert.equal(mergedSummary({ commits: [patch], series: { total: 3, merged: 1, first_release: "v3.1" }, merges: [] }).label, "Merged 1/3 · v3.1");
});
