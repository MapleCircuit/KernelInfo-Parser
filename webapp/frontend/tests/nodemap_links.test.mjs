/**
 * nodemap_links.test.mjs - Unit tests for shared NodeMap link parsing, URL/hashchange hydration,
 * session-targeted tab placement (empty workspace vs open tabs), Paste JSON link auto-load,
 * and inline/toast error handling.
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

const { parseNodemapLink } = await import("../js/utils/nodemap_links.js");
const M = await import("../js/views/nodemap/canvas_model.js");
const { NodeMapController } = await import("../js/views/nodemap/nodemap_controller.js");
const { importCanvasText } = await import("../js/views/nodemap/nodemap_persistence.js");
const { openClipboardImportModal } = await import("../js/views/nodemap/nodemap_dialogs.js");
const { promptNodemapSessionTarget } = await import("../js/components/session_modal.js");
const { sessionManager } = await import("../js/session_manager.js");
const { state } = await import("../js/state.js");
const { urlSync } = await import("../js/url_sync.js");
const { toast } = await import("../js/components/toast.js");

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));

function sampleCanvasDoc(title = "Hydrated Draft") {
  const c = M.emptyCanvas();
  c.nodes.push(M.createNode("note", { id: "n1", x: 40, y: 60, data: { text: title } }));
  return M.serializeCanvas(c);
}

function makeController(tab = { id: "nm-test-1", type: "nodemap", version: "v3.0", repo: "" }) {
  const c = new NodeMapController();
  c.tab = tab;
  c.currentVersion = tab.version || "v3.0";
  c.repo = tab.repo || "";
  c.storageKey = `${M.STORAGE_PREFIX}${tab.id}`;
  c.canvas = M.emptyCanvas();
  c.rootCanvas = c.canvas;
  c.renderer = { sync() {}, invalidate() {}, element: () => null, clear() {} };
  c.renderInspector = () => {};
  c.renderWires = () => {};
  c.minimap = { mount() {}, render() {}, dispose() {} };
  c.searchBar = { mount() {}, dispose() {} };
  c.tourPlayer = { mount() {}, applyHighlights() {}, start() {}, dispose() {} };
  return c;
}

function setupHistoryAndLocation(initialHash = "") {
  const historyCalls = [];
  const origPush = globalThis.history.pushState;
  const origReplace = globalThis.history.replaceState;
  const origHash = globalThis.location.hash;

  globalThis.location.hash = initialHash;
  globalThis.history.state = null;
  globalThis.history.pushState = (snap, _title, url) => {
    historyCalls.push({ kind: "push", url, snap });
    globalThis.history.state = snap;
    if (typeof url === "string") globalThis.location.hash = url.startsWith("#") ? url : `#${url}`;
  };
  globalThis.history.replaceState = (snap, _title, url) => {
    historyCalls.push({ kind: "replace", url, snap });
    globalThis.history.state = snap;
    if (typeof url === "string") globalThis.location.hash = url.startsWith("#") ? url : `#${url}`;
  };

  return {
    historyCalls,
    restore() {
      globalThis.history.pushState = origPush;
      globalThis.history.replaceState = origReplace;
      globalThis.location.hash = origHash;
      globalThis.history.state = null;
    },
  };
}

function resetWorkspace() {
  localStorage.clear();
  state.cancelPendingSave();
  sessionManager.activeSessionId = null;
  sessionManager.activeSessionName = "Default Session";
  state.currentSessionId = null;
  state.currentSessionName = "Default Session";
  state.currentRepo = "";
  state.currentVersion = "v3.0";
  state.selectedVersion = "v3.0";
  state.panes = [{ id: "pane-1", activeTabId: null, tabs: [] }];
  state.activePaneId = "pane-1";
  urlSync.deferred = false;
  urlSync.deferredHash = null;
  urlSync.lastCommittedSnapshot = null;
  urlSync.justPoppedState = false;
  urlSync.setNodemapSessionPromptHandler(null);
  urlSync.setRepoHandler((repo) => ({ repo, version: "" }));
  urlSync.setNoticeHandler(null);
}

test("parseNodemapLink parses full URLs, root-relative, bare hashes, raw fragments, wrappers, and rejects non-links", () => {
  assert.deepEqual(
    parseNodemapLink("https://kernel.example.org/#v=v7.4-rc6&tab=nodemap&draft=draft_10f64f807a24"),
    { draftId: "draft_10f64f807a24", canvasId: "", version: "v7.4-rc6", repo: "" },
  );
  assert.deepEqual(
    parseNodemapLink("http://localhost:8000/?repo=linux-next#v=v6.12&tab=nodemap&canvas=vm_init"),
    { draftId: "", canvasId: "vm_init", version: "v6.12", repo: "linux-next" },
  );
  assert.deepEqual(
    parseNodemapLink("/#v=v7.4-rc6&tab=nodemap&draft=draft_10f64f807a24"),
    { draftId: "draft_10f64f807a24", canvasId: "", version: "v7.4-rc6", repo: "" },
  );
  assert.deepEqual(
    parseNodemapLink("#repo=stable&v=v6.6&tab=nodemap&canvas=sched_map"),
    { draftId: "", canvasId: "sched_map", version: "v6.6", repo: "stable" },
  );
  assert.deepEqual(
    parseNodemapLink("v=v7.4-rc6&tab=nodemap&draft=draft_abc123&repo=my_repo"),
    { draftId: "draft_abc123", canvasId: "", version: "v7.4-rc6", repo: "my_repo" },
  );
  assert.deepEqual(
    parseNodemapLink("draft=draft_only_1"),
    { draftId: "draft_only_1", canvasId: "", version: "", repo: "" },
  );
  assert.deepEqual(
    parseNodemapLink("\n  <\"/#v=v7.4-rc6&tab=nodemap&draft=draft_10f64f807a24\">\n"),
    { draftId: "draft_10f64f807a24", canvasId: "", version: "v7.4-rc6", repo: "" },
  );
  assert.deepEqual(
    parseNodemapLink("  'https://host/#v=v6.8&repo=linux&tab=nodemap&canvas=mm_walk&tour=t1'  "),
    { draftId: "", canvasId: "mm_walk", version: "v6.8", repo: "linux", tourId: "t1" },
  );

  // Non-links, JSON payloads, and non-NodeMap routes must return null
  assert.equal(parseNodemapLink(""), null);
  assert.equal(parseNodemapLink("   \n\t "), null);
  assert.equal(parseNodemapLink('{"schema":"kip-nodemap-canvas","version":1,"nodes":[]}'), null);
  assert.equal(parseNodemapLink('"<{"draft":"x"}>"'), null);
  assert.equal(parseNodemapLink("[1, 2, 3]"), null);
  assert.equal(parseNodemapLink("#v=v7.4-rc6&tab=nodemap"), null);
  assert.equal(parseNodemapLink("#v=v3.0&tab=code&file=kernel/sched.c&draft=ignored"), null);
  assert.equal(parseNodemapLink("not a link at all"), null);
  assert.equal(parseNodemapLink("https://kernel.example.org/about"), null);
});

test("opening NodeMap draft URL with no open tabs adds and activates tab in Default Session and hydrates without IDB race", async () => {
  resetWorkspace();
  const hist = setupHistoryAndLocation("#v=v7.4-rc6&tab=nodemap&draft=draft_10f64f807a24");
  const origError = toast.error;
  const errors = [];
  toast.error = (m) => errors.push(m);

  try {
    const defSess = sessionManager.createSession({
      name: "Default Session",
      version: "v3.0",
      repo: "",
      panes: [{ id: "pane-1", activeTabId: null, tabs: [] }],
      pin: true,
    });
    const otherSess = sessionManager.createSession({
      name: "Other Session",
      version: "v6.1",
      repo: "",
      panes: [{ id: "pane-1", activeTabId: null, tabs: [] }],
      pin: false,
    });
    // Start in Other Session with 0 open tabs: link with 0 open tabs must target Default Session
    state.adoptSession(otherSess);
    assert.equal(state.panes[0].tabs.length, 0);

    let promptCalled = false;
    urlSync.setNodemapSessionPromptHandler(() => {
      promptCalled = true;
      return otherSess.id;
    });

    urlSync.init();
    assert.equal(promptCalled, false, "must not prompt when no tabs are open");
    assert.equal(state.currentSessionId, defSess.id, "focus switches to Default Session");

    const active = state.getActiveTab();
    assert.ok(active, "new NodeMap tab created and activated");
    assert.equal(active.type, "nodemap");
    assert.equal(active.version, "v7.4-rc6");
    assert.equal(active.draftId, "draft_10f64f807a24");

    // Mount controller with a slow IndexedDB record that tries to race the draft fetch
    const ctrl = makeController(active);
    let resolveIdb;
    const staleIdbCanvas = sampleCanvasDoc("Stale IDB");
    ctrl.userDb = {
      userGet: () => new Promise((r) => { resolveIdb = r; }),
      userPut: async () => ({ ok: true }),
    };
    const draftCalls = [];
    ctrl.api = {
      getNodemapDraft: async (id) => {
        draftCalls.push(id);
        return {
          draft_id: id,
          name: "Draft Architecture",
          version: "v7.4-rc6",
          repo: "",
          canvas: sampleCanvasDoc("Draft Node Content"),
          warnings: [],
        };
      },
    };
    const titleEl = { textContent: "" };
    const descEl = { textContent: "" };
    const errEl = { textContent: "", hidden: true };
    ctrl.hintEl = {
      hidden: false,
      querySelector: (s) => (s === ".nm-empty-title" ? titleEl : s === ".nm-empty-desc" ? descEl : s === ".nm-load-error" ? errEl : null),
    };
    ctrl.rootEl = { querySelector: () => null, classList: { toggle() {}, add() {}, remove() {} } };

    // Simulate first mount (as TabsComponent does)
    ctrl._seededAtMount = Boolean(Array.isArray(active.initialNodes) || active.initialCanvas || active.canvasId || active.draftId);
    assert.equal(ctrl._seededAtMount, true, "draftId must mark controller seeded at mount so IDB does not race");
    ctrl.consumeIncoming(active);

    // Even if IDB resolves before or after, it was never invoked and cannot overwrite
    if (resolveIdb) resolveIdb({ value: { canvas: staleIdbCanvas } });
    await tick(10);

    assert.deepEqual(draftCalls, ["draft_10f64f807a24"]);
    assert.equal(ctrl.canvas.nodes.length, 1);
    assert.equal(ctrl.canvas.nodes[0].data.text, "Draft Node Content");
    assert.equal(active.title, "Draft Architecture");
    assert.equal(active.draftId, undefined, "one-shot draftId cleared after hydration");
    assert.ok(!globalThis.location.hash.includes("draft="), "normalized URL drops draft= after load");
    assert.equal(errors.length, 0);

    // Subsequent refresh against normalized hash keeps the tab without re-prompting or wiping
    urlSync.applyHash(globalThis.location.hash.slice(1));
    assert.equal(state.panes[0].tabs.length, 1);
    assert.equal(state.getActiveTab().id, active.id);
    ctrl.dispose();
  } finally {
    toast.error = origError;
    hist.restore();
    resetWorkspace();
  }
});

test("hashchange to NodeMap URL with existing open tabs prompts for session; confirm adds tab without overwriting, cancel leaves intact", async () => {
  resetWorkspace();
  const hist = setupHistoryAndLocation("#v=v3.0&tab=code&file=kernel%2Fsched.c");

  try {
    const defSess = sessionManager.createSession({
      name: "Default Session",
      version: "v3.0",
      repo: "",
      panes: [{
        id: "pane-1",
        activeTabId: "tab-def-1",
        tabs: [{ id: "tab-def-1", type: "code", title: "sched.c", version: "v3.0", path: "kernel/sched.c" }],
      }],
      pin: true,
    });
    const workSess = sessionManager.createSession({
      name: "Work Session",
      version: "v6.6",
      repo: "linux",
      panes: [{
        id: "pane-1",
        activeTabId: "tab-work-1",
        tabs: [{ id: "tab-work-1", type: "explorer", title: "Explorer", version: "v6.6", repo: "linux", path: "mm" }],
      }],
      pin: false,
    });
    state.adoptSession(defSess);
    urlSync.init();

    // 1. Cancel path: leaves current session, tabs, and hash intact
    let promptPayload = null;
    urlSync.setNodemapSessionPromptHandler(async (info) => {
      promptPayload = info;
      return null;
    });
    globalThis.location.hash = "#repo=linux&v=v7.4-rc6&tab=nodemap&draft=draft_canceled";
    window.dispatchEvent(new Event("hashchange"));
    await tick(10);

    assert.ok(promptPayload, "prompt shown when at least one tab is open");
    assert.equal(promptPayload.defaultSessionId, defSess.id);
    assert.equal(promptPayload.sessions.length, 2);
    assert.equal(state.currentSessionId, defSess.id);
    assert.deepEqual(state.panes[0].tabs.map((t) => t.id), ["tab-def-1"]);
    assert.ok(globalThis.location.hash.includes("tab=code"), "hash restored on cancel");

    // 2. Confirm path: choose Work Session -> switches to Work Session, adds new NodeMap tab without overwriting Explorer
    urlSync.setNodemapSessionPromptHandler(async () => workSess.id);
    globalThis.location.hash = "#repo=linux&v=v7.4-rc6&tab=nodemap&draft=draft_target_99";
    window.dispatchEvent(new Event("hashchange"));
    await tick(10);

    assert.equal(state.currentSessionId, workSess.id, "switches focus to chosen session");
    assert.deepEqual(
      state.panes[0].tabs.map((t) => t.type),
      ["explorer", "nodemap"],
      "existing tabs in target session are preserved",
    );
    const nmTab = state.getActiveTab();
    assert.equal(nmTab.type, "nodemap");
    assert.equal(nmTab.version, "v7.4-rc6");
    assert.equal(nmTab.repo, "linux");
    assert.equal(nmTab.draftId, "draft_target_99");
    assert.ok(globalThis.location.hash.includes("draft=draft_target_99"));

    // Verify Default Session's tabs were also untouched
    const reloadedDef = sessionManager.readSession(defSess.id);
    assert.deepEqual(reloadedDef.panes[0].tabs.map((t) => t.id), ["tab-def-1"]);

    // 3. Even if active session already has a NodeMap tab, opening another NodeMap link prompts and creates a NEW tab
    urlSync.setNodemapSessionPromptHandler(async () => workSess.id);
    globalThis.location.hash = "#repo=linux&v=v7.4-rc6&tab=nodemap&canvas=srv_canvas_2";
    window.dispatchEvent(new Event("hashchange"));
    await tick(10);
    assert.equal(state.panes[0].tabs.length, 3);
    assert.equal(state.getActiveTab().canvasId, "srv_canvas_2");
    assert.equal(state.panes[0].tabs[1].draftId, "draft_target_99", "prior NodeMap tab was not overwritten");
  } finally {
    hist.restore();
    resetWorkspace();
  }
});

test("promptNodemapSessionTarget renders all sessions, marks Default and Current badges, and handles Cancel/Select", async () => {
  resetWorkspace();
  const createdModals = [];
  const fakeOpenModal = ({ title, subtitle, onClose }) => {
    const closeBtn = { textContent: "Close", onclick: null };
    const cards = [];
    const openBtns = [];
    const modal = {
      closed: false,
      body: {
        _innerHTML: "",
        set innerHTML(html) {
          this._innerHTML = html;
        },
        get innerHTML() { return this._innerHTML; },
        querySelectorAll: (sel) => {
          if (sel === "[data-choose-session]") return openBtns;
          if (sel === ".session-card") return cards;
          return [];
        },
      },
      footer: {
        querySelector: (sel) => (sel === ".ki-modal-close" ? closeBtn : null),
      },
      close() {
        if (this.closed) return;
        this.closed = true;
        onClose?.();
      },
      _title: title,
      _subtitle: subtitle,
      _closeBtn: closeBtn,
      _cards: cards,
      _openBtns: openBtns,
    };
    // Pre-populate interactive stubs after innerHTML is written via microtask-free proxy helper
    Object.defineProperty(modal.body, "innerHTML", {
      set(html) {
        this._innerHTML = html;
        const ids = [...html.matchAll(/data-choose-session="([^"]+)"/g)].map((m) => m[1]);
        openBtns.length = 0;
        cards.length = 0;
        for (const id of ids) {
          openBtns.push({ dataset: { chooseSession: id }, onclick: null });
          cards.push({ dataset: { sessionId: id }, onclick: null });
        }
      },
      get() { return this._innerHTML; },
    });
    createdModals.push(modal);
    return modal;
  };

  const sessions = [
    { id: "s-def", name: "Default Session", version: "v3.0", repo: "", tabCount: 1, updatedAt: Date.now() },
    { id: "s-two", name: "Kernel Debug", version: "v6.8", repo: "linux", tabCount: 3, updatedAt: Date.now() },
  ];

  // Cancel resolves null
  const pCancel = promptNodemapSessionTarget({
    sessions,
    defaultSessionId: "s-def",
    activeSessionId: "s-two",
    link: { draftId: "draft_abc", canvasId: "", version: "v7.4-rc6", repo: "" },
    openModalFn: fakeOpenModal,
  });
  const m1 = createdModals[0];
  assert.equal(m1._closeBtn.textContent, "Cancel");
  assert.match(m1.body.innerHTML, /Default Session/);
  assert.match(m1.body.innerHTML, /Kernel Debug/);
  assert.match(m1.body.innerHTML, />Default</);
  assert.match(m1.body.innerHTML, />Current</);
  m1.close();
  assert.equal(await pCancel, null);

  // Clicking Open here resolves chosen session id
  const pSelect = promptNodemapSessionTarget({
    sessions,
    defaultSessionId: "s-def",
    activeSessionId: "s-two",
    link: { draftId: "draft_abc", canvasId: "", version: "v7.4-rc6", repo: "" },
    openModalFn: fakeOpenModal,
  });
  const m2 = createdModals[1];
  m2._openBtns[0].onclick({ stopPropagation() {} });
  assert.equal(await pSelect, "s-def");
  assert.equal(m2.closed, true);
});

test("Paste JSON recognizes NodeMap links, fetches and loads automatically, and reports 404/JSON errors cleanly", async () => {
  resetWorkspace();
  const origError = toast.error;
  const origSuccess = toast.success;
  const errors = [];
  const successes = [];
  toast.error = (m) => errors.push(m);
  toast.success = (m) => successes.push(m);

  try {
    const ctrl = makeController({ id: "paste-link-1", type: "nodemap", version: "v3.0", repo: "linux" });
    const draftPayload = sampleCanvasDoc("Pasted Draft Node");
    const calls = [];
    const clientFor = (repo) => ({
      getNodemapDraft: async (id) => {
        calls.push(["draft", repo, id]);
        if (id === "draft_missing") throw new Error("NodeMap draft 'draft_missing' not found or expired.");
        return { draft_id: id, name: "Fetched Draft", canvas: draftPayload, warnings: [] };
      },
      getNodemapCanvas: async (id) => {
        calls.push(["canvas", repo, id]);
        return { id, name: "Fetched Canvas", canvas: sampleCanvasDoc("Pasted Server Node"), warnings: [] };
      },
    });
    ctrl.api = {
      ...clientFor("linux"),
      forRepo: (r) => clientFor(r || "linux"),
    };

    // Fake modal supporting errorEl (.nm-import-error)
    const makeRichModal = () => {
      const textarea = { value: "", listeners: {}, focus() {}, addEventListener(t, fn) { this.listeners[t] = fn; } };
      const errorEl = { textContent: "", hidden: true };
      const form = {
        listeners: {},
        querySelector: (s) => (s.includes("textarea") ? textarea : s.includes("nm-import-error") ? errorEl : null),
        addEventListener(t, fn) { this.listeners[t] = fn; },
      };
      const importBtn = { disabled: false, onclick: null };
      return {
        closed: false,
        body: { isConnected: true, innerHTML: "", querySelector: (s) => (s === "form" ? form : null) },
        footer: { querySelector: (s) => (s.includes("import") ? importBtn : null) },
        close() { this.closed = true; this.body.isConnected = false; },
        _textarea: textarea,
        _errorEl: errorEl,
        _importBtn: importBtn,
      };
    };
    let lastModal = null;
    ctrl.openModalFn = () => { lastModal = makeRichModal(); return lastModal; };

    // 1. Valid NodeMap draft link with repo= and whitespace bypasses JSON.parse, fetches, loads, and closes modal
    const modal1 = openClipboardImportModal(ctrl);
    modal1._textarea.value = "  https://kernel.local/#repo=linux-next&v=v7.4-rc6&tab=nodemap&draft=draft_10f64f807a24  \n";
    await modal1._importBtn.onclick();
    assert.equal(modal1.closed, true);
    assert.deepEqual(calls.at(-1), ["draft", "linux-next", "draft_10f64f807a24"]);
    assert.equal(ctrl.canvas.nodes.length, 1);
    assert.equal(ctrl.canvas.nodes[0].data.text, "Pasted Draft Node");
    assert.equal(errors.length, 0);
    assert.match(successes.at(-1), /^Imported 1 nodes/);

    // 2. 404/expired draft link keeps modal open, shows fetch error (not JSON parse error), and keeps existing canvas intact
    const modal2 = openClipboardImportModal(ctrl);
    modal2._textarea.value = "/#v=v7.4-rc6&tab=nodemap&draft=draft_missing";
    await modal2._importBtn.onclick();
    assert.equal(modal2.closed, false, "modal must stay open on fetch failure");
    assert.equal(modal2._errorEl.hidden, false);
    assert.match(modal2._errorEl.textContent, /Failed to load draft "draft_missing".*not found or expired/);
    assert.doesNotMatch(modal2._errorEl.textContent, /JSON|Unexpected token/i);
    assert.equal(ctrl.canvas.nodes[0].data.text, "Pasted Draft Node", "existing canvas preserved");

    // 3. Garbage non-link text still produces JSON parse error
    modal2._textarea.value = "not valid json or link";
    await modal2._importBtn.onclick();
    assert.equal(modal2.closed, false);
    assert.equal(modal2._errorEl.hidden, false);
    assert.match(modal2._errorEl.textContent, /^Import failed:/);

    // 4. Valid JSON paste still imports identically and closes modal
    const directOk = await importCanvasText(ctrl, JSON.stringify(sampleCanvasDoc("Direct JSON")), { source: "clipboard" });
    assert.equal(directOk, true);
    assert.equal(ctrl.canvas.nodes[0].data.text, "Direct JSON");

    // 5. Server canvas link via Paste JSON also works
    const modal3 = openClipboardImportModal(ctrl);
    modal3._textarea.value = "#v=v6.6&tab=nodemap&canvas=srv_map";
    await modal3._importBtn.onclick();
    assert.equal(modal3.closed, true);
    assert.deepEqual(calls.at(-1), ["canvas", "linux", "srv_map"]);
    assert.equal(ctrl.canvas.nodes[0].data.text, "Pasted Server Node");

    ctrl.dispose();
  } finally {
    toast.error = origError;
    toast.success = origSuccess;
    resetWorkspace();
  }
});

test("failed remote draft URL hydration shows inline canvas error and toast instead of silent empty canvas", async () => {
  resetWorkspace();
  const origError = toast.error;
  const errors = [];
  toast.error = (m) => errors.push(m);

  try {
    const tab = { id: "err-tab-1", type: "nodemap", version: "v7.4-rc6", repo: "", draftId: "draft_gone" };
    const ctrl = makeController(tab);
    const titleEl = { textContent: "" };
    const descEl = { textContent: "" };
    const errEl = { textContent: "", hidden: true };
    ctrl.hintEl = {
      hidden: false,
      querySelector: (s) => (s === ".nm-empty-title" ? titleEl : s === ".nm-empty-desc" ? descEl : s === ".nm-load-error" ? errEl : null),
    };
    ctrl.api = {
      getNodemapDraft: async () => { throw new Error("NodeMap draft 'draft_gone' not found or expired."); },
    };

    const ok = await ctrl.loadDraftCanvas("draft_gone");
    assert.equal(ok, false);
    assert.equal(ctrl.hintEl.hidden, false);
    assert.equal(titleEl.textContent, "Could not load NodeMap");
    assert.equal(errEl.hidden, false);
    assert.match(errEl.textContent, /draft_gone.*not found or expired/);
    assert.equal(tab.draftId, "", "expired draftId cleared so reload will not re-prompt");
    assert.match(errors.at(-1), /Failed to load draft "draft_gone"/);
    ctrl.dispose();
  } finally {
    toast.error = origError;
    resetWorkspace();
  }
});
