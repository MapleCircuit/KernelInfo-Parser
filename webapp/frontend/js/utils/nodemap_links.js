/**
 * nodemap_links.js - Shared parser for NodeMap draft and server-canvas links (`webapp/API_FRONTEND.md` §5.3.7).
 *
 * Accepts full URLs, root-relative paths, bare hashes, or raw query/hash fragments,
 * optionally wrapped in whitespace, newlines, angle brackets, or matching quotes.
 * DOM-free and dependency-free so both `url_sync.js` and `views/nodemap/*` share one parser.
 */

const REPO_RE = /^[\w.@+-]{1,128}$/;

function unwrapDelimiters(raw) {
  let text = raw.trim();
  for (let i = 0; i < 3; i += 1) {
    if (
      (text.startsWith("<") && text.endsWith(">"))
      || (text.startsWith('"') && text.endsWith('"'))
      || (text.startsWith("'") && text.endsWith("'"))
    ) {
      text = text.slice(1, -1).trim();
    } else {
      break;
    }
  }
  return text;
}

/**
 * Parse a NodeMap canvas/draft link into `{ draftId, canvasId, version, repo }` (plus `tourId` when present),
 * or return `null` when `rawInput` is not a recognized NodeMap link (including JSON payloads or other tabs).
 */
export function parseNodemapLink(rawInput) {
  if (typeof rawInput !== "string") return null;
  const text = unwrapDelimiters(rawInput);
  if (!text || text.startsWith("{") || text.startsWith("[") || /[\r\n]/.test(text)) {
    return null;
  }

  let fragment = "";
  let searchFallback = "";

  if (/^https?:\/\//i.test(text)) {
    try {
      const url = new URL(text);
      fragment = url.hash ? url.hash.slice(1) : "";
      searchFallback = url.search ? url.search.slice(1) : "";
      if (!fragment) {
        fragment = searchFallback;
        searchFallback = "";
      }
    } catch {
      return null;
    }
  } else if (text.startsWith("/")) {
    const hashIdx = text.indexOf("#");
    const qIdx = text.indexOf("?");
    if (hashIdx !== -1) {
      fragment = text.slice(hashIdx + 1);
      if (qIdx !== -1 && qIdx < hashIdx) searchFallback = text.slice(qIdx + 1, hashIdx);
    } else if (qIdx !== -1) {
      fragment = text.slice(qIdx + 1);
    } else {
      return null;
    }
  } else if (text.startsWith("#") || text.startsWith("?")) {
    fragment = text.slice(1);
  } else if (text.includes("#")) {
    fragment = text.slice(text.indexOf("#") + 1);
  } else if (text.includes("=")) {
    fragment = text;
  } else {
    return null;
  }

  fragment = fragment.trim();
  if (!fragment || /\s/.test(fragment) || !fragment.includes("=")) {
    return null;
  }

  const params = new URLSearchParams(fragment);
  const extra = searchFallback ? new URLSearchParams(searchFallback) : null;
  const getParam = (name) => {
    const primary = params.get(name);
    if (primary !== null) return primary.trim();
    return extra ? (extra.get(name) || "").trim() : "";
  };

  const tab = getParam("tab");
  if (tab && tab !== "nodemap") return null;

  const draftId = getParam("draft");
  const canvasId = getParam("canvas");
  if (!draftId && !canvasId) return null;

  const version = getParam("v");
  const rawRepo = getParam("repo");
  const repo = REPO_RE.test(rawRepo) ? rawRepo : "";
  const tourId = getParam("tour");

  return {
    draftId,
    canvasId,
    version,
    repo,
    ...(tourId ? { tourId } : {}),
  };
}
