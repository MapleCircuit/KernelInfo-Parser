/**
 * reachability_probe.test.mjs - Reachability gate via GET /webapi/sync, coalescing, post-success cooldown,
 * non-recursive sync probe handling, and structured console.error logging in webapp/frontend/js/api.js.
 */
import "./helpers/dom_shim.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";

// Module singletons start timers: keep them from holding the test process open
const realSetTimeout = globalThis.setTimeout;
const realSetInterval = globalThis.setInterval;
globalThis.setInterval = (...args) => {
  const t = realSetInterval(...args);
  t?.unref?.();
  return t;
};
globalThis.setTimeout = (fn, ms, ...args) => {
  const t = realSetTimeout(fn, ms, ...args);
  if ((Number(ms) || 0) >= 1000) t?.unref?.();
  return t;
};
const sleep = (ms = 20) => new Promise((resolve) => realSetTimeout(resolve, ms));

const consoleErrors = [];
const realConsoleError = console.error;
console.error = (...args) => {
  consoleErrors.push(args.map((a) => String(a)).join(" "));
};

const calls = [];
let handler = async () => jsonReply({ ok: true });
globalThis.fetch = async (url, opts = {}) => {
  const entry = { url: String(url), method: String(opts.method || "GET").toUpperCase(), opts };
  calls.push(entry);
  return handler(entry);
};

const statusEvents = [];
document.addEventListener("app:server-status", (e) => statusEvents.push(e.detail?.up));

const {
  api,
  API_LOG_PREFIX,
  PROBE_SUCCESS_COOLDOWN_MS,
  sanitizeLogUrl,
  isApiProbeEligibleUrl,
} = await import("../js/api.js");

function jsonReply(data, { status = 200, headers = {} } = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function textReply(body, { status = 200, type = "text/plain", headers = {} } = {}) {
  return new Response(body, {
    status,
    headers: { "Content-Type": type, ...headers },
  });
}

function resetState({ serverUp = true, onLine = true } = {}) {
  calls.length = 0;
  consoleErrors.length = 0;
  statusEvents.length = 0;
  api.serverUp = serverUp;
  api.isOnline = onLine;
  api._probeCooldownUntil = 0;
  api._pingInFlight = null;
  Object.defineProperty(globalThis.navigator, "onLine", { value: onLine, configurable: true });
  handler = async () => jsonReply({ ok: true });
}

const syncCalls = () => calls.filter((c) => c.url.includes("/webapi/sync"));
const endpointCalls = (part) => calls.filter((c) => c.url.includes(part));

test("URL eligibility excludes static/non-API paths and /webapi/sync itself", () => {
  assert.equal(isApiProbeEligibleUrl("/webapi/versions"), true);
  assert.equal(isApiProbeEligibleUrl("http://localhost/webapi/fs/v3.0?path=a.c"), true);
  assert.equal(isApiProbeEligibleUrl("/api/webapi/files", "/api"), true);
  assert.equal(isApiProbeEligibleUrl("/webapi/sync"), false);
  assert.equal(isApiProbeEligibleUrl("/webapi/sync?fresh=true"), false);
  assert.equal(isApiProbeEligibleUrl("/webapi/sync/extra"), false);
  assert.equal(isApiProbeEligibleUrl("/sw.js"), false);
  assert.equal(isApiProbeEligibleUrl("/b/abc123/js/app.js"), false);
  assert.equal(isApiProbeEligibleUrl("/static/app.json"), false);
  assert.equal(isApiProbeEligibleUrl("/"), false);
});

test("sanitizeLogUrl redacts sensitive query parameters and keeps safe ones", () => {
  const sanitized = sanitizeLogUrl("/webapi/commits/v3.0?q=sched&token=secret123&api_key=abc&auth=xyz&password=pw&page=2#frag");
  assert.match(sanitized, /q=sched/);
  assert.match(sanitized, /page=2/);
  assert.doesNotMatch(sanitized, /secret123/);
  assert.doesNotMatch(sanitized, /=abc/);
  assert.doesNotMatch(sanitized, /=xyz/);
  assert.doesNotMatch(sanitized, /=pw/);
  assert.doesNotMatch(sanitized, /#frag/);
  assert.match(sanitized, /token=%5BREDACTED%5D/);
  assert.match(sanitized, /api_key=%5BREDACTED%5D/);
});

test("single non-abort failures (network, timeout, JSON parse, 4xx, 5xx) probe sync, log, stay reachable on 200, and do not retry", async () => {
  const cases = [
    {
      name: "network error",
      url: "/webapi/test-net?token=topsecret",
      method: "POST",
      setup: (c) => {
        if (c.url.includes("/webapi/sync")) return jsonReply({ db: "a" });
        throw Object.assign(new TypeError("Failed to fetch"), { name: "TypeError" });
      },
      assertErr: (e) => e.name === "TypeError",
      assertLog: (log) => {
        assert.match(log, /POST \/webapi\/test-net/);
        assert.doesNotMatch(log, /topsecret/);
        assert.match(log, /TypeError: Failed to fetch/);
      },
    },
    {
      name: "timeout (short timer)",
      url: "/webapi/test-timeout",
      timeoutMs: 25,
      setup: (c) => {
        if (c.url.includes("/webapi/sync")) return jsonReply({ db: "a" });
        return new Promise((_resolve, reject) => {
          c.opts.signal?.addEventListener("abort", () => {
            reject(Object.assign(new Error("The operation was aborted"), { name: "AbortError" }));
          });
        });
      },
      assertErr: (e) => e.name === "AbortError",
      assertLog: (log) => {
        assert.match(log, /TimeoutError: Request timed out after 25ms/);
      },
    },
    {
      name: "timeout error object",
      url: "/webapi/test-timeout-err",
      setup: (c) => {
        if (c.url.includes("/webapi/sync")) return jsonReply({ db: "a" });
        throw Object.assign(new Error("Gateway timed out"), { name: "TimeoutError" });
      },
      assertErr: (e) => e.name === "TimeoutError",
      assertLog: (log) => {
        assert.match(log, /TimeoutError: Gateway timed out/);
      },
    },
    {
      name: "JSON parse error",
      url: "/webapi/test-json",
      setup: (c) => {
        if (c.url.includes("/webapi/sync")) return jsonReply({ db: "a" });
        return textReply("not-valid-json payload Bearer supersecret999", { status: 200, type: "application/json" });
      },
      assertErr: (e) => e.name === "SyntaxError",
      assertLog: (log) => {
        assert.match(log, /status=200/);
        assert.match(log, /SyntaxError:/);
        assert.match(log, /not-valid-json payload/);
        assert.doesNotMatch(log, /supersecret999/);
      },
    },
    {
      name: "HTTP 4xx",
      url: "/webapi/test-404",
      setup: (c) => {
        if (c.url.includes("/webapi/sync")) return jsonReply({ db: "a" });
        return jsonReply({ detail: "Missing item" }, { status: 404 });
      },
      assertErr: (e) => e.status === 404 && e.message === "Missing item",
      assertLog: (log) => {
        assert.match(log, /status=404/);
        assert.match(log, /Missing item/);
      },
    },
    {
      name: "HTTP 5xx",
      url: "/webapi/test-500",
      setup: (c) => {
        if (c.url.includes("/webapi/sync")) return jsonReply({ db: "a" });
        return textReply(`Server exploded Authorization: Bearer tok123, Cookie: sid=abc, detail=${"x".repeat(400)}`, { status: 500 });
      },
      assertErr: (e) => e.status === 500,
      assertLog: (log) => {
        assert.match(log, /status=500/);
        assert.match(log, /Server exploded/);
        assert.doesNotMatch(log, /tok123/);
        assert.doesNotMatch(log, /sid=abc/);
        assert.match(log, /…"/, "long response snippet is truncated");
      },
    },
  ];

  for (const tc of cases) {
    resetState({ serverUp: true });
    handler = async (c) => tc.setup(c);
    const opts = {};
    if (tc.method) opts.method = tc.method;
    if (tc.timeoutMs) opts.timeoutMs = tc.timeoutMs;
    await assert.rejects(api.request(tc.url, opts), tc.assertErr, tc.name);
    assert.equal(endpointCalls(tc.url.split("?")[0]).length, 1, `${tc.name}: must not auto-retry`);
    assert.equal(syncCalls().length, 1, `${tc.name}: must trigger one sync probe`);
    assert.equal(api.serverUp, true, `${tc.name}: server stays reachable when sync probe returns 200`);
    assert.deepEqual(statusEvents, [], `${tc.name}: no unreachable transition`);
    assert.equal(consoleErrors.length, 1, `${tc.name}: logs once`);
    assert.ok(consoleErrors[0].startsWith(API_LOG_PREFIX), `${tc.name}: uses prefix`);
    assert.match(consoleErrors[0], /probe=probe-started \(probe-succeeded\)/, `${tc.name}: logs probe outcome`);
    tc.assertLog(consoleErrors[0]);
  }
});

test("AbortError (caller signal, pre-aborted signal, bare AbortError) skips probe, state change, and logging", async () => {
  // 1. Caller aborts in-flight request while serverUp is true
  resetState({ serverUp: true });
  const ac = new AbortController();
  handler = async (c) => {
    setImmediate(() => ac.abort());
    return new Promise((_resolve, reject) => {
      c.opts.signal?.addEventListener("abort", () => {
        reject(Object.assign(new Error("Aborted"), { name: "AbortError" }));
      });
    });
  };
  await assert.rejects(api.request("/webapi/abort-1", { signal: ac.signal }), (e) => e.name === "AbortError");
  assert.equal(syncCalls().length, 0);
  assert.equal(api.serverUp, true);
  assert.deepEqual(consoleErrors, []);

  // 2. Pre-aborted signal while serverUp is false leaves it false
  resetState({ serverUp: false });
  const ac2 = new AbortController();
  ac2.abort();
  handler = async () => {
    throw Object.assign(new Error("Aborted"), { name: "AbortError" });
  };
  await assert.rejects(api.request("/webapi/abort-2", { signal: ac2.signal }), (e) => e.name === "AbortError");
  assert.equal(syncCalls().length, 0);
  assert.equal(api.serverUp, false);
  assert.deepEqual(consoleErrors, []);

  // 3. Bare AbortError without explicit signal
  resetState({ serverUp: true });
  handler = async () => {
    throw Object.assign(new Error("Aborted by user"), { name: "AbortError" });
  };
  await assert.rejects(api.request("/webapi/abort-3"), (e) => e.name === "AbortError");
  assert.equal(syncCalls().length, 0);
  assert.equal(api.serverUp, true);
  assert.deepEqual(consoleErrors, []);
});

test("failed sync probe (network, non-2xx, offline header) marks server unreachable, logs, and does not recurse", async () => {
  const probeFailures = [
    {
      name: "sync network error",
      syncReply: () => { throw new TypeError("Connection refused"); },
      match: /TypeError: Connection refused/,
    },
    {
      name: "sync HTTP 503",
      syncReply: () => textReply("Backend unavailable", { status: 503 }),
      match: /status=503.*Backend unavailable/,
    },
    {
      name: "sync X-KIP-Offline reply",
      syncReply: () => jsonReply({ error: "Offline" }, { status: 503, headers: { "X-KIP-Offline": "1" } }),
      match: /status=503.*OfflineFallback/,
    },
  ];

  for (const pf of probeFailures) {
    resetState({ serverUp: true });
    handler = async (c) => {
      if (c.url.includes("/webapi/sync")) return pf.syncReply();
      return jsonReply({ detail: "boom" }, { status: 500 });
    };
    await assert.rejects(api.request("/webapi/boom"), (e) => e.status === 500);
    assert.equal(syncCalls().length, 1, `${pf.name}: no recursion`);
    assert.equal(api.serverUp, false, `${pf.name}: marks unreachable`);
    assert.deepEqual(statusEvents, [false], `${pf.name}: emits unreachable event`);
    assert.ok(consoleErrors.some((l) => l.includes("probe=sync-probe-self (probe-failed)") && pf.match.test(l)), `${pf.name}: logs failed sync probe`);
    assert.ok(consoleErrors.some((l) => l.includes("/webapi/boom") && l.includes("probe=probe-started (probe-failed)")), `${pf.name}: logs failing API call`);
    assert.equal(api._probeCooldownUntil, 0, `${pf.name}: must not activate success cooldown`);
  }
});

test("concurrent non-abort failures coalesce into one in-flight sync probe", async () => {
  resetState({ serverUp: true });
  let releaseSync;
  const syncGate = new Promise((resolve) => { releaseSync = resolve; });
  handler = async (c) => {
    if (c.url.includes("/webapi/sync")) {
      await syncGate;
      return jsonReply({ db: "x" });
    }
    return jsonReply({ detail: "fail" }, { status: 502 });
  };

  const p1 = api.request("/webapi/c1");
  const p2 = api.forRepo("man-pages").request("/webapi/c2");
  const p3 = api.request("/webapi/c3");
  await sleep(15);
  assert.equal(syncCalls().length, 1, "parallel failures share one in-flight probe");
  assert.equal(api.serverUp, true, "server remains reachable while probe is in flight");
  releaseSync();
  const results = await Promise.allSettled([p1, p2, p3]);
  assert.ok(results.every((r) => r.status === "rejected" && r.reason.status === 502));
  assert.equal(syncCalls().length, 1);
  assert.equal(api.serverUp, true);
  assert.equal(consoleErrors.length, 3);
  assert.equal(consoleErrors.filter((l) => l.includes("probe=probe-started (probe-succeeded)")).length, 1);
  assert.equal(consoleErrors.filter((l) => l.includes("probe=coalesced (probe-succeeded)")).length, 2);
});

test("post-success cooldown suppresses redundant probes while logging and propagating errors", async () => {
  assert.ok(PROBE_SUCCESS_COOLDOWN_MS >= 2000 && PROBE_SUCCESS_COOLDOWN_MS <= 3500);
  resetState({ serverUp: true });
  handler = async (c) => {
    if (c.url.includes("/webapi/sync")) return jsonReply({ db: "ok" });
    return jsonReply({ detail: "bad" }, { status: 500 });
  };

  await assert.rejects(api.request("/webapi/first"), (e) => e.status === 500);
  assert.equal(syncCalls().length, 1);
  assert.ok(api._probeCooldownUntil > Date.now());

  // Second failure within cooldown skips probing
  await assert.rejects(api.request("/webapi/second"), (e) => e.status === 500);
  assert.equal(syncCalls().length, 1, "cooldown suppresses redundant sync probe");
  assert.equal(api.serverUp, true);
  assert.match(consoleErrors[1], /probe=cooldown-skipped/);

  // Expire cooldown: next failure probes again
  api._probeCooldownUntil = Date.now() - 1;
  await assert.rejects(api.request("/webapi/third"), (e) => e.status === 500);
  assert.equal(syncCalls().length, 2);
  assert.match(consoleErrors[2], /probe=probe-started \(probe-succeeded\)/);
});

test("failed sync probe clears active cooldown and recovery clears unreachable state", async () => {
  resetState({ serverUp: true });
  api._probeCooldownUntil = Date.now() + 5000;
  handler = async (c) => {
    if (c.url.includes("/webapi/sync")) return textReply("down", { status: 503 });
    return jsonReply({ ok: true });
  };

  await assert.rejects(api.getSync(), (e) => e.status === 503);
  assert.equal(api.serverUp, false);
  assert.equal(api._probeCooldownUntil, 0, "failed sync clears active success cooldown");
  assert.deepEqual(statusEvents, [false]);
  assert.match(consoleErrors[0], /probe=sync-probe-self \(probe-failed\)/);

  // Recovery via live API 200 clears unreachable state
  handler = async () => jsonReply({ ok: true });
  assert.deepEqual(await api.request("/webapi/recover"), { ok: true });
  assert.equal(api.serverUp, true);
  assert.deepEqual(statusEvents, [false, true]);

  // Mark down again, then recover via getSync()
  handler = async () => { throw new TypeError("offline"); };
  await assert.rejects(api.getSync());
  assert.equal(api.serverUp, false);
  handler = async () => jsonReply({ db: "back" });
  assert.deepEqual(await api.getSync(), { db: "back" });
  assert.equal(api.serverUp, true);
});

test("direct /webapi/sync and static/non-API requests never trigger recursive probes", async () => {
  resetState({ serverUp: true });
  handler = async () => jsonReply({ detail: "not found" }, { status: 404 });

  await assert.rejects(api._fetchJson("/webapi/sync"), (e) => e.status === 404);
  assert.equal(syncCalls().length, 1, "failing /webapi/sync via _fetchJson does not recurse");
  assert.match(consoleErrors[0], /probe=non-api-skipped/);

  resetState({ serverUp: true });
  handler = async () => textReply("missing asset", { status: 404 });
  await assert.rejects(api._fetchJson("/b/deadbeef/js/missing.js"), (e) => e.status === 404);
  assert.equal(syncCalls().length, 0, "static request failure never triggers sync probe");
  assert.equal(api.serverUp, true, "static failure does not mark server unreachable");
  assert.match(consoleErrors[0], /probe=non-api-skipped/);
});

test("X-KIP-Offline 200 response triggers probe without immediately flipping serverUp to false", async () => {
  resetState({ serverUp: true });
  handler = async (c) => {
    if (c.url.includes("/webapi/sync")) return jsonReply({ db: "live" });
    return jsonReply({ cached: true }, { status: 200, headers: { "X-KIP-Offline": "1" } });
  };
  const data = await api.request("/webapi/cached");
  assert.deepEqual(data, { cached: true });
  await sleep(20);
  assert.equal(syncCalls().length, 1);
  assert.equal(api.serverUp, true);
  assert.ok(consoleErrors.some((l) => l.includes("OfflineFallback") && l.includes("probe=probe-started (probe-succeeded)")));
});

test("synchronous throw in fetch during pingServer settles cleanly and clears _pingInFlight", async () => {
  resetState({ serverUp: true });
  globalThis.fetch = () => {
    throw new Error("sync boom");
  };
  const ok = await api.pingServer();
  assert.equal(ok, false);
  assert.equal(api.serverUp, false);
  assert.equal(api._pingInFlight, null);
  assert.equal(api._probeCooldownUntil, 0);
  assert.match(consoleErrors[0], /sync boom/);
  assert.match(consoleErrors[0], /probe=sync-probe-self \(probe-failed\)/);

  // Restore fetch for subsequent tests
  globalThis.fetch = async (url, opts = {}) => {
    const entry = { url: String(url), method: String(opts.method || "GET").toUpperCase(), opts };
    calls.push(entry);
    return handler(entry);
  };
});

test("readBodySnippet handles opaque and disturbed responses safely", async () => {
  resetState({ serverUp: true });
  handler = async (c) => {
    if (c.url.includes("/webapi/sync")) return jsonReply({ db: "ok" });
    return {
      ok: false,
      status: 500,
      type: "opaque",
      bodyUsed: true,
      headers: { get: () => null },
      clone: () => { throw new Error("disturbed"); },
      text: async () => { throw new Error("cannot read"); },
      json: async () => { throw new Error("cannot parse"); },
    };
  };
  await assert.rejects(api.request("/webapi/opaque"), (e) => e.status === 500);
  assert.equal(api.serverUp, true);
  assert.match(consoleErrors[0], /status=500/);
  console.error = realConsoleError;
});
