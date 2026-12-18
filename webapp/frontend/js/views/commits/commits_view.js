/**
 * commits_view.js - Git Commit Timeline & Diff Viewer.
 */
import { progressLabel } from "../../utils/job_poll.js";
import { releaseBadgeHtml, relationChipsHtml, relationsCount, relationsHtml } from "./relations_render.js";
import { mergeMembersBodyHtml, mergeMembersCount, mergedByChipHtml } from "./merge_render.js";
import { KEY_HELP, completeKey, isStructured, parseCommitQuery, queryHelpHtml, queryParams, removeToken } from "./commit_query.js";
import { api } from "../../api.js";
import { state } from "../../state.js";
import { debounce } from "../../utils/debounce.js";
import { showPersonModal } from "../../components/person_modal.js";
import { toast } from "../../components/toast.js";
import { copyToClipboard } from "../../utils/clipboard.js";
import { contextMenu } from "../../components/context_menu.js";
import { COLLAPSE_ICON } from "../../utils/icons.js";
import { hasFeature } from "../../utils/projects.js";
import { buildDeepLink } from "../../tab_routes.js";
import { cveYearFromId } from "../../routes.js";
import { generateImpactMap } from "../nodemap/impact_map.js";
import { safeHttpUrl } from "../../utils/url_safety.js";

const cssEsc = (s) => (globalThis.CSS?.escape ? CSS.escape(s) : String(s).replace(/["\\]/g, "\\$&"));

const STATUS_COLORS = { A: "var(--accent-green)", D: "var(--accent-red)", R: "var(--diff-rename-fg)", M: "var(--accent-yellow)" };
// Files whose diff is longer than this start collapsed in the inline commit diff
const AUTO_EXPAND_ROWS = 120;
const EMPTY_DETAIL_HTML = `
  <div style="color:var(--text-muted);padding-top:40px;text-align:center;">
    Select a commit from the timeline to view message, trailers, touched files, and diff.
  </div>`;
let nextDatalistId = 0;

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/** Collapse the line numbers of one diff side ("+" -> new, "-" -> old) into [[start, end], ...] blocks. */
function changedRanges(file, kind) {
  const nums = [];
  for (const h of file?.hunks || []) {
    for (const [k, oldNo, newNo] of h?.lines || []) {
      if (k === kind) nums.push(kind === "+" ? newNo : oldNo);
    }
  }
  const ranges = [];
  for (const n of nums) {
    const last = ranges[ranges.length - 1];
    if (last && n === last[1] + 1) last[1] = n;
    else ranges.push([n, n]);
  }
  return ranges;
}

/** A commit hash rendered as a one-click copy target; the full hash is copied whatever is shown. */
function hashHtml(hash, { short = false, cls = "" } = {}) {
  const full = String(hash ?? "");
  if (!full) return "";
  const label = short ? full.slice(0, 7) : full;
  return `<span class="commit-hash copy-hash ${cls}" data-hash="${escapeHtml(full)}" role="button" tabindex="0" title="Click to copy ${escapeHtml(full)} - right-click for commit actions">${escapeHtml(label)}</span>`;
}

/**
 * Copy-on-click and a right-click menu for every .copy-hash inside a container (delegated, so
 * re-renders stay live). `onContext` receives the hash and opens the menu for it.
 */
function attachHashCopy(rootEl, onContext) {
  if (!rootEl || rootEl.dataset.hashCopyBound === "1") return;
  rootEl.dataset.hashCopyBound = "1";
  const copy = async (el) => {
    const hash = el.dataset.hash;
    if (!hash) return;
    if (await copyToClipboard(hash)) {
      el.classList.add("copied");
      setTimeout(() => el.classList.remove("copied"), 900);
      toast.success(`Copied ${hash.slice(0, 12)}… to clipboard`);
    } else {
      toast.error("Failed to copy the commit hash");
    }
  };
  // Capture phase: the hash sits inside clickable commit cards, whose own handler would otherwise
  // run first - copying a hash must not also select or re-open the commit
  rootEl.addEventListener("click", (e) => {
    const el = e.target.closest(".copy-hash");
    if (!el || !rootEl.contains(el)) return;
    e.preventDefault();
    e.stopPropagation();
    // The event never reaches the document, which is what closes an open menu
    contextMenu.hide();
    copy(el);
  }, true);
  rootEl.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const el = e.target.closest(".copy-hash");
    if (!el || !rootEl.contains(el)) return;
    e.preventDefault();
    e.stopPropagation();
    copy(el);
  }, true);
  rootEl.addEventListener("contextmenu", (e) => {
    const el = e.target.closest(".copy-hash");
    if (!el || !rootEl.contains(el) || !el.dataset.hash) return;
    e.preventDefault();
    e.stopPropagation();
    if (onContext) onContext(el.dataset.hash, e);
  }, true);
}

export class CommitsView {
  constructor() {
    this.api = api;
    this.tabId = null;
    this.currentVersion = "v3.0";
    this.commits = [];
    this.selectedCommitId = null;
    this.containerEl = null;
    this.currentPage = 1;
    this.currentQuery = "";
    this.hasPast = false;
    this.hasFuture = false;
    this.hasMore = false;
    this.nextPastCursor = null;
    this.nextFutureCursor = null;
    this.isLoadingTop = false;
    this.isLoadingBottom = false;
    this.listCollapsed = false;
    this.listLoaded = false;
    this.showingQueryHelp = false;
    this._listToken = 0;
    this._detailToken = 0;
    this._relToken = 0;
    this._debouncedSearch = null;
    this._datalistId = `commit-query-keys-${++nextDatalistId}`;
  }

  async render(containerEl, tabData) {
    this.containerEl = containerEl;
    this.tabId = tabData.id || null;
    this.currentVersion = tabData.version || "";
    // The tab is the whole truth: a tab without a search or a selection shows none, whatever
    // this view showed before
    this.selectedCommitId = tabData.commitId || null;
    this.currentQuery = tabData.query || "";
    this.listCollapsed = Boolean(tabData.listCollapsed);
    this.listLoaded = false;
    this.showingQueryHelp = Boolean(tabData.queryHelp);
    this._debouncedSearch?.cancel?.();

    containerEl.innerHTML = `
      <div class="commits-view-container${this.listCollapsed ? " list-collapsed" : ""}">
        <!-- Folded list: a rail on the left that unfolds it -->
        <button type="button" class="commits-list-rail" id="btn-commits-expand" title="Show the commit list and search" aria-label="Show the commit list and search">
          <span class="collapse-btn expand">${COLLAPSE_ICON}</span>
          <span class="commits-rail-label">Commits</span>
        </button>

        <!-- Commits List Column -->
        <div class="commits-list-col">
          <div class="commits-search-bar" style="display:flex;gap:6px;">
            <input type="text" id="commit-search-input" placeholder="Search subject, author, hash… or path:fs/ext4 in:v3.0 reviewer:name" style="flex:1;" list="${escapeHtml(this._datalistId)}" />
            <datalist id="${escapeHtml(this._datalistId)}"></datalist>
            <button type="button" class="code-btn commit-query-help" id="btn-commit-query-help" aria-pressed="false" title="Show commit search guide (keys, modes, and examples)">?</button>
            <button type="button" class="collapse-btn" id="btn-commits-collapse" title="Collapse the commit list" aria-label="Collapse the commit list">${COLLAPSE_ICON}</button>
          </div>
          <div class="commit-query-chips" id="commit-query-chips" hidden></div>
          <div class="commits-list" id="commit-list-container">
            <div style="padding:16px;color:var(--text-muted);">Loading commits...</div>
          </div>
        </div>

        <!-- Commit Detail Column -->
        <div class="commit-detail-col" id="commit-detail-container">${EMPTY_DETAIL_HTML}</div>
      </div>
    `;

    // One delegated listener covers every hash in the list, the detail pane and the diff panel
    attachHashCopy(containerEl, (hash, e) => {
      contextMenu.showCommitHashMenu(e.clientX, e.clientY, {
        hash,
        version: this.currentVersion,
        // A hash of a commit already in the timeline is inspected in place; anything else (a parent
        // commit outside the loaded range) falls back to the menu's own "open a tab" behaviour
        onView: (full) => this.selectLoadedCommit(full),
      });
    });

    // Release badge, Relations card links (H1-H3), and Commit Search Guide panel actions
    const detailContainer = containerEl.querySelector("#commit-detail-container");
    detailContainer.addEventListener("click", (e) => {
      if (this.onQueryHelpClick(e)) return;
      this.onFactsClick(e);
    });
    detailContainer.addEventListener("auxclick", (e) => {
      if (e.button === 1 && this.onFactsClick(e, true)) e.preventDefault();
    });

    containerEl.querySelector("#btn-commits-expand").onclick = () => this.setListCollapsed(false);
    containerEl.querySelector("#btn-commits-collapse").onclick = () => this.setListCollapsed(true);

    const searchInput = containerEl.querySelector("#commit-search-input");
    if (this.currentQuery && searchInput) {
      searchInput.value = this.currentQuery;
    }

    const debouncedSearch = debounce((q) => {
      this.persistTabState({ query: q });
      this.loadCommits(q, true);
    }, 250);
    this._debouncedSearch = debouncedSearch;
    searchInput.oninput = () => {
      this.renderQueryChips(searchInput.value);
      this.updateKeyCompletions(searchInput);
      debouncedSearch(searchInput.value.trim());
    };
    this.renderQueryChips(searchInput.value);
    containerEl.querySelector("#btn-commit-query-help").onclick = () => this.toggleQueryHelp();
    containerEl.querySelector("#commit-query-chips").addEventListener("click", (e) => {
      const x = e.target.closest("[data-token]");
      if (!x) return;
      // Removing a chip refines the list at once, and the URL reproduces the query (q=)
      debouncedSearch.cancel();
      const next = removeToken(searchInput.value, parseInt(x.dataset.token, 10));
      searchInput.value = next;
      this.renderQueryChips(next);
      this.updateKeyCompletions(searchInput);
      this.persistTabState({ query: next.trim() });
      this.loadCommits(next.trim(), true);
    });

    // The selected commit is what the reader came for: its detail is requested first (and at high
    // fetch priority) and the list or search loads beside it, so neither waits for the other. A
    // folded list is not loaded at all until it is unfolded.
    let detail = null;
    if (this.showingQueryHelp) {
      this.showQueryHelp({ persist: false });
    } else if (this.selectedCommitId) {
      detail = this.inspectCommit(this.selectedCommitId);
    }
    const list = this.listCollapsed ? null : this.loadCommits(this.currentQuery, true);
    await Promise.all([list, detail]);
  }

  /** Fold the list column to a rail on the left, or unfold it (loading it the first time). */
  async setListCollapsed(collapsed) {
    this.listCollapsed = collapsed;
    this.containerEl.querySelector(".commits-view-container")?.classList.toggle("list-collapsed", collapsed);
    this.persistTabState({ listCollapsed: collapsed || undefined });
    if (collapsed) return;
    this.containerEl.querySelector("#commit-search-input")?.focus();
    if (this.listLoaded) return;
    await this.loadCommits(this.currentQuery, true);
    if (!this.containerEl?.isConnected) return;
    this.containerEl.querySelector(".commit-card.active")?.scrollIntoView({ block: "nearest" });
  }

  /**
   * Record on this tab (and so in its URL, §5.26) what this view is showing. A view whose
   * element was replaced by a re-render is stale: its state is nobody's address any more.
   */
  persistTabState(patch) {
    if (!this.containerEl || !this.containerEl.isConnected) return null;
    return state.updateTabState(this.tabId, patch);
  }

  async loadCommits(query = "", reset = true) {
    const listContainer = this.containerEl.querySelector("#commit-list-container");
    // Only the latest load renders: an older search answering late must not replace a newer one
    const token = this._listToken = (this._listToken || 0) + 1;
    this.listLoaded = true;
    if (reset) {
      this.currentPage = 1;
      this.commits = [];
      this.currentQuery = query;
      this.hasMore = true;
      this.hasPast = false;
      this.hasFuture = false;
      this.nextPastCursor = null;
      this.nextFutureCursor = null;
      this.isLoadingTop = false;
      this.isLoadingBottom = false;
      listContainer.innerHTML = `<div style="padding:16px;color:var(--text-muted);">Loading commits...</div>`;
    }

    try {
      if (this.currentQuery && isStructured(this.currentQuery)) {
        // Structured query (H8): git log, downward pagination only
        const res = await this.api.queryCommits(this.currentVersion, queryParams(parseCommitQuery(this.currentQuery), this.currentPage, 50));
        if (token !== this._listToken || !this.containerEl?.isConnected) return;
        this.commits = res.commits || [];
        this.hasMore = Boolean(res.has_more);
      } else if (this.currentQuery) {
        const res = await this.api.getCommits(this.currentVersion, this.currentPage, 50, this.currentQuery);
        if (token !== this._listToken || !this.containerEl?.isConnected) return;
        const newCommits = res.commits || [];
        this.commits = newCommits;
        this.hasMore = newCommits.length === 50;
      } else {
        const res = await this.api.getCommitTimeline(this.currentVersion, 50, "past", null);
        if (token !== this._listToken || !this.containerEl?.isConnected) return;
        this.commits = res.timeline || [];
        this.hasPast = Boolean(res.has_past);
        this.hasFuture = Boolean(res.has_future);
        this.nextPastCursor = res.next_past_cursor;
        this.nextFutureCursor = res.next_future_cursor;
      }
      this.renderCommitList();
    } catch (e) {
      if (reset && token === this._listToken && this.containerEl?.isConnected) {
        listContainer.innerHTML = `<div style="color:var(--accent-red);padding:16px;">Failed: ${escapeHtml(e.message)}</div>`;
      }
    }
  }

  async loadMoreTop() {
    if (this.isLoadingTop || !this.hasFuture || this.currentQuery) return;
    const token = this._listToken;
    this.isLoadingTop = true;
    const topBtn = this.containerEl.querySelector("#btn-load-more-top");
    if (topBtn) {
      topBtn.textContent = "Loading...";
      topBtn.disabled = true;
    }

    const listContainer = this.containerEl.querySelector("#commit-list-container");
    const prevScrollHeight = listContainer.scrollHeight;
    const prevScrollTop = listContainer.scrollTop;

    try {
      const res = await this.api.getCommitTimeline(this.currentVersion, 50, "future", this.nextFutureCursor);
      if (token !== this._listToken || !this.containerEl?.isConnected) return;
      const newCommits = [...(res.timeline || [])].reverse();
      const known = new Set(this.commits.map((c) => c.commit_id ?? c.commit_hash));
      const fresh = newCommits.filter((c) => !known.has(c.commit_id ?? c.commit_hash));
      this.commits = [...fresh, ...this.commits];
      this.hasFuture = Boolean(res.has_future);
      this.nextFutureCursor = res.next_future_cursor;
      // Cleared before rendering: the new button is built from these flags, so a button rendered
      // while they still said "loading" would stay disabled and keep reading "Loading..."
      this.isLoadingTop = false;
      this.renderCommitList();
      listContainer.scrollTop = prevScrollTop + (listContainer.scrollHeight - prevScrollHeight);
    } catch (e) {
      if (token !== this._listToken || !this.containerEl?.isConnected) return;
      console.error("Failed to load more commits (top):", e);
      this.isLoadingTop = false;
      if (topBtn) {
        topBtn.textContent = "Failed to load - Retry";
        topBtn.disabled = false;
      }
    } finally {
      if (token === this._listToken) this.isLoadingTop = false;
    }
  }

  async loadMoreBottom() {
    if (this.isLoadingBottom) return;
    const token = this._listToken;
    this.isLoadingBottom = true;
    const bottomBtn = this.containerEl.querySelector("#btn-load-more-bottom");
    if (bottomBtn) {
      bottomBtn.textContent = "Loading...";
      bottomBtn.disabled = true;
    }

    try {
      const known = new Set(this.commits.map((c) => c.commit_id ?? c.commit_hash));
      if (this.currentQuery && isStructured(this.currentQuery)) {
        const nextPage = this.currentPage + 1;
        const res = await this.api.queryCommits(this.currentVersion, queryParams(parseCommitQuery(this.currentQuery), nextPage, 50));
        if (token !== this._listToken || !this.containerEl?.isConnected) return;
        this.currentPage = nextPage;
        this.commits.push(...(res.commits || []).filter((c) => !known.has(c.commit_id ?? c.commit_hash)));
        this.hasMore = Boolean(res.has_more);
      } else if (this.currentQuery) {
        const nextPage = this.currentPage + 1;
        const res = await this.api.getCommits(this.currentVersion, nextPage, 50, this.currentQuery);
        if (token !== this._listToken || !this.containerEl?.isConnected) return;
        this.currentPage = nextPage;
        const newCommits = res.commits || [];
        this.commits.push(...newCommits.filter((c) => !known.has(c.commit_id ?? c.commit_hash)));
        this.hasMore = newCommits.length === 50;
      } else {
        const res = await this.api.getCommitTimeline(this.currentVersion, 50, "past", this.nextPastCursor);
        if (token !== this._listToken || !this.containerEl?.isConnected) return;
        const newCommits = res.timeline || [];
        this.commits.push(...newCommits.filter((c) => !known.has(c.commit_id ?? c.commit_hash)));
        this.hasPast = Boolean(res.has_past);
        this.nextPastCursor = res.next_past_cursor;
      }
      // Cleared before rendering, so the next "Load 50 More Commits" button is enabled (see loadMoreTop)
      this.isLoadingBottom = false;
      this.renderCommitList();
    } catch (e) {
      if (token !== this._listToken || !this.containerEl?.isConnected) return;
      console.error("Failed to load more commits (bottom):", e);
      this.isLoadingBottom = false;
      if (bottomBtn) {
        bottomBtn.textContent = "Failed to load - Retry";
        bottomBtn.disabled = false;
      }
    } finally {
      if (token === this._listToken) this.isLoadingBottom = false;
    }
  }

  renderCommitList() {
    const listContainer = this.containerEl.querySelector("#commit-list-container");
    listContainer.innerHTML = "";

    // Top pagination button (timeline mode when there are commits above)
    if (!this.currentQuery && this.hasFuture) {
      const topBtn = document.createElement("button");
      topBtn.type = "button";
      topBtn.className = "code-btn";
      topBtn.id = "btn-load-more-top";
      topBtn.style.width = "100%";
      topBtn.style.margin = "0 0 12px 0";
      topBtn.textContent = this.isLoadingTop ? "Loading..." : "Load 50 More Commits";
      topBtn.disabled = this.isLoadingTop;
      topBtn.onclick = () => this.loadMoreTop();
      listContainer.appendChild(topBtn);
    }

    if (this.commits.length === 0) {
      const emptyDiv = document.createElement("div");
      emptyDiv.style.cssText = "padding:16px;color:var(--text-muted);";
      emptyDiv.textContent = this.currentQuery ? "No matching commits found." : "No commits found.";
      listContainer.appendChild(emptyDiv);
      return;
    }

    this.commits.forEach((c) => {
      const card = document.createElement("div");
      const isSelected = Boolean(this.selectedCommitId)
        && (c.commit_id === this.selectedCommitId || c.commit_hash === this.selectedCommitId);
      card.className = `commit-card ${isSelected ? "active" : ""}`;

      const dateStr = c.author_date ? new Date(c.author_date * 1000).toISOString().split("T")[0] : "";
      const hashShort = (c.commit_hash || "0000000").substring(0, 7);
      const authorName = c.author?.name || c.author_name || "Unknown";
      const authorIdentifier = c.author?.email || c.author_email || authorName;

      card.innerHTML = `
        <div class="commit-subject">${escapeHtml(c.subject || "No subject")}</div>
        <div class="commit-meta">
          <span class="commit-author-link" style="color:var(--text-secondary);cursor:pointer;transition:color 0.15s;" title="View developer profile: ${escapeHtml(authorName)}">${escapeHtml(authorName)}</span>
          <div style="display:flex;gap:6px;align-items:center;">
            <span>${escapeHtml(dateStr)}</span>
            ${hashHtml(c.commit_hash, { short: true })}
          </div>
        </div>
      `;

      const authorLink = card.querySelector(".commit-author-link");
      if (authorLink) {
        authorLink.onmouseenter = () => { authorLink.style.color = "var(--accent-blue)"; };
        authorLink.onmouseleave = () => { authorLink.style.color = "var(--text-secondary)"; };
        authorLink.onclick = (e) => {
          e.stopPropagation();
          showPersonModal(this.currentVersion, authorIdentifier);
        };
      }

      card.onclick = () => {
        this.selectedCommitId = c.commit_id || c.commit_hash;
        this.containerEl.querySelectorAll(".commit-card").forEach((x) => x.classList.remove("active"));
        card.classList.add("active");
        this.inspectCommit(this.selectedCommitId);
      };

      card.addEventListener("auxclick", (e) => {
        if (e.button === 1) {
          e.preventDefault();
          e.stopPropagation();
          state.openTab({
            type: "commits",
            title: `Commit ${hashShort}`,
            commitId: c.commit_hash || c.commit_id,
            listCollapsed: true,
            forceNew: true
          });
        }
      });

      listContainer.appendChild(card);
    });

    // Bottom pagination button
    const showBottomBtn = (!this.currentQuery && this.hasPast) || (this.currentQuery && this.hasMore);
    if (showBottomBtn) {
      const bottomBtn = document.createElement("button");
      bottomBtn.type = "button";
      bottomBtn.className = "code-btn";
      bottomBtn.id = "btn-load-more-bottom";
      bottomBtn.style.width = "100%";
      bottomBtn.style.margin = "12px 0 24px 0";
      bottomBtn.textContent = this.isLoadingBottom ? "Loading..." : "Load 50 More Commits";
      bottomBtn.disabled = this.isLoadingBottom;
      bottomBtn.onclick = () => this.loadMoreBottom();
      listContainer.appendChild(bottomBtn);
    }
    // Relation chips (H1): one batched request for the cards just rendered
    clearTimeout(this.chipTimer);
    this.chipTimer = setTimeout(() => this.decorateCardsWithRelations(), 300);
  }

  async toggleCommitDiff(commitHash, btn, panel) {
    if (!panel.hidden) {
      panel.hidden = true;
      btn.textContent = "± Show changes";
      return;
    }
    panel.hidden = false;
    btn.textContent = "± Hide changes";
    if (panel.dataset.loaded === commitHash) return;
    panel.innerHTML = `<div class="cdiff-status">Loading diff…</div>`;
    try {
      const diff = await this.api.getCommitDiff(this.currentVersion, commitHash);
      if (!panel.isConnected) return;
      panel.dataset.loaded = commitHash;
      this.renderCommitDiff(panel, diff);
    } catch (e) {
      if (!panel.isConnected) return;
      panel.innerHTML = `<div class="cdiff-status" style="color:var(--accent-red);">Failed to load diff: ${escapeHtml(e.message)}</div>`;
    }
    panel.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  renderCommitDiff(panel, diff) {
    const files = diff.files || [];
    const short = (h) => (h || "").slice(0, 8);
    const base = diff.parent_hash ? `vs ${diff.is_merge ? "first parent " : ""}${hashHtml(diff.parent_hash, { short: true })}` : "root commit";
    let html = `<div class="cdiff-summary">
      <span>${files.length} file${files.length === 1 ? "" : "s"} changed</span>
      <span class="cdiff-add">+${diff.additions}</span><span class="cdiff-del">−${diff.deletions}</span>
      <span class="cdiff-muted">${base}</span>
      ${diff.truncated ? `<span class="cdiff-muted" title="Very large commit: only the first part of the diff is shown">(truncated)</span>` : ""}
      <span class="cdiff-muted cdiff-hint">Click a line to open the file there</span>
    </div>`;

    files.forEach((f, fi) => {
      const hunks = f.hunks || [];
      const rows = hunks.reduce((n, h) => n + (h.lines || []).length, 0);
      const pathLabel = f.status === "R" && f.old_path !== f.path
        ? `${escapeHtml(f.old_path)} → ${escapeHtml(f.path)}`
        : escapeHtml(f.path);
      html += `<details class="cdiff-file" data-fi="${fi}" ${rows <= AUTO_EXPAND_ROWS && fi < 25 ? "open" : ""}>
        <summary>
          <span class="cdiff-status-badge" style="color:${STATUS_COLORS[f.status] || "var(--text-secondary)"};">${escapeHtml(f.status)}</span>
          <span class="cdiff-path">${pathLabel}</span>
          <span class="cdiff-add">+${f.additions}</span><span class="cdiff-del">−${f.deletions}</span>
          <button type="button" class="code-btn cdiff-open" data-fi="${fi}" title="Open the file at the first change">Open ↗</button>
        </summary>
        <div class="cdiff-body">`;
      if (f.binary) {
        html += `<div class="cdiff-status">Binary file</div>`;
      } else if (!hunks.length) {
        html += `<div class="cdiff-status">${f.truncated ? "Diff omitted (commit too large)" : "No content changes (mode or rename only)"}</div>`;
      }
      hunks.forEach((h, hi) => {
        html += `<div class="cdiff-hunk" data-fi="${fi}" data-hi="${hi}" title="Open at this change">@@ -${h.old_start},${h.old_count} +${h.new_start},${h.new_count} @@ <span>${escapeHtml(h.heading)}</span></div>`;
        (h.lines || []).forEach(([k, oldNo, newNo, text], li) => {
          const cls = k === "+" ? "add" : k === "-" ? "del" : "ctx";
          html += `<div class="cdiff-row ${cls}" data-fi="${fi}" data-hi="${hi}" data-li="${li}"><span class="cdiff-ln">${oldNo ?? ""}</span><span class="cdiff-ln">${newNo ?? ""}</span><span class="cdiff-sign">${k === " " ? "" : k}</span><span class="cdiff-text">${escapeHtml(text)}</span></div>`;
        });
      });
      if (f.truncated && hunks.length) html += `<div class="cdiff-status">… diff truncated</div>`;
      html += `</div></details>`;
    });
    if (!files.length) html += `<div class="cdiff-status">This commit has no file changes against its parent.</div>`;
    panel.innerHTML = html;

    const handle = (e) => {
      const el = e.target.closest(".cdiff-row, .cdiff-hunk, .cdiff-open");
      if (!el || !panel.contains(el)) return;
      if (e.type === "auxclick" && e.button !== 1) return;
      // Let users select diff text without being navigated away
      if (e.type === "click" && el.classList.contains("cdiff-row") && window.getSelection()?.toString()) return;
      e.preventDefault();
      e.stopPropagation();
      const f = files[parseInt(el.dataset.fi, 10)];
      if (!f) return;
      const forceNew = e.type === "auxclick" || e.ctrlKey || e.metaKey;
      if (el.classList.contains("cdiff-row")) {
        const lineEntry = f.hunks?.[parseInt(el.dataset.hi, 10)]?.lines?.[parseInt(el.dataset.li, 10)];
        if (!lineEntry) return;
        const [k, oldNo, newNo] = lineEntry;
        if (k === "-") this.openChange(diff, f, "-", oldNo, forceNew);
        else this.openChange(diff, f, "+", newNo, forceNew);
      } else {
        const h = el.classList.contains("cdiff-hunk") ? f.hunks?.[parseInt(el.dataset.hi, 10)] : f.hunks?.[0];
        this.openHunk(diff, f, h, forceNew);
      }
    };
    panel.addEventListener("click", handle);
    panel.addEventListener("auxclick", handle);
  }

  /** Open a hunk at its first changed line (on the old side for deletions). */
  openHunk(diff, file, hunk, forceNew) {
    if (!hunk) {
      this.openChange(diff, file, file.status === "D" ? "-" : "+", 1, forceNew);
      return;
    }
    const lines = hunk.lines || [];
    const added = lines.find(([k]) => k === "+");
    const removed = lines.find(([k]) => k === "-");
    if (added || !removed) this.openChange(diff, file, "+", added ? added[2] : hunk.new_start, forceNew);
    else this.openChange(diff, file, "-", removed[1], forceNew);
  }

  /** "+"/context lines open the file at the commit; "-" lines open it at the parent with the removed lines marked. */
  openChange(diff, file, side, line, forceNew) {
    const removedSide = side === "-" || file.status === "D";
    const commitTarget = diff?.commit_hash || this.selectedCommitId || this.currentVersion || state.activeVersion();
    const version = removedSide ? (diff?.parent_hash || `${commitTarget}~1`) : commitTarget;
    if (!version) {
      toast.info("This line has no previous version (root commit).");
      return;
    }
    const path = removedSide ? (file.old_path || file.path) : file.path;
    state.syncVersionFromTab(version);
    state.setSelectedVersion(version);
    state.openTab({
      type: "code",
      title: path.split("/").pop(),
      path,
      version,
      cursorLine: Math.max(1, line || 1),
      diffMarks: { kind: removedSide ? "del" : "add", commit: commitTarget, ranges: changedRanges(file, removedSide ? "-" : "+") },
      forceNew: Boolean(forceNew),
    });
  }

  /** Select and inspect a commit whose card is in the loaded timeline; false when it is not. */
  selectLoadedCommit(hash) {
    const idx = this.commits.findIndex((c) => c.commit_hash === hash);
    if (idx === -1) return false;
    const c = this.commits[idx];
    this.selectedCommitId = c.commit_id || c.commit_hash;
    const cards = this.containerEl.querySelectorAll(".commit-card");
    cards.forEach((x) => x.classList.remove("active"));
    // renderCommitList() may prepend a "Load 50 More Commits" button, so cards are matched by hash
    const card = Array.from(cards).find((x) => x.querySelector(`.copy-hash[data-hash="${cssEsc(hash)}"]`));
    if (card) {
      card.classList.add("active");
      card.scrollIntoView({ block: "nearest" });
    }
    this.inspectCommit(this.selectedCommitId);
    return true;
  }

  /** Chips of the recognized query keys under the search box (H8); each one removes its token. */
  renderQueryChips(text) {
    const box = this.containerEl?.querySelector("#commit-query-chips");
    if (!box) return;
    const q = parseCommitQuery(text);
    box.hidden = !q.chips.length;
    box.innerHTML = q.chips.map((c) => `<span class="cq-chip" title="${escapeHtml(KEY_HELP[c.key] || "")}"><b>${escapeHtml(c.key)}:</b>${escapeHtml(c.value)}<button type="button" data-token="${c.index}" title="Remove this filter" aria-label="Remove ${escapeHtml(c.key)} filter">×</button></span>`).join("")
      + (q.text ? `<span class="cq-chip text" title="Subject or message text"><b>text:</b>${escapeHtml(q.text)}</span>` : "");
  }

  /** Key suggestions while the last word is a known key's prefix (the input's datalist). */
  updateKeyCompletions(input) {
    const list = this.containerEl?.querySelector(`#${this._datalistId}`) || this.containerEl?.querySelector("datalist");
    if (!list) return;
    const words = input.value.split(/\s+/);
    const last = words.pop() || "";
    const head = words.length ? `${words.join(" ")} ` : "";
    list.innerHTML = completeKey(last).map((k) => `<option value="${escapeHtml(head + k)}"></option>`).join("");
  }

  setQueryHelpActive(active) {
    this.showingQueryHelp = Boolean(active);
    const btn = this.containerEl?.querySelector("#btn-commit-query-help");
    if (btn) {
      btn.classList.toggle("active", this.showingQueryHelp);
      btn.setAttribute("aria-pressed", String(this.showingQueryHelp));
    }
  }

  toggleQueryHelp() {
    if (this.showingQueryHelp) this.hideQueryHelp();
    else this.showQueryHelp();
  }

  showQueryHelp({ persist = true } = {}) {
    const detailEl = this.containerEl?.querySelector("#commit-detail-container");
    if (!detailEl) return;
    this._detailToken = (this._detailToken || 0) + 1;
    this.factsAbort?.abort();
    this.setQueryHelpActive(true);
    const selected = this.selectedCommitId
      ? this.commits.find((c) => c.commit_id === this.selectedCommitId || c.commit_hash === this.selectedCommitId)
      : null;
    const hash = selected?.commit_hash
      || (typeof this.selectedCommitId === "string" && /^[0-9a-f]{7,40}$/i.test(this.selectedCommitId) ? this.selectedCommitId : "");
    detailEl.innerHTML = queryHelpHtml({
      hasSelectedCommit: Boolean(this.selectedCommitId),
      selectedCommitLabel: hash ? hash.slice(0, 8) : "",
    });
    detailEl.scrollTop = 0;
    if (persist) this.persistTabState({ queryHelp: true });
  }

  hideQueryHelp({ persist = true } = {}) {
    this.setQueryHelpActive(false);
    if (persist) this.persistTabState({ queryHelp: undefined });
    if (this.selectedCommitId) {
      this.inspectCommit(this.selectedCommitId);
      return;
    }
    const detailEl = this.containerEl?.querySelector("#commit-detail-container");
    if (detailEl) detailEl.innerHTML = EMPTY_DETAIL_HTML;
  }

  onQueryHelpClick(e) {
    if (e.target.closest(".cq-help-close")) {
      e.preventDefault();
      this.hideQueryHelp();
      return true;
    }
    const keyBtn = e.target.closest("[data-insert-key]");
    if (keyBtn) {
      e.preventDefault();
      this.insertQueryKey(keyBtn.dataset.insertKey);
      return true;
    }
    const exBtn = e.target.closest("[data-example]");
    if (exBtn) {
      e.preventDefault();
      this.applyQueryExample(exBtn.dataset.example);
      return true;
    }
    return false;
  }

  insertQueryKey(key) {
    const input = this.containerEl?.querySelector("#commit-search-input");
    if (!input) return;
    const cur = input.value.trimEnd();
    input.value = cur ? `${cur} ${key}` : key;
    this.renderQueryChips(input.value);
    this.updateKeyCompletions(input);
    input.focus();
    if (typeof input.setSelectionRange === "function") {
      const end = input.value.length;
      input.setSelectionRange(end, end);
    }
  }

  applyQueryExample(query) {
    const input = this.containerEl?.querySelector("#commit-search-input");
    if (!input) return;
    const q = String(query || "").trim();
    this._debouncedSearch?.cancel?.();
    input.value = q;
    this.renderQueryChips(q);
    this.updateKeyCompletions(input);
    this.persistTabState({ query: q });
    this.loadCommits(q, true);
  }

  /** Release badge (H3), merge links and Relations card (H1/H2) of the inspected commit; `token` drops stale answers. */
  loadCommitHistoryFacts(detailEl, hash, token, commitObj = null) {
    this.factsAbort?.abort();
    const controller = new AbortController();
    this.factsAbort = controller;
    const live = () => token === this._detailToken && detailEl.isConnected;
    this.loadMergeLinks(detailEl, hash, token, controller.signal);
    const badgeEl = detailEl.querySelector("#commit-release-badge");
    this.api.getCommitRelease(this.currentVersion, hash, {
      signal: controller.signal,
      onProgress: (p) => { if (live() && badgeEl) badgeEl.innerHTML = `<span class="release-badge pending">Indexing releases… ${escapeHtml(progressLabel(p))}</span>`; },
    }).then((info) => {
      if (!live() || !badgeEl) return;
      badgeEl.innerHTML = releaseBadgeHtml(info);
    }).catch((err) => {
      if (err?.name === "AbortError" || !live() || !badgeEl) return;
      badgeEl.innerHTML = `<span class="release-badge unknown" title="${escapeHtml(err.message)}">First release unknown</span>`;
    });
    const body = detailEl.querySelector("#commit-relations-body");
    const countEl = detailEl.querySelector("#commit-relations-count");
    this.api.getCommitRelations(this.currentVersion, hash, {
      signal: controller.signal,
      onProgress: (p) => { if (live() && body) body.innerHTML = `<span class="rel-loading">Indexing commit relations (first use)… ${escapeHtml(progressLabel(p))}</span>`; },
    }).then((rel) => {
      if (!live() || !body) return;
      const repo = this.api?.repo || state.activeRepo();
      const html = relationsHtml(rel, { showCve: hasFeature(repo, "cve"), showMail: hasFeature(repo, "mail") });
      body.innerHTML = html || '<span class="rel-none">No Fixes:, revert or backport relation, and no Cc: stable.</span>';
      if (countEl) countEl.textContent = relationsCount(rel) ? `(${relationsCount(rel)})` : "";
      if (Array.isArray(rel?.linked_emails) && rel.linked_emails.length && commitObj && !(commitObj.linked_emails?.length)) {
        commitObj.linked_emails = rel.linked_emails;
        const mailBodyEl = detailEl.querySelector("#commit-linked-emails-body");
        if (mailBodyEl) {
          mailBodyEl.innerHTML = this.renderLinkedEmailsHtml(commitObj);
          this.wireLinkedEmailsEvents(detailEl, commitObj);
        }
        const mailCountEl = detailEl.querySelector("#commit-mail-card .m-card-title span");
        if (mailCountEl) mailCountEl.textContent = `✉ Mailing List Discussions & Patches (${rel.linked_emails.length})`;
      }
    }).catch((err) => {
      if (err?.name === "AbortError" || !live() || !body) return;
      body.innerHTML = `<span class="rel-none">Relations unavailable: ${escapeHtml(err.message)}</span>`;
    });
  }

  /** "Merged by <sha12>" chip and, on a merge, the first page of its "Merged commits" card (lazy, never cached in the commit detail). */
  loadMergeLinks(detailEl, hash, token, signal) {
    const live = () => token === this._detailToken && detailEl.isConnected;
    const chipEl = detailEl.querySelector("#commit-merged-by");
    if (chipEl) {
      this.api.getCommitMergedBy(this.currentVersion, hash, { signal }).then((info) => {
        if (!live()) return;
        const repo = this.api?.repo || state.activeRepo();
        chipEl.innerHTML = mergedByChipHtml(info, { showMail: hasFeature(repo, "mail") });
      }).catch((err) => {
        if (err?.name === "AbortError" || !live()) return;
        chipEl.innerHTML = `<span class="merged-by-chip unknown" title="${escapeHtml(err.message)}">Merged by: unknown</span>`;
      });
    }
    this._mergeMembers = { detailEl, hash, token, signal };
    if (detailEl.querySelector("#commit-merge-members-body")) this.loadMergeMembersPage(0);
  }

  /** One page of the "Merged commits (N)" card of the inspected merge. */
  loadMergeMembersPage(offset) {
    const ctx = this._mergeMembers;
    if (!ctx) return;
    const { detailEl, hash, token, signal } = ctx;
    const body = detailEl.querySelector("#commit-merge-members-body");
    const countEl = detailEl.querySelector("#commit-merge-members-count");
    if (!body) return;
    const live = () => token === this._detailToken && detailEl.isConnected;
    this.api.getMergeMembers(this.currentVersion, hash, { limit: 50, offset, signal }).then((page) => {
      if (!live()) return;
      body.innerHTML = mergeMembersBodyHtml(page);
      if (countEl) countEl.textContent = mergeMembersCount(page);
    }).catch((err) => {
      if (err?.name === "AbortError" || !live()) return;
      body.innerHTML = `<span class="rel-none">Merged commits unavailable: ${escapeHtml(err.message)}</span>`;
    });
  }

  /** Clicks inside the Relations card and the release badge (delegated from the detail container). */
  onFactsClick(e, forceNew = false) {
    const badge = e.target.closest(".release-badge[data-tag]");
    if (badge && !forceNew) {
      // Like every header pick, selecting the release switches no tab (§5.13)
      state.setSelectedVersion(badge.dataset.tag);
      toast.info(`Selected ${badge.dataset.tag} in the header`);
      return true;
    }
    const pager = e.target.closest(".merge-pager[data-merge-page]");
    if (pager && !forceNew) {
      this.loadMergeMembersPage(Number(pager.dataset.mergePage) || 0);
      return true;
    }
    const openList = e.target.closest(".merge-open-list[data-query]");
    if (openList && !forceNew) {
      this.setListCollapsed(false);
      this.applyQueryExample(openList.dataset.query);
      return true;
    }
    const link = e.target.closest(".rel-subject[data-inspect]");
    if (link) {
      e.preventDefault();
      const hash = link.dataset.inspect;
      if (forceNew || e.ctrlKey || e.metaKey) {
        state.openTab({ type: "commits", title: `Commit ${hash.slice(0, 7)}`, commitId: hash, listCollapsed: true, forceNew: true });
      } else if (!this.selectLoadedCommit(hash)) {
        this.selectedCommitId = hash;
        this.inspectCommit(hash);
      }
      return true;
    }
    const cve = e.target.closest(".rel-cve[data-cve]");
    if (cve && hasFeature(this.api?.repo, "cve")) {
      e.preventDefault();
      const cveId = cve.dataset.cve;
      const cveYear = cveYearFromId(cveId);
      state.openTab({ type: "cve", title: `CVE · ${cveId}`, sel: cveId, ...(cveYear ? { cveYear } : {}), forceNew: forceNew || e.ctrlKey || e.metaKey });
      return true;
    }
    const mail = e.target.closest(".rel-mail[data-mid]");
    if (mail && hasFeature(this.api?.repo, "mail")) {
      e.preventDefault();
      state.openTab({ type: "mail", title: "LKML thread", messageId: mail.dataset.mid, forceNew: forceNew || e.ctrlKey || e.metaKey });
      return true;
    }
    return false;
  }

  /** Relation chips on the cards of the loaded timeline (H1), fetched in one batch per render. */
  async decorateCardsWithRelations() {
    const relToken = ++this._relToken;
    const listToken = this._listToken;
    const cards = [...(this.containerEl?.querySelectorAll(".commit-card") || [])];
    this.relationCounts = this.relationCounts || new Map();
    const missing = [];
    for (const card of cards) {
      const hash = card.querySelector(".copy-hash")?.dataset.hash;
      if (hash && !this.relationCounts.has(hash)) missing.push(hash);
    }
    if (missing.length) {
      try {
        const res = await this.api.getRelationCounts(this.currentVersion, missing.slice(0, 200));
        if (relToken !== this._relToken || listToken !== this._listToken || !this.containerEl?.isConnected) return;
        for (const h of missing) this.relationCounts.set(h, res?.results?.[h] || null);
      } catch {
        return;
      }
    }
    if (relToken !== this._relToken || listToken !== this._listToken || !this.containerEl?.isConnected) return;
    for (const card of this.containerEl?.querySelectorAll(".commit-card") || []) {
      const hash = card.querySelector(".copy-hash")?.dataset.hash;
      const html = relationChipsHtml(this.relationCounts.get(hash));
      let holder = card.querySelector(".rel-chips");
      if (!html) {
        holder?.remove();
        continue;
      }
      if (!holder) {
        holder = document.createElement("div");
        holder.className = "rel-chips";
        card.appendChild(holder);
      }
      holder.innerHTML = html;
    }
  }

  async inspectCommit(commitIdOrHash) {
    this.setQueryHelpActive(false);
    const detailEl = this.containerEl.querySelector("#commit-detail-container");
    detailEl.innerHTML = `<div style="color:var(--text-muted);">Loading commit details...</div>`;
    // Only the latest selection renders: a commit clicked while another is loading wins
    const token = this._detailToken = (this._detailToken || 0) + 1;

    try {
      const c = await this.api.getCommitDetail(this.currentVersion, commitIdOrHash);
      if (token !== this._detailToken || !this.containerEl?.isConnected) return;
      // The commit on screen is recorded on the tab by its hash, never by the integer
      // commit_id: a shared link has to survive a database rebuild (§5.26)
      this.persistTabState({ commitId: c.commit_hash || String(commitIdOrHash), queryHelp: undefined });
      const dateStr = c.author_date ? new Date(c.author_date * 1000).toUTCString() : "";
      const safeLoreUrl = safeHttpUrl(c.lore_url);

      detailEl.innerHTML = `
        <div class="commit-header">
          <div class="commit-detail-title">${escapeHtml(c.subject || "Commit")}</div>
          <div class="commit-detail-meta">
            <div><strong>Author:</strong> <span class="commit-detail-author-link" style="color:var(--accent-blue);cursor:pointer;text-decoration:underline;" title="Click to view developer profile">${escapeHtml(c.author?.name || c.author_name)} &lt;${escapeHtml(c.author?.email || c.author_email)}&gt;</span></div>
            <div><strong>Date:</strong> ${escapeHtml(dateStr)}</div>
            <div><strong>Hash:</strong> ${hashHtml(c.commit_hash)}</div>
            <div class="commit-release" id="commit-release-badge"><span class="release-badge pending">First released in …</span></div>
            <div class="commit-merged-by" id="commit-merged-by"><span class="merged-by-chip pending">Merged by …</span></div>
            ${safeLoreUrl ? `<div><a href="${escapeHtml(safeLoreUrl)}" target="_blank" rel="noopener noreferrer" class="lore-link">lore.kernelinfo.org LKML Thread ↗</a></div>` : ""}
            <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
              <button type="button" class="code-btn active" id="btn-explore-commit" style="font-size:var(--fs-11, 11px);padding:4px 10px;">
                🔍 Explore Files at this Commit (${escapeHtml((c.commit_hash || "").slice(0, 8))})
              </button>
              <button type="button" class="code-btn" id="btn-copy-commit-link" style="font-size:var(--fs-11, 11px);padding:4px 10px;" title="Copy versionless deep link to this commit">
                🔗 Copy link
              </button>
              ${hasFeature(this.api?.repo || state.activeRepo(), "nodemap") ? `<button type="button" class="code-btn" id="btn-commit-impact-map" style="font-size:var(--fs-11, 11px);padding:4px 10px;" title="Auto-generate a NodeMap Impact Map for this commit">
                🕸 Impact Map
              </button>` : ""}
            </div>
          </div>
        </div>

        <!-- Mailing List Discussions & Linked Emails -->
        ${hasFeature(this.api?.repo, "mail") ? `<div class="m-card" style="margin-bottom:16px;" id="commit-mail-card">
          <div class="m-card-title" style="display:flex;justify-content:space-between;align-items:center;">
            <span>✉ Mailing List Discussions &amp; Patches (${(c.linked_emails || []).length})</span>
            <button type="button" class="code-btn" id="btn-open-ml-search" style="font-size:var(--fs-10, 10px);padding:2px 8px;" title="Search LKML for this commit subject">
              Search LKML ↗
            </button>
          </div>
          <div id="commit-linked-emails-body" style="display:flex;flex-direction:column;gap:6px;font-size:var(--fs-11, 11px);">
            ${this.renderLinkedEmailsHtml(c)}
          </div>
        </div>` : ""}

        <!-- Contributors & Signoffs (Trailers) -->
        ${(() => {
          const contribList = Array.isArray(c.contributors) && c.contributors.length > 0 ? c.contributors : (Array.isArray(c.trailers) ? c.trailers : []);
          if (!contribList.length) return "";
          return `
            <div class="m-card" style="margin-bottom:16px;">
              <div class="m-card-title">Contributors &amp; Signoffs (${contribList.length})</div>
              <div style="display:flex;flex-direction:column;gap:6px;font-size:var(--fs-11, 11px);">
                ${contribList.map((contrib) => {
                  const roles = Array.isArray(contrib.roles) ? contrib.roles : [contrib.role_name || (contrib.role_type === 4 ? "Signed-off-by" : (contrib.role_type === 5 ? "Reviewed-by" : (contrib.role_type === 6 ? "Acked-by" : (contrib.role_type === 8 ? "Reported-by" : "Contributor"))))];
                  const badgesHtml = roles.map((role) => {
                    let color = "var(--accent-blue)";
                    if (role.toLowerCase().includes("signed-off")) color = "var(--accent-green)";
                    else if (role.toLowerCase().includes("reported") || role.toLowerCase().includes("suggested")) color = "var(--accent-orange)";
                    else if (role.toLowerCase().includes("co-developed")) color = "var(--diff-rename-fg)";
                    return `<span style="color:${color};font-weight:bold;font-size:var(--fs-10, 10px);background:rgba(255,255,255,0.05);padding:2px 6px;border-radius:3px;border:1px solid rgba(255,255,255,0.1);">${escapeHtml(role)}</span>`;
                  }).join(" ");

                  const contribId = contrib.email || contrib.name;
                  return `
                    <div class="commit-contributor-item" data-person="${escapeHtml(contribId)}" style="display:flex;justify-content:space-between;align-items:center;padding:6px 10px;background:var(--bg-tertiary);border-radius:4px;cursor:pointer;transition:background 0.15s;" title="Click to view developer profile">
                      <span><strong style="color:var(--accent-blue);">${escapeHtml(contrib.name)}</strong> &lt;${escapeHtml(contrib.email || "")}&gt;</span>
                      <div style="display:flex;gap:4px;align-items:center;">${badgesHtml}</div>
                    </div>
                  `;
                }).join("")}
              </div>
            </div>
          `;
        })()}

        <!-- Full Commit Message -->
        <div class="m-card">
          <div class="m-card-title">Commit Message</div>
          <pre style="font-family:var(--font-mono);font-size:var(--fs-12, 12px);white-space:pre-wrap;color:var(--text-primary);line-height:1.4;">${escapeHtml(c.message || c.subject)}</pre>
        </div>

        <!-- Relations: Fixes / Fixed by / Reverts / backports (H1, H2) -->
        <div class="m-card" id="commit-relations-card">
          <div class="m-card-title">Relations <span class="rel-count" id="commit-relations-count"></span></div>
          <div id="commit-relations-body" class="rel-body"><span class="rel-loading">Looking for related commits…</span></div>
        </div>

        ${c.is_merge ? `<!-- Commits this merge brought in (mainline merge lines, else Git) -->
        <div class="m-card" id="commit-merge-members-card">
          <div class="m-card-title">Merged commits <span class="rel-count" id="commit-merge-members-count"></span></div>
          <div id="commit-merge-members-body" class="rel-body"><span class="rel-loading">Listing the commits this merge brought in…</span></div>
        </div>` : ""}

        <!-- Modified Files -->
        <div class="m-card">
          <div class="m-card-title">
            Modified Files (${c.files?.length || 0}${c.files_truncated ? "+" : ""})
            ${c.files_source === "git" ? `<span style="color:var(--text-muted);font-weight:normal;font-size:var(--fs-10, 10px);margin-left:6px;" title="A merge records no tree delta of its own, so its change set is resolved from Git against the first parent - the same comparison the diff below shows">resolved from Git${c.is_merge ? " (merge, vs first parent)" : ""}</span>` : ""}
          </div>
          <div style="display:flex;flex-direction:column;gap:6px;font-family:var(--font-mono);font-size:var(--fs-11, 11px);">
            ${
              Array.isArray(c.files) && c.files.length > 0
                ? c.files.map((f) => `
                    <div style="display:flex;gap:8px;align-items:center;">
                      <span style="font-weight:bold;color:${STATUS_COLORS[f.change_type] || "var(--accent-green)"};">[${escapeHtml(f.change_type)}]</span>
                      <span class="commit-file-link" data-path="${escapeHtml(f.file)}" data-status="${escapeHtml(f.change_type)}" style="color:var(--accent-blue);cursor:pointer;">${escapeHtml(f.file)}</span>
                    </div>
                  `).join("")
                : `<span style="color:var(--text-muted);">This commit changes no files against its parent</span>`
            }
            ${c.files_truncated ? `<span style="color:var(--text-muted);">… list truncated</span>` : ""}
          </div>
        </div>

        <!-- Inline diff of the commit (loaded on demand) -->
        <div class="commit-diff-section">
          <button type="button" class="code-btn" id="btn-commit-diff" title="Show the lines this commit changed; click a line to open the file there">± Show changes</button>
          <div class="commit-diff-panel" id="commit-diff-panel" hidden></div>
        </div>
      `;

      const diffBtn = detailEl.querySelector("#btn-commit-diff");
      const diffPanel = detailEl.querySelector("#commit-diff-panel");
      if (diffBtn && diffPanel && c.commit_hash) {
        diffBtn.onclick = () => this.toggleCommitDiff(c.commit_hash, diffBtn, diffPanel);
      }

      // Author and Contributor profile click handlers
      const authorDetailLink = detailEl.querySelector(".commit-detail-author-link");
      if (authorDetailLink) {
        authorDetailLink.onclick = () => {
          showPersonModal(this.currentVersion, c.author?.email || c.author_email || c.author?.name || c.author_name);
        };
      }

      // First release containing it (H3) and its relations (H1, H2), filled when they arrive
      if (c.commit_hash) this.loadCommitHistoryFacts(detailEl, c.commit_hash, token, c);

      const exploreCommitBtn = detailEl.querySelector("#btn-explore-commit");
      if (exploreCommitBtn && c.commit_hash) {
        exploreCommitBtn.onclick = () => {
          // The commit becomes the header selection (Apply / New Tab act on it) and opens in a
          // repository explorer of its own; no other tab's revision changes
          state.syncVersionFromTab(c.commit_hash);
          state.setSelectedVersion(c.commit_hash);
          state.openTab({
            type: "explorer",
            title: `Explorer ${c.commit_hash.slice(0, 8)}`,
            path: "",
            version: c.commit_hash,
            forceNew: true,
          });
          toast.success(`Browsing the tree at commit ${c.commit_hash.slice(0, 8)}`);
        };
      }

      const copyCommitLinkBtn = detailEl.querySelector("#btn-copy-commit-link");
      if (copyCommitLinkBtn && c.commit_hash) {
        copyCommitLinkBtn.onclick = async () => {
          const p = new URLSearchParams();
          const repo = this.api?.repo || state.repoOf(state.findTab(this.tabId)) || state.activeRepo();
          if (repo) p.set("repo", repo);
          p.set("tab", "commits");
          p.set("cid", c.commit_hash);
          p.set("lc", "1");
          if (await copyToClipboard(buildDeepLink(p))) toast.success(`Copied link to commit ${c.commit_hash.slice(0, 12)}`);
          else toast.error("Failed to copy link to clipboard");
        };
      }

      const impactMapBtn = detailEl.querySelector("#btn-commit-impact-map");
      if (impactMapBtn && c.commit_hash) {
        impactMapBtn.onclick = async () => {
          impactMapBtn.disabled = true;
          try {
            const repo = this.api?.repo || state.repoOf(state.findTab(this.tabId)) || state.activeRepo();
            const mapCanvas = await generateImpactMap({
              api: this.api || api,
              version: this.currentVersion || state.activeVersion(),
              repo,
              commitHash: c.commit_hash,
              title: `Commit Impact: ${c.commit_hash.slice(0, 12)}`,
            });
            state.openTab({
              type: "nodemap",
              title: `Impact: ${c.commit_hash.slice(0, 8)}`,
              repo,
              version: this.currentVersion || state.activeVersion(),
              initialCanvas: mapCanvas,
              forceNew: true,
            });
            toast.success(`Generated Impact Map (${mapCanvas.nodes.length} nodes)`);
          } catch (err) {
            toast.error(`Impact Map failed: ${err.message}`);
          } finally {
            impactMapBtn.disabled = false;
          }
        };
      }

      detailEl.querySelectorAll(".commit-contributor-item").forEach((item) => {
        item.onmouseenter = () => { item.style.background = "rgba(255,255,255,0.08)"; };
        item.onmouseleave = () => { item.style.background = "var(--bg-tertiary)"; };
        item.onclick = () => {
          showPersonModal(this.currentVersion, item.dataset.person);
        };
      });

      // Wire Mailing List discussions card events
      this.wireLinkedEmailsEvents(detailEl, c);

      // Jump to file
      detailEl.querySelectorAll(".commit-file-link").forEach((link) => {
        const fileVer = link.dataset.status === "D" ? `${c.commit_hash}~1` : (c.commit_hash || this.currentVersion || state.activeVersion());
        link.onclick = () => {
          state.syncVersionFromTab(fileVer);
          state.setSelectedVersion(fileVer);
          state.openTab({
            type: "code",
            title: link.dataset.path.split("/").pop(),
            path: link.dataset.path,
            version: fileVer
          });
        };
        link.addEventListener("auxclick", (e) => {
          if (e.button === 1) {
            e.preventDefault();
            e.stopPropagation();
            state.syncVersionFromTab(fileVer);
            state.setSelectedVersion(fileVer);
            state.openTab({
              type: "code",
              title: link.dataset.path.split("/").pop(),
              path: link.dataset.path,
              version: fileVer,
              forceNew: true
            });
          }
        });
      });
    } catch (e) {
      if (token !== this._detailToken || !this.containerEl?.isConnected) return;
      this.persistTabState({ queryHelp: undefined });
      detailEl.innerHTML = `<div style="color:var(--accent-red);padding:16px;">Failed: ${escapeHtml(e.message)}</div>`;
    }
  }

  renderLinkedEmailsHtml(c) {
    const emails = c.linked_emails || [];
    if (!emails.length) {
      return `
        <div style="display:flex;justify-content:space-between;align-items:center;padding:4px 0;color:var(--text-muted);">
          <span>No pre-indexed patch emails found for this commit.</span>
          <button type="button" class="code-btn" id="btn-resolve-mail" style="font-size:var(--fs-10, 10px);padding:2px 8px;" title="Query LKML archive live for this commit">
            🔍 Auto-resolve from LKML
          </button>
        </div>
      `;
    }

    return emails.map((item) => {
      let badgeClass = "patch";
      let badgeText = "Patch";
      if (item.relation_type === 2) {
        badgeClass = "cover";
        badgeText = `Cover Letter [0/${item.patch_total || 'N'}]`;
      } else if (item.relation_type === 4) {
        badgeClass = "pull";
        badgeText = "Pull Request";
      } else if (item.relation_type === 5) {
        badgeClass = "bot";
        badgeText = "PR Tracker Bot";
      } else if (item.patch_version || item.patch_idx) {
        const v = item.patch_version > 1 ? ` v${item.patch_version}` : "";
        const idx = item.patch_idx ? (item.patch_total && item.patch_total >= item.patch_idx ? ` ${item.patch_idx}/${item.patch_total}` : ` ${item.patch_idx}`) : "";
        badgeText = `Patch${v}${idx}`;
      }

      return `
        <div class="commit-linked-mail-row" data-tid="${item.thread_id || 0}" data-mid="${escapeHtml(item.message_id || '')}" style="display:flex;justify-content:space-between;align-items:center;padding:6px 10px;background:var(--bg-tertiary);border-radius:4px;cursor:pointer;transition:background 0.15s;" title="Click to open this email and thread in Mailing List tab">
          <div style="display:flex;gap:8px;align-items:center;">
            <span class="mail-badge ${badgeClass}">${escapeHtml(badgeText)}</span>
            <code style="font-size:var(--fs-11, 11px);color:var(--accent-blue);font-family:var(--font-mono);">${escapeHtml(item.message_id)}</code>
          </div>
          <div style="display:flex;gap:6px;align-items:center;">
            <span style="font-size:var(--fs-10, 10px);color:var(--text-muted);background:rgba(255,255,255,0.05);padding:1px 6px;border-radius:3px;">${escapeHtml(item.match_tier_name || 'Matched')}</span>
            <span style="font-size:var(--fs-10, 10px);color:var(--text-secondary);">Open ↗</span>
          </div>
        </div>
      `;
    }).join("");
  }

  wireLinkedEmailsEvents(detailEl, c) {
    const searchBtn = detailEl.querySelector("#btn-open-ml-search");
    if (searchBtn) {
      searchBtn.onclick = () => {
        state.openTab({
          type: "mail",
          title: `LKML: ${(c.subject || '').slice(0, 24)}`,
          query: c.subject || (c.commit_hash || "").slice(0, 10),
          forceNew: false,
        });
      };
    }

    const resolveBtn = detailEl.querySelector("#btn-resolve-mail");
    if (resolveBtn) {
      resolveBtn.onclick = async () => {
        resolveBtn.disabled = true;
        resolveBtn.textContent = "Resolving...";
        try {
          const res = await this.api.resolveCommitMail(this.currentVersion, c.commit_hash || c.commit_id);
          if (!detailEl.isConnected || !this.containerEl?.isConnected) return;
          if (res.resolved && res.linked_emails?.length) {
            c.linked_emails = res.linked_emails;
            const bodyEl = detailEl.querySelector("#commit-linked-emails-body");
            if (bodyEl) {
              bodyEl.innerHTML = this.renderLinkedEmailsHtml(c);
              this.wireLinkedEmailsEvents(detailEl, c);
            }
            toast.success(`Found ${res.linked_emails.length} matching email(s) on LKML`);
          } else {
            toast.info(res.reason || "No matching emails found in mailing list archive.");
            resolveBtn.textContent = "Not found on LKML";
          }
        } catch (e) {
          toast.error(`Resolution failed: ${e.message}`);
          resolveBtn.textContent = "Retry Resolve";
          resolveBtn.disabled = false;
        }
      };
    }

    detailEl.querySelectorAll(".commit-linked-mail-row").forEach((row) => {
      row.onmouseenter = () => { row.style.background = "rgba(255,255,255,0.08)"; };
      row.onmouseleave = () => { row.style.background = "var(--bg-tertiary)"; };
      row.onclick = (e) => {
        const tid = parseInt(row.dataset.tid || "0", 10);
        const mid = row.dataset.mid || "";
        const forceNew = e.ctrlKey || e.metaKey || e.button === 1;
        state.openTab({
          type: "mail",
          title: `LKML: ${(c.subject || mid).slice(0, 28)}`,
          threadId: tid,
          messageId: mid,
          forceNew,
        });
      };
    });
  }

  dispose() {
    this._listToken = (this._listToken || 0) + 1;
    this._detailToken = (this._detailToken || 0) + 1;
    this._relToken = (this._relToken || 0) + 1;
    this.factsAbort?.abort();
    this._debouncedSearch?.cancel?.();
    this.debouncedApplySearch?.cancel?.();
    clearTimeout(this.chipTimer);
    this.containerEl = null;
  }
}

