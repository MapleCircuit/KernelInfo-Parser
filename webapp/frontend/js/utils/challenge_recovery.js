/**
 * challenge_recovery.js - Recovery from Anubis proof-of-work interceptions of `/webapi/` requests
 * (`webapp/API_FRONTEND.md` §5.1.1).
 *
 * In production every request passes the Anubis bot check. Once the browser's Anubis cookie expires or
 * the proxy restarts, background `/webapi/` requests are answered with the HTML challenge page (any status)
 * instead of JSON; only a top-level navigation can run it. The JSON transports of `js/api.js` ask
 * `isChallenge()` about every live answer and hand a positive one to `recover()`:
 *
 * - every hit of one page shares one recovery: pending saves are flushed (`registerFlush` hooks, bounded by
 *   FLUSH_TIMEOUT_MS), the cached app shell is dropped (the service worker serves it cache-first, so a plain
 *   reload would never reach Anubis) and the top-level window reloads, which solves the challenge for the
 *   whole tab. The returned promise never settles meanwhile, so no caller parses the page or shows an error.
 * - an embed shell in a same-origin iframe hands the hit to the top window's instance; when the top window
 *   cannot be reached it reloads `window.top.location`, else its own location.
 * - a loop guard in sessionStorage allows MAX_RELOADS challenge reloads per RELOAD_WINDOW_MS; any normal
 *   `/webapi/` answer (`noteSuccess`) clears it. Past the cap (cookies blocked, proxy misconfigured) or
 *   without sessionStorage, nothing reloads: one error toast explains what to check and `recover()` rejects
 *   with a `ChallengeBlockedError` (callers fall back to their cache or show the message).
 */
import { toast } from "../components/toast.js";

export const RELOAD_GUARD_KEY = "kip-challenge-reloads";
export const MAX_RELOADS = 3;
export const RELOAD_WINDOW_MS = 60000;
export const FLUSH_TIMEOUT_MS = 2000;
/** Service worker caches dropped before the reload (the shell; see sw.js). */
export const SHELL_CACHE_PREFIX = "kip-shell";
/** `/webapi/` paths that do not answer JSON (raw file bytes, loaded by the browser itself). */
export const NON_JSON_WEBAPI_PREFIXES = ["/webapi/fs/raw/"];
/** Markers of the Anubis challenge page; any other HTML answer to a JSON request counts as well. */
export const ANUBIS_MARKERS = /anubis|\/\.within\.website\/|within\.website\/x\/cmd\/anubis/i;
export const BLOCKED_MESSAGE =
  "The site's bot check (Anubis) keeps intercepting KernelInfo's requests. Make sure cookies are enabled for " +
  "this site, then reload the page.";

const HTML_TYPE = /^\s*(text\/html|application\/xhtml\+xml)\b/i;
const HTML_BODY = /^\s*(<!doctype\s+html|<html[\s>])/i;

/** Rejection of `recover()` once the loop guard stops reloading. */
export class ChallengeBlockedError extends Error {
  constructor(message = BLOCKED_MESSAGE) {
    super(message);
    this.name = "ChallengeBlockedError";
    this.challenge = true;
  }
}

/** True for a `/webapi/` URL (absolute or relative) whose answer is JSON. */
export function isJsonWebapiUrl(url, base = typeof location !== "undefined" ? location.href : "http://localhost/") {
  let path = "";
  try {
    path = new URL(String(url), base).pathname;
  } catch {
    return false;
  }
  return path.startsWith("/webapi/") && !NON_JSON_WEBAPI_PREFIXES.some((p) => path.startsWith(p));
}

/** "anubis" when the page carries Anubis markers, else "html". */
export function challengeKind(bodyText) {
  return ANUBIS_MARKERS.test(String(bodyText || "")) ? "anubis" : "html";
}

/**
 * Whether a live answer to a JSON `/webapi/` request is a challenge page: an HTML content type whatever the
 * status, or (when the caller already read it) a body that is an HTML document. Replies of the service
 * worker's offline cache (`X-KIP-Offline`) never are: they are not live interceptions.
 */
export function isChallengeResponse(response, url, bodyText = null) {
  if (!response || !isJsonWebapiUrl(url)) return false;
  const header = (name) => {
    try {
      return response.headers?.get?.(name) ?? null;
    } catch {
      return null;
    }
  };
  if (header("X-KIP-Offline")) return false;
  if (HTML_TYPE.test(header("Content-Type") || "")) return true;
  return typeof bodyText === "string" && HTML_BODY.test(bodyText);
}

function defaultEnv() {
  const g = globalThis;
  return {
    window: g.window,
    get top() {
      try {
        return g.window?.top ?? g.window;
      } catch {
        return null;
      }
    },
    get storage() {
      return g.sessionStorage;
    },
    get caches() {
      return g.caches;
    },
    now: () => Date.now(),
    notify: (msg) => toast.show(msg, "error", 15000),
  };
}

export class ChallengeRecovery {
  constructor(env = defaultEnv()) {
    this.env = env;
    this._flushers = new Set();
    this._pending = null;
    this._blocked = false;
    this._notified = false;
    // Whether a reload record may exist: cleared once, then success costs nothing
    this._guardDirty = true;
  }

  isChallenge(response, url, bodyText = null) {
    return isChallengeResponse(response, url, bodyText);
  }

  /** A pre-reload save (sync or returning a promise); returns the function removing it. */
  registerFlush(fn) {
    if (typeof fn !== "function") return () => {};
    this._flushers.add(fn);
    return () => this._flushers.delete(fn);
  }

  /** A normal `/webapi/` answer: the loop guard starts over. */
  noteSuccess() {
    if (!this._guardDirty) return;
    this._guardDirty = false;
    try {
      this.env.storage?.removeItem(RELOAD_GUARD_KEY);
    } catch {
      // storage unavailable
    }
  }

  /**
   * Handle a challenge answer: a promise that never settles while the page reloads, rejected with
   * ChallengeBlockedError when the loop guard forbids another reload.
   */
  recover(response = null, url = "", bodyText = null) {
    if (this._blocked) return Promise.reject(new ChallengeBlockedError());
    if (!this._pending) {
      this._pending = this._start({ url: String(url || ""), status: response?.status ?? 0, response, bodyText });
    }
    return this._pending;
  }

  async _start(info) {
    if (typeof info.bodyText !== "string") info.bodyText = await readBody(info.response);
    info.response = null;
    const kind = challengeKind(info.bodyText);
    console.warn(`[challenge] ${info.url} answered ${info.status} with an ${kind === "anubis" ? "Anubis challenge" : "unexpected HTML"} page; reloading`);
    if (this._delegateToTop(info)) return never();
    if (!this._allowReload()) return this._block();
    await this.flushAll();
    await this._dropShellCache();
    this._reloadTop();
    return never();
  }

  /** Embed shell: the top window's instance runs the one recovery of the tab. */
  _delegateToTop(info) {
    const { window: win } = this.env;
    let top = null;
    try {
      top = this.env.top;
      if (!top || top === win) return false;
      const other = top.KIP_CHALLENGE_RECOVERY;
      if (!other || other === this || typeof other.recover !== "function") return false;
      other.recover(null, info.url, info.bodyText).catch((err) => {
        this._blocked = true;
        this._pending = null;
        this._notify(err?.message);
      });
      return true;
    } catch {
      return false;
    }
  }

  /** Records this reload in the guard; false past the cap or without sessionStorage. */
  _allowReload() {
    const { storage } = this.env;
    const now = this.env.now();
    try {
      if (!storage) return false;
      let stamps = [];
      try {
        stamps = JSON.parse(storage.getItem(RELOAD_GUARD_KEY) || "[]");
      } catch {
        stamps = [];
      }
      stamps = (Array.isArray(stamps) ? stamps : []).filter((t) => Number.isFinite(t) && now - t < RELOAD_WINDOW_MS);
      if (stamps.length >= MAX_RELOADS) return false;
      stamps.push(now);
      storage.setItem(RELOAD_GUARD_KEY, JSON.stringify(stamps));
      this._guardDirty = true;
      return true;
    } catch {
      return false;
    }
  }

  _block() {
    this._blocked = true;
    this._pending = null;
    this._notify();
    return Promise.reject(new ChallengeBlockedError());
  }

  _notify(message = BLOCKED_MESSAGE) {
    if (this._notified) return;
    this._notified = true;
    try {
      this.env.notify(message || BLOCKED_MESSAGE);
    } catch {
      // no UI to report to
    }
  }

  /** Run every registered flush, waiting at most FLUSH_TIMEOUT_MS (env.flushTimeoutMs) for asynchronous ones. */
  async flushAll() {
    const runs = [];
    for (const fn of this._flushers) {
      try {
        runs.push(Promise.resolve(fn()).catch(() => {}));
      } catch {
        // one failing hook does not stop the others
      }
    }
    if (!runs.length) return;
    let timer = null;
    await Promise.race([
      Promise.all(runs),
      new Promise((resolve) => { timer = setTimeout(resolve, this.env.flushTimeoutMs ?? FLUSH_TIMEOUT_MS); }),
    ]);
    clearTimeout(timer);
  }

  async _dropShellCache() {
    const store = this.env.caches;
    if (!store?.keys) return;
    try {
      const keys = await store.keys();
      await Promise.all(keys.filter((k) => String(k).startsWith(SHELL_CACHE_PREFIX)).map((k) => store.delete(k)));
    } catch {
      // the reload still reaches Anubis once the shell is not cached
    }
  }

  _reloadTop() {
    const { window: win } = this.env;
    try {
      const top = this.env.top;
      if (top && top !== win) {
        top.location.reload();
        return;
      }
    } catch {
      // cross-origin parent: reload this frame
    }
    win.location.reload();
  }
}

function never() {
  return new Promise(() => {});
}

/** The page's text (only for the log line: any HTML answer is recovered from). */
async function readBody(response) {
  try {
    return typeof response?.text === "function" ? String(await response.text()) : "";
  } catch {
    return "";
  }
}

export const challengeRecovery = new ChallengeRecovery();
if (typeof window !== "undefined" && window) window.KIP_CHALLENGE_RECOVERY = challengeRecovery;
