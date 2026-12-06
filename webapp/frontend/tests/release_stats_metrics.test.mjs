/**
 * release_stats_metrics.test.mjs - Insights · Release stats metric selector, Developers & By Employer
 * visual bars, secondary line breakdowns, and `&metric=` URL state round-trip.
 */
import { FakeElement } from "./helpers/dom_shim.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";

const realSetInterval = globalThis.setInterval;
globalThis.setInterval = (...args) => {
  const t = realSetInterval(...args);
  t?.unref?.();
  return t;
};
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (...args) => {
  const t = realSetTimeout(...args);
  t?.unref?.();
  return t;
};

await import("../js/routes.js");
const { tabRoute } = await import("../js/tab_routes.js");
const { state } = await import("../js/state.js");
const { sectionStateFromParams } = await import("../js/views/sections/section_model.js");
const { InsightsView, insightsSections } = await import("../js/views/insights/insights_view.js");
const { activeReleaseMetric, DEFAULT_RELEASE_METRICS } = await import("../js/views/insights/release_sections.js");

const statsSec = () => insightsSections().find((s) => s.id === "release-stats");

function makeDom() {
  const mk = (tag = "div") => {
    const el = new FakeElement(tag);
    el.clientHeight = 400;
    el.setAttribute ??= () => {};
    el.removeAttribute ??= () => {};
    return el;
  };
  const metricSel = mk("select");
  metricSel.value = "commits";
  const extraEl = mk("div");
  extraEl.querySelector = (sel) => (sel === ".sv-metric-select" ? metricSel : null);

  const listEl = mk("div");
  const vlEls = { ".vl-viewport": mk("div"), ".vl-spacer": mk("div"), ".vl-rows": mk("div") };
  listEl.querySelector = (sel) => vlEls[sel] || null;
  const els = {
    ".sv-container": mk("div"), ".sv-sections": mk("div"), ".sv-detected": mk("span"),
    ".sv-arch": mk("select"), ".sv-window": mk("select"), ".sv-search": mk("input"),
    ".sv-toggles": mk("span"), ".sv-chips": mk("div"), ".sv-filter-extra": extraEl,
    ".sv-download": mk("button"), ".sv-collapse": mk("button"), ".sv-rail": mk("button"),
    ".sv-detail": mk("div"), ".sv-list": listEl, ".sv-status": mk("div"), ".sv-summary": mk("div"),
  };
  const containerEl = {
    isConnected: true,
    _html: "",
    set innerHTML(v) { this._html = v; },
    get innerHTML() { return this._html; },
    querySelector: (sel) => els[sel] || null,
    querySelectorAll: () => [],
  };
  return { containerEl, els, extraEl, metricSel };
}

function metricReport(metric, availableMetrics = DEFAULT_RELEASE_METRICS) {
  const meta = availableMetrics.find((m) => m.key === metric) || availableMetrics[0];
  return {
    release: "v6.12",
    prev: "v6.11",
    source: "database",
    metric,
    metric_label: meta.label,
    metric_short_label: meta.short_label,
    metric_total: metric === "kconfig_added" ? 4 : 150,
    available_metrics: availableMetrics,
    commits: 10,
    merges: 1,
    authors: 2,
    first_time_authors: 1,
    files_changed: 5,
    lines_added: 120,
    lines_removed: 30,
    kconfig_added: 4,
    days: 7,
    rc_count: 2,
    top: {
      authors: [
        {
          person: "Alice Dev",
          email: "alice@redhat.com",
          count: metric === "kconfig_added" ? 3 : 100,
          value: metric === "kconfig_added" ? 3 : 100,
          share: 0.75,
          commits: 6,
          lines_added: 80,
          lines_removed: 20,
          lines_changed: 100,
          kconfig_added: 3,
        },
      ],
    },
    first_timers: [],
    employers: [
      {
        org: "Red Hat",
        commits: 8,
        authors: 2,
        value: metric === "kconfig_added" ? 4 : 150,
        share: 1.0,
        lines_added: 120,
        lines_removed: 30,
        lines_changed: 150,
        kconfig_added: 4,
      },
    ],
  };
}

test("activeReleaseMetric defaults to commits and URL hash syncs non-default metrics cleanly", () => {
  assert.equal(activeReleaseMetric({}), "commits");
  assert.equal(activeReleaseMetric({ metric: "lines_changed" }), "lines_changed");

  const route = tabRoute("insights");
  const defaultTab = { id: "t1", type: "insights", view: "release-stats", metric: "commits" };
  const pDefault = new URLSearchParams();
  route.toHash(defaultTab, pDefault);
  assert.equal(pDefault.get("metric"), null);

  const customTab = { id: "t2", type: "insights", view: "release-stats", metric: "kconfig_added" };
  const pCustom = new URLSearchParams();
  route.toHash(customTab, pCustom);
  assert.equal(pCustom.get("metric"), "kconfig_added");
  assert.equal(sectionStateFromParams(pCustom).metric, "kconfig_added");
  assert.notEqual(route.navKey(defaultTab), route.navKey(customTab));
});

test("InsightsView release-stats metric dropdown populates dynamically, refetches, updates bars, and renders breakdowns", async () => {
  const realUpdateTabState = state.updateTabState;
  const { containerEl, els, extraEl, metricSel } = makeDom();
  const tab = { id: "tab-metric-1", type: "insights", view: "release-stats", version: "v6.12" };
  state.updateTabState = (_id, patch) => {
    for (const [k, v] of Object.entries(patch)) {
      if (v === null || v === undefined || v === "" || v === false) delete tab[k];
      else tab[k] = v;
    }
  };

  const extendedMetrics = [
    ...DEFAULT_RELEASE_METRICS,
    { key: "custom_score", label: "Custom Score", short_label: "custom score", unit: "pt", unit_plural: "pts", has_line_breakdown: false },
  ];
  const calls = [];
  const view = new InsightsView();
  view.api = {
    async resolveInsightsTag(rev) {
      return { rev, sha: "a".repeat(40), tag: rev, exact: true, latest: false, source: "tag", final: rev, series: rev };
    },
    async getInsights(ver, path, opts) {
      calls.push({ ver, path, cacheKey: opts.cacheKey });
      const qIdx = path.indexOf("?");
      const m = qIdx >= 0 ? (new URLSearchParams(path.slice(qIdx + 1)).get("metric") || "commits") : "commits";
      return metricReport(m, extendedMetrics);
    },
    async getVersionsCached() { return { versions: ["v6.11", "v6.12"] }; },
    async request() {
      return {
        series: [
          { release: "v6.11", commits: 8, lines_added: 60, lines_removed: 10, lines_changed: 70, kconfig_added: 2 },
          { release: "v6.12", commits: 10, lines_added: 120, lines_removed: 30, lines_changed: 150, kconfig_added: 4 },
        ],
      };
    },
  };
  const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };

  try {
    await view.render(containerEl, tab);
    await flush();

    // Default commits request preserves clean path & cacheKey
    assert.equal(calls[0].path, "release-stats");
    assert.equal(calls[0].cacheKey, "rstats2_v6.12");
    assert.equal(extraEl.hidden, false);
    // Dynamic population includes the custom 6th metric returned by server metadata
    assert.match(metricSel.innerHTML, /value="custom_score">Custom Score<\/option>/);
    assert.match(els[".sv-summary"].innerHTML, /Developers \(by commits\)/);
    assert.match(els[".sv-summary"].innerHTML, /By Employer \(by commits\)/);
    assert.match(els[".sv-summary"].innerHTML, /Kconfig added/);

    // Switch to lines_changed -> refetches with ?metric=lines_changed & isolated cacheKey + secondary breakdowns
    metricSel.value = "lines_changed";
    metricSel.dispatchEvent({ type: "change" });
    await flush();

    assert.equal(tab.metric, "lines_changed");
    assert.equal(calls.at(-1).path, "release-stats?metric=lines_changed");
    assert.equal(calls.at(-1).cacheKey, "rstats2_v6.12_m_lines_changed");
    assert.match(els[".sv-summary"].innerHTML, /Developers \(by lines changed\)/);
    assert.match(els[".sv-summary"].innerHTML, /By Employer \(by lines changed\)/);
    assert.match(els[".sv-summary"].innerHTML, /class="sv-add">\+80<\/span> \/ <span class="sv-del">−20<\/span> · 6c/);
    assert.match(els[".sv-summary"].innerHTML, /class="sv-add">\+120<\/span> \/ <span class="sv-del">−30<\/span> · 8c/);

    const sec = statsSec();
    const rowHtml = sec.rowHtml(view.rows[0], view.ctx());
    assert.match(rowHtml, /sv-add">\+80/);
    assert.match(sec.detailHtml(view.rows[0], view.ctx()), /\+80<\/span> \/ <span class="sv-del">−20/);

    // Switch to kconfig_added
    metricSel.value = "kconfig_added";
    metricSel.dispatchEvent({ type: "change" });
    await flush();
    assert.equal(calls.at(-1).path, "release-stats?metric=kconfig_added");
    assert.equal(calls.at(-1).cacheKey, "rstats2_v6.12_m_kconfig_added");
    assert.match(els[".sv-summary"].innerHTML, /Developers \(by Kconfig symbols\)/);
    assert.match(els[".sv-summary"].innerHTML, /By Employer \(by Kconfig symbols\)/);

    // Switch back to commits -> omits metric from tab state
    metricSel.value = "commits";
    metricSel.dispatchEvent({ type: "change" });
    await flush();
    assert.equal(tab.metric, undefined);
    assert.equal(calls.at(-1).path, "release-stats");
    view.dispose();
  } finally {
    state.updateTabState = realUpdateTabState;
  }
});
