/**
 * startup_default.test.mjs - Fresh-load startup behavior, URL sync for root `/`,
 * preservation of deep links and persisted sessions, and missing-data fallbacks.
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

globalThis.__KIP_SKIP_AUTOSTART__ = true;

function makeStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
  };
}

globalThis.localStorage = makeStorage();
globalThis.sessionStorage = makeStorage();

const historyCalls = [];
globalThis.location.hash = "";
globalThis.history = {
  state: null,
  replaceState(st, _title, url) {
    this.state = st;
    globalThis.location.hash = url || "";
    historyCalls.push({ op: "replace", url });
  },
  pushState(st, _title, url) {
    this.state = st;
    globalThis.location.hash = url || "";
    historyCalls.push({ op: "push", url });
  },
};

const { api } = await import("../js/api.js");
const { state } = await import("../js/state.js");
const { sessionManager } = await import("../js/session_manager.js");
const { urlSync } = await import("../js/url_sync.js");
const { KernelIdeApp } = await import("../js/app.js");

function resetFreshState() {
  localStorage.clear();
  sessionStorage.clear();
  historyCalls.length = 0;
  globalThis.location.hash = "";
  globalThis.history.state = null;
  urlSync.lastCommittedSnapshot = null;
  urlSync.deferred = false;
  urlSync.deferredHash = null;
  state.currentSessionId = null;
  state.currentRepo = "";
  state.currentVersion = "";
  state.selectedVersion = "";
  state.selectedBranch = "";
  state.selectedVersionByRepo = {};
  state.selectedBranchByRepo = {};
  state.panes = [{ id: "pane-1", activeTabId: null, tabs: [] }];
  state.activePaneId = "pane-1";
  state._needsStartupDefault = false;
  sessionManager.activeSessionId = null;
}

test("fresh session defaults have no hardcoded v3.0 or sched.c", () => {
  resetFreshState();
  state.loadState();
  assert.equal(state._needsStartupDefault, true);
  assert.equal(state.currentVersion, "");
  assert.equal(state.selectedVersion, "");
  assert.equal(state.panes[0].tabs.length, 0);
  assert.equal(state.getActiveTab(), null);
  assert.equal(api._sanitizeVer(""), "");
  assert.equal(api._sanitizeVer("[object Object]"), "");
});

test("fresh load opens linux root / in explorer at latest parsed version and syncs URL hash", async () => {
  resetFreshState();
  state.loadState();
  const app = new KernelIdeApp();
  const origGetStartup = api.getStartup;
  api.getStartup = async () => ({
    repo: "linux",
    version: "v6.12",
    path: "/",
    parsed: true,
    source: "linux_parsed",
  });
  try {
    await app.resolveStartupView();
    assert.equal(state.currentRepo, "linux");
    assert.equal(state.currentVersion, "v6.12");
    assert.equal(state.selectedVersion, "v6.12");
    const active = state.getActiveTab();
    assert.ok(active, "explorer tab should be open");
    assert.equal(active.type, "explorer");
    assert.equal(active.repo, "linux");
    assert.equal(active.version, "v6.12");
    assert.equal(active.path, "");
    assert.equal(state.panes[0].tabs.filter((t) => t.type === "code").length, 0);

    urlSync.init();
    const params = new URLSearchParams(globalThis.location.hash.replace(/^#/, ""));
    assert.equal(params.get("repo"), "linux");
    assert.equal(params.get("v"), "v6.12");
    assert.equal(params.get("tab"), "explorer");
    assert.equal(params.get("dir"), "/");
  } finally {
    api.getStartup = origGetStartup;
  }
});

test("explorer root dir=/ round-trips cleanly via urlSync.applyHash", () => {
  resetFreshState();
  state.currentRepo = "linux";
  state.currentVersion = "v6.12";
  urlSync.applyHash("repo=linux&v=v6.12&tab=explorer&dir=%2F");
  const active = state.getActiveTab();
  assert.equal(active.type, "explorer");
  assert.equal(active.repo, "linux");
  assert.equal(active.version, "v6.12");
  assert.equal(active.path, "");
  const out = urlSync.paramsForTab(active);
  assert.equal(out.get("dir"), "/");
});

test("explicit deep link to sched.c on v3.0 on a fresh load is preserved", async () => {
  resetFreshState();
  state.loadState();
  globalThis.location.hash = "#repo=linux&v=v3.0&tab=code&file=kernel%2Fsched.c";
  const app = new KernelIdeApp();
  const origGetStartup = api.getStartup;
  api.getStartup = async () => ({
    repo: "linux",
    version: "v6.12",
    path: "/",
    parsed: true,
    source: "linux_parsed",
  });
  try {
    await app.resolveStartupView();
    // Must not inject a default explorer tab when an explicit deep link is present
    assert.equal(state.panes[0].tabs.length, 0);
    urlSync.init();
    const active = state.getActiveTab();
    assert.equal(active.type, "code");
    assert.equal(active.repo, "linux");
    assert.equal(active.version, "v3.0");
    assert.equal(active.path, "kernel/sched.c");
  } finally {
    api.getStartup = origGetStartup;
  }
});

test("persisted session with sched.c on v3.0 is preserved verbatim", async () => {
  resetFreshState();
  const saved = sessionManager.createSession({
    name: "Saved Work",
    repo: "linux",
    version: "v3.0",
    panes: [{
      id: "pane-1",
      activeTabId: "tab-saved",
      tabs: [{
        id: "tab-saved",
        type: "code",
        title: "sched.c",
        repo: "linux",
        version: "v3.0",
        path: "kernel/sched.c",
      }],
    }],
  });
  state.loadState();
  assert.equal(state._needsStartupDefault, false);
  const app = new KernelIdeApp();
  let startupCalled = false;
  const origGetStartup = api.getStartup;
  api.getStartup = async () => { startupCalled = true; return { repo: "linux", version: "v6.12", path: "/" }; };
  try {
    await app.resolveStartupView();
    assert.equal(startupCalled, false);
    assert.equal(state.currentSessionId, saved.id);
    assert.equal(state.currentVersion, "v3.0");
    assert.equal(state.getActiveTab().type, "code");
    assert.equal(state.getActiveTab().path, "kernel/sched.c");
  } finally {
    api.getStartup = origGetStartup;
  }
});

test("missing linux / unparsed / empty-repo startup fallbacks never use v3.0 or sched.c", async () => {
  const origGetStartup = api.getStartup;
  const origGetProjects = api.getProjects;
  try {
    // 1. Server returns fallback parsed repo
    resetFreshState();
    state.loadState();
    api.getStartup = async () => ({
      repo: "man-pages",
      version: "man-pages-6.10",
      path: "/",
      parsed: true,
      source: "fallback_parsed",
    });
    const app1 = new KernelIdeApp();
    await app1.resolveStartupView();
    assert.equal(state.getActiveTab().type, "explorer");
    assert.equal(state.getActiveTab().repo, "man-pages");
    assert.equal(state.getActiveTab().version, "man-pages-6.10");
    assert.equal(state.getActiveTab().path, "");

    // 2. Server returns no repos configured -> empty state
    resetFreshState();
    state.loadState();
    api.getStartup = async () => ({ repo: "", version: "", path: "", parsed: false, source: "empty" });
    const app2 = new KernelIdeApp();
    await app2.resolveStartupView();
    assert.equal(state.currentRepo, "");
    assert.equal(state.currentVersion, "");
    assert.equal(state.panes[0].tabs.length, 0);

    // 3. Server /webapi/startup unreachable & no projects -> empty state (no v3.0/sched.c)
    resetFreshState();
    state.loadState();
    api.getStartup = async () => { throw new Error("offline"); };
    api.getProjects = async () => ({ projects: [] });
    const app3 = new KernelIdeApp();
    await app3.resolveStartupView();
    assert.equal(state.currentRepo, "");
    assert.equal(state.currentVersion, "");
    assert.equal(state.panes[0].tabs.length, 0);
  } finally {
    api.getStartup = origGetStartup;
    api.getProjects = origGetProjects;
  }
});

test("defaultVersionOf uses kernel release order and falls back to parsed -rc tags", async () => {
  const app = new KernelIdeApp();
  const origForRepo = api.forRepo;
  try {
    // 1. v3.10 beats v3.9 even when listed before v3.9
    api.forRepo = () => ({
      getVersions: async () => ({
        versions: [
          { vname: "v3.10", ref_type: 1, indexed: true, is_prerelease: false },
          { vname: "v3.9", ref_type: 1, indexed: true, is_prerelease: false },
          { vname: "v4.0", ref_type: 1, indexed: false, is_prerelease: false },
        ],
      }),
      getBranches: async () => ({ branches: [{ name: "master", is_default: true }] }),
      getBranchTags: async () => ({ tags: ["v3.9", "v3.10", "v4.0"] }),
    });
    assert.equal(await app.defaultVersionOf("linux"), "v3.10");

    // 2. Only -rc tags parsed -> falls back to highest parsed -rc (v4.0-rc10 > v4.0-rc2)
    api.forRepo = () => ({
      getVersions: async () => ({
        versions: [
          { vname: "v3.9", ref_type: 1, indexed: false, is_prerelease: false },
          { vname: "v4.0-rc10", ref_type: 1, indexed: true, is_prerelease: true },
          { vname: "v4.0-rc2", ref_type: 1, indexed: true, is_prerelease: true },
        ],
      }),
      getBranches: async () => ({ branches: [{ name: "master", is_default: true }] }),
      getBranchTags: async () => ({ tags: ["v3.9", "v4.0-rc2", "v4.0-rc10"] }),
    });
    assert.equal(await app.defaultVersionOf("linux"), "v4.0-rc10");
  } finally {
    api.forRepo = origForRepo;
  }
});
