/**
 * challenge_recovery.test.mjs - Recovery from Anubis challenge pages answering `/webapi/` requests
 * (webapp/API_FRONTEND.md §5.1.1): detection, one coalesced reload, pre-reload flushes, iframe delegation,
 * the sessionStorage loop guard, and the api.js transports (_fetchJson, heartbeat, getSync).
 */
import "./helpers/dom_shim.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";

// Module singletons start timers: they must not keep the test process alive (sleep() keeps a real one)
const realSetTimeout = globalThis.setTimeout;
const realSetInterval = globalThis.setInterval;
globalThis.setInterval = (...args) => {
  const t = realSetInterval(...args);
  t?.unref?.();
  return t;
};
globalThis.setTimeout = (...args) => {
  const t = realSetTimeout(...args);
  t?.unref?.();
  return t;
};
const sleep = (ms = 20) => new Promise((resolve) => realSetTimeout(resolve, ms));

const {
  ChallengeRecovery, ChallengeBlockedError, RELOAD_GUARD_KEY, MAX_RELOADS, RELOAD_WINDOW_MS,
  isChallengeResponse, isJsonWebapiUrl, challengeKind,
} = await import("../js/utils/challenge_recovery.js");

const ANUBIS_PAGE = `<!doctype html><html><head><title>Making sure you're not a bot!</title>
<script id="anubis_challenge" type="application/json">{}</script>
<script src="/.within.website/x/cmd/anubis/static/js/main.mjs"></script></head><body></body></html>`;
const GENERIC_PAGE = "<!DOCTYPE html><html><body>Checking your browser</body></html>";

/** A fetch Response stand-in. */
function reply({ status = 200, type = "application/json", body = "{}", headers = {} } = {}) {
  const all = { ...(type ? { "content-type": type } : {}), ...Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v])) };
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: (name) => all[String(name).toLowerCase()] ?? null },
    json: async () => JSON.parse(body),
    text: async () => body,
  };
}

function memoryStorage() {
  const store = new Map();
  return {
    store,
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

/** A recovery on a fake window: counts reloads, notifications and dropped caches. */
function harness({ top = "self", storage = memoryStorage(), now = () => 1_000_000, cacheKeys = ["kip-shell", "kip-assets", "kip-api"] } = {}) {
  const log = { reloads: 0, topReloads: 0, notes: [], deleted: [] };
  const win = { location: { reload: () => { log.reloads += 1; } } };
  let topWin = win;
  if (top === "other") topWin = { location: { reload: () => { log.topReloads += 1; } } };
  const env = {
    window: win,
    get top() {
      if (top === "cross-origin") return { get location() { throw new Error("SecurityError"); }, get KIP_CHALLENGE_RECOVERY() { throw new Error("SecurityError"); } };
      return topWin;
    },
    storage,
    caches: { keys: async () => cacheKeys, delete: async (k) => { log.deleted.push(k); return true; } },
    now,
    notify: (msg) => log.notes.push(msg),
    flushTimeoutMs: 30,
  };
  const recovery = new ChallengeRecovery(env);
  return { recovery, log, env, win, topWin, storage };
}

/** Whether a promise is still pending after the microtask queue drained. */
async function pending(promise) {
  const marker = Symbol("pending");
  const result = await Promise.race([promise.then(() => "resolved", () => "rejected"), sleep(5).then(() => marker)]);
  return result === marker;
}

// --- detection ---------------------------------------------------------------------------------------

test("an Anubis challenge page is detected on 200 and 403 answers", () => {
  for (const status of [200, 403]) {
    const r = reply({ status, type: "text/html; charset=utf-8", body: ANUBIS_PAGE });
    assert.equal(isChallengeResponse(r, "/webapi/versions"), true, `status ${status}`);
  }
  assert.equal(challengeKind(ANUBIS_PAGE), "anubis");
});

test("any unexpected HTML answer to a JSON /webapi/ request counts as a challenge", () => {
  for (const status of [200, 403, 503]) {
    assert.equal(isChallengeResponse(reply({ status, type: "text/html", body: GENERIC_PAGE }), "/webapi/files/v3.0/"), true);
  }
  assert.equal(challengeKind(GENERIC_PAGE), "html");
  // No content type: an error body that is an HTML document gives it away
  assert.equal(isChallengeResponse(reply({ status: 403, type: null }), "/webapi/sync", GENERIC_PAGE), true);
  assert.equal(isChallengeResponse(reply({ status: 403, type: "application/xhtml+xml" }), "http://localhost/webapi/sync"), true);
});

test("JSON answers, JSON API errors, offline-cache replies and non-JSON endpoints are left alone", () => {
  assert.equal(isChallengeResponse(reply(), "/webapi/versions"), false);
  assert.equal(isChallengeResponse(reply({ status: 404, body: '{"detail":"Not found"}' }), "/webapi/x", '{"detail":"Not found"}'), false);
  assert.equal(isChallengeResponse(reply({ status: 500, type: "text/plain" }), "/webapi/x", "Internal Server Error"), false);
  // Existing mocks: no headers at all
  assert.equal(isChallengeResponse({ status: 200, ok: true, headers: { get: () => null } }, "/webapi/x"), false);
  assert.equal(isChallengeResponse(reply({ type: "text/html", headers: { "X-KIP-Offline": "1" } }), "/webapi/x"), false);
  assert.equal(isChallengeResponse(reply({ type: "text/html" }), "/"), false);
  assert.equal(isChallengeResponse(reply({ type: "text/html" }), "/webapi/fs/raw/v3.0?path=a.svg"), false);
  assert.equal(isJsonWebapiUrl("/webapi/fs/raw/v3.0"), false);
  assert.equal(isJsonWebapiUrl("/webapi/fs/v3.0"), true);
});

// --- recovery --------------------------------------------------------------------------------------

test("concurrent challenge hits coalesce into one reload and never settle", async () => {
  const { recovery, log } = harness();
  const hits = [1, 2, 3].map(() => recovery.recover(reply({ status: 403, type: "text/html", body: ANUBIS_PAGE }), "/webapi/a"));
  await sleep();
  assert.equal(log.reloads, 1);
  for (const p of hits) assert.equal(await pending(p), true);
  // Only the app shell cache is dropped: the reload then reaches the proxy
  assert.deepEqual(log.deleted, ["kip-shell"]);
  assert.equal(log.notes.length, 0);
});

test("pending saves are flushed before the reload, and a stuck flush does not block it", async () => {
  const { recovery, log } = harness();
  const order = [];
  recovery.registerFlush(() => order.push(`sync@${log.reloads}`));
  recovery.registerFlush(async () => { await sleep(5); order.push(`async@${log.reloads}`); });
  recovery.registerFlush(() => new Promise(() => {}));
  recovery.registerFlush(() => { throw new Error("broken hook"); });
  const off = recovery.registerFlush(() => order.push("removed"));
  off();
  recovery.recover(null, "/webapi/a");
  await sleep(80);
  assert.deepEqual(order, ["sync@0", "async@0"]);
  assert.equal(log.reloads, 1);
});

test("an embed shell in a same-origin iframe hands the hit to the top window's recovery", async () => {
  const { recovery, log, topWin } = harness({ top: "other" });
  const calls = [];
  topWin.KIP_CHALLENGE_RECOVERY = { recover: (r, url) => { calls.push(url); return new Promise(() => {}); } };
  const hit = recovery.recover(null, "/webapi/a");
  await sleep();
  assert.deepEqual(calls, ["/webapi/a"]);
  assert.equal(log.reloads + log.topReloads, 0);
  assert.equal(await pending(hit), true);
});

test("a same-origin top window without a recovery is reloaded through window.top.location", async () => {
  const { recovery, log } = harness({ top: "other" });
  recovery.recover(null, "/webapi/a");
  await sleep();
  assert.equal(log.topReloads, 1);
  assert.equal(log.reloads, 0);
});

test("an unreachable (cross-origin) top window falls back to reloading this frame", async () => {
  const { recovery, log } = harness({ top: "cross-origin" });
  recovery.recover(null, "/webapi/a");
  await sleep();
  assert.equal(log.reloads, 1);
});

// --- loop guard --------------------------------------------------------------------------------------

test("past MAX_RELOADS challenge reloads within the window, nothing reloads and the user is told", async () => {
  const storage = memoryStorage();
  let clock = 5_000_000;
  const now = () => clock;
  let reloads = 0;
  // Each page load is a new recovery over the same sessionStorage
  for (let i = 0; i < MAX_RELOADS; i += 1) {
    const { recovery, log } = harness({ storage, now });
    recovery.recover(null, "/webapi/a");
    await sleep();
    reloads += log.reloads;
    clock += 1000;
  }
  assert.equal(reloads, MAX_RELOADS);
  const { recovery, log } = harness({ storage, now });
  await assert.rejects(recovery.recover(null, "/webapi/a"), (err) => err instanceof ChallengeBlockedError && err.challenge === true);
  await assert.rejects(recovery.recover(null, "/webapi/b"), ChallengeBlockedError);
  assert.equal(log.reloads, 0);
  assert.equal(log.notes.length, 1, "one message, not one per request");
  assert.match(log.notes[0], /cookies/);
  // Once the window has passed, reloading is allowed again
  clock += RELOAD_WINDOW_MS;
  const later = harness({ storage, now });
  later.recovery.recover(null, "/webapi/a");
  await sleep();
  assert.equal(later.log.reloads, 1);
});

test("a normal /webapi/ answer resets the loop guard", async () => {
  const storage = memoryStorage();
  storage.setItem(RELOAD_GUARD_KEY, JSON.stringify(Array(MAX_RELOADS).fill(1_000_000)));
  const { recovery, log } = harness({ storage });
  recovery.noteSuccess();
  assert.equal(storage.getItem(RELOAD_GUARD_KEY), null);
  recovery.recover(null, "/webapi/a");
  await sleep();
  assert.equal(log.reloads, 1);
});

test("without sessionStorage the guard cannot hold, so it never reloads", async () => {
  const broken = { getItem() { throw new Error("denied"); }, setItem() { throw new Error("denied"); }, removeItem() {} };
  const { recovery, log } = harness({ storage: broken });
  await assert.rejects(recovery.recover(null, "/webapi/a"), ChallengeBlockedError);
  assert.equal(log.reloads, 0);
  assert.equal(log.notes.length, 1);
});

// --- api.js transports (the shared singleton) --------------------------------------------------------

let reloads = 0;
globalThis.location.reload = () => { reloads += 1; };
const consoleErrors = [];
const realConsoleError = console.error;
console.error = (...args) => { consoleErrors.push(args.join(" ")); };
let route = () => reply();
globalThis.fetch = async (url) => route(String(url));
const { api } = await import("../js/api.js");
const { challengeRecovery } = await import("../js/utils/challenge_recovery.js");

test("api.js: JSON answers and JSON API errors pass through and reset the guard", async () => {
  globalThis.sessionStorage.setItem(RELOAD_GUARD_KEY, "[1]");
  route = () => reply({ body: '{"ok":true}' });
  assert.deepEqual(await api.request("/webapi/ok"), { ok: true });
  assert.equal(globalThis.sessionStorage.getItem(RELOAD_GUARD_KEY), null);
  route = () => reply({ status: 404, body: '{"detail":"No such file"}' });
  await assert.rejects(api.request("/webapi/missing"), (err) => err.status === 404 && err.message === "No such file");
  assert.equal(reloads, 0);
});

test("api.js: concurrent challenged requests (200 and 403, request/requestJob/getSync/heartbeat) reload the tab once", async () => {
  consoleErrors.length = 0;
  const flushed = [];
  const off = challengeRecovery.registerFlush(() => flushed.push("state"));
  route = (url) => (url.includes("forbidden")
    ? reply({ status: 403, type: "text/html", body: ANUBIS_PAGE })
    : reply({ status: 200, type: "text/html; charset=utf-8", body: GENERIC_PAGE }));
  const calls = [
    api.request("/webapi/a"),
    api.request("/webapi/forbidden"),
    api.requestJob("/webapi/job"),
    api.getSync(),
    api.pingServer(),
  ];
  await sleep(50);
  off();
  assert.equal(reloads, 1);
  assert.deepEqual(flushed, ["state"]);
  for (const p of calls) assert.equal(await pending(p), true, "no caller parses the page or reports an error");
  assert.deepEqual(consoleErrors, [], "no API error is logged for a challenge page");
  console.error = realConsoleError;
});

// --- sw.js: challenge pages are never cached ------------------------------------------------------

const { readFile } = await import("node:fs/promises");
const vm = await import("node:vm");

/** sw.js in a sandbox: dispatch(url, {mode}) answers like the worker, `stored` lists cache writes. */
async function serviceWorker(network) {
  const handlers = {};
  const stores = new Map();
  const stored = [];
  const cacheOf = (name) => {
    if (!stores.has(name)) stores.set(name, new Map());
    const m = stores.get(name);
    return {
      match: async (key) => m.get(String(key?.url ?? key)) || undefined,
      put: async (key, res) => { m.set(String(key?.url ?? key), res); stored.push(`${name} ${String(key?.url ?? key)}`); },
      keys: async () => [...m.keys()].map((url) => ({ url })),
      delete: async (key) => m.delete(String(key?.url ?? key)),
    };
  };
  const context = {
    self: { addEventListener: (type, fn) => { handlers[type] = fn; }, location: { origin: "http://localhost" }, skipWaiting() {}, clients: { claim() {} } },
    caches: { open: async (name) => cacheOf(name), keys: async () => [...stores.keys()], delete: async (n) => stores.delete(n) },
    fetch: async (request) => network(new URL(request.url).pathname),
    URL, Response, Headers, Promise, JSON,
  };
  vm.runInNewContext(await readFile(new URL("../sw.js", import.meta.url), "utf8"), context);
  const dispatch = async (path, { mode = "cors" } = {}) => {
    let answer = null;
    handlers.fetch({ request: { method: "GET", mode, url: `http://localhost${path}`, headers: new Headers() }, respondWith: (p) => { answer = p; } });
    const res = await answer;
    await sleep(10);
    return res;
  };
  return { dispatch, stored };
}

const page = (body, type = "text/html; charset=utf-8") => new Response(body, { status: 200, headers: { "Content-Type": type } });

test("sw.js: an Anubis page answering the shell navigation is passed through, the real shell is kept", async () => {
  let body = ANUBIS_PAGE;
  const sw = await serviceWorker(() => page(body));
  const first = await sw.dispatch("/", { mode: "navigate" });
  assert.match(await first.text(), /anubis/);
  assert.deepEqual(sw.stored, []);
  body = '<!doctype html><html><head><script src="/boot.js"></script></head></html>';
  await sw.dispatch("/", { mode: "navigate" });
  assert.deepEqual(sw.stored, ["kip-shell /"]);
});

test("sw.js: HTML answering an API or asset request is never cached; JSON and JS are", async () => {
  const sw = await serviceWorker((path) => (path.includes("good")
    ? page(path.endsWith(".js") ? "export {};" : "{}", path.endsWith(".js") ? "text/javascript" : "application/json")
    : page(GENERIC_PAGE)));
  await sw.dispatch("/webapi/bad");
  await sw.dispatch("/b/1/js/bad.js");
  assert.deepEqual(sw.stored, []);
  await sw.dispatch("/webapi/good");
  await sw.dispatch("/b/1/js/good.js");
  assert.equal(sw.stored.length, 2);
});
