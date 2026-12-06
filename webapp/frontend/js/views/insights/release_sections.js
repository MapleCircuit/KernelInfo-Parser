/**
 * release_sections.js - Insights · Release stats (H6), Merge window (H5) and Subsystem health (H7)
 * (webapp/API.md §5.30).
 */
import { api } from "../../api.js";
import { state } from "../../state.js";
import { escapeHtml } from "../../components/modal.js";
import { showPersonModal } from "../../components/person_modal.js";
import { registerInsightsSection } from "./insights_view.js";
import { parseChips, toTsv } from "../sections/section_model.js";
import { compareReleases, parseTag } from "../sections/release_order.js";
import { barChartSvg, hbarsHtml, kpiHtml, sparklineSvg } from "../../utils/svg_charts.js";
import { hasFeature, isManPagesRepo, projectOf, repoInsights } from "../../utils/projects.js";

const n = (x) => (x == null ? "—" : Number(x).toLocaleString("en-US"));
const date = (t) => (t ? new Date(t * 1000).toISOString().slice(0, 10) : "");
const ROLE_LABEL = { authors: "Authors", reviewers: "Reviewed-by", testers: "Tested-by", reporters: "Reported-by", ackers: "Acked-by", signers: "Signed-off-by", first: "First-timers" };

// ------------------------------------------------------------------ H6 release stats
const _sectionState = new WeakMap();
function sectionSlot(sec, ctx) {
  const key = ctx?.view && typeof ctx.view === "object" ? ctx.view : sec;
  let bySec = _sectionState.get(key);
  if (!bySec) _sectionState.set(key, (bySec = new Map()));
  let slot = bySec.get(sec.id);
  if (!slot) bySec.set(sec.id, (slot = {}));
  return slot;
}

const ROLE_CHIPS = Object.entries(ROLE_LABEL).map(([id, label]) => ({ id, label, test: (r) => r.role === id }));
/** Chip id of the release a release candidate belongs to (`f=cycle`): it selects `release-stats?cycle=1`. */
export const CYCLE_CHIP = "cycle";

/** Fallback release-stats metric catalog before the first server payload arrives. */
export const DEFAULT_RELEASE_METRICS = [
  { key: "commits", label: "Commits", short_label: "commits", unit: "commit", unit_plural: "commits", has_line_breakdown: false },
  { key: "lines_changed", label: "Lines Changed", short_label: "lines changed", unit: "line", unit_plural: "lines", has_line_breakdown: true },
  { key: "lines_added", label: "Lines Added", short_label: "lines added", unit: "line added", unit_plural: "lines added", has_line_breakdown: true },
  { key: "lines_removed", label: "Lines Removed", short_label: "lines removed", unit: "line removed", unit_plural: "lines removed", has_line_breakdown: true },
  { key: "kconfig_added", label: "Kconfig Added", short_label: "Kconfig symbols", unit: "symbol", unit_plural: "symbols", has_line_breakdown: false },
];

export function activeReleaseMetric(tab) {
  const raw = String(tab?.metric || "").trim().toLowerCase();
  return raw || "commits";
}

function metricMetaOf(metrics, key) {
  const list = Array.isArray(metrics) && metrics.length ? metrics : DEFAULT_RELEASE_METRICS;
  return list.find((m) => m.key === key) || list[0] || DEFAULT_RELEASE_METRICS[0];
}

function metricValueHtml(item, meta) {
  const val = item?.value ?? item?.count ?? 0;
  const primary = escapeHtml(n(val));
  if (meta?.has_line_breakdown) {
    const la = item?.lines_added ?? 0;
    const lr = item?.lines_removed ?? 0;
    const c = item?.commits ?? 0;
    return `${primary} <span class="sv-metric-breakdown">(<span class="sv-add">+${escapeHtml(n(la))}</span> / <span class="sv-del">−${escapeHtml(n(lr))}</span> · ${escapeHtml(n(c))}c)</span>`;
  }
  if (meta?.key === "kconfig_added" && item?.commits != null) {
    return `${primary} <span class="sv-metric-breakdown">(${escapeHtml(n(item.commits))}c)</span>`;
  }
  return primary;
}

function metricTitle(item, meta, extra = "") {
  const parts = [];
  if (extra) parts.push(extra);
  if (item?.lines_added != null || item?.lines_removed != null) {
    parts.push(`+${n(item.lines_added ?? 0)} / -${n(item.lines_removed ?? 0)} (${n(item.lines_changed ?? ((item.lines_added ?? 0) + (item.lines_removed ?? 0)))} churn)`);
  }
  if (item?.commits != null) parts.push(`${n(item.commits)} commits`);
  if (item?.kconfig_added != null && (meta?.key === "kconfig_added" || item.kconfig_added > 0)) {
    parts.push(`${n(item.kconfig_added)} Kconfig added`);
  }
  return parts.join(" · ");
}

function syncMetricSelect(extraEl, sec, view) {
  const sel = extraEl?.querySelector?.(".sv-metric-select");
  if (!sel) return;
  const slot = sectionSlot(sec, { view });
  const metrics = Array.isArray(slot.availableMetrics) && slot.availableMetrics.length
    ? slot.availableMetrics
    : DEFAULT_RELEASE_METRICS;
  const mKey = metrics.map((m) => `${m.key}:${m.label}`).join("|");
  if (sel._metricsKey !== mKey) {
    sel._metricsKey = mKey;
    sel.innerHTML = metrics.map((m) => `<option value="${escapeHtml(m.key)}">${escapeHtml(m.label)}</option>`).join("");
  }
  const cur = activeReleaseMetric(view?.tab);
  sel.value = metrics.some((m) => m.key === cur) ? cur : "commits";
}

/**
 * The first `sv-chips` entry of release stats on a release candidate (or 'latest' past its first -rc): the
 * `cycle` the server reports (`release_service.release_cycle()`), labelled with its release (`vX.Y`, or
 * `vX.Y (so far)` while untagged). A `reload` chip without `test`: toggling it fetches the list again.
 */
export function releaseCycleChip(cycle) {
  if (!cycle?.release) return null;
  const end = cycle.prospective ? (cycle.head === "latest" ? "latest" : cycle.rc) : cycle.release;
  const span = `${cycle.base || "first commit"}..${end}`;
  return {
    id: CYCLE_CHIP, reload: true,
    label: cycle.prospective ? `${cycle.release} (so far)` : cycle.release,
    title: cycle.prospective ? `The upcoming ${cycle.release} release so far (${span})` : `The whole ${cycle.release} release (${span})`,
  };
}

function targetRev(ctx, reportRev) {
  return reportRev || (ctx.release === "latest" ? (ctx.view?.version || ctx.release) : ctx.release);
}

registerInsightsSection({
  id: "release-stats", label: "Release stats", order: 10, keywords: "statistics contributors employers authors",
  needsListForDetail: true,
  visible: (repo) => hasFeature(repo, "commits"),
  hint: "Commits, contributors, first-timers, reviewers and employers of a release",
  emptyText: "No commits in this release cycle yet.",
  mountExtraChips(extraEl, view) {
    const slot = sectionSlot(this, { view });
    const metrics = Array.isArray(slot.availableMetrics) && slot.availableMetrics.length
      ? slot.availableMetrics
      : DEFAULT_RELEASE_METRICS;
    const cur = activeReleaseMetric(view?.tab);
    const chosen = metrics.some((m) => m.key === cur) ? cur : "commits";
    extraEl.innerHTML = `<label class="sv-metric-control">Metric <select class="sv-metric-select" aria-label="Release statistics metric">${
      metrics.map((m) => `<option value="${escapeHtml(m.key)}"${m.key === chosen ? " selected" : ""}>${escapeHtml(m.label)}</option>`).join("")
    }</select></label>`;
    const sel = extraEl.querySelector?.(".sv-metric-select");
    if (!sel) return;
    sel._metricsKey = metrics.map((m) => `${m.key}:${m.label}`).join("|");
    sel.value = chosen;
    sel.addEventListener("change", () => {
      const next = String(sel.value || "commits").trim().toLowerCase() || "commits";
      view.persist({ metric: next === "commits" ? "" : next, sel: "" });
      view.loadList();
    });
  },
  updateExtraChips(extraEl, view) {
    syncMetricSelect(extraEl, this, view);
  },
  async fetchList(ctx) {
    if (!ctx.release) return { rows: [], emptyText: "No release tag found for this revision." };
    const client = ctx.api || api;
    const verKey = client._vk ? client._vk(ctx.release) : ctx.release;
    const slot = sectionSlot(this, ctx);
    // `f=cycle` asks for the release this revision belongs to, unless it is already known to have none
    const knownNone = slot.cycleOf === ctx.release && !slot.cycle;
    const useCycle = parseChips(ctx.view?.tab?.filter).has(CYCLE_CHIP) && !knownNone;
    const metric = activeReleaseMetric(ctx.view?.tab);
    const params = new URLSearchParams();
    if (useCycle) params.set("cycle", "1");
    if (metric !== "commits") params.set("metric", metric);
    const qs = params.toString();
    const apiPath = qs ? `release-stats?${qs}` : "release-stats";
    const cacheKey = `rstats2_${verKey}${useCycle ? "_cycle" : ""}${metric !== "commits" ? `_m_${metric}` : ""}`;
    const r = await client.getInsights(ctx.release, apiPath,
      { ...ctx, cacheKey, networkFirst: ctx.release === "latest" });
    slot.cycleOf = ctx.release;
    slot.cycle = r.cycle || null;
    const availableMetrics = Array.isArray(r.available_metrics) && r.available_metrics.length
      ? r.available_metrics
      : DEFAULT_RELEASE_METRICS;
    const activeMetric = r.metric || metric;
    const metricMeta = metricMetaOf(availableMetrics, activeMetric);
    slot.availableMetrics = availableMetrics;
    slot.metric = activeMetric;
    slot.metricMeta = metricMeta;
    slot.employers = r.employers || [];
    const inCycle = Boolean(useCycle && r.cycle);
    // Profiles and commit links follow the shown range: the final release, the -rc / branch of a prospective one
    slot.targetRev = r.branch || r.head || (inCycle && !r.prospective ? r.release : ctx.release);
    slot.scope = inCycle ? r.cycle.commit_scope : `in:${ctx.release}`;
    slot.label = inCycle ? (r.prospective ? `${r.release} (so far)` : r.release) : ctx.release;
    const rows = [];
    for (const [role, list] of Object.entries(r.top || {})) {
      list.forEach((p, i) => rows.push({ role, rank: i + 1, metric: activeMetric, metricMeta, ...p, key: `${role}:${p.email || p.person}` }));
    }
    (r.first_timers || []).forEach((p, i) => rows.push({
      role: "first", rank: i + 1, metric: activeMetric, metricMeta,
      person: p.person, email: p.email, count: p.commits, commits: p.commits,
      key: `first:${p.email}`,
    }));
    // Trend over the releases before this one (cached statistics only)
    let trend = "";
    try {
      const all = (await ctx.view?.defaultReleases?.()) || [];
      let start = 0;
      const trendRelease = inCycle ? r.release : ctx.release;
      if (trendRelease !== "latest") {
        const idx = all.indexOf(trendRelease);
        start = idx >= 0 ? idx : all.findIndex((t) => compareReleases(t, trendRelease) <= 0);
        if (start < 0) start = all.length;
      }
      const window = all.slice(start, start + 12).reverse();
      if (window.length) {
        const series = await (ctx.api || api).request(`/webapi/insights/release-stats/series?${window.map((t) => `tag=${encodeURIComponent(t)}`).join("&")}`);
        const pts = (series.series || []).filter((x) => !x.pending);
        if (pts.length > 1) {
          const vals = pts.map((x) => Number(x[activeMetric] ?? x.commits) || 0);
          trend = `<div class="sv-trend">${escapeHtml(metricMeta.label)}, last ${pts.length} releases ${sparklineSvg(vals, { title: pts.map((x, idx) => `${x.release}: ${n(vals[idx])}`).join(", ") })}</div>`;
        }
      }
    } catch {
      trend = "";
    }
    const devBars = (r.top?.authors || []).slice(0, 10).map((a) => ({
      label: a.person,
      value: a.value ?? a.count ?? 0,
      valueHtml: metricValueHtml(a, metricMeta),
      title: metricTitle(a, metricMeta, a.email),
    }));
    const empBars = (r.employers || []).slice(0, 12).map((e) => ({
      label: e.org,
      value: e.value ?? e.commits ?? 0,
      valueHtml: metricValueHtml(e, metricMeta),
      title: metricTitle(e, metricMeta, `${e.authors} authors`),
    }));
    const metricBadgeLabel = escapeHtml(metricMeta.short_label || metricMeta.label);
    const devSection = devBars.length
      ? `<div class="sv-sub">Developers (by ${metricBadgeLabel})</div>${hbarsHtml(devBars)}`
      : "";
    const empSection = `<div class="sv-sub">By Employer (by ${metricBadgeLabel})</div>${hbarsHtml(empBars)}`;
    const kpiTiles = [
      [n(r.commits), "commits", `${n(r.merges)} merges`], [n(r.authors), "authors"], [n(r.first_time_authors), "first-timers"],
      [r.days == null ? "—" : `${r.days} d`, "since " + (r.prev || "?")], [`+${n(r.lines_added)} −${n(r.lines_removed)}`, "lines", `${n(r.files_changed)} files`],
      ...(r.kconfig_added != null ? [[n(r.kconfig_added), "Kconfig added", "Newly added config/menuconfig symbols"]] : []),
      [n(r.rc_count), "release candidates"],
    ];
    const summaryHtml = kpiHtml(kpiTiles) + devSection + empSection + trend;
    const endLabel = r.branch ? `${r.branch} (unreleased)` : (r.prospective ? r.cycle?.rc || ctx.release : r.release);
    const source = r.prospective
      ? "upcoming release so far · computed from Git"
      : r.release === "latest"
        ? "unreleased cycle · computed from Git"
        : (r.source === "database" ? "from the parser's release statistics" : "computed from Git (not summarized by the parser yet)");
    const name = r.prospective ? `${r.release} (so far)` : r.release;
    return { rows, summaryHtml, note: `${name}: ${r.prev || "first release"}..${endLabel} · ${source}${r.first_time_authors == null ? " · first-timers: mainline releases only" : ""}` };
  },
  rowKey: (r) => r.key,
  rowText: (r) => `${r.person} ${r.email} ${ROLE_LABEL[r.role]}`,
  rowHtml: (r, ctx) => {
    const meta = r.metricMeta || sectionSlot({ id: "release-stats" }, ctx)?.metricMeta;
    const sub = r.role === "authors" && meta && meta.key !== "commits"
      ? `${metricValueHtml(r, meta)}${r.share ? ` · ${(r.share * 100).toFixed(1)}%` : ""}`
      : `${escapeHtml(n(r.count))}${r.share ? ` · ${(r.share * 100).toFixed(1)}%` : ""}`;
    return `<span class="sv-tag info">${escapeHtml(ROLE_LABEL[r.role] || r.role)}</span><span class="sv-row-main">${escapeHtml(r.person)}</span><span class="sv-row-sub">${sub}</span>`;
  },
  chips: ROLE_CHIPS,
  // The release-cycle chip first (a release candidate or 'latest' past its first -rc), then the role chips
  getChips(rows, ctx) {
    const slot = sectionSlot(this, ctx);
    const chip = slot.cycleOf === ctx?.release ? releaseCycleChip(slot.cycle) : null;
    return chip ? [chip, ...ROLE_CHIPS] : ROLE_CHIPS;
  },
  detailHtml(r, ctx) {
    const slot = sectionSlot(this, ctx);
    const label = slot.cycleOf === ctx.release && slot.label ? slot.label : ctx.release;
    const scope = slot.cycleOf === ctx.release && slot.scope !== undefined ? slot.scope : `in:${ctx.release}`;
    const who = r.role === "authors" || r.role === "first" ? `author:${r.email}` : `${{ reviewers: "reviewer", testers: "tested", reporters: "reported", ackers: "acked", signers: "signed" }[r.role]}:${r.email}`;
    const meta = r.metricMeta || slot.metricMeta || DEFAULT_RELEASE_METRICS[0];
    const primaryDt = r.role === "authors" && meta.key !== "commits" ? meta.label : ROLE_LABEL[r.role];
    const primaryDd = r.role === "authors" && meta.key !== "commits"
      ? `${n(r.value ?? r.count)} ${meta.unit_plural || meta.short_label} in ${label}${r.share ? ` (${(r.share * 100).toFixed(2)}%)` : ""}`
      : `${n(r.count)} commit(s) in ${label}${r.share ? ` (${(r.share * 100).toFixed(2)}%)` : ""}`;
    const breakdownHtml = r.role === "authors" && (r.lines_added != null || r.kconfig_added != null)
      ? `<dt>Breakdown</dt><dd><span class="sv-add">+${escapeHtml(n(r.lines_added ?? 0))}</span> / <span class="sv-del">−${escapeHtml(n(r.lines_removed ?? 0))}</span> (${escapeHtml(n(r.lines_changed ?? ((r.lines_added ?? 0) + (r.lines_removed ?? 0))))} churn) · ${escapeHtml(n(r.commits ?? r.count))} commit(s)${r.kconfig_added != null ? ` · ${escapeHtml(n(r.kconfig_added))} Kconfig added` : ""}</dd>`
      : "";
    return `<h2>${escapeHtml(r.person)}</h2>
    <dl class="sv-kv"><dt>Email</dt><dd>${escapeHtml(r.email)}</dd><dt>${escapeHtml(primaryDt)}</dt><dd>${escapeHtml(primaryDd)}</dd>${breakdownHtml}</dl>
    <p><a href="#" data-profile="${escapeHtml(r.email || r.person)}">Developer profile</a> ·
       <a href="#" data-query="${escapeHtml(scope ? `${who} ${scope}` : who)}">Their commits in ${escapeHtml(label)}</a></p>`;
  },
  onDetailClick(e, ctx) {
    const rev = targetRev(ctx, sectionSlot(this, ctx).targetRev);
    const prof = e.target.closest("[data-profile]");
    if (prof) {
      e.preventDefault();
      showPersonModal(rev, prof.dataset.profile);
      return true;
    }
    const q = e.target.closest("[data-query]");
    if (q) {
      e.preventDefault();
      state.openTab({ type: "commits", title: "Commits", query: q.dataset.query, version: rev, forceNew: ctx.forceNew || e.ctrlKey || e.metaKey });
      return true;
    }
    return false;
  },
  downloads: [
    {
      label: "People",
      ext: "tsv",
      build: (rows) => toTsv(rows, [
        ["role", (r) => r.role],
        ["rank", (r) => r.rank],
        ["person", (r) => r.person],
        ["email", (r) => r.email],
        ["value", (r) => r.value ?? r.count],
        ["commits", (r) => r.commits ?? r.count],
        ["lines_added", (r) => r.lines_added ?? ""],
        ["lines_removed", (r) => r.lines_removed ?? ""],
        ["lines_changed", (r) => r.lines_changed ?? ""],
        ["kconfig_added", (r) => r.kconfig_added ?? ""],
      ]),
    },
    {
      label: "Employers",
      ext: "tsv",
      build: (_rows, ctx) => {
        const emps = sectionSlot({ id: "release-stats" }, ctx).employers || [];
        return toTsv(emps, [
          ["org", (e) => e.org],
          ["value", (e) => e.value ?? e.commits],
          ["commits", (e) => e.commits],
          ["authors", (e) => e.authors],
          ["lines_added", (e) => e.lines_added ?? ""],
          ["lines_removed", (e) => e.lines_removed ?? ""],
          ["lines_changed", (e) => e.lines_changed ?? ""],
          ["kconfig_added", (e) => e.kconfig_added ?? ""],
        ]);
      },
    },
  ],
});

// ------------------------------------------------------------------ H5 merge window
const GENERIC_REF_WORDS = new Set([
  "for", "to", "from", "of", "in", "on", "the", "and",
  "linus", "torvalds", "upstream", "misc", "linux", "next",
  "master", "main", "head", "devel", "dev", "work",
  "branch", "branches", "tag", "tags", "pull", "pulls", "request", "merge",
  "fixes", "fix", "urgent", "updates", "update", "changes", "change", "cleanup", "cleanups",
  "stable", "testing", "current", "baseline",
]);

export function isGenericRef(ref, repo = "") {
  const s = String(ref || "").trim();
  if (!s) return true;
  const words = new Set(GENERIC_REF_WORDS);
  const extra = (repoInsights(repo)?.generic_ref_words || []).map((w) => String(w).toLowerCase());
  for (const w of extra) words.add(w);
  const tokens = s.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  return tokens.every((t) => words.has(t) || /^v?\d+$/.test(t) || /^rc\d*$/.test(t));
}

export function repoNameFromUrl(url, repo = "") {
  const clean = String(url || "").trim().replace(/[?#].*$/, "").replace(/\/+$/, "").replace(/\.git$/i, "");
  if (!clean) return "";
  const parts = clean.split("/").filter(Boolean);
  if (!parts.length) return "";
  const last = parts[parts.length - 1];
  const genericNames = new Set((repoInsights(repo)?.generic_repo_names || ["linux", "linux-2.6", "kernel"]).map((n) => String(n).toLowerCase()));
  if (genericNames.has(last.toLowerCase()) && parts.length >= 2) {
    return `${parts[parts.length - 2]}/${last}`;
  }
  return last;
}

export function mergeRowTag(p, repo = "") {
  const ref = String(p?.ref || "").trim();
  const repoName = repoNameFromUrl(p?.source_url, repo);
  if (ref && (!isGenericRef(ref, repo) || !repoName)) return ref;
  return repoName || ref || "";
}

function renderMergeChart(chart, selectedPull) {
  if (!chart) return "";
  const markers = chart.rc1Marker ? [chart.rc1Marker] : [];
  let highlightX = null;
  if (selectedPull && selectedPull.day != null) {
    highlightX = Math.trunc(selectedPull.day);
    markers.push({ x: selectedPull.day, label: `d${selectedPull.day}`, color: "var(--accent-green)", dash: "", width: 1.5, y: 26 });
  }
  return barChartSvg(chart.pts, { markers, highlightX, unit: " commits", x0: chart.x0, x1: chart.x1 });
}

registerInsightsSection({
  id: "merge-window", label: "Merge window", order: 20, keywords: "pulls merge window rc1 maintainers",
  needsListForDetail: true,
  visible: (repo) => {
    if (!hasFeature(repo, "commits")) return false;
    const ins = repoInsights(repo);
    if (ins?.merge_window === false) return false;
    const p = projectOf(repo);
    const explicit = p?.insights && typeof p.insights.merge_window === "boolean" ? p.insights.merge_window : false;
    return (hasFeature(repo, "kconfig") || hasFeature(repo, "maintainers") || hasFeature(repo, "mail") || explicit) && ins?.merge_window !== false;
  },
  hint: "The pulls merged for a release, day by day",
  emptyText: "No merge pulls in this cycle yet.",
  async fetchList(ctx) {
    if (!ctx.release) {
      const tag = ctx.resolved?.tag;
      return {
        rows: [],
        emptyText: tag
          ? "Merge windows are available for final releases (vX.Y) and -rc tags of an unreleased cycle, not historical -rc or stable tags."
          : "No release tag found for this revision.",
        note: tag ? `${tag} is not a final release or unreleased -rc tag` : "",
      };
    }
    const client = ctx.api || api;
    const verKey = client._vk ? client._vk(ctx.release) : ctx.release;
    const isInProgressTag = Boolean(ctx.resolved?.in_progress || parseTag(ctx.release)?.pre);
    const r = await client.getInsights(ctx.release, "merge-window", {
      ...ctx,
      cacheKey: `mwin_${verKey}`,
      networkFirst: ctx.release === "latest" || isInProgressTag,
    });
    const slot = sectionSlot(this, ctx);
    slot.targetRev = r.branch || r.head || r.end_tag || ctx.release;
    const pts = (r.totals?.by_day || []).map((d) => ({ x: d.day, value: d.commits, label: `day ${d.day}` }));
    const dayVals = [...pts.map((d) => d.x), ...(r.pulls || []).filter((p) => p.day != null).map((p) => Math.trunc(p.day))];
    slot.chart = pts.length ? {
      pts,
      x0: Math.min(0, ...dayVals),
      x1: Math.max(0, ...dayVals),
      rc1Marker: r.rc1_day != null ? { x: r.rc1_day, label: r.rc1 } : null,
    } : null;
    const endTag = r.end_tag || r.latest_rc || r.release;
    const cycleLabel = r.cycle_target || r.release;
    const inProgressBanner = r.in_progress && !r.branch
      ? `<div class="sv-sub"><span class="sv-tag info">in-progress cycle</span> ${escapeHtml(cycleLabel)} through ${escapeHtml(endTag)}</div>`
      : "";
    const summaryHtml = inProgressBanner
      + kpiHtml([[n(r.totals?.pulls), "pulls"], [n(r.totals?.commits), "commits pulled"], [n(r.totals?.before_rc1), "before rc1"], [r.rc1_day == null ? "—" : `day ${r.rc1_day}`, r.rc1 || "rc1"]])
      + `<div class="sv-chart-wrap">${renderMergeChart(slot.chart, null)}</div>`;
    const endLabel = r.branch ? `${r.branch} (unreleased)` : endTag;
    const baseSource = r.release === "latest"
      ? "unreleased cycle · computed from Git"
      : (r.source === "database" ? "from the parser's release statistics" : "computed from Git");
    const source = r.in_progress && !r.branch
      ? `in-progress ${cycleLabel} cycle (through ${endLabel}) · ${baseSource}`
      : baseSource;
    return { rows: r.pulls || [], summaryHtml, note: `${r.prev || "?"}..${endLabel} · ${source}` };
  },
  rowKey: (p) => p.merge,
  rowText: (p) => `${p.subject} ${p.source_url} ${p.ref} ${p.sender} ${p.section?.name || ""}`,
  toggles: [{ id: "sender", label: "Sender", title: "Show the pull sender in the list", stateKey: "showSender" }],
  rowHtml: (p, ctx = {}) => {
    const repo = ctx?.view?.repo?.() || "";
    const tag = mergeRowTag(p, repo);
    const showSender = Boolean(ctx?.showSender);
    const label = tag || p.subject || p.sender;
    const sender = p.sender && p.sender !== label ? p.sender : "";
    return `<span class="sv-row-sub">d${p.day ?? "?"}</span>`
      + `<span class="sv-row-main" title="${escapeHtml(p.subject || label)}">${showSender && sender ? `${escapeHtml(sender)} <span class="sv-row-muted">· ${escapeHtml(label)}</span>` : escapeHtml(label)}</span>`
      + `${p.section ? `<span class="sv-tag info">${escapeHtml(p.section.name.slice(0, 24))}</span>` : ""}`
      + `<span class="sv-row-sub">${n(p.commits)}</span>`;
  },
  chips: [
    { id: "before", label: "before rc1", test: (p) => !p.after_rc1 },
    { id: "after", label: "after rc1", test: (p) => p.after_rc1 },
    { id: "big", label: "≥ 100 commits", test: (p) => p.commits >= 100 },
  ],
  detailHtml: (p, ctx) => `<h2>${escapeHtml(p.subject)}</h2>
    <dl class="sv-kv">
      <dt>Merge</dt><dd><a href="#" data-commit="${escapeHtml(p.merge)}">${escapeHtml(p.merge.slice(0, 12))}</a> · ${escapeHtml(date(p.date))} (day ${p.day ?? "?"}${p.after_rc1 ? ", after rc1" : ""})</dd>
      <dt>Source</dt><dd>${escapeHtml(p.source_url || "local branch")} ${p.ref ? `<code>${escapeHtml(p.ref)}</code>` : ""}</dd>
      ${p.sender ? `<dt>Sender</dt><dd>${escapeHtml(p.sender)}</dd>` : ""}
      <dt>Commits</dt><dd>${n(p.commits)} — <a href="#" data-query="${escapeHtml(`range:${p.parents[0]}..${p.parents[1]}`)}">list them</a></dd>
      ${p.section && hasFeature(ctx.view?.repo(), "maintainers") ? `<dt>Subsystem</dt><dd>${p.section.sec_id != null ? `<a href="#" data-section="${escapeHtml(p.section.sec_id)}">${escapeHtml(p.section.name)}</a>` : escapeHtml(p.section.name)}</dd>` : ""}
      ${p.thread && hasFeature(ctx.view?.repo(), "mail") ? `<dt>Pull request</dt><dd><a href="#" data-mid="${escapeHtml(p.thread.message_id)}" data-tid="${p.thread.thread_id}">[GIT PULL] thread</a></dd>` : ""}
    </dl>
    ${p.dirs?.length ? `<h3>Top directories</h3>${hbarsHtml(p.dirs.map((d) => ({ label: d.dir, value: d.percent })), { max: 100, format: (v) => `${v}%` })}` : ""}
    ${p.body ? `<h3>Tag message</h3><pre>${escapeHtml(p.body)}</pre>` : ""}`,
  afterDetail(_el, pull, ctx) {
    const wrap = ctx.view?.containerEl?.querySelector(".sv-chart-wrap");
    const chart = sectionSlot(this, ctx).chart;
    if (wrap && chart) wrap.innerHTML = renderMergeChart(chart, pull);
  },
  onDetailClick(e, ctx) {
    const nt = ctx.forceNew || e.ctrlKey || e.metaKey;
    const rev = targetRev(ctx, sectionSlot(this, ctx).targetRev);
    const q = e.target.closest("[data-query]");
    if (q) {
      e.preventDefault();
      state.openTab({ type: "commits", title: "Commits", query: q.dataset.query, version: rev, forceNew: nt });
      return true;
    }
    const sec = e.target.closest("[data-section]");
    if (sec) {
      e.preventDefault();
      state.openTab({ type: "maintainers", title: "Maintainers", secId: parseInt(sec.dataset.section, 10), version: rev, forceNew: nt });
      return true;
    }
    const mail = e.target.closest("[data-mid]");
    if (mail) {
      e.preventDefault();
      state.openTab({ type: "mail", title: "LKML pull", threadId: parseInt(mail.dataset.tid, 10) || 0, messageId: mail.dataset.mid, forceNew: nt });
      return true;
    }
    return false;
  },
  downloads: [{
    label: "Pulls", ext: "tsv", build: (rows) => toTsv(rows, [["merge", (p) => p.merge], ["day", (p) => p.day], ["after_rc1", (p) => p.after_rc1],
    ["commits", (p) => p.commits], ["source", (p) => p.source_url], ["ref", (p) => p.ref], ["sender", (p) => p.sender], ["section", (p) => p.section?.name || ""], ["subject", (p) => p.subject]])
  }],
});

// ------------------------------------------------------------------ H7 subsystem health
const FLAG = { orphan_active: "orphan but active", silent_maintainers: "silent maintainers", single_author: "single author", no_review: "no review", no_activity: "no activity" };

registerInsightsSection({
  id: "subsystems", label: "Subsystem health", order: 30, keywords: "maintainers health review bus factor orphan",
  needsListForDetail: true,
  visible: (repo) => hasFeature(repo, "maintainers"),
  hint: "Review coverage, bus factor and maintainer activity of every MAINTAINERS section",
  emptyText: "No MAINTAINERS sections found.",
  windowOptions: [1, 2, 3, 4, 6, 8, 12], windowDefault: 4, windowLabel: (w) => `${w} release${w > 1 ? "s" : ""}`,
  async fetchList(ctx) {
    if (!ctx.release) return { rows: [], emptyText: "No release tag found for this revision." };
    const client = ctx.api || api;
    const verKey = client._vk ? client._vk(ctx.release) : ctx.release;
    const w = ctx.window || 4;
    const r = await client.getInsights(ctx.release, `subsystems?window=${w}`, { ...ctx, cacheKey: `health_${verKey}_${w}`, networkFirst: ctx.release === "latest" });
    const slot = sectionSlot(this, ctx);
    const branchNoSlash = r.branch && !String(r.branch).includes("/") ? r.branch : "";
    slot.targetRev = branchNoSlash || r.head || ctx.release;
    slot.window = r.window;
    const flagged = {};
    for (const s of r.sections) for (const f of s.flags) flagged[f] = (flagged[f] || 0) + 1;
    const endLabel = r.branch ? `${r.branch} (unreleased)` : r.window?.[r.window.length - 1];
    const winSpan = !r.window?.length
      ? ""
      : r.window.length === 1
        ? (r.window[0] === "latest" && r.branch ? endLabel : (r.branch ? `${r.window[0]}..${endLabel}` : r.window[0]))
        : `${r.window[0]}..${endLabel}`;
    const source = r.release === "latest"
      ? "unreleased cycle · computed from Git"
      : (r.source === "database" ? "from the parser's database" : "computed from Git");
    return {
      rows: r.sections, note: winSpan ? `${winSpan} · ${source}` : source,
      summaryHtml: kpiHtml([[n(r.sections.length), "sections"], ...Object.entries(FLAG).map(([k, l]) => [n(flagged[k] || 0), l])])
    };
  },
  rowKey: (s) => (s.sec_id != null ? String(s.sec_id) : String(s.name || "")),
  rowText: (s) => `${s.name} ${s.status} ${s.maintainers.map((m) => m.person).join(" ")}`,
  rowHtml: (s) => `<span class="sv-row-main">${escapeHtml(s.name)}</span>${s.flags.slice(0, 2).map((f) => `<span class="sv-tag ${f === "no_activity" ? "info" : "warn"}">${escapeHtml(FLAG[f] || f)}</span>`).join("")}<span class="sv-row-sub">${n(s.commits)} · ${(s.review_coverage * 100).toFixed(0)}%</span>`,
  chips: Object.entries(FLAG).map(([id, label]) => ({ id, label, test: (s) => s.flags.includes(id) })),
  detailHtml(s, ctx) {
    const win = sectionSlot(this, ctx).window || [];
    const openMaint = s.sec_id != null ? `<a href="#" data-section="${escapeHtml(s.sec_id)}">Open in Maintainers</a> · ` : "";
    const secFilter = s.sec_id != null ? `section:${s.sec_id}` : `section:${JSON.stringify(String(s.name || ""))}`;
    const releaseTarget = ctx.release || (win.length ? win[win.length - 1] : "");
    const commitLink = s.has_file_patterns === false
      ? '<span class="sv-row-muted" title="This section has no F: file patterns to filter commits">Commits touching this section unavailable (no F: patterns)</span>'
      : `<a href="#" data-query="${escapeHtml(`${secFilter} in:${releaseTarget}`)}">Commits touching this section in ${escapeHtml(releaseTarget)}</a>`;
    const topAuthorsHtml = s.commits > 0 && s.top_authors?.length
      ? `<h3>Top authors</h3><table>${s.top_authors.map((a) => `<tr><td>${escapeHtml(a.identity.replace(/^[ne]:/, ""))}</td><td>${n(a.commits)}</td></tr>`).join("")}</table>`
      : "";
    return `<h2>${escapeHtml(s.name)}</h2>
    <dl class="sv-kv">
      <dt>Status</dt><dd>${escapeHtml(s.status)}</dd>
      <dt>Commits</dt><dd>${n(s.commits)} over ${win.length} release(s) ${sparklineSvg(s.per_release, { title: win.map((t, i) => `${t}: ${s.per_release[i]}`).join(", ") })}</dd>
      <dt>Authors</dt><dd>${n(s.authors)} · bus factor ${n(s.bus_factor)}</dd>
      <dt>Review coverage</dt><dd>${(s.review_coverage * 100).toFixed(1)}% of commits carry a Reviewed-by or Acked-by from someone other than the author</dd>
      ${s.flags.length ? `<dt>Flags</dt><dd>${s.flags.map((f) => `<span class="sv-tag warn">${escapeHtml(FLAG[f] || f)}</span>`).join(" ")}</dd>` : ""}
    </dl>
    <h3>Maintainers and reviewers — last activity in the window</h3>
    <table>${s.maintainers.map((m) => `<tr><td>${escapeHtml(m.role)}</td><td>${escapeHtml(m.person)}</td><td>${m.last_active ? escapeHtml(date(m.last_active)) : '<span class="sv-tag warn">none</span>'}</td></tr>`).join("") || "<tr><td>none listed</td></tr>"}</table>
    ${topAuthorsHtml}
    <p>${openMaint}${commitLink}</p>`;
  },
  onDetailClick(e, ctx) {
    const nt = ctx.forceNew || e.ctrlKey || e.metaKey;
    const rev = targetRev(ctx, sectionSlot(this, ctx).targetRev);
    const sec = e.target.closest("[data-section]");
    if (sec) {
      e.preventDefault();
      state.openTab({ type: "maintainers", title: "Maintainers", secId: parseInt(sec.dataset.section, 10), version: rev, forceNew: nt });
      return true;
    }
    const q = e.target.closest("[data-query]");
    if (q) {
      e.preventDefault();
      state.openTab({ type: "commits", title: "Commits", query: q.dataset.query, version: rev, forceNew: nt });
      return true;
    }
    return false;
  },
  downloads: [{
    label: "Sections", ext: "tsv", build: (rows) => toTsv(rows, [["sec_id", (s) => s.sec_id ?? ""], ["name", (s) => s.name], ["status", (s) => s.status], ["commits", (s) => s.commits],
    ["authors", (s) => s.authors], ["review_coverage", (s) => s.review_coverage], ["bus_factor", (s) => s.bus_factor], ["flags", (s) => s.flags.join(",")]])
  }],
});

export { compareReleases };
