/**
 * merged_render.js - "Merged k/N · v3.1" / "Merged as <merge12> · N commits" badge and the commit list of a mail
 * thread, with each commit's "via <merge12>" mainline merge (P2, webapp/API_FRONTEND.md §5.22). Pure and escaped
 * (webapp/frontend/tests/merged_render.test.mjs).
 */
function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

const SOURCE_LABELS = {
  db: "the parser's commit-mail links",
  trailers: "Link:/Message-Id: trailers",
  pr_tracker_bot: "pr-tracker-bot confirmation",
  pr_head_commit: "PR head SHA parent match",
  pr_merge_tag: "unambiguous merge tag match",
  pull_request: "pull-request merge match",
};

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** Merge info (`res.merges[]`: members_total, pull_mid) of a pull request's merge commit, by hash. */
function mergesByHash(res) {
  return new Map((res?.merges || []).filter((m) => m?.hash).map((m) => [m.hash, m]));
}

/** {label, cls, title} of the thread badge. */
export function mergedSummary(res) {
  const commits = res?.commits || [];
  const merges = res?.merges || [];
  if (merges.length && commits.every((c) => mergesByHash(res).has(c.hash))) {
    // A [GIT PULL]: the merge(s) it became and how many commits they brought in
    const m = merges[0];
    const n = Number.isFinite(m.members_total) ? ` · ${plural(m.members_total, "commit")}` : "";
    const rel = res.series?.first_release ? ` · ${res.series.first_release}` : " · not released yet";
    const more = merges.length > 1 ? ` (+${merges.length - 1})` : "";
    return {
      label: `Merged as ${String(m.hash).slice(0, 12)}${more}${n}${rel}`,
      cls: "merged",
      title: `${m.subject || "Merge commit"} — click to list the merge and its commits`,
    };
  }
  if (!commits.length) {
    return { label: "Not merged", cls: "none", title: res?.source === "trailers"
      ? "No commit links this thread (commit-mail links unavailable: Link: trailers searched)" : "No commit was linked to this thread" };
  }
  const s = res.series || {};
  const count = s.total > 1 ? `${s.merged}/${s.total}` : commits.length > 1 ? `${commits.length} commits` : "";
  const rel = s.first_release ? ` · ${s.first_release}` : " · not released yet";
  const srcDesc = SOURCE_LABELS[res?.source] || res?.source || "the parser's commit-mail links";
  return {
    label: `Merged${count ? ` ${count}` : ""}${rel}`,
    cls: s.total > 1 && s.merged < s.total ? "partial" : "merged",
    title: `${commits.length} commit(s) from ${srcDesc} — click to list them`,
  };
}

/** "via <merge12>" of a commit a mainline merge brought in (`merged_by.state === "merged"`), else "". */
export function viaLabel(c) {
  const m = c?.merged_by;
  return m?.state === "merged" && m.merge?.commit_hash ? `via ${String(m.merge.commit_hash).slice(0, 12)}` : "";
}

/** Title of the "via" chip: the merge subject, and "from Git" when the parser's merge lines did not answer. */
export function viaTitle(c) {
  const m = c?.merged_by;
  if (!m?.merge) return "";
  return `Merged into mainline by ${m.merge.subject || m.merge.commit_hash}${m.source === "git" ? " (from Git)" : ""}`;
}

export function mergedListHtml(res) {
  const merges = mergesByHash(res);
  return (res?.commits || []).map((c) => {
    const rel = c.released?.released ? (c.released.first_release || c.released.first_tag) : "not released yet";
    const idx = c.patch_total ? `[${c.patch_idx}/${c.patch_total}] ` : (c.relation === "pull" ? "[PULL] " : "");
    const tier = c.match_tier_name ? ` <span class="mail-merged-tier">${esc(c.match_tier_name)}</span>` : "";
    const via = viaLabel(c);
    const viaHtml = via ? ` <a href="#" class="mail-merged-via" data-commit="${esc(c.merged_by.merge.commit_hash)}" title="${esc(viaTitle(c))}">${esc(via)}</a>` : "";
    const m = merges.get(c.hash);
    const n = m && Number.isFinite(m.members_total) ? m.members_total : null;
    const toggle = m ? ` <button type="button" class="code-btn mail-merge-toggle" data-merge="${esc(c.hash)}" title="List the commits this merge brought in">${esc(n === null ? "Show commits" : `Show ${plural(n, "commit")}`)}</button>` : "";
    const members = m ? `<div class="mail-merge-members" data-merge-members="${esc(c.hash)}" hidden></div>` : "";
    return `<div class="mail-merged-row"><a href="#" data-commit="${esc(c.hash)}" title="Open in the Commits tab (middle-click: new tab)"><code>${esc(c.hash.slice(0, 12))}</code> ${esc(idx)}${esc(c.subject)}</a>${tier} <span class="mail-merged-rel">${esc(rel)}</span>${viaHtml}${toggle}</div>${members}`;
  }).join("");
}
