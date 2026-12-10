/**
 * cve.test.mjs - Tests for the independent CVE tab route, feature gating, cve_render.js, and CveView.
 */
import "./helpers/dom_shim.mjs";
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
const { urlSync } = await import("../js/url_sync.js");
const { setProjects, isTabFeatureEnabled } = await import("../js/utils/projects.js");
const {
  SETUP_HTML,
  NOT_INGESTED_HTML,
  STATE_TAG,
  STATE_LABEL,
  BASIS,
  KIND,
  severityTag,
  renderCveDetailHtml,
} = await import("../js/views/cve/cve_render.js");
const {
  CVE_CHIPS,
  CVE_SECTION_MODEL,
  CveView,
  cveRowHtml,
  cveTsv,
} = await import("../js/views/cve/cve_view.js");
const { filterRows, parseChips } = await import("../js/views/sections/section_model.js");

test("tabRoute('cve') roundtrips id/sel/cve aliases, year, ver, q, f, lc and navKey", () => {
  const route = tabRoute("cve");
  assert.ok(route);
  assert.equal(route.badge, "[V]");
  assert.deepEqual(route.keys, ["sel", "query", "filter", "cveVersion", "cveYear", "listCollapsed"]);

  const fromId = route.fromHash(new URLSearchParams("id=CVE-2024-12345&year=2024&ver=6.6.15&q=net&f=kev,high&lc=1"));
  assert.equal(fromId.sel, "CVE-2024-12345");
  assert.equal(fromId.cveYear, "2024");
  assert.equal(fromId.cveVersion, "6.6.15");
  assert.equal(fromId.query, "net");
  assert.equal(fromId.filter, "kev,high");
  assert.equal(fromId.listCollapsed, true);
  assert.equal(fromId.title, "CVE · CVE-2024-12345");

  const fromSel = route.fromHash(new URLSearchParams("sel=CVE-2024-99999"));
  assert.equal(fromSel.sel, "CVE-2024-99999");
  assert.equal(fromSel.cveYear, "2024");

  const fromCve = route.fromHash(new URLSearchParams("cve=CVE-2023-0001"));
  assert.equal(fromCve.sel, "CVE-2023-0001");
  assert.equal(fromCve.cveYear, "2023");

  const empty = route.fromHash(new URLSearchParams(""));
  assert.equal(empty.sel, "");
  assert.equal(empty.cveYear, "");
  assert.equal(empty.title, "CVEs");

  const out = new URLSearchParams();
  route.toHash(fromId, out);
  assert.equal(out.get("id"), "CVE-2024-12345");
  assert.equal(out.get("year"), "2024");
  assert.equal(out.get("ver"), "6.6.15");
  assert.equal(out.get("q"), "net");
  assert.equal(out.get("f"), "kev,high");
  assert.equal(out.get("lc"), "1");

  assert.equal(route.navKey(fromId), "CVE-2024-12345:2024:6.6.15");
});

test("isTabFeatureEnabled gates 'cve' per project", () => {
  setProjects([
    { repo: "linux", project: "linux", available: true },
    { repo: "linux-nocve", project: "linux", available: true, features: { cve: false } },
    { repo: "man-pages", project: "man-pages", available: true },
  ]);

  assert.equal(isTabFeatureEnabled("linux", "cve"), true);
  assert.equal(isTabFeatureEnabled("linux-nocve", "cve"), false);
  assert.equal(isTabFeatureEnabled("man-pages", "cve"), false);
});

test("cve_render.js exports constants, escapes HTML, and renders version_summary and check-release form", () => {
  assert.ok(SETUP_HTML.includes("cvelistV5"));
  assert.ok(NOT_INGESTED_HTML.includes("--cve"));
  assert.equal(STATE_TAG.affected, "bad");
  assert.equal(STATE_TAG.unaffected, "neutral");
  assert.equal(STATE_LABEL.fixed, "fixed");
  assert.equal(STATE_LABEL.unaffected, "unaffected");
  assert.ok(BASIS.record);
  assert.ok(KIND.cna);
  assert.match(severityTag(9.8, "CRITICAL"), /9\.8 critical/);

  const html = renderCveDetailHtml({
    id: "CVE-2024-12345",
    title: "Use after free <script>alert(1)</script>",
    url: "javascript:alert(1)",
    kind: "cna",
    published: "2024-02-01",
    description: "Details <b>bold</b>",
    cwes: ["CWE-416<img onerror=alert(1)>"],
    files: ["net/core/dev.c"],
    references: ["https://lore.kernel.org/r/123", "javascript:alert(2)", "data:text/html,<script>"],
    version_summary: {
      text: "Affects 6.1 through 6.6; fixed in 6.6.15 & 6.7",
      affected: "6.1 - 6.6.14",
      fixed: "6.6.15, 6.7",
      unfixed: false,
    },
    release_state: { state: "affected", release: "v6.6.10", basis: "record" },
  }, {
    showCopyLink: true,
    showCheckRelease: true,
    checkedRelease: "v6.6.10",
  });

  assert.doesNotMatch(html, /<script>/);
  assert.doesNotMatch(html, /<img /);
  assert.doesNotMatch(html, /<b>bold<\/b>/);
  assert.doesNotMatch(html, /javascript:/i);
  assert.doesNotMatch(html, /data:text\/html/i);
  assert.match(html, /https:\/\/www\.cve\.org\/CVERecord\?id=CVE-2024-12345/);
  assert.match(html, /https:\/\/lore\.kernel\.org\/r\/123/);
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(html, /Applies to Versions/);
  assert.match(html, /6\.1 - 6\.6\.14/);
  assert.match(html, /6\.6\.15, 6\.7/);
  assert.match(html, /data-copy-cve="CVE-2024-12345"/);
  assert.match(html, /data-check-release="CVE-2024-12345"/);
  assert.match(html, /value="v6\.6\.10"/);

  const unfixedHtml = renderCveDetailHtml({
    id: "CVE-2024-00002",
    title: "Unfixed issue",
    version_summary: { text: "No fix yet", unfixed: true },
  });
  assert.match(unfixedHtml, /<span class="sv-tag bad">unfixed<\/span>/);
});

test("CveView row filtering, rowHtml, and TSV export", () => {
  const rows = [
    {
      id: "CVE-2024-1111",
      title: "net: fix skb leak",
      kind: "cna",
      score: 7.8,
      kev: "2024-03-01",
      unfixed: false,
      versions: "6.1..6.6.14",
      fixed_versions: ["6.6.15"],
      cwes: ["CWE-401"],
      files: ["net/core/skbuff.c"],
      published: "2024-02-15",
    },
    {
      id: "CVE-2024-2222",
      title: "ext4: null deref",
      kind: "text",
      score: 4.5,
      kev: "",
      unfixed: true,
      versions: "6.8",
      fixed_versions: [],
      cwes: ["CWE-476"],
      files: ["fs/ext4/inode.c"],
      published: "2024-04-01",
    },
  ];

  assert.equal(CVE_CHIPS.length, 8);
  const kevOnly = filterRows(CVE_SECTION_MODEL, rows, "", parseChips("kev"));
  assert.equal(kevOnly.length, 1);
  assert.equal(kevOnly[0].id, "CVE-2024-1111");

  const unfixedOnly = filterRows(CVE_SECTION_MODEL, rows, "", parseChips("unfixed"));
  assert.equal(unfixedOnly.length, 1);
  assert.equal(unfixedOnly[0].id, "CVE-2024-2222");

  const fixedOnly = filterRows(CVE_SECTION_MODEL, rows, "", parseChips("fixed"));
  assert.equal(fixedOnly.length, 1);
  assert.equal(fixedOnly[0].id, "CVE-2024-1111");

  const unaffRows = [
    ...rows,
    { id: "CVE-2024-3333", title: "introduced later", kind: "cna", status: "unaffected", unfixed: false, cwes: [], files: [] },
  ];
  const unaffOnly = filterRows(CVE_SECTION_MODEL, unaffRows, "", parseChips("unaffected"));
  assert.deepEqual(unaffOnly.map((r) => r.id), ["CVE-2024-3333"]);
  assert.match(cveRowHtml(unaffRows[2]), /<span class="sv-tag neutral"[^>]*>unaffected<\/span>/);
  assert.doesNotMatch(cveRowHtml(unaffRows[2]), />unfixed</);
  assert.match(cveTsv(unaffRows), /CVE-2024-3333\tcna\t\t\t\t\t\t\tintroduced later/);

  const byFile = filterRows(CVE_SECTION_MODEL, rows, "skbuff.c", new Set());
  assert.equal(byFile.length, 1);
  assert.equal(byFile[0].id, "CVE-2024-1111");

  const rowMarkup = cveRowHtml(rows[1]);
  assert.match(rowMarkup, /unfixed/);
  assert.match(rowMarkup, /cve-ver-badge/);
  assert.match(rowMarkup, /CVE-2024-2222/);

  const tsv = cveTsv(rows);
  assert.match(tsv, /^id\tkind\tcvss\tkev\tpublished\tversions\tfixed\tunfixed\ttitle\n/);
  assert.match(tsv, /CVE-2024-1111\tcna\t7\.8\t2024-03-01\t2024-02-15\t6\.1\.\.6\.6\.14\t6\.6\.15\t\tnet: fix skb leak/);
  assert.match(tsv, /CVE-2024-2222\ttext\t4\.5\t\t2024-04-01\t6\.8\t\tyes\text4: null deref/);
});

function makeFakeCveHost() {
  const mk = (tag = "div") => {
    const el = document.createElement(tag);
    el.clientHeight = 400;
    el.scrollTop = 0;
    return el;
  };
  const listEl = mk("div");
  const vlEls = {
    ".vl-viewport": mk("div"),
    ".vl-spacer": mk("div"),
    ".vl-rows": mk("div"),
  };
  listEl.querySelector = (sel) => vlEls[sel] || null;
  const els = {
    ".sv-container": mk("div"),
    ".cve-year-select": mk("select"),
    ".sv-search": mk("input"),
    ".cve-version-input": mk("input"),
    ".sv-chips": mk("div"),
    ".sv-download": mk("button"),
    ".sv-collapse": mk("button"),
    ".sv-rail": mk("button"),
    ".sv-detail": mk("div"),
    ".sv-list": listEl,
    ".sv-status": mk("div"),
    ".sv-summary": mk("div"),
  };
  const containerEl = {
    isConnected: true,
    _html: "",
    set innerHTML(v) { this._html = v; },
    get innerHTML() { return this._html; },
    querySelector: (sel) => els[sel] || null,
    querySelectorAll: () => [],
  };
  return { containerEl, detailEl: els[".sv-detail"], els, vlRows: vlEls[".vl-rows"] };
}

const flush = async (n = 8) => {
  for (let i = 0; i < n; i++) await Promise.resolve();
};

test("CveView fetches detail immediately when sel is set and skips list fetch when listCollapsed", async () => {
  const { containerEl, detailEl } = makeFakeCveHost();

  const calls = { list: 0, detail: [] };
  const view = new CveView();
  view.api = {
    async getCveList() {
      calls.list++;
      return { configured: true, ingested: true, year: 2024, years: [2024], total: 0, cves: [] };
    },
    async getCveDetail(cveId, release) {
      calls.detail.push({ cveId, release });
      return { id: cveId, title: "Fast detail", description: "Loaded directly" };
    },
  };

  view.render(containerEl, {
    id: "tab-cve-1",
    type: "cve",
    sel: "CVE-2024-55555",
    listCollapsed: true,
    version: "v6.6",
  });

  await Promise.resolve();
  await Promise.resolve();
  assert.equal(calls.list, 0);
  assert.equal(view.selectedYear, "2024");
  assert.deepEqual(calls.detail, [{ cveId: "CVE-2024-55555", release: "" }]);
  assert.match(detailEl.innerHTML, /Fast detail/);
  view.dispose();
});

test("CveView populates mandatory year selector without All years, defaults to latest, and switches years cleanly", async () => {
  const { containerEl, els } = makeFakeCveHost();
  const listCalls = [];
  const rowsByYear = {
    2025: [{ id: "CVE-2025-0001", title: "2025 bug", kind: "cna", score: 7.5, cwes: [], files: [] }],
    2024: [{ id: "CVE-2024-0002", title: "2024 bug", kind: "commit", score: 5.0, cwes: [], files: [] }],
  };
  const tab = { id: "tab-cve-yr", type: "cve", title: "CVEs" };
  state.panes = [{ id: "p1", activeTabId: tab.id, tabs: [tab] }];
  state.activePaneId = "p1";

  const view = new CveView();
  view.api = {
    async getCveList(opts) {
      listCalls.push(opts);
      const yr = Number(opts.year || 2025);
      const cves = rowsByYear[yr] || [];
      return { configured: true, ingested: true, year: yr, years: [2025, 2024], total: cves.length, cves };
    },
    async getCveDetail(cveId) {
      return { id: cveId, title: `Detail ${cveId}`, description: "ok" };
    },
  };

  view.render(containerEl, tab);
  await flush();

  assert.equal(listCalls.length, 1);
  assert.equal(listCalls[0].year, "");
  assert.equal(view.selectedYear, "2025");
  assert.equal(tab.cveYear, "2025");
  const yearSelect = els[".cve-year-select"];
  assert.equal(yearSelect.disabled, false);
  assert.equal(yearSelect.value, "2025");
  assert.match(yearSelect.innerHTML, /<option value="2025">2025<\/option><option value="2024">2024<\/option>/);
  assert.doesNotMatch(yearSelect.innerHTML, /all/i);
  assert.deepEqual(view.rows.map((r) => r.id), ["CVE-2025-0001"]);

  // Switch year to 2024
  yearSelect.value = "2024";
  yearSelect.dispatchEvent({ type: "change" });
  await flush();

  assert.equal(listCalls.length, 2);
  assert.equal(listCalls[1].year, "2024");
  assert.equal(view.selectedYear, "2024");
  assert.equal(tab.cveYear, "2024");
  assert.deepEqual(view.rows.map((r) => r.id), ["CVE-2024-0002"]);
  view.dispose();
});

test("CveView falls back to latest year when persisted year is absent and switches year on cross-year CVE ID search", async () => {
  const { containerEl, els, detailEl } = makeFakeCveHost();
  const listCalls = [];
  const detailCalls = [];
  const rowsByYear = {
    2026: [{ id: "CVE-2026-0001", title: "2026 issue", kind: "cna", score: 8.0, cwes: [], files: [] }],
    2024: [{ id: "CVE-2024-9876", title: "2024 target", kind: "cna", score: 7.2, cwes: [], files: [] }],
  };
  const tab = { id: "tab-cve-fb", type: "cve", title: "CVEs", cveYear: "2019" };
  state.panes = [{ id: "p1", activeTabId: tab.id, tabs: [tab] }];
  state.activePaneId = "p1";

  const view = new CveView();
  view.api = {
    async getCveList(opts) {
      listCalls.push(opts);
      const yr = Number(opts.year || 2026);
      const cves = rowsByYear[yr] || [];
      return { configured: true, ingested: true, year: yr, years: [2026, 2024], total: cves.length, cves };
    },
    async getCveDetail(cveId) {
      detailCalls.push(cveId);
      return { id: cveId, title: `Loaded ${cveId}`, description: "Found cross-year" };
    },
  };

  view.render(containerEl, tab);
  await flush();

  // Stale year 2019 triggers fallback to latest year 2026
  assert.deepEqual(listCalls.map((c) => c.year), ["2019", "2026"]);
  assert.equal(view.selectedYear, "2026");
  assert.equal(tab.cveYear, "2026");

  // Search explicit CVE-2024-9876 from another year via Enter
  const searchInput = els[".sv-search"];
  searchInput.value = "CVE-2024-9876";
  searchInput.dispatchEvent({ type: "keydown", key: "Enter" });
  await flush();

  assert.equal(view.selectedYear, "2024");
  assert.equal(els[".cve-year-select"].value, "2024");
  assert.equal(tab.cveYear, "2024");
  assert.equal(tab.sel, "CVE-2024-9876");
  assert.equal(listCalls.at(-1).year, "2024");
  assert.deepEqual(detailCalls, ["CVE-2024-9876"]);
  assert.match(detailEl.innerHTML, /Loaded CVE-2024-9876/);
  assert.match(els[".sv-list"].querySelector(".vl-rows").innerHTML, /vl-row selected.*CVE-2024-9876/);
  view.dispose();
});

test("CveView handles empty DB without errors or redundant fetches and urlSync deep links switch year", async () => {
  const { containerEl, els } = makeFakeCveHost();
  let calls = 0;
  const tab = { id: "tab-cve-empty", type: "cve", title: "CVEs" };
  state.panes = [{ id: "p1", activeTabId: tab.id, tabs: [tab] }];
  state.activePaneId = "p1";

  const view = new CveView();
  view.api = {
    async getCveList() {
      calls++;
      return { configured: true, ingested: true, year: null, years: [], total: 0, cves: [] };
    },
    async getCveDetail() {
      return {};
    },
  };
  view.render(containerEl, tab);
  await flush();

  assert.equal(calls, 1);
  assert.equal(els[".cve-year-select"].disabled, true);
  assert.equal(els[".sv-status"].textContent, "No CVE records in database.");
  view.dispose();

  // Deep link to CVE-2023-4444 updates existing CVE tab's cveYear to 2023
  state.currentRepo = "linux";
  state.panes = [{ id: "p1", activeTabId: "t1", tabs: [{ id: "t1", type: "cve", title: "CVEs", cveYear: "2026" }] }];
  state.activePaneId = "p1";
  urlSync.applyHash("repo=linux&tab=cve&id=CVE-2023-4444");
  const active = state.getActiveTab();
  assert.equal(active.sel, "CVE-2023-4444");
  assert.equal(active.cveYear, "2023");
});

test("CveView hides Unaffected sv-chip when count is 0 and shows/filters it when > 0", async () => {
  const { containerEl, els, vlRows } = makeFakeCveHost();
  const calls = [];
  const tab = { id: "tab-cve-unaff", type: "cve", title: "CVEs", cveVersion: "v3.0" };
  state.panes = [{ id: "p1", activeTabId: tab.id, tabs: [tab] }];
  state.activePaneId = "p1";

  let zeroUnaffected = false;
  const view = new CveView();
  view.api = {
    async getCveList(opts) {
      calls.push(opts);
      if (zeroUnaffected) {
        return {
          configured: true,
          ingested: true,
          year: 2024,
          years: [2024],
          total: 1,
          counts: { total: 1, fixed: 0, unfixed: 1, unaffected: 0 },
          cves: [{ id: "CVE-2024-0001", title: "unfixed bug", kind: "cna", status: "unfixed", unfixed: true, cwes: [], files: [] }],
        };
      }
      const cves = [{ id: "CVE-2024-0001", title: "unfixed bug", kind: "cna", status: "unfixed", unfixed: true, cwes: [], files: [] }];
      if (opts.includeUnaffected) {
        cves.push({ id: "CVE-2024-0002", title: "post-dates v3.0", kind: "cna", status: "unaffected", unfixed: false, cwes: [], files: [] });
      }
      return {
        configured: true,
        ingested: true,
        year: 2024,
        years: [2024],
        total: cves.length,
        counts: { total: cves.length, fixed: 0, unfixed: 1, unaffected: 1 },
        cves,
      };
    },
    async getCveDetail() { return {}; },
  };

  view.render(containerEl, tab);
  await flush();

  // Unaffected chip rendered alongside Fixed and Unfixed when unaffected count > 0
  assert.match(els[".sv-chips"].innerHTML, /data-chip="fixed"[^>]*>Fixed <span>0<\/span>/);
  assert.match(els[".sv-chips"].innerHTML, /data-chip="unfixed"[^>]*>Unfixed <span>1<\/span>/);
  assert.match(els[".sv-chips"].innerHTML, /data-chip="unaffected"[^>]*>Unaffected <span>1<\/span>/);

  // Clicking Unaffected triggers reload with includeUnaffected=true and filters to unaffected rows
  els[".sv-chips"].dispatchEvent({
    type: "click",
    target: { closest: (sel) => (sel === "[data-chip]" ? { dataset: { chip: "unaffected" } } : null) },
  });
  await flush();
  assert.equal(calls.at(-1).includeUnaffected, true);
  assert.deepEqual(view.filtered.map((r) => r.id), ["CVE-2024-0002"]);
  assert.match(vlRows.innerHTML, /sv-tag neutral[^>]*>unaffected</);

  // When unaffected count is 0 and chip is inactive, Unaffected chip is omitted
  zeroUnaffected = true;
  tab.filter = "";
  await view.loadList();
  await flush();
  assert.doesNotMatch(els[".sv-chips"].innerHTML, /data-chip="unaffected"/);
  assert.match(els[".sv-chips"].innerHTML, /data-chip="fixed"/);
  assert.match(els[".sv-chips"].innerHTML, /data-chip="unfixed"/);
  view.dispose();
});
