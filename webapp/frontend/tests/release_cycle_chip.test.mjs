/**
 * release_cycle_chip.test.mjs - Insights · Release stats on a release candidate (or 'latest' past its first
 * -rc): the first `sv-chips` entry selects the release it belongs to (`f=cycle` -> `release-stats?cycle=1`),
 * the final release when tagged, else the prospective one (previous final release..-rc / latest).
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
const { sectionStateFromParams, resolveChips, filterRows, parseChips } = await import("../js/views/sections/section_model.js");
const { InsightsView, insightsSections } = await import("../js/views/insights/insights_view.js");
const { CYCLE_CHIP, releaseCycleChip } = await import("../js/views/insights/release_sections.js");

const statsSec = () => insightsSections().find((s) => s.id === "release-stats");
const ROLE_IDS = ["authors", "reviewers", "testers", "reporters", "ackers", "signers", "first"];

const cycleFinal = { release: "v6.12", final: "v6.12", prospective: false, base: "v6.11", head: "v6.12-rc3", rc: "v6.12-rc3", rc_count: 3, commit_scope: "in:v6.12" };
const cycleRc = { release: "v7.4", final: null, prospective: true, base: "v7.3", head: "v7.4-rc2", rc: "v7.4-rc2", rc_count: 2, commit_scope: "range:v7.3..v7.4-rc2" };
const cycleRc1 = { ...cycleRc, head: "v7.4-rc1", rc: "v7.4-rc1", rc_count: 1, commit_scope: "range:v7.3..v7.4-rc1" };
const cycleLatest = { release: "v7.4", final: null, prospective: true, base: "v7.3", head: "latest", rc: "v7.4-rc2", rc_count: 2, commit_scope: "in:latest" };

function report(extra = {}) {
  return {
    prev: "v7.3", source: "git", commits: 5, merges: 1, authors: 2, first_time_authors: 1,
    files_changed: 3, lines_added: 10, lines_removed: 2, days: 4, rc_count: 2,
    top: { authors: [{ person: "Alice", email: "a@example.com", count: 5, share: 1 }] }, first_timers: [], employers: [], ...extra,
  };
}

function fakeView(filter = "", version = "") {
  return { version, tab: { filter }, defaultReleases: async () => [] };
}

function fakeApi(answer, calls) {
  return {
    async getInsights(ver, path, opts) {
      calls.push({ ver, path, cacheKey: opts.cacheKey });
      return answer(ver, path);
    },
    async request() { return { series: [] }; },
  };
}

test("releaseCycleChip labels the final or prospective release and is a reload chip", () => {
  assert.equal(releaseCycleChip(null), null);
  assert.equal(releaseCycleChip({}), null);
  const fin = releaseCycleChip(cycleFinal);
  assert.deepEqual([fin.id, fin.label, fin.reload, typeof fin.test], [CYCLE_CHIP, "v6.12", true, "undefined"]);
  assert.match(fin.title, /v6\.11\.\.v6\.12/);
  const pro = releaseCycleChip(cycleRc);
  assert.equal(pro.label, "v7.4 (so far)");
  assert.match(pro.title, /upcoming v7\.4 release so far \(v7\.3\.\.v7\.4-rc2\)/);
  assert.match(releaseCycleChip(cycleLatest).title, /v7\.3\.\.latest/);
  assert.match(releaseCycleChip({ ...cycleRc, base: null }).title, /first commit\.\.v7\.4-rc2/);
});

test("RC whose final release exists: cycle chip first, cycle=1 shows the final release's stats and links", async () => {
  const sec = statsSec();
  const calls = [];
  const opened = [];
  const realOpenTab = state.openTab;
  state.openTab = (t) => opened.push(t);
  const api = fakeApi((ver, path) => (path.includes("cycle=1")
    ? report({ release: "v6.12", prev: "v6.11", source: "database", cycle: cycleFinal })
    : report({ release: "v6.12-rc3", prev: "v6.12-rc2", source: "database", cycle: cycleFinal })), calls);
  try {
    const view = fakeView("");
    const ctx = { release: "v6.12-rc3", view, api };
    const own = await sec.fetchList(ctx);
    assert.equal(calls[0].path, "release-stats");
    assert.ok(own.note.startsWith("v6.12-rc3: v6.12-rc2..v6.12-rc3"));
    const chips = resolveChips(sec, own.rows, ctx);
    assert.deepEqual(chips.map((c) => c.id), [CYCLE_CHIP, ...ROLE_IDS]);
    assert.equal(chips[0].label, "v6.12");
    // The cycle chip is no row filter: combined with a role chip only the role filters
    assert.equal(filterRows(sec, own.rows, "", parseChips("cycle"), ctx).length, own.rows.length);
    assert.equal(filterRows(sec, own.rows, "", parseChips("cycle,reviewers"), ctx).length, 0);

    view.tab.filter = "authors,cycle";
    const full = await sec.fetchList(ctx);
    assert.equal(calls[1].path, "release-stats?cycle=1");
    assert.ok(calls[1].cacheKey.startsWith("rstats2_") && calls[1].cacheKey.endsWith("_cycle"));
    assert.ok(full.note.startsWith("v6.12: v6.11..v6.12 · from the parser's release statistics"));
    assert.equal(resolveChips(sec, full.rows, ctx)[0].id, CYCLE_CHIP);
    const detail = sec.detailHtml(full.rows[0], ctx);
    assert.match(detail, /commit\(s\) in v6\.12/);
    assert.match(detail, /data-query="author:a@example\.com in:v6\.12"/);
    sec.onDetailClick({ preventDefault() {}, target: { closest: (s) => (s === "[data-query]" ? { dataset: { query: "q" } } : null) } }, ctx);
    assert.equal(opened.at(-1).version, "v6.12");
  } finally {
    state.openTab = realOpenTab;
  }
});

test("unreleased RC: the chip stays shown and cycle=1 shows the prospective release previous final..-rc", async () => {
  const sec = statsSec();
  const calls = [];
  const opened = [];
  const realOpenTab = state.openTab;
  state.openTab = (t) => opened.push(t);
  const api = fakeApi((ver, path) => (path.includes("cycle=1")
    ? report({ release: "v7.4", prev: "v7.3", prospective: true, commits: 9, cycle: cycleRc })
    : report({ release: "v7.4-rc2", prev: "v7.4-rc1", commits: 2, cycle: cycleRc })), calls);
  try {
    // Reloaded from a URL with f=cycle: the first fetch already asks for the cycle
    const view = fakeView("cycle");
    const ctx = { release: "v7.4-rc2", view, api };
    const pro = await sec.fetchList(ctx);
    assert.equal(calls[0].path, "release-stats?cycle=1");
    assert.equal(pro.note, "v7.4 (so far): v7.3..v7.4-rc2 · upcoming release so far · computed from Git");
    const chips = resolveChips(sec, pro.rows, ctx);
    assert.equal(chips[0].id, CYCLE_CHIP);
    assert.equal(chips[0].label, "v7.4 (so far)");
    const detail = sec.detailHtml(pro.rows[0], ctx);
    assert.match(detail, /commit\(s\) in v7\.4 \(so far\)/);
    assert.match(detail, /data-query="author:a@example\.com range:v7\.3\.\.v7\.4-rc2"/);
    sec.onDetailClick({ preventDefault() {}, target: { closest: (s) => (s === "[data-query]" ? { dataset: { query: "q" } } : null) } }, ctx);
    assert.equal(opened.at(-1).version, "v7.4-rc2");

    // Back to the -rc's own delta: the chip is still offered
    view.tab.filter = "";
    const own = await sec.fetchList(ctx);
    assert.equal(calls[1].path, "release-stats");
    assert.ok(own.note.startsWith("v7.4-rc2: v7.4-rc1..v7.4-rc2"));
    assert.equal(resolveChips(sec, own.rows, ctx)[0].label, "v7.4 (so far)");
    assert.match(sec.detailHtml(own.rows[0], ctx), /in:v7\.4-rc2/);

    // -rc1: its own range already starts at the previous final release
    const rc1Calls = [];
    const rc1Ctx = { release: "v7.4-rc1", view: fakeView("cycle"), api: fakeApi(() => report({ release: "v7.4", prev: "v7.3", prospective: true, rc_count: 1, cycle: cycleRc1 }), rc1Calls) };
    const rc1 = await sec.fetchList(rc1Ctx);
    assert.equal(rc1Calls[0].path, "release-stats?cycle=1");
    assert.equal(rc1.note, "v7.4 (so far): v7.3..v7.4-rc1 · upcoming release so far · computed from Git");
    assert.equal(resolveChips(sec, rc1.rows, rc1Ctx)[0].label, "v7.4 (so far)");
  } finally {
    state.openTab = realOpenTab;
  }
});

test("latest: the chip appears only past the first -rc; a stale f=cycle on a final release is dropped", async () => {
  const sec = statsSec();
  const calls = [];
  const api = fakeApi((ver, path) => (path.includes("cycle=1")
    ? report({ release: "v7.4", prev: "v7.3", branch: "master", head: "a".repeat(40), prospective: true, cycle: cycleLatest })
    : report({ release: "latest", prev: "v7.3", branch: "master", head: "a".repeat(40), cycle: cycleLatest })), calls);
  const view = fakeView("cycle", "master");
  const ctx = { release: "latest", view, api };
  const pro = await sec.fetchList(ctx);
  assert.equal(calls[0].path, "release-stats?cycle=1");
  assert.equal(pro.note, "v7.4 (so far): v7.3..master (unreleased) · upcoming release so far · computed from Git");
  assert.equal(resolveChips(sec, pro.rows, ctx)[0].label, "v7.4 (so far)");
  assert.match(sec.detailHtml(pro.rows[0], ctx), /author:a@example\.com in:latest/);

  // 'latest' in its merge window (resolving to the final v7.3): no cycle, no extra chip
  const mwCalls = [];
  const mwView = fakeView("cycle", "master");
  const mwCtx = { release: "latest", view: mwView, api: fakeApi(() => report({ release: "latest", prev: "v7.3", branch: "master", head: "b".repeat(40), cycle: null }), mwCalls) };
  const first = await sec.fetchList(mwCtx);
  assert.deepEqual(resolveChips(sec, first.rows, mwCtx).map((c) => c.id), ROLE_IDS);
  assert.ok(first.note.startsWith("latest: v7.3..master (unreleased) · unreleased cycle"));
  await sec.fetchList(mwCtx);
  assert.deepEqual(mwCalls.map((c) => c.path), ["release-stats?cycle=1", "release-stats"]);
  assert.match(sec.detailHtml(first.rows[0], mwCtx), /in:latest/);
});

function makeDom() {
  const mk = (tag = "div") => {
    const el = new FakeElement(tag);
    el.clientHeight = 400;
    el.setAttribute ??= () => {};
    el.removeAttribute ??= () => {};
    return el;
  };
  const listEl = mk("div");
  const vlEls = { ".vl-viewport": mk("div"), ".vl-spacer": mk("div"), ".vl-rows": mk("div") };
  listEl.querySelector = (sel) => vlEls[sel] || null;
  const els = {
    ".sv-container": mk("div"), ".sv-sections": mk("div"), ".sv-detected": mk("span"),
    ".sv-arch": mk("select"), ".sv-window": mk("select"), ".sv-search": mk("input"),
    ".sv-toggles": mk("span"), ".sv-chips": mk("div"), ".sv-filter-extra": mk("div"), ".sv-download": mk("button"),
    ".sv-collapse": mk("button"), ".sv-rail": mk("button"), ".sv-detail": mk("div"),
    ".sv-list": listEl, ".sv-status": mk("div"), ".sv-summary": mk("div"),
  };
  const containerEl = {
    isConnected: true,
    _html: "",
    set innerHTML(v) { this._html = v; },
    get innerHTML() { return this._html; },
    querySelector: (sel) => els[sel] || null,
    querySelectorAll: () => [],
  };
  return { containerEl, els };
}

test("InsightsView: clicking the first chip refetches the cycle, keeps role chips, and round-trips through the URL", async () => {
  const realUpdateTabState = state.updateTabState;
  const { containerEl, els } = makeDom();
  const tab = { id: "tab-cycle-1", type: "insights", view: "release-stats", version: "v7.4-rc2" };
  state.updateTabState = (_id, patch) => { Object.assign(tab, patch); };
  const calls = [];
  const view = new InsightsView();
  view.api = {
    async resolveInsightsTag(rev) {
      return { rev, sha: "c".repeat(40), tag: rev, exact: true, latest: true, source: "tag", final: null, series: "v7.4" };
    },
    async getInsights(ver, path) {
      calls.push({ ver, path });
      return path.includes("cycle=1")
        ? report({ release: "v7.4", prev: "v7.3", prospective: true, commits: 9, cycle: cycleRc })
        : report({ release: "v7.4-rc2", prev: "v7.4-rc1", commits: 2, cycle: cycleRc });
    },
    async getVersionsCached() { return { versions: ["v7.3"] }; },
    async request() { return { series: [] }; },
  };
  const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
  const click = (chip) => els[".sv-chips"].dispatchEvent({
    type: "click", target: { closest: (sel) => (sel === "[data-chip]" ? { dataset: { chip } } : null) },
  });
  try {
    await view.render(containerEl, tab);
    await flush();
    assert.deepEqual(calls, [{ ver: "v7.4-rc2", path: "release-stats" }]);
    const html = () => els[".sv-chips"].innerHTML;
    // The cycle chip is the first entry, before the unchanged role chips
    assert.ok(html().startsWith('<button type="button" class="sv-chip" data-chip="cycle"'));
    assert.ok(html().indexOf('data-chip="cycle"') < html().indexOf('data-chip="authors"'));
    assert.match(html(), />v7\.4 \(so far\)<\/button>/);

    click("authors");
    await flush();
    assert.equal(calls.length, 1); // a role chip only filters
    click("cycle");
    await flush();
    assert.deepEqual(calls.at(-1), { ver: "v7.4-rc2", path: "release-stats?cycle=1" });
    assert.equal(tab.filter, "authors,cycle");
    assert.match(html(), /class="sv-chip active" data-chip="cycle"/);
    assert.match(html(), /class="sv-chip active" data-chip="authors"/);
    assert.equal(tab.version, "v7.4-rc2"); // the header revision (and other sections) are untouched

    // URL round-trip: f=authors,cycle restores the cycle view
    const params = new URLSearchParams();
    tabRoute("insights").toHash(tab, params);
    assert.equal(params.get("f"), "authors,cycle");
    assert.equal(params.get("view"), "release-stats");
    assert.equal(sectionStateFromParams(params).filter, "authors,cycle");

    // Back to the -rc
    click("cycle");
    await flush();
    assert.deepEqual(calls.at(-1), { ver: "v7.4-rc2", path: "release-stats" });
    assert.equal(tab.filter, "authors");
    assert.match(html(), /class="sv-chip" data-chip="cycle"/);
    view.dispose();
  } finally {
    state.updateTabState = realUpdateTabState;
  }
});
