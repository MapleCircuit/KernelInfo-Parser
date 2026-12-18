/**
 * mail_view.js - Linux Kernel Mailing List (LKML) & Public-Inbox Thread Viewer.
 *
 * Provides an integrated two-column interface for searching, browsing, beautifying,
 * and navigating LKML patch series and email discussion threads with direct code editor jumps.
 *
 * The left column switches between two modes: archive search, and a reply tree of the
 * active thread with a revision picker for multi-version patch series.
 */
import { mergedListHtml, mergedSummary, viaLabel, viaTitle } from "./merged_render.js";
import { memberRowsHtml, pagerHtml } from "../commits/merge_render.js";
import { pickAndTry, seriesMessages } from "./patch_try.js";
import { api } from "../../api.js";
import { state } from "../../state.js";
import { mailSpec, sendToNodemap } from "../nodemap/nodemap_bridge.js";
import { debounce } from "../../utils/debounce.js";
import { escapeHtml } from "../../components/modal.js";
import { toast } from "../../components/toast.js";
import { copyToClipboard } from "../../utils/clipboard.js";
import { COLLAPSE_ICON } from "../../utils/icons.js";
import { buildDeepLink } from "../../tab_routes.js";
import { safeHttpUrl } from "../../utils/url_safety.js";

const STATUS_COLORS = {
  A: "var(--accent-green)",
  D: "var(--accent-red)",
  R: "var(--diff-rename-fg)",
  M: "var(--accent-yellow)",
};

// Self-hosted public-inbox mirror (clone of lore.kernel.org).
const LORE_BASE_URL = "https://lore.kernelinfo.org/all/";

/** Normalize a Message-ID for comparison: percent-decoded, unbracketed, lowercased. */
function normalizeMid(mid) {
  let text = String(mid ?? "").trim();
  try {
    text = decodeURIComponent(text);
  } catch {
    // Keep the raw text when it is not valid percent-encoding
  }
  return text.replace(/^<|>$/g, "").trim().toLowerCase();
}

/** Split a subject into its leading bracket tag, reply marker, and remaining text. */
function splitSubject(subject) {
  let text = String(subject || "");
  let isReply = false;
  let tag = "";
  for (;;) {
    const reply = text.match(/^\s*(?:re|aw|fwd?)\s*:\s*/i);
    if (reply) {
      isReply = true;
      text = text.slice(reply[0].length);
      continue;
    }
    const bracket = text.match(/^\s*\[([^\]]*)\]\s*/);
    if (bracket) {
      if (!tag) tag = bracket[1].trim();
      text = text.slice(bracket[0].length);
      continue;
    }
    break;
  }
  return { tag, isReply, text: text.replace(/\s+/g, " ").trim() };
}

export class MailView {
  constructor() {
    this.containerEl = null;
    this.tabId = null;
    this.currentQuery = "";
    this.currentFilter = "all";
    this.currentPage = 1;
    this.totalResults = 0;
    this.results = [];

    this.activeThreadId = 0;
    this.activeMessageId = "";
    this.activeSid = 0;
    this.subthreadOnly = false;
    this.activeThreadData = null;
    this.loadedMessageDetails = new Map(); // mid -> message detail object
    this.rawModeMap = new Map(); // mid -> boolean (true if in raw view)

    // Left column mode: "search" (archive query) or "tree" (thread reply tree)
    this.listMode = "search";
    this.versionsData = null;
    this.selectedVersion = 0;
    this.isLoadingVersions = false;
    this._versionsToken = 0;
    this.treeOpen = new Map(); // normalized mid -> explicit user expand/collapse

    this.isLoadingSearch = false;
    this.isLoadingThread = false;
    this._searchToken = 0;
    this._threadToken = 0;
    this.daemonStatus = null;
    this._checkingDaemon = false;
    this.listCollapsed = false;
    this.listLoaded = false;
    this.debouncedSearch = null;
  }

  dispose() {
    this.debouncedSearch?.cancel?.();
    this.debouncedSearch = null;
    this._searchToken = (this._searchToken || 0) + 1;
    this._threadToken = (this._threadToken || 0) + 1;
    this._versionsToken = (this._versionsToken || 0) + 1;
    this.containerEl = null;
  }

  async render(containerEl, tabData = {}) {
    this.containerEl = containerEl;
    this.tabId = tabData.id || null;
    if (tabData.query !== undefined) this.currentQuery = tabData.query;
    if (tabData.filter) this.currentFilter = tabData.filter;
    if (tabData.threadId) this.activeThreadId = parseInt(tabData.threadId, 10);
    if (tabData.messageId) this.activeMessageId = String(tabData.messageId).trim();
    this.activeSid = parseInt(tabData.sid || "0", 10) || 0;
    this.subthreadOnly = Boolean(tabData.subthread || this.activeSid);
    if (tabData.listMode === "tree" || tabData.listMode === "search") this.listMode = tabData.listMode;
    this.listCollapsed = Boolean(tabData.listCollapsed);
    this.listLoaded = false;

    const treeActive = this.listMode === "tree";

    containerEl.innerHTML = `
      <div class="mail-view-container${this.listCollapsed ? " list-collapsed" : ""}">
        <!-- Folded list: a rail on the left that unfolds it -->
        <button type="button" class="mail-list-rail" id="btn-mail-expand" title="Show mailing list" aria-label="Show mailing list">
          <span class="collapse-btn expand">${COLLAPSE_ICON}</span>
          <span class="mail-rail-label">Mailing List</span>
        </button>

        <!-- Left Column: Search / Thread Tree -->
        <div class="mail-list-col">
          <div class="mail-list-switcher">
            <button type="button" class="mail-list-mode-btn ${treeActive ? '' : 'active'}" data-list-mode="search" title="Search the mailing list archive">🔍 Search</button>
            <button type="button" class="mail-list-mode-btn ${treeActive ? 'active' : ''}" data-list-mode="tree" title="Browse the reply tree of the open thread">🌲 Thread Tree</button>
            <button type="button" class="collapse-btn" id="btn-mail-collapse" title="Collapse mailing list" aria-label="Collapse mailing list">${COLLAPSE_ICON}</button>
          </div>

          <div id="mail-status-banner" class="mail-status-banner" style="display:none;"></div>

          <div class="mail-list-pane" id="mail-search-pane" ${treeActive ? 'hidden' : ''}>
            <div class="mail-search-bar">
              <div style="display:flex;gap:6px;align-items:center;">
                <span style="font-size:var(--fs-14, 14px);">✉</span>
                <input type="text" id="mail-search-input" class="mail-search-input" placeholder="Search LKML subject, author, s:, f:, m:..." />
                <button type="button" id="mail-search-clear-btn" class="mail-clear-btn" title="Clear search" aria-label="Clear search" style="display:none;">&times;</button>
              </div>
              <!-- Quick Filter Chips -->
              <div class="mail-filter-chips">
                <button type="button" class="mail-chip ${this.currentFilter === 'all' ? 'active' : ''}" data-filter="all">All</button>
                <button type="button" class="mail-chip ${this.currentFilter === 'patch' ? 'active' : ''}" data-filter="patch">Patches</button>
                <button type="button" class="mail-chip ${this.currentFilter === 'cover' ? 'active' : ''}" data-filter="cover">Cover Letters</button>
                <button type="button" class="mail-chip ${this.currentFilter === 'pull' ? 'active' : ''}" data-filter="pull">Pull Requests</button>
              </div>
            </div>

            <div class="mail-results-list" id="mail-results-container">
              <div style="padding:16px;color:var(--text-muted);text-align:center;">
                Loading mailing list...
              </div>
            </div>
          </div>

          <div class="mail-list-pane" id="mail-tree-pane" ${treeActive ? '' : 'hidden'}>
            <div class="mail-tree-versions" id="mail-tree-versions"></div>
            <div class="mail-tree-body" id="mail-tree-container"></div>
          </div>
        </div>

        <!-- Right Column: Thread Conversation & Patch Viewer -->
        <div class="mail-detail-col" id="mail-detail-container">
          <div class="mail-empty-state">
            <span style="font-size:var(--fs-28, 28px);">✉</span>
            <p>Select a thread from the list or search the Linux Kernel Mailing List to view conversations, patches, and replies.</p>
          </div>
        </div>
      </div>
    `;

    // 1. Wire search inputs and filter chips
    const searchInput = containerEl.querySelector("#mail-search-input");
    const clearBtn = containerEl.querySelector("#mail-search-clear-btn");
    if (this.currentQuery && searchInput) {
      searchInput.value = this.currentQuery;
      if (clearBtn) clearBtn.style.display = "block";
    }

    this.debouncedSearch?.cancel?.();
    const debouncedSearch = debounce((q) => {
      this.currentQuery = q;
      if (clearBtn) clearBtn.style.display = q ? "block" : "none";
      this.persistTabState({ query: q });
      this.loadSearch(true);
    }, 250);
    this.debouncedSearch = debouncedSearch;

    searchInput.oninput = () => {
      debouncedSearch(searchInput.value.trim());
    };

    if (clearBtn) {
      clearBtn.onclick = () => {
        searchInput.value = "";
        clearBtn.style.display = "none";
        this.currentQuery = "";
        this.persistTabState({ query: "" });
        this.loadSearch(true);
      };
    }

    containerEl.querySelectorAll(".mail-chip").forEach((chip) => {
      chip.onclick = () => {
        containerEl.querySelectorAll(".mail-chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        this.currentFilter = chip.dataset.filter;
        this.persistTabState({ filter: this.currentFilter });
        this.loadSearch(true);
      };
    });

    // 2. Wire the left column mode switcher
    containerEl.querySelectorAll(".mail-list-mode-btn").forEach((btn) => {
      btn.onclick = () => this.setListMode(btn.dataset.listMode);
    });

    containerEl.querySelector("#btn-mail-expand").onclick = () => this.setListCollapsed(false);
    containerEl.querySelector("#btn-mail-collapse").onclick = () => this.setListCollapsed(true);

    // 3. Initial checks & search in parallel
    this.checkDaemonStatus();

    // 4. If initial thread or message was requested, inspect it immediately
    if (this.activeThreadId > 0 || this.activeMessageId) {
      this.inspectThread(this.activeThreadId, this.activeMessageId);
    } else if (treeActive) {
      this.renderTree();
    }
    if (!this.listCollapsed) {
      this.loadSearch(true);
    }
  }

  /** Fold the left column to a rail on the left, or unfold it (loading search the first time). */
  async setListCollapsed(collapsed) {
    this.listCollapsed = collapsed;
    this.containerEl.querySelector(".mail-view-container")?.classList.toggle("list-collapsed", collapsed);
    this.persistTabState({ listCollapsed: collapsed || undefined });
    if (collapsed) return;
    if (this.listMode === "search") {
      this.containerEl.querySelector("#mail-search-input")?.focus();
      if (!this.listLoaded) {
        await this.loadSearch(true);
        if (!this.containerEl?.isConnected) return;
      }
    } else if (this.listMode === "tree") {
      this.renderTree();
      this.loadThreadVersions();
    }
  }

  /**
   * Record on this tab (and so in its URL, §5.26) what this view is showing. A view whose
   * element was replaced by a re-render is stale: its state is nobody's address any more.
   */
  persistTabState(patch) {
    if (!this.containerEl || !this.containerEl.isConnected) return null;
    return state.updateTabState(this.tabId, patch);
  }

  /** Switch the left column between archive search and the thread reply tree. */
  setListMode(mode) {
    const next = mode === "tree" ? "tree" : "search";
    this.listMode = next;

    const searchPane = this.containerEl?.querySelector("#mail-search-pane");
    const treePane = this.containerEl?.querySelector("#mail-tree-pane");
    if (searchPane) searchPane.hidden = next !== "search";
    if (treePane) treePane.hidden = next !== "tree";

    this.containerEl?.querySelectorAll(".mail-list-mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.listMode === next);
    });

    this.persistTabState({ listMode: next });

    if (next === "tree") {
      this.renderTree();
      this.loadThreadVersions();
    } else if (next === "search" && !this.listLoaded) {
      this.loadSearch(true);
    }
  }

  /** Load the revision list (v1, v2, ...) of the series the active thread belongs to. */
  async loadThreadVersions() {
    if (!this.activeThreadId && !this.activeMessageId) return;
    if (this.versionsData && this.versionsData.tid === this.activeThreadId) {
      this.renderVersionSelector();
      return;
    }

    const token = ++this._versionsToken;
    this.isLoadingVersions = true;
    this.renderVersionSelector();
    try {
      const data = await this.api.getMailThreadVersions(this.activeThreadId, this.activeMessageId);
      if (token !== this._versionsToken || !this.containerEl?.isConnected) return;
      this.versionsData = data;
      if (data?.available && data.current_version) {
        this.selectedVersion = data.current_version;
      }
    } catch (e) {
      if (token !== this._versionsToken || !this.containerEl?.isConnected) return;
      this.versionsData = { available: false, error: e.message, versions: [] };
    } finally {
      if (token === this._versionsToken && this.containerEl?.isConnected) {
        this.isLoadingVersions = false;
        this.renderVersionSelector();
        this.renderTree();
      }
    }
  }

  /** Render the revision picker above the tree. */
  renderVersionSelector() {
    const host = this.containerEl?.querySelector("#mail-tree-versions");
    if (!host) return;

    if (this.isLoadingVersions && !this.versionsData) {
      host.innerHTML = `<div class="mail-tree-versions-empty">Looking for other revisions of this series...</div>`;
      return;
    }

    const versions = this.versionsData?.versions || [];
    if (!versions.length) {
      const reason = this.versionsData?.error;
      host.innerHTML = this.activeThreadId
        ? `<div class="mail-tree-versions-empty">${reason ? `Revisions unavailable: ${escapeHtml(reason)}` : 'No revision information for this thread.'}</div>`
        : "";
      return;
    }

    const chips = versions
      .map((v) => {
        const isActive = v.version === this.selectedVersion;
        const count = v.patches || v.total || 0;
        return `
          <button type="button" class="mail-version-chip ${isActive ? 'active' : ''}" data-version="${v.version}"
                  title="${escapeHtml(v.subject || '')}\n${escapeHtml(v.author || '')}${v.date_iso ? ' · ' + escapeHtml(v.date_iso) : ''}">
            v${v.version}
            <span class="mail-version-count">${count}</span>
          </button>
        `;
      })
      .join("");

    host.innerHTML = `
      <div class="mail-version-row">
        <span class="mail-version-label" title="${escapeHtml(this.versionsData?.base_subject || '')}">Revision</span>
        <div class="mail-version-chips">${chips}</div>
      </div>
    `;

    host.querySelectorAll(".mail-version-chip").forEach((chip) => {
      chip.onclick = () => this.selectVersion(parseInt(chip.dataset.version, 10));
    });
  }

  /** Show the tree (and conversation) of one revision of the series. */
  selectVersion(version) {
    const entry = (this.versionsData?.versions || []).find((v) => v.version === version);
    if (!entry) return;

    this.selectedVersion = version;
    this.renderVersionSelector();

    if (entry.tid && entry.tid !== this.activeThreadId) {
      // A different revision lives in its own thread: load it.
      this.treeOpen = new Map();
      this.inspectThread(entry.tid, entry.cover_message_id || entry.root_message_id || "");
      return;
    }

    // Same thread holds several revisions: re-filter the tree in place.
    this.renderTree();
    const targetMid = entry.cover_message_id || entry.root_message_id;
    if (targetMid) this.focusMessageCard(targetMid);
  }

  /**
   * Build the reply hierarchy of a thread from each message's References chain.
   * Patches with no resolvable parent attach to the series cover letter.
   */
  buildThreadTree(messages) {
    const byMid = new Map();
    const nodes = messages.map((msg) => ({ msg, children: [], parent: null, version: 0 }));

    nodes.forEach((node) => {
      const ids = [...(node.msg.mids || []), node.msg.message_id].filter(Boolean);
      for (const id of ids) {
        const key = normalizeMid(id);
        if (key && !byMid.has(key)) byMid.set(key, node);
      }
    });

    const ordered = [...nodes].sort(
      (a, b) => (a.msg.timestamp || 0) - (b.msg.timestamp || 0) || (a.msg.num || 0) - (b.msg.num || 0)
    );
    const coverNode = ordered.find((n) => n.msg.is_cover) || null;

    const isAncestor = (candidate, node) => {
      let cur = candidate;
      while (cur) {
        if (cur === node) return true;
        cur = cur.parent;
      }
      return false;
    };

    for (const node of ordered) {
      const refs = [...(node.msg.references || [])].reverse();
      let parent = null;
      for (const ref of refs) {
        const cand = byMid.get(normalizeMid(ref));
        if (cand && cand !== node && !isAncestor(cand, node)) {
          parent = cand;
          break;
        }
      }
      if (!parent && coverNode && coverNode !== node && node.msg.is_patch && !node.msg.is_cover) {
        parent = coverNode;
      }
      if (parent) {
        node.parent = parent;
        parent.children.push(node);
      }
    }

    // Each node inherits the revision of its nearest series ancestor, so that a
    // plain "Re: ..." reply stays with the patch it answers.
    const assignVersion = (node, inherited) => {
      const own = node.msg.is_patch || node.msg.is_cover || node.msg.is_pull
        ? parseInt(node.msg.patch_version, 10) || 1
        : inherited;
      node.version = own || inherited || 1;
      node.children.forEach((child) => assignVersion(child, node.version));
    };

    const roots = ordered.filter((n) => !n.parent);
    roots.forEach((root) => assignVersion(root, parseInt(root.msg.patch_version, 10) || 1));
    return roots;
  }

  /** Render the reply tree of the active thread into the left column. */
  renderTree() {
    const host = this.containerEl?.querySelector("#mail-tree-container");
    if (!host) return;

    if (this.isLoadingThread && !this.activeThreadData) {
      host.innerHTML = `<div class="mail-tree-empty">Loading thread...</div>`;
      return;
    }

    const messages = this.activeThreadData?.messages || [];
    if (!messages.length) {
      host.innerHTML = `
        <div class="mail-tree-empty">
          <p>No thread open.</p>
          <button type="button" class="code-btn" id="mail-tree-goto-search">Find a thread in Search</button>
        </div>
      `;
      const gotoBtn = host.querySelector("#mail-tree-goto-search");
      if (gotoBtn) gotoBtn.onclick = () => this.setListMode("search");
      return;
    }

    const roots = this.buildThreadTree(messages);

    // Keep only the revision being viewed when one thread carries several.
    const allVersions = new Set();
    const collectVersions = (node) => {
      allVersions.add(node.version);
      node.children.forEach(collectVersions);
    };
    roots.forEach(collectVersions);

    let visibleRoots = roots;
    if (allVersions.size > 1 && this.selectedVersion && allVersions.has(this.selectedVersion)) {
      const prune = (node) => {
        const children = node.children.map(prune).filter(Boolean);
        if (node.version !== this.selectedVersion && !children.length) return null;
        return { ...node, children };
      };
      visibleRoots = roots.map(prune).filter(Boolean);
    }

    host.innerHTML = "";
    const activeMid = normalizeMid(this.activeMessageId);
    visibleRoots.forEach((root) => host.appendChild(this.renderTreeNode(root, 0, activeMid)));
  }

  /** Render one tree row plus, when expanded, its replies. */
  renderTreeNode(node, depth, activeMid) {
    const msg = node.msg;
    const mid = msg.message_id || String(msg.num || "");
    const key = normalizeMid(mid);
    const { tag, isReply, text } = splitSubject(msg.subject);
    const authorShort = (msg.author || "Unknown").split("<")[0].trim();
    const dateStr = (msg.date_iso || "").split(" ")[0];
    const replyCount = this.countReplies(node);

    const holdsActive = this.subtreeHasMid(node, activeMid);
    const explicit = this.treeOpen.get(key);
    const isOpen = explicit !== undefined ? explicit : (depth === 0 || holdsActive);

    const wrapper = document.createElement("div");
    wrapper.className = "mail-tree-branch";

    const row = document.createElement("div");
    row.className = `mail-tree-node ${activeMid && key === activeMid ? 'active' : ''}`;
    row.dataset.mid = mid;
    row.title = msg.subject || "";

    let badge = "";
    if (msg.is_pull) badge = `<span class="mail-badge pull">PULL</span>`;
    else if (msg.is_cover) badge = `<span class="mail-badge cover">0/${msg.patch_total || 'N'}</span>`;
    else if (msg.is_patch) {
      const tot = msg.patch_total && msg.patch_total >= (msg.patch_idx || 1) ? msg.patch_total : (msg.patch_idx || 1);
      badge = `<span class="mail-badge patch">${msg.patch_idx || 1}/${tot}</span>`;
    }
    else if (isReply) badge = `<span class="mail-badge reply">RE</span>`;

    row.innerHTML = `
      <button type="button" class="mail-tree-twisty ${node.children.length ? '' : 'leaf'}"
              aria-label="${node.children.length ? (isOpen ? 'Collapse replies' : `Show ${replyCount} replies`) : 'No replies'}"
              title="${node.children.length ? (isOpen ? 'Collapse replies' : `Show ${replyCount} repl${replyCount === 1 ? 'y' : 'ies'}`) : 'No replies'}">
        ${node.children.length ? (isOpen ? '▾' : '▸') : '·'}
      </button>
      <div class="mail-tree-label">
        <div class="mail-tree-subject">
          ${badge}
          <span class="mail-tree-text">${escapeHtml(text || msg.subject || '(no subject)')}</span>
        </div>
        <div class="mail-tree-meta">
          <span class="mail-tree-author">${escapeHtml(authorShort)}</span>
          ${dateStr ? `<span class="mail-tree-date">${escapeHtml(dateStr)}</span>` : ''}
          ${node.children.length ? `<span class="mail-tree-replies" title="${replyCount} message${replyCount === 1 ? '' : 's'} below">↳ ${replyCount}</span>` : ''}
        </div>
      </div>
      ${tag ? `<span class="mail-tree-tag" title="${escapeHtml(tag)}">${escapeHtml(tag.length > 18 ? tag.slice(0, 17) + '…' : tag)}</span>` : ''}
    `;

    const childrenHost = document.createElement("div");
    childrenHost.className = "mail-tree-children";
    childrenHost.hidden = !isOpen;

    const twisty = row.querySelector(".mail-tree-twisty");
    if (node.children.length) {
      twisty.onclick = (e) => {
        e.stopPropagation();
        const nowOpen = childrenHost.hidden;
        childrenHost.hidden = !nowOpen;
        twisty.textContent = nowOpen ? "▾" : "▸";
        this.treeOpen.set(key, nowOpen);
      };
    }

    row.onclick = (e) => {
      if (e.target.closest(".mail-tree-twisty")) return;
      this.containerEl?.querySelectorAll(".mail-tree-node").forEach((n) => n.classList.remove("active"));
      row.classList.add("active");
      this.selectTreeMessage(mid);
    };

    row.addEventListener("auxclick", (e) => {
      if (e.button !== 1) return;
      e.preventDefault();
      e.stopPropagation();
      state.openTab({
        type: "mail",
        title: `LKML: ${(msg.subject || "Thread").slice(0, 32)}`,
        threadId: msg.tid || this.activeThreadId,
        messageId: mid,
        forceNew: true,
      });
    });

    wrapper.appendChild(row);
    node.children
      .slice()
      .sort((a, b) => (a.msg.timestamp || 0) - (b.msg.timestamp || 0))
      .forEach((child) => childrenHost.appendChild(this.renderTreeNode(child, depth + 1, activeMid)));
    wrapper.appendChild(childrenHost);
    return wrapper;
  }

  /** Total number of messages below a node. */
  countReplies(node) {
    return node.children.reduce((sum, child) => sum + 1 + this.countReplies(child), 0);
  }

  /** True when a node or any of its replies carries this normalized Message-ID. */
  subtreeHasMid(node, normalizedMid) {
    if (!normalizedMid) return false;
    const ids = [...(node.msg.mids || []), node.msg.message_id, node.msg.num].filter(Boolean);
    if (ids.some((id) => normalizeMid(id) === normalizedMid)) return true;
    return node.children.some((child) => this.subtreeHasMid(child, normalizedMid));
  }

  /** Clicking a tree row focuses that message in the conversation column. */
  selectTreeMessage(mid) {
    this.activeMessageId = mid;
    this.persistTabState({ messageId: mid });
    this.focusMessageCard(mid);
  }

  /** Expand and scroll to one message card in the conversation column. */
  focusMessageCard(mid) {
    const container = this.containerEl?.querySelector("#mail-detail-container");
    if (!container) return;
    const wanted = normalizeMid(mid);
    const card = Array.from(container.querySelectorAll(".mail-card")).find(
      (c) => normalizeMid(c.dataset.mid) === wanted
    );
    if (!card) return;

    const bodyEl = card.querySelector(".mail-card-body");
    if (bodyEl && bodyEl.style.display === "none") {
      const toggle = card.querySelector(".mail-card-toggle");
      if (toggle) toggle.click();
    }
    card.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async checkDaemonStatus() {
    if (this._checkingDaemon || this.daemonStatus !== null) return;
    this._checkingDaemon = true;
    const container = this.containerEl;
    try {
      const st = await this.api.getMailStatus();
      if (!this.containerEl?.isConnected || this.containerEl !== container) return;
      this.daemonStatus = st;
      const banner = this.containerEl?.querySelector("#mail-status-banner");
      if (!banner) return;

      if (!st.available) {
        banner.style.display = "flex";
        banner.innerHTML = `
          <div style="display:flex;align-items:center;gap:8px;font-size:var(--fs-11, 11px);color:var(--accent-yellow);flex:1;">
            <span>⚠️</span>
            <span>Mailing list backend is offline (${escapeHtml(st.reason || 'Not reachable')}). Showing cached threads.</span>
          </div>
          <button type="button" class="code-btn" id="mail-retry-status-btn" style="font-size:var(--fs-10, 10px);padding:2px 8px;">Retry</button>
        `;
        const retryBtn = banner.querySelector("#mail-retry-status-btn");
        if (retryBtn) {
          retryBtn.onclick = () => {
            banner.style.display = "none";
            this.daemonStatus = null;
            this.checkDaemonStatus();
            this.loadSearch(true);
          };
        }
      } else {
        banner.style.display = "none";
      }
    } catch {
      // Ignore network errors in status check
    } finally {
      this._checkingDaemon = false;
    }
  }

  async loadSearch(reset = true) {
    const listContainer = this.containerEl?.querySelector("#mail-results-container");
    if (!listContainer) return;

    const token = ++this._searchToken;
    this.listLoaded = true;
    if (reset) {
      this.currentPage = 1;
      this.results = [];
      listContainer.innerHTML = `<div style="padding:16px;color:var(--text-muted);text-align:center;">Searching...</div>`;
    }

    this.isLoadingSearch = true;
    try {
      const data = await this.api.searchMailingList(this.currentQuery, {
        page: this.currentPage,
        limit: 50,
        filterType: this.currentFilter,
      });
      if (token !== this._searchToken || !this.containerEl?.isConnected) return;

      this.totalResults = data.total || 0;
      const newItems = data.results || [];
      if (reset) {
        this.results = newItems;
      } else {
        const known = new Set(this.results.map((r) => r.message_id || r.num));
        const before = this.results.length;
        for (const item of newItems) {
          if (!known.has(item.message_id || item.num)) {
            this.results.push(item);
          }
        }
        // The archive reports the size of the candidate pool it searched, which can
        // exceed what it will actually hand out; a page that adds nothing is the end
        // of the roster, so the exhausted "Load More" control retires instead of
        // promising rows that never arrive.
        if (this.results.length === before) {
          this.totalResults = this.results.length;
          this.currentPage = Math.max(1, this.currentPage - 1);
        }
      }
      // Cleared before rendering: the roster draws its own "Load More" control, which
      // must come back enabled once this page has landed.
      this.isLoadingSearch = false;
      this.renderResultsList();
    } catch (e) {
      if (token !== this._searchToken || !this.containerEl?.isConnected) return;
      if (reset) {
        listContainer.innerHTML = `
          <div style="padding:16px;color:var(--accent-red);font-size:var(--fs-12, 12px);">
            Search failed: ${escapeHtml(e.message)}
          </div>
        `;
      }
    } finally {
      if (token === this._searchToken) this.isLoadingSearch = false;
    }
  }

  renderResultsList() {
    const listContainer = this.containerEl.querySelector("#mail-results-container");
    if (!listContainer) return;
    listContainer.innerHTML = "";

    if (!this.results.length) {
      listContainer.innerHTML = `
        <div style="padding:24px 16px;text-align:center;color:var(--text-muted);font-size:var(--fs-12, 12px);">
          ${this.currentQuery ? `No emails matching "${escapeHtml(this.currentQuery)}"` : 'No emails found.'}
        </div>
      `;
      return;
    }

    this.results.forEach((item) => {
      const card = document.createElement("div");
      const isSelected = (item.tid && item.tid === this.activeThreadId) || (item.message_id && item.message_id === this.activeMessageId);
      card.className = `mail-result-card ${isSelected ? 'active' : ''}`;

      const dateStr = item.date_iso ? item.date_iso.split(" ")[0] : "";
      const authorShort = (item.author || "Unknown").split("<")[0].trim();

      let badgesHtml = "";
      if (item.is_pull) {
        badgesHtml += `<span class="mail-badge pull">GIT PULL</span>`;
      } else if (item.is_cover) {
        badgesHtml += `<span class="mail-badge cover">Cover [0/${item.patch_total || 'N'}]</span>`;
      } else if (item.is_patch) {
        const vStr = item.patch_version > 1 ? ` v${item.patch_version}` : "";
        const tot = item.patch_total && item.patch_total >= item.patch_idx ? item.patch_total : item.patch_idx;
        const idxStr = item.patch_idx ? ` ${item.patch_idx}/${tot}` : "";
        badgesHtml += `<span class="mail-badge patch">PATCH${vStr}${idxStr}</span>`;
      }

      card.innerHTML = `
        <div class="mail-result-subject">${escapeHtml(item.subject || 'No Subject')}</div>
        <div class="mail-result-meta">
          <span class="mail-result-author" title="${escapeHtml(item.author)}">${escapeHtml(authorShort)}</span>
          <div style="display:flex;gap:6px;align-items:center;">
            ${badgesHtml}
            <span class="mail-result-date">${escapeHtml(dateStr)}</span>
          </div>
        </div>
      `;

      card.onclick = () => {
        this.containerEl.querySelectorAll(".mail-result-card").forEach((c) => c.classList.remove("active"));
        card.classList.add("active");
        this.inspectThread(item.tid, item.message_id);
      };

      card.addEventListener("auxclick", (e) => {
        if (e.button === 1) {
          e.preventDefault();
          e.stopPropagation();
          state.openTab({
            type: "mail",
            title: `LKML: ${(item.subject || "Thread").slice(0, 32)}`,
            threadId: item.tid,
            messageId: item.message_id,
            forceNew: true,
          });
        }
      });

      listContainer.appendChild(card);
    });

    // Pagination button
    if (this.results.length < this.totalResults) {
      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "code-btn";
      moreBtn.style.width = "100%";
      moreBtn.style.margin = "12px 0 24px 0";
      moreBtn.textContent = this.isLoadingSearch ? "Loading..." : `Load More (${this.results.length} of ${this.totalResults})`;
      moreBtn.disabled = this.isLoadingSearch;
      moreBtn.onclick = () => {
        if (this.isLoadingSearch) return;
        moreBtn.disabled = true;
        moreBtn.textContent = "Loading...";
        this.currentPage++;
        this.loadSearch(false);
      };
      listContainer.appendChild(moreBtn);
    }
  }

  async inspectThread(tid, targetMid = "", opts = {}) {
    const token = ++this._threadToken;
    this.isLoadingThread = true;
    this.activeThreadId = tid || 0;
    this.activeMessageId = targetMid || "";
    if (opts && opts.sid !== undefined) this.activeSid = parseInt(opts.sid || "0", 10) || 0;
    if (opts && opts.subthread !== undefined) this.subthreadOnly = Boolean(opts.subthread);
    const detailEl = this.containerEl?.querySelector("#mail-detail-container");
    if (!detailEl) {
      this.isLoadingThread = false;
      return;
    }

    detailEl.innerHTML = `<div style="padding:32px;color:var(--text-muted);text-align:center;">Loading thread discussion...</div>`;

    try {
      const threadData = (this.activeSid || this.subthreadOnly)
        ? await this.api.getMailThread(tid, targetMid, { sid: this.activeSid, subthread: this.subthreadOnly })
        : await this.api.getMailThread(tid, targetMid);
      if (token !== this._threadToken || !this.containerEl?.isConnected) return;
      this.activeThreadData = threadData;
      this.activeThreadId = threadData.tid || tid;

      // Update active tab title in state & DOM directly without re-rendering tab content
      const title = threadData.subject ? `LKML: ${threadData.subject.slice(0, 30)}` : "LKML Thread";
      const tab = this.persistTabState({
        title,
        threadId: this.activeThreadId,
        messageId: this.activeMessageId,
        sid: threadData.subthread ? (threadData.sid || this.activeSid || undefined) : undefined,
        subthread: threadData.subthread ? true : undefined,
      });
      if (tab) {
        const tabEl = document.querySelector(`.tab[data-tab-id="${tab.id}"] .tab-title`);
        if (tabEl) tabEl.textContent = title;
      }

      this.renderThreadView(detailEl, threadData, targetMid);

      // Keep the left column in step with the thread that was just loaded
      if (this.listMode === "tree") {
        this.renderTree();
        this.loadThreadVersions();
      }
    } catch (e) {
      if (token !== this._threadToken || !this.containerEl?.isConnected) return;
      detailEl.innerHTML = `
        <div style="padding:32px;color:var(--accent-red);text-align:center;">
          Failed to load thread: ${escapeHtml(e.message)}
        </div>
      `;
    } finally {
      if (token === this._threadToken) {
        this.isLoadingThread = false;
      }
    }
  }

  renderThreadView(container, threadData, targetMid = "") {
    const messages = threadData.messages || [];
    const rootSubj = threadData.subject || "Discussion Thread";
    const participants = threadData.participants || [];

    const cleanTargetMid = normalizeMid(targetMid);

    // Find the intended target message (or default to the first message)
    let targetIdx = -1;
    if (cleanTargetMid) {
      targetIdx = messages.findIndex((m) => {
        const mMid = normalizeMid(m.message_id);
        return mMid === cleanTargetMid || String(m.num) === cleanTargetMid;
      });
    }
    if (targetIdx === -1) {
      targetIdx = 0;
    }

    const safeThreadLoreUrl = safeHttpUrl(threadData.lore_url || (LORE_BASE_URL + "t/" + encodeURIComponent(threadData.tid || 0)));
    const targetMsg = messages[targetIdx] || {};
    const distinctSids = new Set(messages.map((m) => Number(m.sid || 0)).filter(Boolean));
    const activeSid = Number(threadData.sid || targetMsg.sid || this.activeSid || 0);
    const isSubthread = Boolean(threadData.subthread);
    const fullTotal = Number(threadData.thread_total || messages.length);
    const showSubthreadToggle = (isSubthread && fullTotal > messages.length) || (!isSubthread && distinctSids.size > 1 && activeSid > 0);
    const subthreadToggleHtml = showSubthreadToggle
      ? `<span>·</span><button class="code-btn mail-subthread-toggle" type="button" data-act="toggle-subthread">${isSubthread ? `Show full thread (${fullTotal})` : "Subthread only"}</button>`
      : "";

    container.innerHTML = `
      <div class="mail-thread-wrapper">
        <!-- Thread Header Bar -->
        <div class="mail-thread-header">
          <div class="mail-thread-title">${escapeHtml(rootSubj)}</div>
          <div class="mail-thread-meta">
            <span><strong>${messages.length}</strong> message${messages.length === 1 ? '' : 's'}</span>
            <span>·</span>
            <span><strong>${participants.length}</strong> contributor${participants.length === 1 ? '' : 's'}</span>
            ${safeThreadLoreUrl ? `<span>·</span>
            <a href="${escapeHtml(safeThreadLoreUrl)}" target="_blank" rel="noopener noreferrer" class="lore-link">lore.kernelinfo.org ↗</a>` : ""}
            <span>·</span>
            <button class="code-btn mail-copy-link-btn" type="button" data-act="copy-thread-link" title="Copy versionless deep link to this thread">🔗 Copy link</button>
            ${subthreadToggleHtml}
            <span>·</span>
            <span class="mail-merged-badge pending" id="mail-merged-badge" title="Looking for the commits this thread became">Merged: …</span>
            ${seriesMessages(messages).some((m) => m.is_patch) ? `<span>·</span><button class="code-btn mail-try-series" type="button" title="Apply the newest version of this series to a revision, in memory">Try the series…</button>` : ""}
          </div>
          <div class="mail-merged-list" id="mail-merged-list" hidden></div>
        </div>

        <!-- Messages Conversation Cards -->
        <div class="mail-messages-container" id="mail-cards-list"></div>
      </div>
    `;

    const subthreadBtn = container.querySelector('[data-act="toggle-subthread"]');
    if (subthreadBtn) {
      subthreadBtn.onclick = () => {
        const nextMid = targetMsg.message_id || targetMid;
        if (isSubthread) {
          this.inspectThread(threadData.tid, nextMid, { sid: 0, subthread: false });
        } else {
          this.inspectThread(threadData.tid, nextMid, { sid: activeSid, subthread: true });
        }
      };
    }

    const copyThreadBtn = container.querySelector('[data-act="copy-thread-link"]');
    if (copyThreadBtn) {
      copyThreadBtn.onclick = async () => {
        const p = new URLSearchParams();
        const repo = this.api?.repo || state.repoOf(state.findTab(this.tabId)) || state.activeRepo();
        if (repo) p.set("repo", repo);
        p.set("tab", "mail");
        if (threadData.tid) p.set("tid", String(threadData.tid));
        if (targetMid) p.set("mid", String(targetMid));
        if (isSubthread && activeSid) p.set("sid", String(activeSid));
        if (await copyToClipboard(buildDeepLink(p))) toast.success("Copied link to mailing list thread");
        else toast.error("Failed to copy link to clipboard");
      };
    }

    const trySeries = container.querySelector(".mail-try-series");
    if (trySeries) {
      trySeries.onclick = () => {
        const series = seriesMessages(messages);
        const v = Math.max(...series.map((m) => m.patch_version || 1));
        pickAndTry(trySeries, series.map((m) => m.message_id), `Series${v > 1 ? ` v${v}` : ""} (${series.filter((m) => m.is_patch && !m.is_cover).length} patches)`);
      };
    }
    const cardsContainer = container.querySelector("#mail-cards-list");
    let targetCardEl = null;
    if (cardsContainer) {
      messages.forEach((m, idx) => {
        const isTarget = (idx === targetIdx);
        const cardEl = this.createMessageCard(m, isTarget);
        cardsContainer.appendChild(cardEl);
        if (isTarget) {
          targetCardEl = cardEl;
          this.fetchAndRenderMessageDetail(m.message_id || m.num, cardEl);
        }
      });
    }

    if (targetCardEl && targetIdx > 0) {
      setTimeout(() => {
        targetCardEl.scrollIntoView?.({ behavior: "smooth", block: "start" });
      }, 50);
    }
    const scopedMid = (targetMsg.is_pull || isSubthread)
      ? (targetMsg.message_id || targetMid)
      : (threadData.tid ? "" : (targetMsg.message_id || targetMid));
    this.loadMergedState(container, threadData, scopedMid);
  }

  /** One page of the commits a pull request's merge brought in (`mode=members`), into its list row's container. */
  async loadMergeMembers(holder, threadData, mid, merge, offset = 0) {
    holder.innerHTML = '<span class="mail-merge-loading">Listing the commits of this merge…</span>';
    try {
      const page = await this.api.getMergedCommits({ tid: threadData.tid || 0, mid: mid || "", mode: "members", merge, limit: 50, offset });
      if (!holder.isConnected) return;
      const src = page?.source === "git" ? ' <span class="merge-src" title="Computed from Git: the parser has not stored this merge line yet">from Git</span>' : "";
      holder.innerHTML = (page?.commits || []).length
        ? `${memberRowsHtml(page.commits)}${pagerHtml(page)}${src}`
        : '<span class="mail-merge-loading">This merge brought in no commit.</span>';
    } catch (err) {
      if (holder.isConnected) holder.textContent = `Merged commits unavailable: ${err.message}`;
    }
  }

  /** "Merged k/N · v3.1" (or "Merged as <merge12> · N commits" for a [GIT PULL]) for the thread, and "Merged as <sha>" / "via <merge12>" on its patches (P2). */
  async loadMergedState(container, threadData, mid) {
    const badge = container.querySelector("#mail-merged-badge");
    const list = container.querySelector("#mail-merged-list");
    if (!badge) return;
    let res;
    try {
      res = await this.api.getMergedCommits({ tid: threadData.tid || 0, mid: mid || "" });
    } catch (err) {
      if (badge.isConnected) {
        badge.className = "mail-merged-badge unknown";
        badge.textContent = "Merged: unknown";
        badge.title = err.message;
      }
      return;
    }
    if (!badge.isConnected) return;
    const view = mergedSummary(res);
    badge.className = `mail-merged-badge ${view.cls}`;
    badge.textContent = view.label;
    badge.title = view.title;
    if (!res?.commits?.length) return;
    badge.style.cursor = "pointer";
    list.innerHTML = mergedListHtml(res);
    badge.onclick = () => { list.hidden = !list.hidden; };
    const openCommit = (hash, forceNew) => state.openTab({ type: "commits", title: `Commit ${hash.slice(0, 7)}`, commitId: hash, listCollapsed: true, forceNew });
    list.addEventListener("click", (e) => {
      const toggle = e.target.closest(".mail-merge-toggle[data-merge]");
      if (toggle) {
        e.preventDefault();
        const holder = [...list.querySelectorAll(".mail-merge-members[data-merge-members]")].find((h) => h.dataset.mergeMembers === toggle.dataset.merge);
        if (!holder) return;
        holder.hidden = !holder.hidden;
        if (!holder.hidden && !holder.dataset.loaded) {
          holder.dataset.loaded = "1";
          this.loadMergeMembers(holder, threadData, mid, toggle.dataset.merge, 0);
        }
        return;
      }
      const pager = e.target.closest(".merge-pager[data-merge-page]");
      if (pager) {
        e.preventDefault();
        const holder = pager.closest(".mail-merge-members[data-merge-members]");
        if (holder) this.loadMergeMembers(holder, threadData, mid, holder.dataset.mergeMembers, Number(pager.dataset.mergePage) || 0);
        return;
      }
      const a = e.target.closest("[data-commit]");
      if (!a) return;
      e.preventDefault();
      openCommit(a.dataset.commit, e.ctrlKey || e.metaKey);
    });
    list.addEventListener("auxclick", (e) => {
      const a = e.target.closest("[data-commit]");
      if (!a || e.button !== 1) return;
      e.preventDefault();
      openCommit(a.dataset.commit, true);
    });
    // Message cards of patches that landed
    const byMid = new Map(res.commits.filter((c) => c.message_id).map((c) => [normalizeMid(c.message_id), c]));
    container.querySelectorAll(".mail-card[data-mid]").forEach((card) => {
      const c = byMid.get(normalizeMid(card.dataset.mid));
      if (!c || card.querySelector(".mail-merged-as")) return;
      const holder = card.querySelector(".mail-card-actions");
      if (!holder) return;
      const el = document.createElement("a");
      el.href = "#";
      el.className = "mail-merged-as";
      el.dataset.commit = c.hash;
      el.textContent = `Merged as ${c.hash.slice(0, 12)}`;
      el.title = `${c.subject}${c.released?.released ? ` — first in ${c.released.first_release || c.released.first_tag}` : ""}`;
      el.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        openCommit(c.hash, e.ctrlKey || e.metaKey);
      };
      const via = viaLabel(c);
      if (via) {
        const chip = document.createElement("a");
        chip.href = "#";
        chip.className = "mail-merged-via";
        chip.dataset.commit = c.merged_by.merge.commit_hash;
        chip.textContent = via;
        chip.title = viaTitle(c);
        chip.onclick = (e) => {
          e.preventDefault();
          e.stopPropagation();
          openCommit(chip.dataset.commit, e.ctrlKey || e.metaKey);
        };
        holder.prepend(chip);
      }
      holder.prepend(el);
    });
  }

  createMessageCard(msgSummary, startExpanded = false) {
    const card = document.createElement("div");
    card.className = `mail-card ${startExpanded ? 'expanded' : ''}`;
    card.dataset.mid = msgSummary.message_id || msgSummary.num;

    const authorShort = (msgSummary.author || "Unknown").split("<")[0].trim();
    const authorEmail = (msgSummary.author || "").match(/<([^>]+)>/)?.[1] || "";
    const dateStr = msgSummary.date_iso || "";

    let badgeHtml = "";
    if (msgSummary.is_pull) {
      badgeHtml = `<span class="mail-badge pull">GIT PULL</span>`;
    } else if (msgSummary.is_cover) {
      badgeHtml = `<span class="mail-badge cover">Cover Letter [0/${msgSummary.patch_total || 'N'}]</span>`;
    } else if (msgSummary.is_patch) {
      const vStr = msgSummary.patch_version > 1 ? ` v${msgSummary.patch_version}` : "";
      const tot = msgSummary.patch_total && msgSummary.patch_total >= msgSummary.patch_idx ? msgSummary.patch_total : msgSummary.patch_idx;
      const idxStr = msgSummary.patch_idx ? ` ${msgSummary.patch_idx}/${tot}` : "";
      badgeHtml = `<span class="mail-badge patch">PATCH${vStr}${idxStr}</span>`;
    }

    const msgLoreUrl = safeHttpUrl(`${LORE_BASE_URL}${encodeURIComponent(msgSummary.message_id || "")}/`);

    card.innerHTML = `
      <div class="mail-card-header">
        <div class="mail-card-header-line mail-card-header-top">
          <button type="button" class="mail-card-toggle" title="Toggle message body" aria-label="Toggle message body">
            ${startExpanded ? '▼' : '▶'}
          </button>
          <div class="mail-card-author-group">
            <strong class="mail-author-name" title="${escapeHtml(authorShort)}">${escapeHtml(authorShort)}</strong>
            ${authorEmail ? `<span class="mail-author-email" title="&lt;${escapeHtml(authorEmail)}&gt;">&lt;${escapeHtml(authorEmail)}&gt;</span>` : ''}
            ${badgeHtml}
          </div>
          <span class="mail-card-date" title="${escapeHtml(dateStr)}">${escapeHtml(dateStr)}</span>
        </div>

        <div class="mail-card-header-line mail-card-header-bottom">
          <div class="mail-card-subject" title="${escapeHtml(msgSummary.subject || '')}">${escapeHtml(msgSummary.subject || '')}</div>
          <div class="mail-card-actions">
            <!-- View Mode Toggle -->
            <div class="mail-view-mode-toggle" title="Toggle Beautified / Raw RFC-822 view">
              <button type="button" class="mail-mode-btn active" data-mode="beautified">Beautified</button>
              <button type="button" class="mail-mode-btn" data-mode="raw">Raw</button>
            </div>
            <button type="button" class="code-btn mail-action-btn" data-act="copy" title="Copy RFC-822 payload to clipboard">📋 Copy</button>
            <button type="button" class="code-btn mail-action-btn" data-act="copy-link" title="Copy versionless deep link to this message">🔗 Link</button>
            <button type="button" class="code-btn mail-action-btn" data-act="download" title="Download message as .eml / .patch">⬇ Download</button>
            <button type="button" class="code-btn mail-action-btn" data-act="nodemap" title="Send this thread, focused on this message, to the NodeMap canvas">🕸 NodeMap</button>
            ${msgSummary.is_patch && !/^\s*re\s*:/i.test(msgSummary.subject || "") ? `<button type="button" class="code-btn mail-action-btn" data-act="try" title="Apply this patch to a revision, in memory">Try on revision…</button>` : ""}
            ${msgLoreUrl ? `<a href="${escapeHtml(msgLoreUrl)}" target="_blank" rel="noopener noreferrer" class="lore-link" title="Open on lore.kernelinfo.org">Lore ↗</a>` : ""}
          </div>
        </div>
      </div>

      <div class="mail-card-body" style="display:${startExpanded ? 'block' : 'none'};">
        <div class="mail-card-loading">Loading message content...</div>
      </div>
    `;

    // 1. Toggle collapse on header click
    const headerEl = card.querySelector(".mail-card-header");
    const bodyEl = card.querySelector(".mail-card-body");
    const toggleBtn = card.querySelector(".mail-card-toggle");

    const toggleOpen = () => {
      const isCurrentlyOpen = bodyEl.style.display !== "none";
      if (isCurrentlyOpen) {
        bodyEl.style.display = "none";
        toggleBtn.textContent = "▶";
        card.classList.remove("expanded");
      } else {
        bodyEl.style.display = "block";
        toggleBtn.textContent = "▼";
        card.classList.add("expanded");
        const mid = msgSummary.message_id || msgSummary.num;
        if (!this.loadedMessageDetails.has(mid)) {
          this.fetchAndRenderMessageDetail(mid, card);
        } else {
          const detail = this.loadedMessageDetails.get(mid);
          const isRaw = this.rawModeMap.get(mid) || false;
          this.renderCardContent(bodyEl, detail, isRaw);
        }
      }
    };

    if (toggleBtn) {
      toggleBtn.onclick = (e) => {
        e.stopPropagation();
        toggleOpen();
      };
    }

    if (headerEl) {
      headerEl.onclick = (e) => {
        // Avoid collapsing if user clicked buttons inside header
        if (e.target.closest("button, a, input")) return;
        toggleOpen();
      };
    }

    // 2. Wire action buttons
    const modeBtns = card.querySelectorAll(".mail-mode-btn");
    modeBtns.forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        modeBtns.forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        const mode = b.dataset.mode;
        const mid = msgSummary.message_id || msgSummary.num;
        this.rawModeMap.set(mid, mode === "raw");
        const detail = this.loadedMessageDetails.get(mid);
        if (detail) {
          this.renderCardContent(bodyEl, detail, mode === "raw");
        }
      };
    });

    const tryBtn = card.querySelector('[data-act="try"]');
    if (tryBtn) {
      tryBtn.onclick = (e) => {
        e.stopPropagation();
        pickAndTry(tryBtn, [msgSummary.message_id], msgSummary.subject || "Patch");
      };
    }

    const copyBtn = card.querySelector('[data-act="copy"]');
    if (copyBtn) {
      copyBtn.onclick = async (e) => {
        e.stopPropagation();
        const token = this._threadToken;
        const mid = msgSummary.message_id || msgSummary.num;
        let detail = this.loadedMessageDetails.get(mid);
        if (!detail) {
          detail = await this.api.getMailMessage(mid);
          if (token !== this._threadToken || !this.containerEl?.isConnected || !detail) return;
        }
        const textToCopy = detail?.raw || detail?.body || "";
        if (textToCopy) {
          copyToClipboard(textToCopy);
          toast.success("Copied email RFC-822 to clipboard");
        } else {
          toast.error("No raw content available to copy");
        }
      };
    }

    const nodemapBtn = card.querySelector('[data-act="nodemap"]');
    if (nodemapBtn) {
      nodemapBtn.onclick = (e) => {
        e.stopPropagation();
        const repo = this.api?.repo || state.repoOf(state.findTab(this.tabId)) || state.activeRepo();
        const spec = mailSpec({ tid: msgSummary.tid || this.activeThreadId, mid: msgSummary.message_id || "", subject: msgSummary.subject || "", repo });
        if (spec) sendToNodemap(spec, { repo });
      };
    }

    const copyLinkBtn = card.querySelector('[data-act="copy-link"]');
    if (copyLinkBtn) {
      copyLinkBtn.onclick = async (e) => {
        e.stopPropagation();
        const mid = msgSummary.message_id || msgSummary.num;
        const p = new URLSearchParams();
        const repo = this.api?.repo || state.repoOf(state.findTab(this.tabId)) || state.activeRepo();
        if (repo) p.set("repo", repo);
        p.set("tab", "mail");
        if (this.activeThreadId) p.set("tid", String(this.activeThreadId));
        if (mid) p.set("mid", String(mid));
        if (await copyToClipboard(buildDeepLink(p))) toast.success("Copied link to message");
        else toast.error("Failed to copy link to clipboard");
      };
    }

    const downloadBtn = card.querySelector('[data-act="download"]');
    if (downloadBtn) {
      downloadBtn.onclick = async (e) => {
        e.stopPropagation();
        const token = this._threadToken;
        const mid = msgSummary.message_id || msgSummary.num;
        let detail = this.loadedMessageDetails.get(mid);
        if (!detail) {
          detail = await this.api.getMailMessage(mid);
          if (token !== this._threadToken || !this.containerEl?.isConnected || !detail) return;
        }
        const content = detail?.raw || detail?.body || "";
        const filename = `${(detail?.subject || mid).replace(/[^a-zA-Z0-9._-]+/g, "_").slice(0, 40)}.eml`;
        const blob = new Blob([content], { type: "message/rfc822" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        a.click();
        URL.revokeObjectURL(url);
      };
    }

    const mid = msgSummary.message_id || msgSummary.num;
    if (this.loadedMessageDetails.has(mid)) {
      const detail = this.loadedMessageDetails.get(mid);
      const isRaw = this.rawModeMap.get(mid) || false;
      this.renderCardContent(bodyEl, detail, isRaw);
    }

    return card;
  }

  async fetchAndRenderMessageDetail(mid, cardEl) {
    const token = this._threadToken;
    const bodyEl = cardEl.querySelector(".mail-card-body");
    if (!bodyEl) return;

    try {
      const detail = await this.api.getMailMessage(mid);
      if (token !== this._threadToken || !this.containerEl?.isConnected || !cardEl.isConnected || !bodyEl.isConnected) return;
      this.loadedMessageDetails.set(mid, detail);
      const isRaw = this.rawModeMap.get(mid) || false;
      this.renderCardContent(bodyEl, detail, isRaw);
    } catch (e) {
      if (token !== this._threadToken || !this.containerEl?.isConnected || !cardEl.isConnected || !bodyEl.isConnected) return;
      bodyEl.innerHTML = `
        <div style="padding:16px;color:var(--accent-red);font-size:var(--fs-12, 12px);">
          Failed to load message: ${escapeHtml(e.message)}
        </div>
      `;
    }
  }

  renderCardContent(bodyEl, detail, isRaw) {
    bodyEl.innerHTML = "";
    if (!detail || detail.available === false || detail.error) {
      const detailLoreUrl = safeHttpUrl(detail?.lore_url);
      bodyEl.innerHTML = `
        <div class="mail-empty-message-error" style="padding:14px;background:rgba(255,200,0,0.08);border:1px solid rgba(255,200,0,0.25);border-radius:6px;margin:8px 0;">
          <div style="font-weight:600;color:var(--accent-yellow);margin-bottom:6px;display:flex;align-items:center;gap:6px;">
            <span>⚠️</span>
            <span>Content currently unavailable from local archive</span>
          </div>
          <div style="font-size:var(--fs-12, 12px);color:var(--text-secondary);margin-bottom:10px;">
            ${escapeHtml(detail?.error || "The message content could not be located in the local public-inbox mirror.")}
          </div>
          <div style="display:flex;gap:10px;align-items:center;">
            ${detailLoreUrl ? `<a href="${escapeHtml(detailLoreUrl)}" target="_blank" rel="noopener noreferrer" class="lore-link" style="font-size:var(--fs-12, 12px);">View on lore.kernelinfo.org ↗</a>` : ""}
            <button type="button" class="code-btn mail-retry-msg-btn" style="font-size:var(--fs-11, 11px);padding:3px 10px;">Retry</button>
          </div>
        </div>
      `;
      const retryBtn = bodyEl.querySelector(".mail-retry-msg-btn");
      if (retryBtn) {
        retryBtn.onclick = (e) => {
          e.stopPropagation();
          bodyEl.innerHTML = `<div class="mail-card-loading">Retrying message content...</div>`;
          const parentCard = bodyEl.closest(".mail-card");
          const mid = parentCard?.dataset?.mid || detail?.message_id || detail?.num;
          if (parentCard && mid) {
            this.fetchAndRenderMessageDetail(mid, parentCard);
          }
        };
      }
      return;
    }

    if (isRaw) {
      const rawText = detail.raw || detail.body || "(No raw content)";
      bodyEl.innerHTML = `
        <div class="mail-raw-container">
          <pre class="mail-raw-pre"><code>${escapeHtml(rawText)}</code></pre>
        </div>
      `;
      return;
    }

    // Beautified View
    const headers = detail.headers || {};
    let headersSummaryHtml = "";
    if (Object.keys(headers).length > 0) {
      const headerKeys = ["from", "to", "cc", "date", "message-id", "in-reply-to"];
      const rows = headerKeys
        .filter((k) => headers[k])
        .map((k) => `<div><strong style="color:var(--text-secondary);">${escapeHtml(k.toUpperCase())}:</strong> ${escapeHtml(headers[k])}</div>`)
        .join("");

      if (rows) {
        headersSummaryHtml = `
          <details class="mail-headers-details">
            <summary class="mail-headers-summary">RFC-822 Headers (${Object.keys(headers).length})</summary>
            <div class="mail-headers-table">${rows}</div>
          </details>
        `;
      }
    }

    // Parse and beautify body lines (quotes, indentation, commentary)
    const bodyText = detail.body || "";
    const beautifiedBodyHtml = bodyText
      ? this.formatEmailBodyText(bodyText)
      : `<div style="padding:12px;color:var(--text-muted);font-style:italic;">(No text body available for this email)</div>`;

    // Pull Request metadata block (when parsed from [GIT PULL])
    let prMetaHtml = "";
    const pr = detail.pull_request;
    if (pr && typeof pr === "object" && (pr.url || pr.tag || pr.branch || pr.head_commit || pr.base_commit)) {
      const refHtml = pr.tag
        ? `<div><strong>Tag:</strong> <code>${escapeHtml(pr.tag)}</code></div>`
        : (pr.branch ? `<div><strong>Branch:</strong> <code>${escapeHtml(pr.branch)}</code></div>` : "");
      const shaLink = (sha) => `<a href="#" class="mail-pr-commit" data-commit="${escapeHtml(sha)}" title="Open commit in Commits tab"><code>${escapeHtml(sha)}</code></a>`;
      prMetaHtml = `
        <div class="mail-pr-meta">
          <div class="mail-pr-meta-title">Pull Request Metadata</div>
          ${pr.url ? `<div><strong>Repository:</strong> <code>${escapeHtml(pr.url)}</code></div>` : ""}
          ${refHtml}
          ${pr.base_commit ? `<div><strong>Base Commit:</strong> ${shaLink(pr.base_commit)}</div>` : ""}
          ${pr.head_commit ? `<div><strong>Head Commit:</strong> ${shaLink(pr.head_commit)}</div>` : ""}
        </div>
      `;
    }

    // If message contains structured diff hunks (never for pull requests), render the interactive patch viewer
    let diffHtml = "";
    if (detail.is_patch && !detail.is_pull && detail.diff) {
      diffHtml = this.renderPatchDiff(detail.diff);
    }

    let extraPatchMetaHtml = "";
    if (detail.base_commit && !pr?.base_commit) {
      extraPatchMetaHtml += `<div style="margin:6px 0;font-size:var(--fs-12, 12px);color:var(--text-muted);"><strong>Base commit:</strong> <code style="color:var(--accent-cyan);">${escapeHtml(detail.base_commit)}</code></div>`;
    }
    if (detail.commentary) {
      extraPatchMetaHtml += `<div class="mail-commentary" style="margin:8px 0;padding:8px 12px;border-left:3px solid var(--accent-orange);background:var(--bg-secondary);font-size:var(--fs-12, 12px);border-radius:0 4px 4px 0;"><strong style="color:var(--accent-orange);">Author Notes (under ---):</strong><div style="white-space:pre-wrap;margin-top:4px;">${escapeHtml(detail.commentary)}</div></div>`;
    }
    if (detail.diffstat) {
      extraPatchMetaHtml += `<pre class="mail-diffstat" style="font-size:var(--fs-11, 11px);color:var(--text-muted);padding:8px;background:var(--bg-tertiary);border-radius:4px;overflow-x:auto;margin:8px 0;">${escapeHtml(detail.diffstat)}</pre>`;
    }

    bodyEl.innerHTML = `
      ${headersSummaryHtml}
      ${prMetaHtml}
      <div class="mail-body-content">${beautifiedBodyHtml}</div>
      ${extraPatchMetaHtml}
      ${diffHtml}
    `;

    bodyEl.querySelectorAll(".mail-pr-commit[data-commit]").forEach((a) => {
      a.onclick = (e) => {
        e.preventDefault();
        const sha = a.dataset.commit || "";
        if (!sha) return;
        state.openTab({
          type: "commits",
          title: `Commit ${sha.slice(0, 7)}`,
          commitId: sha,
          listCollapsed: true,
          forceNew: e.ctrlKey || e.metaKey,
        });
      };
    });

    // Wire "Open in Code Editor" and diff hunk clicks
    if (detail.is_patch && !detail.is_pull && detail.diff) {
      this.wireDiffInteractions(bodyEl, detail.diff);
    }
  }

  formatEmailBodyText(text) {
    if (!text) return "";
    const lines = text.split("\n");
    let result = "";
    let inQuote = false;
    let quoteBlock = [];

    const flushQuote = () => {
      if (quoteBlock.length > 0) {
        result += `<blockquote class="mail-quote-block">${quoteBlock.map(escapeHtml).join("<br/>")}</blockquote>`;
        quoteBlock = [];
      }
      inQuote = false;
    };

    for (const line of lines) {
      if (line.startsWith(">")) {
        inQuote = true;
        quoteBlock.push(line);
      } else {
        if (inQuote) flushQuote();
        if (line.trim().startsWith("Signed-off-by:") || line.trim().startsWith("Acked-by:") || line.trim().startsWith("Reviewed-by:") || line.trim().startsWith("Reported-by:")) {
          result += `<div class="mail-trailer-line">${escapeHtml(line)}</div>`;
        } else {
          result += `<div class="mail-text-line">${escapeHtml(line)}</div>`;
        }
      }
    }
    if (inQuote) flushQuote();

    return result;
  }

  renderPatchDiff(diff) {
    const files = diff.files || [];
    let html = `
      <div class="mail-patch-section">
        <div class="cdiff-summary">
          <span>${files.length} file${files.length === 1 ? '' : 's'} modified in patch</span>
          <span class="cdiff-add">+${diff.additions || 0}</span>
          <span class="cdiff-del">−${diff.deletions || 0}</span>
          <span class="cdiff-muted cdiff-hint">Click Open ↗ to view file in editor</span>
        </div>
    `;

    files.forEach((f, fi) => {
      const pathLabel = f.status === "R" && f.old_path !== f.path
        ? `${escapeHtml(f.old_path)} → ${escapeHtml(f.path)}`
        : escapeHtml(f.path);

      html += `
        <details class="cdiff-file" data-fi="${fi}" open>
          <summary>
            <span class="cdiff-status-badge" style="color:${STATUS_COLORS[f.status] || 'var(--text-secondary)'};">${escapeHtml(f.status || 'M')}</span>
            <span class="cdiff-path">${pathLabel}</span>
            <span class="cdiff-add">+${f.additions || 0}</span>
            <span class="cdiff-del">−${f.deletions || 0}</span>
            <button type="button" class="code-btn cdiff-open" data-fi="${fi}" title="Open this file in Code Editor">Open ↗</button>
          </summary>
          <div class="cdiff-body">
      `;

      if (f.binary) {
        html += `<div class="cdiff-status">Binary file</div>`;
      } else if (!f.hunks || !f.hunks.length) {
        html += `<div class="cdiff-status">No content changes</div>`;
      } else {
        f.hunks.forEach((h, hi) => {
          html += `<div class="cdiff-hunk" data-fi="${fi}" data-hi="${hi}">@@ -${h.old_start},${h.old_count} +${h.new_start},${h.new_count} @@ <span>${escapeHtml(h.heading || '')}</span></div>`;
          (h.lines || []).forEach(([k, oldNo, newNo, lineText], li) => {
            const cls = k === "+" ? "add" : k === "-" ? "del" : "ctx";
            html += `
              <div class="cdiff-row ${cls}" data-fi="${fi}" data-hi="${hi}" data-li="${li}">
                <span class="cdiff-ln">${oldNo ?? ""}</span>
                <span class="cdiff-ln">${newNo ?? ""}</span>
                <span class="cdiff-sign">${k === " " ? "" : k}</span>
                <span class="cdiff-text">${escapeHtml(lineText)}</span>
              </div>
            `;
          });
        });
      }

      html += `</div></details>`;
    });

    html += `</div>`;
    return html;
  }

  wireDiffInteractions(bodyEl, diff) {
    const files = diff.files || [];
    bodyEl.querySelectorAll(".cdiff-open").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const fi = parseInt(btn.dataset.fi, 10);
        const f = files[fi];
        if (f) {
          state.openTab({
            type: "code",
            title: f.path.split("/").pop(),
            path: f.path,
            cursorLine: f.hunks?.[0]?.new_start || 1,
            version: state.currentVersion,
            forceNew: true,
          });
        }
      };
    });

    bodyEl.querySelectorAll(".cdiff-row").forEach((row) => {
      row.onclick = (e) => {
        if (window.getSelection()?.toString()) return;
        const fi = parseInt(row.dataset.fi, 10);
        const f = files[fi];
        if (!f) return;
        const hi = parseInt(row.dataset.hi, 10);
        const li = parseInt(row.dataset.li, 10);
        const line = f.hunks?.[hi]?.lines?.[li];
        const lineNum = line ? (line[2] || line[1] || 1) : 1;
        state.openTab({
          type: "code",
          title: f.path.split("/").pop(),
          path: f.path,
          cursorLine: lineNum,
          version: state.currentVersion,
          forceNew: false,
        });
      };
    });
  }
}
