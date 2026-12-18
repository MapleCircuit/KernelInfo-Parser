/**
 * merge_render.js - HTML of the commit view's merge links (webapp/API_FRONTEND.md §5.12): the "Merged by <sha12>"
 * chip of a commit and the "Merged commits (N)" card of a merge, also used by the mail view's pull-request member
 * list (§5.22). Pure (data in, strings out) and escaped throughout (webapp/frontend/tests/merge_render.test.mjs).
 */

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

const SKIPPED = {
  range_too_large: "the history between the commit and its first mainline tag is too large to scan",
  timeout: "Git took too long to answer",
  budget: "not computed in this listing (open the commit to compute it)",
  git_error: "Git could not answer",
  no_mainline_head: "the repository has no mainline branch",
};

const short = (sha) => String(sha || "").slice(0, 12);

/** "from Git" tag of an answer computed without the parser's merge lines. */
function sourceTag(info) {
  return info?.source === "git"
    ? ' <span class="merge-src" title="Computed from Git: the parser has not stored this merge line yet">from Git</span>'
    : "";
}

/** Link to the [GIT PULL] / pr-tracker-bot mail of a merge (`data-mid`, opened by the view). */
export function pullMailLinkHtml(pull) {
  if (!pull?.message_id) return "";
  const label = pull.relation === "pr_tracker_bot" ? "[pr-tracker-bot]" : "[GIT PULL]";
  return ` <a href="#" class="rel-mail merge-pull" data-mid="${escapeHtml(pull.message_id)}" title="Open the pull request mail (middle-click: new tab)">${escapeHtml(label)}</a>`;
}

/**
 * Chip of `GET /webapi/commits/merged_by/{hash}`: "Merged by <sha12>" (+ [GIT PULL] link, "from Git" tag),
 * "Direct on mainline", "Not merged into mainline", or "Merged by: unknown". `data-inspect` opens the merge.
 */
export function mergedByChipHtml(info, { showMail = true } = {}) {
  if (!info) return "";
  const state = info.state || "unknown";
  if (state === "merged" && info.merge?.commit_hash) {
    const m = info.merge;
    const n = Number.isFinite(m.members_total) ? ` · ${m.members_total} commit${m.members_total === 1 ? "" : "s"}` : "";
    const title = `${m.subject || "Merge commit"}${n} — click to inspect the merge`;
    return `<span class="merged-by-chip merged">Merged by <a href="#" class="rel-subject merge-link" data-inspect="${escapeHtml(m.commit_hash)}" title="${escapeHtml(title)}"><code>${escapeHtml(short(m.commit_hash))}</code></a>${showMail ? pullMailLinkHtml(info.pull_mail) : ""}${sourceTag(info)}</span>`;
  }
  if (state === "direct") {
    return `<span class="merged-by-chip direct" title="Committed (or fast-forwarded) on the mainline first-parent line itself">Direct on mainline${sourceTag(info)}</span>`;
  }
  if (state === "unmerged") {
    const where = info.tip ? ` (not reachable from ${info.tip})` : "";
    return `<span class="merged-by-chip unmerged" title="${escapeHtml(`No mainline merge brought this commit in${where}`)}">Not merged into mainline</span>`;
  }
  const why = SKIPPED[info.skipped] || "no answer";
  return `<span class="merged-by-chip unknown" title="${escapeHtml(`Merged by: unknown — ${why}`)}">Merged by: unknown</span>`;
}

/** One member row (hash, subject opening the commit, author, merge marker). */
export function memberRowsHtml(commits) {
  return (commits || []).map((c) => {
    const sha = c.commit_hash || c.hash || "";
    const merge = c.is_merge ? ' <span class="merge-member-merge" title="A merge commit inside this merge">merge</span>' : "";
    const who = c.author_name ? `<span class="rel-author">${escapeHtml(c.author_name)}</span>` : "";
    return `<div class="rel-row merge-member"><span class="commit-hash copy-hash" data-hash="${escapeHtml(sha)}" role="button" tabindex="0" title="Click to copy ${escapeHtml(sha)} - right-click for commit actions">${escapeHtml(short(sha))}</span><a href="#" class="rel-subject" data-inspect="${escapeHtml(sha)}" data-commit="${escapeHtml(sha)}" title="Inspect this commit (middle-click: new tab)">${escapeHtml(c.subject || "(no subject)")}</a>${merge}${who}</div>`;
  }).join("");
}

/** "1–50 of 312" of a page. */
export function pageLabel(page) {
  const total = Number(page?.total) || 0;
  const n = (page?.commits || []).length;
  if (!total || !n) return `0 of ${total}`;
  const from = (Number(page.offset) || 0) + 1;
  return `${from}–${from + n - 1} of ${total}`;
}

/** Pager buttons (`data-merge-page` = the offset to load), empty when one page holds everything. */
export function pagerHtml(page) {
  const total = Number(page?.total) || 0;
  const limit = Number(page?.limit) || 50;
  const offset = Number(page?.offset) || 0;
  if (total <= limit && offset === 0) return "";
  const prev = offset > 0 ? `<button type="button" class="code-btn merge-pager" data-merge-page="${Math.max(0, offset - limit)}">‹ Newer</button>` : "";
  const next = offset + limit < total ? `<button type="button" class="code-btn merge-pager" data-merge-page="${offset + limit}">Older ›</button>` : "";
  return `<div class="merge-pager-row">${prev}<span class="merge-page-label">${escapeHtml(pageLabel(page))}</span>${next}</div>`;
}

/** Commit query listing exactly the merge and its members: `range:<first parent>..<merge>`. */
export function openAsListQuery(page) {
  const sha = page?.commit_hash || "";
  if (!sha) return "";
  const base = page.base_parent || `${sha}^1`;
  return `range:${base}..${sha}`;
}

/** Body of the "Merged commits (N)" card: rows, pager, "Open as list" (data-query) and the source tag. */
export function mergeMembersBodyHtml(page) {
  if (!page) return "";
  if (!page.is_merge && !(page.commits || []).length) return '<span class="rel-none">Not a merge commit.</span>';
  if (!(page.commits || []).length) return '<span class="rel-none">This merge brought in no commit.</span>';
  const q = openAsListQuery(page);
  const open = q ? `<button type="button" class="code-btn merge-open-list" data-query="${escapeHtml(q)}" title="${escapeHtml(`List them in the commit query: ${q}`)}">Open as list</button>` : "";
  return `<div class="merge-members">${memberRowsHtml(page.commits)}</div>${pagerHtml(page)}<div class="merge-members-foot">${open}${sourceTag(page)}</div>`;
}

/** Count of the card title: "(312)". */
export function mergeMembersCount(page) {
  return Number.isFinite(page?.total) ? `(${page.total})` : "";
}
