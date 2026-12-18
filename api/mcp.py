"""api/mcp.py - Zero-dependency Model Context Protocol (MCP) server over curated `/api/v1/*` handlers.

One transport-agnostic JSON-RPC 2.0 dispatcher (`handle_payload()` / `handle_raw()`) serves the
Streamable HTTP endpoints `POST /api/mcp` (`?toolset=all|core|nodemap`), `POST /api/mcp/core`, and
`POST /api/mcp/nodemap` (`router`, mounted by `api/app.py` behind the full API middleware stack) as
well as the local stdio entrypoint `api/mcp_stdio.py`. The consolidated tool registry (`TOOLS`)
combines direct `/api/v1/*` handlers with consolidated MCP tools in `api/mcp_tools.py`, dynamically
filters `tools/list` by active toolset and target repository features, slims advertised JSON schemas
while keeping full server-side Pydantic validation, and executes handlers in-process. See `api/API.md` §5.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, get_args, get_origin

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.config import (
    DEFAULT_MCP_TOOLSET,
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    VALID_MCP_TOOLSETS,
    default_man_repo_name,
    get_active_features,
    get_active_repo_name,
    get_api_server_config,
    get_default_mcp_toolset,
    remaining_request_budget,
    request_deadline_context,
    require_feature,
    reset_active_repository,
    set_active_repository,
)
from api.mcp_sessions import (
    McpSession,
    McpSessionStore,
    compute_auth_fingerprint,
    mcp_session_store,
    validate_session_id,
)
from api.mcp_tools import (
    CONSOLIDATED_SUBSUMED_ROUTES,
    CONSOLIDATED_TOOL_SPECS,
    ConsolidatedToolSpec,
    validate_preview_with_structural_ops,
)
from api.routers import v1 as v1_module
from api.security import get_active_api_key_id, get_active_api_scopes, has_write_scope
from db_engine.errors import QueryTimeoutError

logger = logging.getLogger(__name__)

SERVER_NAME = "kernelinfo-parser"
SERVER_TITLE = "KernelInfo-Parser AI API"
SERVER_VERSION = "1.0.0"
MCP_PATH = "/api/mcp"
MCP_CORE_PATH = "/api/mcp/core"
MCP_NODEMAP_PATH = "/api/mcp/nodemap"
SESSION_ID_HEADER = "Mcp-Session-Id"
TOOLS_LIST_CHANGED_METHOD = "notifications/tools/list_changed"
VALID_TOOLSETS: frozenset[str] = VALID_MCP_TOOLSETS
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MAX_BODY_BYTES = 1 << 20
MAX_BATCH_SIZE = 16
MAX_REPO_NAME_LENGTH = 128
PROGRESS_INTERVAL_SECONDS = 5.0
_SSE_POLL_INTERVAL_SECONDS = 1.0
_SSE_KEEPALIVE_SECONDS = 25.0
_SINGLEFLIGHT_BYPASS_TOOLS: frozenset[str] = frozenset(
    {"preview_nodemap_canvas", "manage_toolset", "invoke_tool"}
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
_ENVELOPE_ERRORS = (PARSE_ERROR, INVALID_REQUEST)


@dataclass
class _ActiveSessionContext:
    """Mutable per-session state bound across tool calls and worker threads via `_ACTIVE_MCP_SESSION`."""

    mode: Literal["http", "stdio"]
    session_id: str | None = None
    toolset: str = DEFAULT_MCP_TOOLSET
    fixed_toolset: str | None = None
    auth_fingerprint: str = ""
    read_only: bool = True
    allow_writes: bool = False
    store: McpSessionStore | None = None
    on_toolset_changed: Callable[[str], None] | None = None
    pending_notifications: list[dict[str, Any]] = field(default_factory=list)


_ACTIVE_MCP_TOOLSET: ContextVar[str | None] = ContextVar("kip_mcp_toolset", default=None)
_ACTIVE_MCP_SESSION: ContextVar[_ActiveSessionContext | None] = ContextVar("kip_mcp_session", default=None)
_ACTIVE_FIXED_TOOLSET: ContextVar[str | None] = ContextVar("kip_mcp_fixed_toolset", default=None)
_IN_MCP_REQUEST: ContextVar[bool] = ContextVar("kip_in_mcp_request", default=False)
_ACTIVE_PROGRESS_EMITTER: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "kip_mcp_progress_emitter", default=None
)
_ACTIVE_PROGRESS_TOKEN: ContextVar[str | int | None] = ContextVar("kip_mcp_progress_token", default=None)

TOOL_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

SERVER_INSTRUCTIONS = (
    "Indexed kernel repository analysis: source, ASTs, symbols, call graphs, git history, Kconfig, "
    "KAPI, LKML, maintainers, docs, man pages, CVEs, and NodeMap canvases. Call `get_capabilities` "
    "first for repos, features, limits, and timeouts. Optional `repo` overrides active repo "
    "(`lookup_man` defaults to `man-pages` when configured); `version` defaults to the active "
    "repository's latest release/ref; `arch` defaults to `x86_64`.\n"
    "Toolsets: default is `core`; call `manage_toolset` to switch to `nodemap`/`all` or inspect "
    "schemas on demand, or `invoke_tool` to run non-loaded tools directly.\n"
    "NodeMap: call `preview_nodemap_canvas` to build/edit/nest/group/export (`hydrate=true` resolves "
    "identifiers server-side; defaults to `mermaid` export + `draft_id` + `webapp_url`, omitting raw JSON unless "
    "`include_canvas=true` or `export_format=\"none\"`, and `verbose=false` strips default UI keys). Pass `draft_id` for "
    "incremental edits, and `get_nodemap_canvas` to list server canvases or fetch/export a canvas/draft."
)

# Concise 2-4 word titles for direct v1 tools (used in both `title` and `annotations.title`).
_DIRECT_TOOL_TITLES: dict[str, str] = {
    "get_tree": "Directory tree",
    "search_files": "Search files",
    "get_file_outline": "File outline",
    "get_file_imports": "File imports",
    "resolve_file_target": "Resolve target",
    "get_file_references": "File references",
    "search_symbols": "Search symbols",
    "get_symbol_references": "Symbol references",
    "get_implementations": "Ops implementations",
    "grep_code": "Grep code",
    "query_commits": "Query commits",
    "get_file_blame": "File blame",
    "search_kconfig": "Search Kconfig",
    "lookup_kconfig_defconfigs": "Kconfig defconfigs",
    "search_mail": "Search mail",
    "get_stable_backport_gaps": "Stable backports",
    "check_watched_changes": "Watch changes",
    "lookup_docs": "Lookup docs",
    "lookup_man": "Lookup man pages",
    "get_nodemap_struct": "NodeMap struct",
}

# Tightened MCP tool descriptions for direct v1 tools (REST OpenAPI docstrings stay untouched).
_DIRECT_TOOL_DESCS: dict[str, str] = {
    "get_tree": "Paginated directory listing.",
    "search_files": "Fuzzy file path search.",
    "get_file_outline": "AST/symbol outline of a file.",
    "get_file_imports": "File includes, imported symbols, and optional header resolution.",
    "resolve_file_target": "Resolve `#include` header or `.o` Kbuild target to repo path.",
    "get_file_references": "Files, Kconfig, docs, and Kbuild rules referencing `path`.",
    "search_symbols": "Prefix search over symbol definitions.",
    "get_symbol_references": "Symbol cross-references, local scope, and `CPPro_include` lookup.",
    "get_implementations": "Ops-table / function-pointer implementations by `struct` or `function`.",
    "grep_code": "Bounded `git grep` over a revision tree.",
    "query_commits": (
        "Commit search via `git log` (omitted `version` covers up to latest branch/RC; "
        "supports `diff_filter`, `merges`, `sort`, `include_stats`, `include_body`). Prefer `search_mail` or `get_release_insights` for broad discovery."
    ),
    "get_file_blame": "Bounded `git blame` line slice.",
    "search_kconfig": "Search Kconfig symbols by name or prompt.",
    "lookup_kconfig_defconfigs": "List/read arch defconfigs or ARCH presets.",
    "search_mail": "Search LKML archive messages.",
    "get_stable_backport_gaps": "Stable series list, summary, or missing backport candidates.",
    "check_watched_changes": "Check watched files/dirs/symbols/Kconfig/sections between `from` and `to`.",
    "lookup_docs": "Kernel-doc for `path` or `Documentation/` RST label search.",
    "lookup_man": "Linux man-pages lookup (auto-routes to `man-pages`; returns full page directly on unique `name`/`section` match).",
    "get_nodemap_struct": "Struct/union AST members with preprocessor guards.",
}

# Multi-feature overrides for direct v1 routes whose runtime dependencies check more than one feature.
_DIRECT_TOOL_FEATURES: dict[str, tuple[str, ...]] = {
    "get_stable_backport_gaps": ("insights", "stable"),
}

# MCP-only lowered default `limit` values on direct v1 tools (REST /api/v1/* defaults untouched).
_MCP_DEFAULT_LIMIT_OVERRIDES: dict[str, int] = {
    "get_tree": 50,
    "search_files": 25,
    "get_file_outline": 100,
    "get_file_imports": 50,
    "get_file_references": 50,
    "search_symbols": 25,
    "get_symbol_references": 50,
    "grep_code": 50,
    "query_commits": 25,
    "get_file_blame": 50,
    "search_kconfig": 25,
    "search_mail": 25,
    "get_stable_backport_gaps": 50,
    "lookup_docs": 50,
    "lookup_man": 50,
}

# Fallback docs only for names that are ambiguous on their own.
_PARAM_DOCS: dict[str, str] = {
    "path": "Repository-relative path.",
}

# Duplicate REST convenience aliases omitted from MCP inputSchema (preserved on REST /api/v1/*).
_MCP_OMITTED_PARAMS: dict[str, frozenset[str]] = {
    "resolve_file_target": frozenset({"from_file"}),
    "search_mail": frozenset({"page"}),
}

_MCP_PROJECTION_KEYS: frozenset[str] = frozenset({
    "verbose",
    "include_canvas",
    "include_endpoints",
    "include_raw",
    "include_headers",
})

_ESSENTIAL_MAIL_HEADERS: frozenset[str] = frozenset({
    "from",
    "to",
    "cc",
    "date",
    "subject",
    "message-id",
    "in-reply-to",
    "references",
})

_NODEMAP_STRICT_TOOLS: frozenset[str] = frozenset({
    "preview_nodemap_canvas",
    "inspect_nodemap_hierarchy",
})

# Validation-only JSON Schema facets stripped from advertised `tools/list` (enforced server-side by Pydantic).
_STRIPPED_SCHEMA_FACETS: frozenset[str] = frozenset({
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "pattern",
    "title",
    "$defs",
    "$ref",
})

# Webapp-only UI state keys removed from advertised `preview_nodemap_canvas` inputSchema (still accepted server-side).
_NODEMAP_ADVERTISED_EXCLUDED_KEYS: frozenset[str] = frozenset({
    "collapsed",
    "collapsedGuards",
    "disableKconfigEngine",
    "embedSessionId",
    "expanded",
    "fieldLocks",
    "frozen",
    "fullBody",
    "fullMids",
    "hiddenItems",
    "highQualityPreview",
    "hint",
    "oldPath",
    "openMids",
    "pinnedBodies",
    "preview",
    "showGuards",
    "showTypes",
    "single",
    "subCanvas",
    "subject",
    "summary",
    "typeOverrides",
    "viewState",
    "autoFit",
    "baseW",
    "baseH",
    "hideHeader",
    "scale",
    "waypoints",
    "callSite",
})

_SIMPLE_ENUM_PATTERN_RE = re.compile(r"^\^\(([A-Za-z0-9_|.-]+)\)\$$")

# `verbose=false` NodeMap compaction: a key is dropped only when the webapp importer
# (`webapp/frontend/js/views/nodemap/canvas_model.js` `normalizeNode` / `normalizeData` / `normalizeEdge`)
# restores the identical value for a missing key, so a compact canvas imports unchanged.
_EMPTY_NODE_UI_KEYS: frozenset[str] = frozenset({
    "version",
    "repo",
    "color",
    "bgColor",
    "customTitle",
    "locks",
    "layerId",
    "hideHeader",
    "autoFit",
    "groupId",
})
_DATA_FALSE_DEFAULT_KEYS: frozenset[str] = frozenset({"expanded", "single", "frozen", "disableKconfigEngine"})
_DATA_TRUE_DEFAULT_KEYS: frozenset[str] = frozenset({"showTypes", "showGuards", "markdown"})
_DATA_VALUE_DEFAULTS: dict[str, dict[str, Any]] = {
    "struct": {"kind": "struct", "style": "list"},
    "symbol": {"kind": "symbol"},
    "source": {"mode": "file", "context": 0},
    "kconfig": {"arch": "x86_64"},
    "kapi": {"catalog": "summary", "arch": "x86_64"},
    "doc": {"mode": "auto"},
    "history": {"mode": "symbol", "line": 1},
}
_DATA_NONEMPTY_DEFAULT_KEYS: dict[str, frozenset[str]] = {
    "kconfig": frozenset({"arch"}),
    "kapi": frozenset({"arch", "catalog"}),
    "history": frozenset({"line", "mode"}),
    "struct": frozenset({"kind", "style"}),
    "symbol": frozenset({"kind"}),
    "source": frozenset({"mode", "context"}),
    "doc": frozenset({"mode"}),
    "diff": frozenset({"mode"}),
}
_EDGE_DEFAULTS: dict[str, Any] = {
    "fromSide": "auto",
    "toSide": "auto",
    "arrow": "forward",
    "style": "solid",
    "curve": "bezier",
}
_EMPTY_EDGE_UI_KEYS: frozenset[str] = frozenset({
    "color",
    "waypoints",
    "layerId",
    "lockKind",
    "fromField",
    "toField",
    "callSite",
    "label",
})


class _SessionSubscriberRegistry:
    """Per-process subscriber table for instant `GET /api/mcp` SSE delivery on toolset change or delete."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}

    def subscribe(
        self,
        session_id: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        with self._lock:
            self._subs.setdefault(session_id, set()).add((loop, queue))

    def unsubscribe(
        self,
        session_id: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        with self._lock:
            entries = self._subs.get(session_id)
            if not entries:
                return
            entries.discard((loop, queue))
            if not entries:
                self._subs.pop(session_id, None)

    def notify(self, session_id: str, frame: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._subs.get(session_id, ()))
        for loop, queue in targets:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, frame)

    def close_session(self, session_id: str) -> None:
        with self._lock:
            targets = list(self._subs.pop(session_id, ()))
        for loop, queue in targets:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, None)


_SESSION_SUBSCRIBERS = _SessionSubscriberRegistry()


def current_auth_fingerprint() -> str:
    """Hash the current caller's principal ID, effective scopes, and write ceiling."""
    srv_cfg = get_api_server_config()
    return compute_auth_fingerprint(
        principal_id=get_active_api_key_id(),
        scopes=get_active_api_scopes(),
        allow_writes=bool(srv_cfg.get("allow_writes", False)),
    )


def get_active_mcp_session() -> _ActiveSessionContext | None:
    """Return the active stateful MCP session context (HTTP or stdio), or None if stateless."""
    return _ACTIVE_MCP_SESSION.get()


def is_in_mcp_request() -> bool:
    """True while executing inside an MCP transport dispatch (HTTP or stdio)."""
    return bool(_IN_MCP_REQUEST.get())


def is_list_changed_supported() -> bool:
    """True when dynamic toolset switching and `notifications/tools/list_changed` are supported."""
    if _ACTIVE_FIXED_TOOLSET.get() is not None:
        return False
    sess = _ACTIVE_MCP_SESSION.get()
    if sess is not None:
        if sess.fixed_toolset is not None:
            return False
        if sess.mode == "stdio":
            return True
    sess_cfg = get_api_server_config().get("mcp_sessions") or {}
    return bool(sess_cfg.get("enabled", True))


@contextlib.contextmanager
def mcp_session_context(
    *,
    mode: Literal["http", "stdio"],
    session_id: str | None = None,
    toolset: str = DEFAULT_MCP_TOOLSET,
    fixed_toolset: str | None = None,
    auth_fingerprint: str = "",
    read_only: bool = True,
    allow_writes: bool = False,
    store: McpSessionStore | None = None,
    on_toolset_changed: Callable[[str], None] | None = None,
) -> Iterator[_ActiveSessionContext]:
    """Bind a mutable stateful MCP session context for the current request or stdio process."""
    ctx_obj = _ActiveSessionContext(
        mode=mode,
        session_id=session_id,
        toolset=toolset,
        fixed_toolset=fixed_toolset,
        auth_fingerprint=auth_fingerprint,
        read_only=read_only,
        allow_writes=allow_writes,
        store=store,
        on_toolset_changed=on_toolset_changed,
    )
    tok_sess = _ACTIVE_MCP_SESSION.set(ctx_obj)
    tok_in = _IN_MCP_REQUEST.set(True)
    tok_fixed = _ACTIVE_FIXED_TOOLSET.set(fixed_toolset)
    try:
        yield ctx_obj
    finally:
        _ACTIVE_FIXED_TOOLSET.reset(tok_fixed)
        _IN_MCP_REQUEST.reset(tok_in)
        _ACTIVE_MCP_SESSION.reset(tok_sess)


def _caller_has_tool_write_access(
    required_scope: str | None,
    scopes: frozenset[str] | None = None,
) -> bool:
    """Check write-scope access while strictly respecting any session-level read_only/allow_writes ceiling."""
    if required_scope is None:
        return True
    if not has_write_scope(required_scope, scopes):
        return False
    sess = _ACTIVE_MCP_SESSION.get()
    return not (sess is not None and (sess.read_only or not sess.allow_writes))


def get_active_mcp_toolset() -> str:
    """Return the active MCP toolset profile (`all`, `core`, or `nodemap`)."""
    active = _ACTIVE_MCP_TOOLSET.get()
    if active is not None:
        return active
    sess = _ACTIVE_MCP_SESSION.get()
    if sess is not None and sess.toolset:
        return sess.toolset
    return get_default_mcp_toolset()


def set_active_mcp_toolset(toolset: str | None, *, clear: bool = False) -> Token[str | None]:
    """Bind the active MCP toolset profile for the current request/session (pass `clear=True` to defer to session)."""
    if clear and toolset is None:
        return _ACTIVE_MCP_TOOLSET.set(None)
    norm = get_default_mcp_toolset() if toolset is None else (toolset or DEFAULT_MCP_TOOLSET).strip().lower()
    if norm not in VALID_TOOLSETS:
        raise ValueError(f"Invalid MCP toolset {toolset!r}; expected one of: all, core, nodemap.")
    return _ACTIVE_MCP_TOOLSET.set(norm)


def reset_active_mcp_toolset(token: Token[str | None] | None) -> None:
    """Restore the active MCP toolset profile."""
    if token is not None:
        _ACTIVE_MCP_TOOLSET.reset(token)


@contextlib.contextmanager
def progress_emitter_context(emitter: Callable[[dict[str, Any]], None] | None) -> Iterator[None]:
    """Bind a transport callback that emits MCP `notifications/progress` frames during long tool calls."""
    tok = _ACTIVE_PROGRESS_EMITTER.set(emitter)
    try:
        yield
    finally:
        _ACTIVE_PROGRESS_EMITTER.reset(tok)


def _valid_progress_token(value: Any) -> str | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        return value
    return None


def _emit_progress(progress: int, message: str, *, total: int | None = None) -> None:
    emitter = _ACTIVE_PROGRESS_EMITTER.get()
    token = _ACTIVE_PROGRESS_TOKEN.get()
    if emitter is None or token is None:
        return
    params: dict[str, Any] = {
        "progressToken": token,
        "progress": progress,
        "message": message,
    }
    if total is not None:
        params["total"] = total
    try:
        emitter({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})
    except Exception as exc:  # noqa: BLE001 - progress is best-effort
        logger.debug("MCP progress notification dropped: %s", exc)


@dataclass
class _InFlightCall:
    done: threading.Event = field(default_factory=threading.Event)
    started: float = field(default_factory=time.monotonic)
    result: dict[str, Any] | None = None
    waiters: int = 0


class _SingleflightRegistry:
    """Thread-safe in-flight deduplication keyed by canonical `(repo, tool_name, normalized_args)`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: dict[tuple[str, str, str], _InFlightCall] = {}
        self._coalesced_total: int = 0

    def acquire(self, key: tuple[str, str, str]) -> tuple[_InFlightCall, bool]:
        with self._lock:
            existing = self._in_flight.get(key)
            if existing is not None:
                existing.waiters += 1
                self._coalesced_total += 1
                return existing, False
            entry = _InFlightCall()
            self._in_flight[key] = entry
            return entry, True

    def finish(self, key: tuple[str, str, str], entry: _InFlightCall, result: dict[str, Any]) -> None:
        with self._lock:
            entry.result = result
            if self._in_flight.get(key) is entry:
                self._in_flight.pop(key, None)
            entry.done.set()

    def clear(self) -> None:
        with self._lock:
            self._in_flight.clear()
            self._coalesced_total = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"in_flight": len(self._in_flight), "coalesced_total": self._coalesced_total}


_SINGLEFLIGHT = _SingleflightRegistry()


def clear_singleflight() -> None:
    """Clear the MCP singleflight in-flight registry and counters (for tests)."""
    _SINGLEFLIGHT.clear()


def singleflight_stats() -> dict[str, int]:
    """Return current in-flight count and cumulative coalesced call count."""
    return _SINGLEFLIGHT.stats()


def _canonical_singleflight_key(
    repo_name: str,
    tool_name: str,
    validated_args: dict[str, Any],
    proj_opts: dict[str, Any],
) -> tuple[str, str, str]:
    payload = {"args": validated_args, "proj": proj_opts}
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return (repo_name, tool_name, canon)


def _query_timeout_seconds() -> float:
    try:
        val = float(get_api_server_config().get("query_timeout_seconds", DEFAULT_QUERY_TIMEOUT_SECONDS))
        if val > 0:
            return val
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falling back to default query timeout: %s", exc)
    return float(DEFAULT_QUERY_TIMEOUT_SECONDS)


def _timeout_tool_error(tool_name: str, timeout_seconds: float, detail: str | None = None) -> dict[str, Any]:
    rounded = round(float(timeout_seconds), 2)
    msg = detail or (
        f"Tool '{tool_name}' exceeded the server query timeout ({rounded:g}s). "
        "Narrow the scope (e.g., path, version, range, or limit) and retry."
    )
    return _tool_error(
        504,
        {
            "code": "query_timeout",
            "status": 504,
            "tool": tool_name,
            "timeout_seconds": rounded,
            "message": msg,
        },
    )


class McpError(Exception):
    """JSON-RPC protocol error carrying a standard error code."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True)
class McpTool:
    """One MCP tool bound to an in-process handler."""

    name: str
    title: str
    description: str
    rest_path: str
    feature: str | None
    endpoint: Callable[..., Any]
    model: type[BaseModel]
    input_schema: dict[str, Any]
    dependencies: tuple[Callable[[], Any], ...] = ()
    list_params: frozenset[str] = field(default_factory=frozenset)
    http_method: str = "GET"
    required_scope: str | None = None
    annotations: dict[str, bool] = field(default_factory=lambda: dict(TOOL_ANNOTATIONS))
    body_param_name: str | None = None
    body_model: type[BaseModel] | None = None
    direct_param_names: frozenset[str] = field(default_factory=frozenset)
    toolsets: frozenset[str] = field(default_factory=lambda: frozenset({"core"}))
    required_features: tuple[str, ...] = ()

    def describe(self) -> dict[str, Any]:
        """`tools/list` entry for this tool."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {"title": self.title, **self.annotations},
        }


# ------------------------------------------------------------------ Schema projection & slimming


def _is_string_type(ann: Any) -> bool:
    if ann is str:
        return True
    if get_origin(ann) is Literal:
        vals = get_args(ann)
        return bool(vals) and all(isinstance(v, str) for v in vals)
    return False


def _is_string_list_annotation(annotation: Any) -> bool:
    """True for `list[str]`, `list[Literal[str, ...]]`, and Optional variants."""
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        return bool(args) and _is_string_list_annotation(args[0])
    if origin is list:
        args = get_args(annotation)
        return not args or _is_string_type(args[0])
    for arg in get_args(annotation):
        if get_origin(arg) is list:
            sub = get_args(arg)
            if not sub or _is_string_type(sub[0]):
                return True
    return False


def _mcp_extra_fields(tool_name: str) -> dict[str, Any]:
    """MCP-only projection/compactness parameters added to specific direct v1 tools."""
    if tool_name in ("get_nodemap_struct", "get_tree"):
        return {
            "verbose": (
                bool,
                Field(default=False, description="Include default/empty fields."),
            )
        }
    return {}


def _deref_schema(node: Any, defs: dict[str, Any], seen: set[str] | None = None) -> Any:
    """Recursively inline/dereference Pydantic `$defs` / `$ref` pointers."""
    if not isinstance(node, dict):
        if isinstance(node, list):
            return [_deref_schema(item, defs, seen) for item in node]
        return node
    active_seen = set(seen or ())
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        ref_name = ref[len("#/$defs/") :]
        if ref_name in defs and ref_name not in active_seen:
            active_seen.add(ref_name)
            target = _deref_schema(dict(defs[ref_name]), defs, active_seen)
            overlay = {k: v for k, v in node.items() if k != "$ref"}
            return {**target, **_deref_schema(overlay, defs, active_seen)}
        return {"type": "object"}
    return {k: _deref_schema(v, defs, active_seen) for k, v in node.items() if k != "$defs"}


def _clean_property(prop: dict[str, Any], defs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Drop pydantic titles/validation facets, inline `$ref`, convert enum patterns, and collapse `anyOf`."""
    derefed = _deref_schema(prop, defs or {}) if defs else prop
    out: dict[str, Any] = {}
    for k, v in derefed.items():
        if k == "pattern" and isinstance(v, str) and "enum" not in derefed:
            m = _SIMPLE_ENUM_PATTERN_RE.match(v)
            if m:
                alts = [a for a in m.group(1).split("|") if a]
                if alts:
                    out["enum"] = alts
            continue
        if k in _STRIPPED_SCHEMA_FACETS:
            continue
        out[k] = v

    variants = out.get("anyOf")
    if isinstance(variants, list):
        non_null = [v for v in variants if v != {"type": "null"}]
        if non_null:
            out.pop("anyOf")
            primary = _clean_property(non_null[0], defs) if isinstance(non_null[0], dict) else {}
            out = {**primary, **out}

    if "enum" in out and out.get("format") == "enum":
        out.pop("format", None)
    if out.get("enum") and isinstance(out["enum"], list):
        # Drop empty-string sentinel from optional enums in advertised schema (still accepted server-side).
        non_empty = [v for v in out["enum"] if v != ""]
        if non_empty and len(non_empty) < len(out["enum"]):
            out["enum"] = non_empty

    if out.get("default", "") is None:
        out.pop("default")
    if out.get("default") == "" and out.get("type") == "string":
        out.pop("default")
    if out.get("default") == [] and out.get("type") == "array":
        out.pop("default")

    if "type" not in out:
        out["type"] = "object"
    if isinstance(out.get("items"), dict):
        cleaned_items = _clean_property(out["items"], defs) if out["items"] else {"type": "string"}
        out["items"] = cleaned_items
    elif out.get("type") == "array" and "items" not in out:
        out["items"] = {"type": "string"}
    if isinstance(out.get("properties"), dict):
        out["properties"] = {k: _clean_property(v, defs) for k, v in out["properties"].items()}
    if isinstance(out.get("additionalProperties"), dict):
        out["additionalProperties"] = _clean_property(out["additionalProperties"], defs)
    return out


_NODEMAP_DATA_DOC = (
    "Per-type keys (hydrate fills rest): struct name [path, kind]; symbol name [path, kind]; "
    "source path [mode, start, end, symbol]; commit commitHash; diff commitHash or path+versionA+versionB; "
    "mail mid|tid; kconfig symbol [arch]; maintainer query|secId|path; cve cveId|filePath; "
    "kapi catalog, query|symbol; doc path; history path+line|name; man name, section; note text; tab tabType, hash."
)

_NESTED_SCHEMA_KEYS: frozenset[str] = frozenset({
    "type",
    "enum",
    "description",
    "items",
    "properties",
    "required",
    "additionalProperties",
})


def _slim_nested_schema(prop: dict[str, Any]) -> None:
    """Strip value constraints and model docstrings below a top-level property (in place)."""

    def slim_object(obj: dict[str, Any]) -> None:
        props = obj.get("properties")
        if isinstance(props, dict):
            for key, sub in list(props.items()):
                if isinstance(sub, dict):
                    props[key] = slim_value(sub)
        if isinstance(obj.get("additionalProperties"), dict):
            obj.pop("additionalProperties")

    def slim_value(node: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in node.items() if k in _NESTED_SCHEMA_KEYS}
        if isinstance(out.get("properties"), dict):
            out.pop("description", None)
        if out.get("type") == "object" and "properties" not in out:
            out.pop("additionalProperties", None)
        if isinstance(out.get("items"), dict):
            out["items"] = slim_value(out["items"])
        if isinstance(out.get("properties"), dict):
            slim_object(out)
        return out

    items = prop.get("items")
    if isinstance(items, dict) and isinstance(items.get("properties"), dict):
        items.pop("description", None)
        slim_object(items)
    elif isinstance(prop.get("properties"), dict):
        slim_object(prop)


def _slim_nodemap_preview_schema(properties: dict[str, Any]) -> None:
    """Strip webapp-only UI state keys from advertised `preview_nodemap_canvas` inputSchema.

    Sets `additionalProperties: true` on nested NodeMap item schemas so full round-tripped webapp
    canvases still conform to the advertised JSON Schema while server-side validation enforces exact keys.
    """
    for list_key in ("nodes", "edges", "groups"):
        item_schema = (properties.get(list_key) or {}).get("items")
        if not isinstance(item_schema, dict):
            continue
        item_props = item_schema.get("properties")
        if isinstance(item_props, dict):
            for ui_key in list(item_props):
                if ui_key in _NODEMAP_ADVERTISED_EXCLUDED_KEYS:
                    item_props.pop(ui_key, None)
            item_schema["additionalProperties"] = True

    node_data = ((properties.get("nodes") or {}).get("items") or {}).get("properties", {}).get("data")
    if isinstance(node_data, dict) and isinstance(node_data.get("properties"), dict):
        for ui_key in list(node_data["properties"]):
            if ui_key in _NODEMAP_ADVERTISED_EXCLUDED_KEYS:
                node_data["properties"].pop(ui_key, None)
        node_data["description"] = _NODEMAP_DATA_DOC
        node_data["additionalProperties"] = True
        for sub in node_data["properties"].values():
            if isinstance(sub, dict):
                sub.pop("description", None)


def _project_advertised_schema(
    name: str,
    model: type[BaseModel],
    list_params: frozenset[str],
) -> dict[str, Any]:
    """Generate the slimmed, dereferenced MCP `inputSchema` for `tools/list`."""
    raw = model.model_json_schema(by_alias=True)
    defs = raw.get("$defs") if isinstance(raw.get("$defs"), dict) else {}
    properties = {key: _clean_property(value, defs) for key, value in (raw.get("properties") or {}).items()}
    for key, prop in properties.items():
        # Strip repeated boilerplate descriptions on `version` and `arch` (documented once in SERVER_INSTRUCTIONS).
        if key in ("version", "arch"):
            prop.pop("description", None)
            continue
        existing = prop.get("description")
        if not existing:
            doc = _PARAM_DOCS.get(key, "")
            if key in list_params:
                doc = f"{doc} String or list.".strip()
            if doc:
                prop["description"] = doc
        elif key in list_params and "string" not in existing.lower():
            prop["description"] = f"{existing} String or list."
    for prop in properties.values():
        _slim_nested_schema(prop)
    if name == "preview_nodemap_canvas":
        _slim_nodemap_preview_schema(properties)
    # Described once in SERVER_INSTRUCTIONS instead of on every tool.
    properties["repo"] = {"type": "string"}
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if raw.get("required"):
        schema["required"] = [r for r in raw["required"] if r != "repo"]
    return schema


# ------------------------------------------------------------------ Tool registry


def _annotations_for_route(http_method: str, required_scope: str | None) -> dict[str, bool]:
    if required_scope is None:
        return dict(TOOL_ANNOTATIONS)
    is_delete = http_method == "DELETE"
    is_idempotent = http_method in ("PUT", "DELETE")
    return {
        "readOnlyHint": False,
        "destructiveHint": is_delete,
        "idempotentHint": is_idempotent,
        "openWorldHint": False,
    }


def _collect_list_params(model: type[BaseModel]) -> frozenset[str]:
    names: set[str] = set()
    for fname, finfo in model.model_fields.items():
        if _is_string_list_annotation(finfo.annotation):
            names.add(fname)
            if finfo.alias:
                names.add(finfo.alias)
    return frozenset(names)


def _build_consolidated_tool(spec: ConsolidatedToolSpec) -> McpTool:
    list_params = _collect_list_params(spec.model)
    schema = _project_advertised_schema(spec.name, spec.model, list_params)
    deps: tuple[Callable[[], Any], ...] = (
        (require_feature(*spec.required_features),) if spec.required_features else ()
    )
    return McpTool(
        name=spec.name,
        title=spec.title,
        description=spec.description,
        rest_path=spec.rest_path,
        feature=spec.required_features[0] if spec.required_features else None,
        endpoint=spec.handler,
        model=spec.model,
        input_schema=schema,
        dependencies=deps,
        list_params=list_params,
        http_method=spec.http_method,
        required_scope=None,
        annotations=dict(TOOL_ANNOTATIONS),
        toolsets=spec.toolsets,
        required_features=spec.required_features,
    )


def _build_tool(route: APIRoute, catalog: dict[tuple[str, str], dict[str, Any]], http_method: str) -> McpTool:
    endpoint = route.endpoint
    name = endpoint.__name__
    omitted = _MCP_OMITTED_PARAMS.get(name, frozenset())
    extra_fields = _mcp_extra_fields(name)
    limit_override = _MCP_DEFAULT_LIMIT_OVERRIDES.get(name)
    fields: dict[str, Any] = {}
    list_params: set[str] = set()
    direct_param_names: set[str] = set()

    for param in [*route.dependant.path_params, *route.dependant.query_params]:
        if param.name in omitted or param.alias in omitted:
            continue
        if param.name in extra_fields:
            continue
        info = param.field_info
        annotation = Annotated[(info.annotation, *info.metadata)] if info.metadata else info.annotation
        alias = param.alias if param.alias != param.name else None
        is_req = param.required
        default: Any = ... if is_req else param.default
        if param.name == "limit" and limit_override is not None and not is_req:
            default = limit_override
        fields[param.name] = (annotation, Field(default, alias=alias, description=info.description))
        direct_param_names.add(param.name)
        if _is_string_list_annotation(info.annotation):
            list_params.add(param.alias)
            list_params.add(param.name)

    body_param_name: str | None = None
    body_model: type[BaseModel] | None = None
    for bparam in route.dependant.body_params:
        btype = bparam.field_info.annotation
        if isinstance(btype, type) and issubclass(btype, BaseModel):
            body_param_name = bparam.name
            body_model = btype
            for bfname, bfinfo in btype.model_fields.items():
                if bfname == "repo" or bfinfo.alias == "repo" or bfname in fields:
                    continue
                if bfname in omitted or (bfinfo.alias and bfinfo.alias in omitted):
                    continue
                b_annotation = Annotated[(bfinfo.annotation, *bfinfo.metadata)] if bfinfo.metadata else bfinfo.annotation
                b_alias = bfinfo.alias if bfinfo.alias and bfinfo.alias != bfname else None
                if bfinfo.is_required():
                    b_field = Field(..., alias=b_alias, description=bfinfo.description)
                elif bfinfo.default_factory is not None:
                    b_field = Field(default_factory=bfinfo.default_factory, alias=b_alias, description=bfinfo.description)
                else:
                    b_field = Field(default=bfinfo.default, alias=b_alias, description=bfinfo.description)
                fields[bfname] = (b_annotation, b_field)
                if _is_string_list_annotation(bfinfo.annotation):
                    list_params.add(bfname)
                    if b_alias:
                        list_params.add(b_alias)

    for efname, efspec in extra_fields.items():
        fields[efname] = efspec

    model = create_model(
        f"McpArgs_{name}",
        __config__=ConfigDict(extra="forbid", validate_by_alias=True, validate_by_name=True),
        **fields,
    )
    schema = _project_advertised_schema(name, model, frozenset(list_params))

    deps: list[Callable[[], Any]] = []
    required_scope: str | None = None
    for dep in route.dependant.dependencies:
        if dep.path_params or dep.query_params or dep.header_params or dep.dependencies:
            raise RuntimeError(f"MCP tool {name}: unsupported parameterized dependency {dep.call!r}")
        deps.append(dep.call)
        dep_scope = getattr(dep.call, "__kip_required_scope__", None)
        if isinstance(dep_scope, str) and dep_scope:
            required_scope = dep_scope

    entry = catalog.get((http_method, route.path), {})
    if not required_scope and isinstance(entry.get("scope"), str):
        required_scope = entry["scope"]
    feature = entry.get("feature")
    req_features = _DIRECT_TOOL_FEATURES.get(name, (feature,) if feature else ())
    title = _DIRECT_TOOL_TITLES.get(name) or name.replace("_", " ").capitalize()
    doc = _DIRECT_TOOL_DESCS.get(name) or " ".join((endpoint.__doc__ or title).split())
    annotations = _annotations_for_route(http_method, required_scope)
    is_nodemap = route.path.startswith("/api/v1/nodemap")
    toolsets = frozenset({"nodemap"}) if is_nodemap else frozenset({"core"})

    return McpTool(
        name=name,
        title=title,
        description=doc,
        rest_path=route.path,
        feature=feature,
        endpoint=endpoint,
        model=model,
        input_schema=schema,
        dependencies=tuple(deps),
        list_params=frozenset(list_params),
        http_method=http_method,
        required_scope=required_scope,
        annotations=annotations,
        body_param_name=body_param_name,
        body_model=body_model,
        direct_param_names=frozenset(direct_param_names),
        toolsets=toolsets,
        required_features=req_features,
    )


def build_tool_registry(routes: list[Any] | None = None) -> dict[str, McpTool]:
    """Build the consolidated MCP tool registry from curated `/api/v1/*` routes and `CONSOLIDATED_TOOL_SPECS`."""
    catalog = {(e["method"], e["path"]): e for e in v1_module._ENDPOINT_CATALOG}
    tools: dict[str, McpTool] = {}

    if routes is None:
        for spec in CONSOLIDATED_TOOL_SPECS:
            tool = _build_consolidated_tool(spec)
            if tool.name in tools:
                raise RuntimeError(f"Duplicate MCP tool name: {tool.name}")
            tools[tool.name] = tool

    for route in routes if routes is not None else v1_module.router.routes:
        if not isinstance(route, APIRoute):
            continue
        if routes is None and route.endpoint.__name__ in CONSOLIDATED_SUBSUMED_ROUTES:
            continue
        method: str | None = None
        if "GET" in route.methods:
            entry = catalog.get(("GET", route.path), {})
            if entry.get("mcp", True) is not False:
                method = "GET"
        else:
            for candidate in ("POST", "PUT", "DELETE"):
                if candidate in route.methods:
                    entry = catalog.get((candidate, route.path), {})
                    if entry.get("mcp") is False:
                        continue
                    has_scope_dep = any(getattr(d.call, "__kip_required_scope__", None) for d in route.dependant.dependencies)
                    if entry.get("mcp") or has_scope_dep:
                        method = candidate
                        break
        if method is None:
            continue
        tool = _build_tool(route, catalog, method)
        if tool.name in tools:
            raise RuntimeError(f"Duplicate MCP tool name: {tool.name}")
        tools[tool.name] = tool
    return tools


TOOLS: dict[str, McpTool] = build_tool_registry()


# ------------------------------------------------------------------ Tool execution


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _tool_error(status: int, detail: Any) -> dict[str, Any]:
    text = detail if isinstance(detail, str) else _dump(detail)
    return {
        "content": [{"type": "text", "text": f"HTTP {status}: {text}"}],
        "structuredContent": {"error": {"status": status, "detail": jsonable_encoder(detail)}},
        "isError": True,
    }


def _tool_success(value: Any) -> dict[str, Any]:
    payload = jsonable_encoder(value)
    structured = payload if isinstance(payload, dict) else {"result": payload}
    return {"content": [{"type": "text", "text": _dump(payload)}], "structuredContent": structured, "isError": False}


def _response_result(resp: Response) -> dict[str, Any]:
    """Translate a handler `Response` (e.g. `job_answer()`'s `202` building state) into a tool result."""
    raw = bytes(resp.body or b"")
    try:
        body: Any = json.loads(raw) if raw else {}
    except ValueError:
        body = raw.decode("utf-8", errors="replace")
    if resp.status_code >= 400:
        detail = body.get("detail", body) if isinstance(body, dict) else body
        return _tool_error(resp.status_code, detail)
    return _tool_success(body)


def _validation_detail(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type", "")}
        for err in exc.errors(include_url=False, include_context=False, include_input=False)
    ]


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, (str, list, dict)) and not value)


def _same(value: Any, default: Any) -> bool:
    return type(value) is type(default) and value == default


def _default_node_title(node: dict[str, Any]) -> str | None:
    from webapp.backend.services.nodemap_canvas_schema import default_title

    data = node.get("data")
    try:
        return default_title(node.get("type"), data if isinstance(data, dict) else {})
    except Exception:  # noqa: BLE001 - a payload default_title cannot read keeps its title
        return None


def _compact_node_data(node_type: Any, data: dict[str, Any], keep_preview: bool) -> dict[str, Any]:
    keep_empty = _DATA_NONEMPTY_DEFAULT_KEYS.get(str(node_type), frozenset())
    value_defaults = _DATA_VALUE_DEFAULTS.get(str(node_type), {})
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in ("subCanvas", "canvas") and isinstance(value, dict):
            out[key] = _compact_nodemap_canvas(value, keep_preview)
            continue
        if key == "preview" and not keep_preview:
            continue
        if key in value_defaults and _same(value, value_defaults[key]):
            continue
        if key == "mode" and node_type == "diff" and value == ("commit" if data.get("commitHash") else "file"):
            continue
        if key in _DATA_FALSE_DEFAULT_KEYS and value is False:
            continue
        if key in _DATA_TRUE_DEFAULT_KEYS and value is True:
            continue
        if key not in keep_empty and _is_empty(value):
            continue
        out[key] = value
    return out


def _compact_nodemap_node(node: dict[str, Any], keep_preview: bool) -> dict[str, Any]:
    out = {
        k: v
        for k, v in node.items()
        if not (k in _EMPTY_NODE_UI_KEYS and (v is False or _is_empty(v)))
    }
    if "title" in out and not out.get("customTitle") and out["title"] == _default_node_title(node):
        out.pop("title")
    auto_fit = node.get("autoFit") is True
    scale = node.get("scale")
    unit_scale = scale is None or (isinstance(scale, (int, float)) and not isinstance(scale, bool) and scale == 1)
    if "scale" in out and unit_scale:
        out.pop("scale")
    if not auto_fit:
        out.pop("baseW", None)
        out.pop("baseH", None)
    data = out.get("data")
    if isinstance(data, dict):
        cdata = _compact_node_data(node.get("type"), data, keep_preview)
        if cdata:
            out["data"] = cdata
        else:
            out.pop("data")
    return out


def _compact_nodemap_edge(edge: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in edge.items()
        if not (k in _EMPTY_EDGE_UI_KEYS and _is_empty(v)) and not (k in _EDGE_DEFAULTS and v == _EDGE_DEFAULTS[k])
    }


def _default_nodemap_settings() -> dict[str, Any]:
    from webapp.backend.services.nodemap_canvas_schema import normalize_settings

    return normalize_settings({})


def _compact_nodemap_canvas(canvas: dict[str, Any], keep_preview: bool = False) -> dict[str, Any]:
    """Drop NodeMap node/edge/settings/viewport keys equal to webapp importer defaults, recursing into nested canvases."""
    out = dict(canvas)
    nodes = out.get("nodes")
    if isinstance(nodes, list):
        out["nodes"] = [_compact_nodemap_node(n, keep_preview) if isinstance(n, dict) else n for n in nodes]
    edges = out.get("edges")
    if isinstance(edges, list):
        out["edges"] = [_compact_nodemap_edge(e) if isinstance(e, dict) else e for e in edges]
    if out.get("tours") == []:
        out.pop("tours")
    if out.get("viewport") == {"x": 0, "y": 0, "zoom": 1}:
        out.pop("viewport")
    settings = out.get("settings")
    if isinstance(settings, dict):
        defaults = _default_nodemap_settings()
        trimmed = {k: v for k, v in settings.items() if k not in defaults or not _same(v, defaults[k])}
        if trimmed:
            out["settings"] = trimmed
        else:
            out.pop("settings")
    return out


def _compact_nodemap_struct_items(items: list[Any]) -> list[Any]:
    """Strip null, empty-list, and 0-default per-item fields from `get_nodemap_struct` items."""
    out: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        c = dict(item)
        if c.get("bits") is None:
            c.pop("bits", None)
        if c.get("array") is None:
            c.pop("array", None)
        if c.get("conds") == []:
            c.pop("conds", None)
        if c.get("expr") in (None, ""):
            c.pop("expr", None)
        if c.get("depth") == 0:
            c.pop("depth", None)
        if c.get("kind") == "aggregate":
            if c.get("name") == "":
                c.pop("name", None)
            if c.get("type_name") == "":
                c.pop("type_name", None)
            if isinstance(c.get("children"), list):
                c["children"] = _compact_nodemap_struct_items(c["children"])
        out.append(c)
    return out


def _same_release_info(top_rel: Any, nested_rel: Any) -> bool:
    """True when a nested `released` object duplicates the top-level `released` payload."""
    if top_rel == nested_rel:
        return True
    if not isinstance(top_rel, dict) or not isinstance(nested_rel, dict) or not nested_rel:
        return False
    return all(top_rel.get(k) == v for k, v in nested_rel.items())


def _contributors_match_trailers(trailers: list[Any], contributors: list[Any]) -> bool:
    """True when `contributors` is an exact person/role rollup of `trailers`."""
    if not trailers and not contributors:
        return True
    derived: dict[tuple[str, str], list[str]] = {}
    for t in trailers:
        if not isinstance(t, dict):
            return False
        name = str(t.get("name") or "").strip().lower()
        email = str(t.get("email") or "").strip().lower()
        role = str(t.get("role_name") or t.get("tag") or "").strip()
        roles = derived.setdefault((name, email), [])
        if role and role not in roles:
            roles.append(role)
    actual: dict[tuple[str, str], list[str]] = {}
    for c in contributors:
        if not isinstance(c, dict):
            return False
        name = str(c.get("name") or "").strip().lower()
        email = str(c.get("email") or "").strip().lower()
        roles = [str(r).strip() for r in (c.get("roles") or ()) if str(r).strip()]
        actual[(name, email)] = roles
    return list(derived.items()) == list(actual.items())


def _compact_commit_diff(diff_obj: dict[str, Any]) -> dict[str, Any]:
    """Render commit diff hunks as compact unified diff text instead of 4-element JSON line arrays."""
    out = dict(diff_obj)
    raw_files = out.get("files")
    if not isinstance(raw_files, list):
        return out
    compact_files: list[Any] = []
    for f in raw_files:
        if not isinstance(f, dict):
            compact_files.append(f)
            continue
        cf: dict[str, Any] = {
            "path": f.get("path"),
            "status": f.get("status", "M"),
            "additions": int(f.get("additions") or 0),
            "deletions": int(f.get("deletions") or 0),
            "truncated": bool(f.get("truncated")),
        }
        old_path = f.get("old_path")
        if old_path and old_path != cf["path"]:
            cf["old_path"] = old_path
        if f.get("binary"):
            cf["binary"] = True
        raw_hunks = f.get("hunks")
        if isinstance(raw_hunks, list):
            compact_hunks: list[Any] = []
            for h in raw_hunks:
                if isinstance(h, dict) and isinstance(h.get("lines"), list):
                    heading = str(h.get("heading") or "")
                    if heading and not heading.startswith((" ", "\t")):
                        heading = f" {heading}"
                    header = (
                        f"@@ -{int(h.get('old_start') or 0)},{int(h.get('old_count') or 0)} "
                        f"+{int(h.get('new_start') or 0)},{int(h.get('new_count') or 0)} @@{heading}"
                    )
                    lines_txt = "\n".join(
                        f"{row[0]}{row[3]}" if isinstance(row, (list, tuple)) and len(row) >= 4 else str(row)
                        for row in h["lines"]
                    )
                    compact_hunks.append({"header": header, "lines": lines_txt})
                else:
                    compact_hunks.append(h)
            cf["hunks"] = compact_hunks
        compact_files.append(cf)
    out["files"] = compact_files
    return out


def _project_mcp_result(
    name: str,
    result: Any,
    proj_opts: dict[str, Any],
    input_args: dict[str, Any],
) -> Any:
    """Apply MCP-only compact payload projections while keeping REST responses untouched."""
    if not isinstance(result, dict):
        return result
    verbose = bool(proj_opts.get("verbose"))

    if name == "get_capabilities":
        out = dict(result)
        if isinstance(out.get("mcp"), dict):
            mcp_meta = dict(out["mcp"])
            mcp_meta["toolset"] = get_active_mcp_toolset()
            mcp_meta["toolsets"] = sorted(VALID_TOOLSETS)
            mcp_meta["tools"] = len(visible_tools())
            if not verbose:
                mcp_meta.pop("read_only", None)
            out["mcp"] = mcp_meta
        if not verbose:
            active = out.get("repo")
            if out.get("active_repo") == active:
                out.pop("active_repo", None)
            top_feats = out.get("features")
            if isinstance(out.get("repositories"), list) and isinstance(top_feats, dict):
                deduped_repos: list[Any] = []
                for entry in out["repositories"]:
                    if (
                        isinstance(entry, dict)
                        and entry.get("repo") == active
                        and isinstance(entry.get("features"), dict)
                        and all(top_feats.get(k) == v for k, v in entry["features"].items())
                    ):
                        ce = dict(entry)
                        ce.pop("features", None)
                        deduped_repos.append(ce)
                    else:
                        deduped_repos.append(entry)
                out["repositories"] = deduped_repos
            if isinstance(out.get("status"), dict):
                st = dict(out["status"])
                if isinstance(st.get("db"), dict):
                    db_d = dict(st["db"])
                    db_d.pop("tables", None)
                    if db_d:
                        st["db"] = db_d
                    else:
                        st.pop("db", None)
                if isinstance(st.get("recent"), list) and len(st["recent"]) > 5:
                    st["recent"] = st["recent"][:5]
                out["status"] = st
        return out

    if name == "preview_nodemap_canvas":
        out = dict(result)
        out.pop("export_content", None)
        include_canvas = proj_opts.get("include_canvas")
        if include_canvas is None:
            include_canvas = not bool(out.get("export_format"))
        compact = None
        if not verbose and isinstance(out.get("canvas"), dict):
            compact = _compact_nodemap_canvas(out["canvas"], bool(input_args.get("include_preview")))
        if compact is not None and out.get("export_format") == "json":
            out["export"] = json.dumps(compact, separators=(",", ":"), ensure_ascii=False)
        if not include_canvas:
            out.pop("canvas", None)
        elif compact is not None:
            out["canvas"] = compact
        return out

    if name == "get_nodemap_canvas":
        out = dict(result)
        if not verbose:
            if isinstance(out.get("canvas"), dict):
                out["canvas"] = _compact_nodemap_canvas(out["canvas"], bool(input_args.get("include_preview")))
            elif out.get("format") == "json" and isinstance(out.get("content"), str):
                try:
                    parsed = json.loads(out["content"])
                    if isinstance(parsed, dict):
                        out["content"] = json.dumps(
                            _compact_nodemap_canvas(parsed, bool(input_args.get("include_preview"))),
                            separators=(",", ":"),
                            ensure_ascii=False,
                        )
                except ValueError:
                    pass
        return out

    if verbose:
        return result

    if name == "get_mail" and (input_args.get("mode") in (None, "message")):
        def _compact_msg(msg_obj: dict[str, Any]) -> dict[str, Any]:
            c = dict(msg_obj)
            include_raw = bool(proj_opts.get("include_raw"))
            if not include_raw:
                c.pop("raw", None)
            if "commit_message" in c and (c["commit_message"] is None or c["commit_message"] == c.get("body")):
                c.pop("commit_message", None)
            if "review_trailers" in c and "trailers" in c and c["review_trailers"] == c["trailers"]:
                c.pop("review_trailers", None)
            if c.get("pull_request") is None:
                c.pop("pull_request", None)
            if include_raw and c.get("raw") is not None:
                c.pop("headers", None)
                c.pop("body", None)
            elif proj_opts.get("include_headers", "essential") != "all" and isinstance(c.get("headers"), dict):
                c["headers"] = {
                    k: v for k, v in c["headers"].items() if str(k).lower() in _ESSENTIAL_MAIL_HEADERS
                }
            return c

        out = _compact_msg(result)
        if isinstance(out.get("messages"), list):
            out["messages"] = [_compact_msg(m) if isinstance(m, dict) else m for m in out["messages"]]
        return out

    if name == "get_commit":
        out = dict(result)
        author_obj = out.get("author")
        if isinstance(author_obj, dict):
            if "author_name" in out and (out["author_name"] == author_obj.get("name") or author_obj.get("name") is not None):
                out.pop("author_name", None)
            if "author_email" in out and (out["author_email"] == author_obj.get("email") or author_obj.get("email") is not None):
                out.pop("author_email", None)
        committer_obj = out.get("committer")
        if isinstance(committer_obj, dict):
            if "committer_name" in out and (out["committer_name"] == committer_obj.get("name") or committer_obj.get("name") is not None):
                out.pop("committer_name", None)
            if "committer_email" in out and (out["committer_email"] == committer_obj.get("email") or committer_obj.get("email") is not None):
                out.pop("committer_email", None)
        if (
            isinstance(out.get("trailers"), list)
            and isinstance(out.get("contributors"), list)
            and _contributors_match_trailers(out["trailers"], out["contributors"])
        ):
            out.pop("contributors", None)
        if isinstance(out.get("relations"), dict):
            rels = dict(out["relations"])
            if "released" in out and "released" in rels and _same_release_info(out.get("released"), rels["released"]):
                rels.pop("released", None)
            if isinstance(rels.get("index"), dict):
                rel_idx = dict(rels["index"])
                if "released" in out and "released" in rel_idx and _same_release_info(out.get("released"), rel_idx["released"]):
                    rel_idx.pop("released", None)
                if "index" in out and rel_idx == out["index"]:
                    rels.pop("index", None)
                elif not rel_idx and "released" in rels["index"]:
                    rels.pop("index", None)
                else:
                    rels["index"] = rel_idx
            if "linked_emails" in out and "linked_emails" in rels:
                if rels["linked_emails"] != out["linked_emails"] and isinstance(out.get("linked_emails"), list) and isinstance(rels.get("linked_emails"), list):
                    seen_mids = {e.get("message_id") for e in out["linked_emails"] if isinstance(e, dict) and e.get("message_id")}
                    merged_le = list(out["linked_emails"])
                    for item in rels["linked_emails"]:
                        if isinstance(item, dict) and item.get("message_id") not in seen_mids:
                            if item.get("message_id"):
                                seen_mids.add(item["message_id"])
                            merged_le.append(item)
                    out["linked_emails"] = merged_le
                rels.pop("linked_emails", None)
            out["relations"] = rels
        if isinstance(out.get("diff"), dict):
            diff_obj = out["diff"]
            diff_files = diff_obj.get("files")
            if (
                not diff_obj.get("truncated")
                and not input_args.get("path")
                and int(diff_obj.get("offset") or 0) == 0
                and isinstance(diff_files, list)
                and len(diff_files) == int(diff_obj.get("total_files") or len(diff_files))
                and not out.get("files_truncated")
            ):
                out.pop("files", None)
            out["diff"] = _compact_commit_diff(diff_obj)
        return out

    if name == "get_kconfig_symbol" and (input_args.get("mode") in (None, "detail")):
        out = dict(result)
        top_help = out.get("help")
        top_prompt = out.get("prompt")
        if isinstance(out.get("definition"), dict):
            defn = dict(out["definition"])
            if defn.get("help") == top_help:
                defn.pop("help", None)
            if defn.get("prompt") == top_prompt:
                defn.pop("prompt", None)
            out["definition"] = defn
        if isinstance(out.get("definitions"), list):
            new_defs: list[Any] = []
            multi_defs = len(out["definitions"]) > 1
            for d in out["definitions"]:
                if isinstance(d, dict):
                    cd = dict(d)
                    if cd.get("help") == top_help:
                        cd.pop("help", None)
                    if not multi_defs and cd.get("prompt") == top_prompt:
                        cd.pop("prompt", None)
                    new_defs.append(cd)
                else:
                    new_defs.append(d)
            out["definitions"] = new_defs
        prompts = out.get("prompts")
        if isinstance(prompts, list) and (not prompts or (top_prompt is not None and prompts == [top_prompt])):
            out.pop("prompts", None)
        declarations = out.get("declarations")
        if (
            isinstance(declarations, list)
            and isinstance(out.get("definitions"), list)
            and len(declarations) == len(out["definitions"])
            and all(
                isinstance(d, dict)
                and isinstance(x, dict)
                and (d.get("file_path"), d.get("line_s"), d.get("line_e"))
                == (x.get("file_path"), x.get("line_s"), x.get("line_e"))
                for d, x in zip(out["definitions"], declarations)
            )
        ):
            out.pop("declarations", None)
        if isinstance(out.get("kbuild"), list) and isinstance(out.get("compiled_files"), list):
            kb_paths = {r.get("path") for r in out["kbuild"] if isinstance(r, dict)}
            if all(isinstance(cf, dict) and cf.get("file_path") in kb_paths for cf in out["compiled_files"]):
                out.pop("compiled_files", None)
        return out

    if name == "get_nodemap_struct":
        out = dict(result)
        if out.get("outer_conds") == []:
            out.pop("outer_conds", None)
        if isinstance(out.get("items"), list):
            out["items"] = _compact_nodemap_struct_items(out["items"])
        return out

    if name == "inspect_struct" and (input_args.get("mode") in (None, "layout")):
        out = dict(result)
        if isinstance(out.get("members"), list):
            compact_members: list[Any] = []
            for m in out["members"]:
                if not isinstance(m, dict):
                    compact_members.append(m)
                    continue
                cm = dict(m)
                if cm.get("estimated") is False:
                    cm.pop("estimated", None)
                if cm.get("padding_before") == 0:
                    cm.pop("padding_before", None)
                if cm.get("crosses_cacheline") is False:
                    cm.pop("crosses_cacheline", None)
                if cm.get("bitfield_width") is None:
                    cm.pop("bitfield_width", None)
                if cm.get("bit_offset") is None:
                    cm.pop("bit_offset", None)
                compact_members.append(cm)
            out["members"] = compact_members
        return out

    if name == "get_release_insights" and (input_args.get("kind") in (None, "stats")):
        out = dict(result)
        if out.get("cycle") is None:
            out.pop("cycle", None)
        if out.get("compute_on_the_fly") is False:
            out.pop("compute_on_the_fly", None)
        if isinstance(out.get("available_metrics"), list):
            out["available_metrics"] = [
                {"key": m.get("key"), "label": m.get("label")}
                for m in out["available_metrics"]
                if isinstance(m, dict)
            ]
        if isinstance(out.get("first_timers"), list):
            out["first_timers"] = out["first_timers"][:10]
        if isinstance(out.get("top"), dict):
            compact_top = {}
            for role_key, role_rows in out["top"].items():
                if role_key == "authors" or not isinstance(role_rows, list):
                    compact_top[role_key] = role_rows
                else:
                    compact_top[role_key] = role_rows[:10]
            out["top"] = compact_top
        return out

    if name == "get_release_insights" and input_args.get("kind") == "removals":
        out = dict(result)
        for bucket in ("removed_subsystems", "removed_parts"):
            rows = out.get(bucket)
            if not isinstance(rows, list):
                continue
            compact_rows: list[Any] = []
            for item in rows:
                if not isinstance(item, dict):
                    compact_rows.append(item)
                    continue
                ci = dict(item)
                if isinstance(ci.get("commits"), list) and len(ci["commits"]) > 5:
                    ci["commits_total"] = len(ci["commits"])
                    ci["commits"] = ci["commits"][:5]
                if isinstance(ci.get("removed_dirs"), list) and len(ci["removed_dirs"]) > 10:
                    ci["removed_dirs_total"] = len(ci["removed_dirs"])
                    ci["removed_dirs"] = ci["removed_dirs"][:10]
                compact_rows.append(ci)
            out[bucket] = compact_rows
        return out

    if name == "get_tree":
        out = dict(result)
        if isinstance(out.get("entries"), list):
            compact_entries: list[Any] = []
            for e in out["entries"]:
                if not isinstance(e, dict):
                    compact_entries.append(e)
                    continue
                ce = dict(e)
                ce.pop("fid", None)
                if ce.get("ftype") in (None, "", 1, "1", 7, "7"):
                    ce.pop("ftype", None)
                if ce.get("s_stat") in (None, "", "0"):
                    ce.pop("s_stat", None)
                    ce.pop("s_stat_label", None)
                if ce.get("e_stat") in (None, "", "0"):
                    ce.pop("e_stat", None)
                compact_entries.append(ce)
            out["entries"] = compact_entries
        return out

    return result


def _execute_manage_toolset(
    *,
    toolset: str | None = None,
    describe_toolset: str | None = None,
    tools: list[str] | None = None,
    include_loaded: bool = False,
) -> dict[str, Any]:
    """Inspect or switch the active session toolset, or return full schemas for non-loaded tools."""
    sess = _ACTIVE_MCP_SESSION.get()
    fixed_ts = sess.fixed_toolset if sess is not None else _ACTIVE_FIXED_TOOLSET.get()
    prev_toolset = get_active_mcp_toolset()
    before_names = {t.name for t in visible_tools()}
    active_toolset = prev_toolset
    changed = False
    list_changed_sent = False

    if toolset is not None:
        target = toolset.strip().lower()
        if target not in VALID_TOOLSETS:
            raise StarletteHTTPException(
                status_code=422,
                detail=f"Invalid toolset {toolset!r}; expected one of: all, core, nodemap.",
            )
        if fixed_ts is not None and target != fixed_ts:
            raise StarletteHTTPException(
                status_code=400,
                detail={
                    "code": "fixed_toolset_endpoint",
                    "fixed_toolset": fixed_ts,
                    "message": (
                        f"Endpoint is pinned to the {fixed_ts!r} toolset; connect to {MCP_PATH} to switch "
                        "toolsets dynamically, or use invoke_tool."
                    ),
                },
            )
        if sess is None:
            if target != prev_toolset:
                raise StarletteHTTPException(
                    status_code=400,
                    detail={
                        "code": "stateless_session",
                        "active_toolset": prev_toolset,
                        "requested_toolset": target,
                        "message": (
                            f"Dynamic toolset switching requires an active MCP session (send {SESSION_ID_HEADER} "
                            f"from initialize). For stateless requests, connect with ?toolset={target} or use "
                            f"manage_toolset(describe_toolset={target!r}) + invoke_tool(name=..., arguments=...)."
                        ),
                    },
                )
        elif sess.mode == "http":
            store = sess.store or mcp_session_store
            updated, changed, status = store.update_toolset(
                sess.session_id or "",
                target,
                auth_fingerprint=sess.auth_fingerprint,
            )
            if status in ("not_found", "expired") or updated is None:
                raise StarletteHTTPException(
                    status_code=404,
                    detail={
                        "code": "session_not_found",
                        "message": "MCP session not found or expired. Re-initialize to start a new session.",
                    },
                )
            if status == "auth_mismatch":
                raise StarletteHTTPException(
                    status_code=403,
                    detail={
                        "code": "session_auth_mismatch",
                        "message": "Session does not match the authenticated caller or scope.",
                    },
                )
            sess.toolset = updated.toolset
            active_toolset = updated.toolset
        else:
            changed = sess.toolset != target
            sess.toolset = target
            active_toolset = target

        if changed and sess is not None:
            notif = {"jsonrpc": "2.0", "method": TOOLS_LIST_CHANGED_METHOD}
            sess.pending_notifications.append(notif)
            if sess.on_toolset_changed is not None:
                try:
                    sess.on_toolset_changed(active_toolset)
                except Exception as exc:  # noqa: BLE001 - notification delivery is best-effort
                    logger.debug("MCP tools/list_changed emitter error: %s", exc)
            list_changed_sent = True

    current_visible = visible_tools(toolset=active_toolset)
    current_names = [t.name for t in current_visible]
    current_name_set = set(current_names)
    describing_only = toolset is None and (describe_toolset is not None or tools is not None)
    out: dict[str, Any] = {
        "active_toolset": active_toolset,
        "session_active": sess is not None,
        "available_toolsets": sorted(VALID_TOOLSETS),
        "tool_count": len(current_visible),
    }
    if not describing_only:
        out["tools"] = current_names
    if toolset is not None:
        out["previous_toolset"] = prev_toolset
        out["changed"] = changed
        out["list_changed_sent"] = list_changed_sent
        out["added_tools"] = [n for n in current_names if n not in before_names]
    else:
        unloaded: dict[str, list[str]] = {}
        for ts_name in ("core", "nodemap"):
            extra = [t.name for t in visible_tools(toolset=ts_name) if t.name not in current_name_set]
            if extra:
                unloaded[ts_name] = extra
        out["unloaded_toolsets"] = unloaded

    if describe_toolset is not None or tools is not None:
        schemas: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        if describe_toolset is not None:
            norm_desc = describe_toolset.strip().lower()
            if norm_desc not in VALID_TOOLSETS:
                raise StarletteHTTPException(
                    status_code=422,
                    detail=f"Invalid describe_toolset {describe_toolset!r}; expected one of: all, core, nodemap.",
                )
            for t in visible_tools(toolset=norm_desc):
                if not include_loaded and t.name in current_name_set:
                    continue
                if t.name not in seen_names:
                    schemas.append(t.describe())
                    seen_names.add(t.name)
        if tools is not None:
            req_names = [str(n).strip() for n in tools if str(n).strip()]
            unknown = [n for n in req_names if n not in TOOLS]
            if unknown:
                raise StarletteHTTPException(
                    status_code=404,
                    detail={
                        "code": "unknown_tool",
                        "unknown_tools": unknown,
                        "message": f"Unknown tool(s): {', '.join(unknown[:10])}",
                    },
                )
            active_features = get_active_features()
            active_repo = get_active_repo_name()
            for n in req_names:
                if n in seen_names:
                    continue
                t = TOOLS[n]
                if not _caller_has_tool_write_access(t.required_scope):
                    raise StarletteHTTPException(
                        status_code=403,
                        detail=f"Tool {n!r} requires write scope {t.required_scope!r} and api.allow_writes=true.",
                    )
                if (
                    t.required_features
                    and not all(active_features.get(feat, False) for feat in t.required_features)
                    and not (t.name == "lookup_man" and default_man_repo_name() is not None)
                ):
                    missing = [feat for feat in t.required_features if not active_features.get(feat, False)]
                    raise StarletteHTTPException(
                        status_code=403,
                        detail=f"Feature(s) {', '.join(missing)} disabled for repository {active_repo!r}.",
                    )
                schemas.append(t.describe())
                seen_names.add(n)
        out["schemas"] = schemas

    return out


def call_tool(name: Any, arguments: Any, *, bypass_toolset_gate: bool = False) -> dict[str, Any]:
    """Validate `arguments`, enforce toolset, scope, & repo feature gates, and run one tool."""
    if not isinstance(name, str) or name not in TOOLS:
        raise McpError(INVALID_PARAMS, f"Unknown tool: {str(name)[:128]!r}")
    tool = TOOLS[name]
    if not bypass_toolset_gate:
        active_toolset = get_active_mcp_toolset()
        if active_toolset != "all" and active_toolset not in tool.toolsets:
            raise McpError(
                INVALID_PARAMS,
                f"Tool {name!r} is not available in the {active_toolset!r} toolset.",
            )
    if not _caller_has_tool_write_access(tool.required_scope):
        return _tool_error(403, f"Tool {name!r} requires write scope {tool.required_scope!r} and api.allow_writes=true.")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise McpError(INVALID_PARAMS, "Tool arguments must be a JSON object.")

    args = dict(arguments)
    repo = args.pop("repo", None)
    if repo is not None and (not isinstance(repo, str) or not repo.strip() or len(repo) > MAX_REPO_NAME_LENGTH):
        return _tool_error(422, [{"loc": ["repo"], "msg": "repo must be a non-empty repository name", "type": "string_type"}])
    for key in tool.list_params:
        if isinstance(args.get(key), str):
            args[key] = [args[key]]

    if name in _NODEMAP_STRICT_TOOLS:
        if name == "preview_nodemap_canvas":
            strict_errors = validate_preview_with_structural_ops(args)
        else:
            from api.routers.nodemap import validate_nodemap_payload_strict

            strict_errors = validate_nodemap_payload_strict(args)
        if strict_errors:
            return _tool_error(422, strict_errors)

    try:
        validated = tool.model.model_validate(args)
    except ValidationError as exc:
        return _tool_error(422, _validation_detail(exc))

    if name == "invoke_tool":
        target_name = str(getattr(validated, "name", "")).strip()
        target_args = dict(getattr(validated, "arguments", {}) or {})
        if target_name == "invoke_tool":
            return _tool_error(400, "Cannot invoke 'invoke_tool' recursively.")
        if target_name not in TOOLS:
            return _tool_error(404, f"Unknown tool: {target_name[:128]!r}")
        target_tool = TOOLS[target_name]
        if not _caller_has_tool_write_access(target_tool.required_scope):
            return _tool_error(
                403,
                f"Tool {target_name!r} requires write scope {target_tool.required_scope!r} and api.allow_writes=true.",
            )
        if repo is not None and "repo" not in target_args:
            target_args["repo"] = repo
        return call_tool(target_name, target_args, bypass_toolset_gate=True)

    proj_opts = {
        key: getattr(validated, key)
        for key in _MCP_PROJECTION_KEYS
        if hasattr(validated, key)
    }

    if tool.body_param_name and tool.body_model is not None:
        kwargs = {key: getattr(validated, key) for key in tool.direct_param_names if hasattr(validated, key)}
        set_fields = getattr(validated, "model_fields_set", set())
        body_data = {
            key: getattr(validated, key)
            for key in tool.body_model.model_fields
            if hasattr(validated, key) and (key in set_fields or getattr(validated, key) is not None)
        }
        try:
            kwargs[tool.body_param_name] = tool.body_model.model_validate(body_data)
        except ValidationError as exc:
            return _tool_error(422, _validation_detail(exc))
    else:
        kwargs = {
            key: getattr(validated, key)
            for key in type(validated).model_fields
            if key not in _MCP_PROJECTION_KEYS
        }
        if name == "get_capabilities":
            kwargs["include_endpoints"] = bool(proj_opts.get("include_endpoints") or proj_opts.get("verbose"))
            kwargs["verbose"] = bool(proj_opts.get("verbose"))
        elif name == "preview_nodemap_canvas":
            kwargs["_fields_set"] = set(getattr(validated, "model_fields_set", set()))
        elif name == "get_file_slice":
            if "limit" not in getattr(validated, "model_fields_set", set()):
                kwargs["limit"] = None

    token = None
    repo_name = (repo or "").strip()
    if repo is not None:
        token = set_active_repository(repo_name)
        if token is None:
            return _tool_error(404, f"Unknown repository: {repo_name[:64]!r} (see get_capabilities or list_refs)")
    elif name == "lookup_man":
        auto_man_repo = default_man_repo_name()
        if auto_man_repo:
            token = set_active_repository(auto_man_repo)

    def _run_once(timeout_s: float) -> dict[str, Any]:
        with request_deadline_context(timeout_s):
            try:
                for dep in tool.dependencies:
                    dep()
                result = tool.endpoint(**kwargs)
                # If a real background job is actively building in `jobs`, wait up to remaining budget.
                if isinstance(result, Response) and result.status_code == 202:
                    try:
                        from webapp.backend.services.jobs import jobs as _job_mgr

                        wait_budget = remaining_request_budget(timeout_s, reserve=2.0, minimum=1.0)
                        deadline = time.monotonic() + wait_budget
                        while (
                            isinstance(result, Response)
                            and result.status_code == 202
                            and time.monotonic() < deadline
                        ):
                            with _job_mgr._lock:
                                has_active_jobs = bool(_job_mgr._jobs)
                            if not has_active_jobs:
                                break
                            time.sleep(0.5)
                            result = tool.endpoint(**kwargs)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("MCP job wait interrupted: %s", exc)
            except (QueryTimeoutError, TimeoutError, subprocess.TimeoutExpired) as exc:
                return _timeout_tool_error(name, timeout_s, str(exc) or None)
            except StarletteHTTPException as exc:
                if exc.status_code == 504:
                    detail_msg = exc.detail if isinstance(exc.detail, str) else None
                    return _timeout_tool_error(name, timeout_s, detail_msg)
                return _tool_error(exc.status_code, exc.detail)
            except Exception:
                logger.exception("MCP tool %s failed", name)
                return _tool_error(500, "Internal server error")
            if isinstance(result, Response):
                return _response_result(result)
            projected = _project_mcp_result(name, result, proj_opts, args)
            out = _tool_success(projected)
            if (
                name in ("search_mail", "get_mail")
                and isinstance(projected, dict)
                and (projected.get("available") is False or bool(projected.get("error")))
            ):
                out["isError"] = True
            return out

    def _wait_with_progress(event: threading.Event, timeout_s: float, *, label: str) -> bool:
        started = time.monotonic()
        deadline = started + timeout_s
        step = max(0.01, float(PROGRESS_INTERVAL_SECONDS))
        tick = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return event.is_set()
            if event.wait(timeout=min(step, remaining)):
                return True
            tick += 1
            elapsed = time.monotonic() - started
            _emit_progress(tick, f"{label} ({elapsed:.1f}s elapsed)")

    try:
        timeout_s = _query_timeout_seconds()
        resolved_repo = get_active_repo_name()
        use_singleflight = name not in _SINGLEFLIGHT_BYPASS_TOOLS
        if not use_singleflight:
            done_evt = threading.Event()
            holder: dict[str, Any] = {}
            ctx = contextvars.copy_context()

            def _direct_worker() -> None:
                try:
                    holder["result"] = ctx.run(_run_once, timeout_s)
                except Exception:
                    logger.exception("MCP worker %s failed", name)
                    holder["result"] = _tool_error(500, "Internal server error")
                finally:
                    done_evt.set()

            worker_t = threading.Thread(target=_direct_worker, name=f"mcp-{name}", daemon=True)
            worker_t.start()
            if _wait_with_progress(done_evt, timeout_s, label=f"Running {name}"):
                return holder["result"]
            return _timeout_tool_error(name, timeout_s)

        normalized_for_key = validated.model_dump(mode="python")
        sf_key = _canonical_singleflight_key(resolved_repo, name, normalized_for_key, proj_opts)
        entry, is_leader = _SINGLEFLIGHT.acquire(sf_key)
        if is_leader:
            worker_done = threading.Event()
            holder_sf: dict[str, Any] = {}
            ctx = contextvars.copy_context()

            def _sf_worker() -> None:
                try:
                    res = ctx.run(_run_once, timeout_s)
                except Exception:
                    logger.exception("MCP singleflight worker %s failed", name)
                    res = _tool_error(500, "Internal server error")
                holder_sf["result"] = res
                _SINGLEFLIGHT.finish(sf_key, entry, res)
                worker_done.set()

            worker_t = threading.Thread(target=_sf_worker, name=f"mcp-{name}", daemon=True)
            worker_t.start()
            if _wait_with_progress(worker_done, timeout_s, label=f"Running {name}"):
                return copy.deepcopy(holder_sf["result"])
            timeout_err = _timeout_tool_error(name, timeout_s)
            _SINGLEFLIGHT.finish(sf_key, entry, timeout_err)
            return copy.deepcopy(timeout_err)

        if _wait_with_progress(entry.done, timeout_s, label=f"Waiting on coalesced {name}") and entry.result is not None:
            return copy.deepcopy(entry.result)
        return _timeout_tool_error(name, timeout_s)
    finally:
        reset_active_repository(token)


# ------------------------------------------------------------------ JSON-RPC dispatcher


def _error(msg_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def negotiate_protocol_version(requested: Any) -> str:
    """Echo a supported client version, otherwise answer with the latest supported version."""
    return requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION


def _initialize(params: dict[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    if requested is not None and not isinstance(requested, str):
        raise McpError(INVALID_PARAMS, "protocolVersion must be a string.")
    return {
        "protocolVersion": negotiate_protocol_version(requested),
        "capabilities": {"tools": {"listChanged": is_list_changed_supported()}},
        "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": SERVER_VERSION},
        "instructions": SERVER_INSTRUCTIONS,
    }


def visible_tools(
    scopes: frozenset[str] | None = None,
    *,
    toolset: str | None = None,
    filter_features: bool = True,
) -> list[McpTool]:
    """Return tools visible to the current caller, filtered by scope, active toolset, and repo features."""
    eff_toolset = (toolset if toolset is not None else get_active_mcp_toolset()).strip().lower()
    active_features = get_active_features() if filter_features else None
    visible: list[McpTool] = []
    for tool in TOOLS.values():
        if not _caller_has_tool_write_access(tool.required_scope, scopes):
            continue
        if eff_toolset != "all" and eff_toolset not in tool.toolsets:
            continue
        if (
            active_features is not None
            and tool.required_features
            and not all(active_features.get(feat, False) for feat in tool.required_features)
            and not (tool.name == "lookup_man" and default_man_repo_name() is not None)
        ):
            continue
        visible.append(tool)
    return visible


def _tools_list(params: dict[str, Any]) -> dict[str, Any]:
    if params.get("cursor") not in (None, ""):
        raise McpError(INVALID_PARAMS, "Invalid cursor: this server returns every tool in one page.")
    return {"tools": [tool.describe() for tool in visible_tools()]}


def _tools_call(params: dict[str, Any]) -> dict[str, Any]:
    if "name" not in params:
        raise McpError(INVALID_PARAMS, "tools/call requires `name`.")
    meta = params.get("_meta")
    progress_token = _valid_progress_token(meta.get("progressToken")) if isinstance(meta, dict) else None
    tok = _ACTIVE_PROGRESS_TOKEN.set(progress_token)
    try:
        return call_tool(params.get("name"), params.get("arguments"))
    finally:
        _ACTIVE_PROGRESS_TOKEN.reset(tok)


_METHODS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "initialize": _initialize,
    "ping": lambda _params: {},
    "tools/list": _tools_list,
    "tools/call": _tools_call,
}


def handle_message(msg: Any) -> dict[str, Any] | None:
    """Dispatch one JSON-RPC message; returns the response, or None for notifications and client responses."""
    if not isinstance(msg, dict):
        return _error(None, INVALID_REQUEST, "Invalid Request: expected a JSON-RPC 2.0 object.")
    has_id = "id" in msg
    msg_id = msg.get("id") if has_id and _valid_id(msg.get("id")) else None
    if msg.get("jsonrpc") != "2.0":
        return _error(msg_id, INVALID_REQUEST, 'Invalid Request: jsonrpc must be "2.0".')
    if "method" not in msg:
        if has_id and ("result" in msg or "error" in msg):
            return None
        return _error(msg_id, INVALID_REQUEST, "Invalid Request: missing method.")
    method = msg["method"]
    if not isinstance(method, str) or not method:
        return _error(msg_id, INVALID_REQUEST, "Invalid Request: method must be a non-empty string.")
    if has_id and not _valid_id(msg["id"]):
        return _error(None, INVALID_REQUEST, "Invalid Request: id must be a string or integer.")
    params = msg.get("params")
    if params is not None and not isinstance(params, (dict, list)):
        return _error(msg_id, INVALID_REQUEST, "Invalid Request: params must be an object.")
    if not has_id:
        return None
    if isinstance(params, list):
        return _error(msg_id, INVALID_PARAMS, "Invalid params: params must be an object.")
    handler = _METHODS.get(method)
    if handler is None:
        return _error(msg_id, METHOD_NOT_FOUND, f"Method not found: {method[:128]}")
    try:
        return _result(msg_id, handler(params or {}))
    except McpError as exc:
        return _error(msg_id, exc.code, exc.message, exc.data)
    except Exception:
        logger.exception("MCP method %s failed", method)
        return _error(msg_id, INTERNAL_ERROR, "Internal error")


def handle_payload(payload: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Dispatch a decoded message or JSON-RPC batch (at most `MAX_BATCH_SIZE` messages, at most 1 `tools/call`)."""
    if isinstance(payload, list):
        if not payload:
            return _error(None, INVALID_REQUEST, "Invalid Request: empty batch.")
        if len(payload) > MAX_BATCH_SIZE:
            return _error(None, INVALID_REQUEST, f"Invalid Request: batch exceeds {MAX_BATCH_SIZE} messages.")
        if sum(1 for m in payload if isinstance(m, dict) and m.get("method") == "tools/call") > 1:
            return _error(None, INVALID_REQUEST, "Invalid Request: at most one tools/call per batch.")
        responses = [r for r in (handle_message(m) for m in payload) if r is not None]
        return responses or None
    return handle_message(payload)


_UNPARSABLE = object()


def _decode_json(raw: str | bytes) -> Any:
    """Decoded JSON, or `_UNPARSABLE` for malformed, non-UTF, or too deeply nested input."""
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return _UNPARSABLE


def handle_raw(raw: str | bytes) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Decode one JSON text and dispatch it (`-32700` on malformed JSON)."""
    payload = _decode_json(raw)
    if payload is _UNPARSABLE:
        return _error(None, PARSE_ERROR, "Parse error: invalid JSON.")
    return handle_payload(payload)


def is_envelope_error(response: Any) -> bool:
    """True for a parse / invalid-request error answering an unusable message (HTTP 400)."""
    return (
        isinstance(response, dict)
        and response.get("id") is None
        and isinstance(response.get("error"), dict)
        and response["error"].get("code") in _ENVELOPE_ERRORS
    )


# ------------------------------------------------------------------ Streamable HTTP transport

router = APIRouter()
_NOT_ALLOWED_METHODS = ["PUT", "PATCH", "HEAD", "OPTIONS"]


def _sessions_enabled() -> bool:
    return bool((get_api_server_config().get("mcp_sessions") or {}).get("enabled", True))


async def _read_body(request: Request) -> bytes | None:
    """Request body, or None once it exceeds `MAX_BODY_BYTES`."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _summarize_mcp_call(payload: Any) -> str:
    if isinstance(payload, dict):
        method = str(payload.get("method") or "?")
        if method == "tools/call" and isinstance(payload.get("params"), dict):
            tname = payload["params"].get("name", "?")
            targs = payload["params"].get("arguments")
            arg_str = json.dumps(targs, ensure_ascii=False)[:160] if isinstance(targs, dict) else ""
            return f"tools/call {tname}({arg_str})"
        return method
    if isinstance(payload, list):
        return f"batch[{len(payload)}]"
    return "invalid"


def _session_error_response(status: str) -> JSONResponse:
    if status == "auth_mismatch":
        return JSONResponse(
            _error(None, -32000, "Session does not match the authenticated caller or scope."),
            status_code=403,
        )
    return JSONResponse(
        _error(None, -32000, "Session not found or expired. Re-initialize to start a new session."),
        status_code=404,
    )


async def _mcp_post_impl(request: Request, *, fixed_toolset: str | None = None) -> Response:
    """Streamable HTTP handler (stateful with `Mcp-Session-Id`, plus stateless fallback) shared by `/api/mcp*`."""
    query_toolset = request.query_params.get("toolset")
    header_toolset = request.headers.get("x-ki-toolset")
    raw_toolset = query_toolset if query_toolset is not None else header_toolset
    explicit_toolset: str | None = None
    if raw_toolset is not None:
        norm_q = raw_toolset.strip().lower()
        if norm_q not in VALID_TOOLSETS:
            logger.warning("MCP[%s] 400 invalid toolset %r", fixed_toolset or get_default_mcp_toolset(), raw_toolset[:32])
            return JSONResponse(
                _error(
                    None,
                    INVALID_REQUEST,
                    f"Invalid toolset {raw_toolset[:32]!r}; expected one of: all, core, nodemap.",
                ),
                status_code=400,
            )
        if fixed_toolset is not None and norm_q != fixed_toolset:
            logger.warning("MCP[%s] 400 conflicting toolset %r", fixed_toolset, norm_q)
            return JSONResponse(
                _error(
                    None,
                    INVALID_REQUEST,
                    f"Conflicting toolset {norm_q!r} on fixed {fixed_toolset!r} endpoint.",
                ),
                status_code=400,
            )
        explicit_toolset = norm_q

    header_version = request.headers.get("mcp-protocol-version")
    if header_version and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
        logger.warning(
            "MCP[%s] 400 unsupported MCP-Protocol-Version %r",
            explicit_toolset or fixed_toolset or get_default_mcp_toolset(),
            header_version[:32],
        )
        return JSONResponse(
            _error(None, INVALID_REQUEST, f"Unsupported MCP-Protocol-Version: {header_version[:32]}"),
            status_code=400,
        )

    sessions_enabled = _sessions_enabled()
    raw_session_id = request.headers.get("mcp-session-id")
    caller_fingerprint = current_auth_fingerprint()
    active_session: McpSession | None = None

    if raw_session_id is not None:
        if not validate_session_id(raw_session_id):
            logger.warning("MCP 400 malformed Mcp-Session-Id header")
            return JSONResponse(
                _error(None, INVALID_REQUEST, f"Invalid {SESSION_ID_HEADER} header."),
                status_code=400,
            )
        if not sessions_enabled:
            return JSONResponse(
                _error(None, -32000, "MCP sessions are disabled; omit Mcp-Session-Id for stateless requests."),
                status_code=404,
            )
        active_session, sess_status = await run_in_threadpool(
            mcp_session_store.verify_and_touch,
            raw_session_id,
            auth_fingerprint=caller_fingerprint,
        )
        if sess_status != "ok" or active_session is None:
            logger.warning("MCP session rejected (%s)", sess_status)
            return _session_error_response(sess_status)
        if fixed_toolset is not None and active_session.toolset != fixed_toolset:
            return JSONResponse(
                _error(
                    None,
                    INVALID_REQUEST,
                    f"Session toolset {active_session.toolset!r} conflicts with fixed {fixed_toolset!r} endpoint.",
                ),
                status_code=400,
            )

    # Toolset precedence: fixed endpoint > explicit ?toolset= > X-KI-Toolset > active session > configured default.
    if fixed_toolset is not None:
        active_toolset = fixed_toolset
    elif explicit_toolset is not None:
        active_toolset = explicit_toolset
    elif active_session is not None:
        active_toolset = active_session.toolset
    else:
        active_toolset = get_default_mcp_toolset()

    body = await _read_body(request)
    if body is None:
        logger.warning("MCP[%s] 413 request body too large", active_toolset)
        return JSONResponse(_error(None, INVALID_REQUEST, "Request body too large."), status_code=413)
    payload = _decode_json(body)
    if payload is _UNPARSABLE:
        logger.warning(
            "MCP[%s] 400 invalid JSON (bytes=%d content_type=%r)",
            active_toolset,
            len(body),
            (request.headers.get("content-type") or "")[:64],
        )
        return JSONResponse(_error(None, PARSE_ERROR, "Parse error: invalid JSON."), status_code=400)

    summary = _summarize_mcp_call(payload)
    started = time.monotonic()
    accept_header = (request.headers.get("accept") or "").lower()
    is_init_request = (
        isinstance(payload, dict)
        and payload.get("method") == "initialize"
        and "id" in payload
        and _valid_id(payload.get("id"))
    )
    wants_progress_sse = (
        "text/event-stream" in accept_header
        and isinstance(payload, dict)
        and payload.get("method") == "tools/call"
        and isinstance(payload.get("params"), dict)
        and isinstance(payload["params"].get("_meta"), dict)
        and _valid_progress_token(payload["params"]["_meta"].get("progressToken")) is not None
    )

    resp_headers: dict[str, str] = {}
    if active_session is not None:
        resp_headers[SESSION_ID_HEADER] = active_session.session_id

    if wants_progress_sse:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        def _push_event(frame: dict[str, Any]) -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, frame)

        def _on_sse_toolset_changed(_new_ts: str) -> None:
            notif = {"jsonrpc": "2.0", "method": TOOLS_LIST_CHANGED_METHOD}
            _push_event(notif)
            if active_session is not None:
                _SESSION_SUBSCRIBERS.notify(active_session.session_id, notif)

        eff_fixed = fixed_toolset or (active_session.fixed_toolset or None if active_session is not None else None)

        async def _sse_stream():
            if active_session is not None and explicit_toolset is None and fixed_toolset is None:
                toolset_tok = set_active_mcp_toolset(None, clear=True)
            else:
                toolset_tok = set_active_mcp_toolset(active_toolset)
            tok_in = _IN_MCP_REQUEST.set(True)
            tok_fixed = _ACTIVE_FIXED_TOOLSET.set(eff_fixed)
            try:
                with (
                    mcp_session_context(
                        mode="http",
                        session_id=active_session.session_id,
                        toolset=active_session.toolset,
                        fixed_toolset=eff_fixed,
                        auth_fingerprint=caller_fingerprint,
                        read_only=active_session.read_only,
                        allow_writes=active_session.allow_writes,
                        store=mcp_session_store,
                        on_toolset_changed=_on_sse_toolset_changed,
                    )
                    if active_session is not None
                    else contextlib.nullcontext()
                ):
                    ctx = contextvars.copy_context()

                    def _run_sse() -> None:
                        try:
                            with progress_emitter_context(_push_event):
                                resp_obj = handle_payload(payload)
                            if resp_obj is not None:
                                _push_event(resp_obj)
                        finally:
                            with contextlib.suppress(RuntimeError):
                                loop.call_soon_threadsafe(queue.put_nowait, None)

                    fut = loop.run_in_executor(None, ctx.run, _run_sse)
                    while True:
                        item = await queue.get()
                        if item is None:
                            break
                        yield f"data: {_dump(item)}\n\n".encode()
                    await fut
            finally:
                _ACTIVE_FIXED_TOOLSET.reset(tok_fixed)
                _IN_MCP_REQUEST.reset(tok_in)
                reset_active_mcp_toolset(toolset_tok)
                elapsed_ms = (time.monotonic() - started) * 1000.0
                logger.info("MCP[%s] %s -> sse (%.1f ms)", active_toolset, summary, elapsed_ms)

        return StreamingResponse(
            _sse_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **resp_headers},
        )

    def _on_http_toolset_changed(_new_ts: str) -> None:
        if active_session is not None:
            _SESSION_SUBSCRIBERS.notify(
                active_session.session_id,
                {"jsonrpc": "2.0", "method": TOOLS_LIST_CHANGED_METHOD},
            )

    eff_fixed = fixed_toolset or (active_session.fixed_toolset or None if active_session is not None else None)
    if active_session is not None and explicit_toolset is None and fixed_toolset is None:
        toolset_token = set_active_mcp_toolset(None, clear=True)
    else:
        toolset_token = set_active_mcp_toolset(active_toolset)
    tok_in = _IN_MCP_REQUEST.set(True)
    tok_fixed = _ACTIVE_FIXED_TOOLSET.set(eff_fixed)
    pending_notifications: list[dict[str, Any]] = []
    try:
        if active_session is not None:
            with mcp_session_context(
                mode="http",
                session_id=active_session.session_id,
                toolset=active_session.toolset,
                fixed_toolset=eff_fixed,
                auth_fingerprint=caller_fingerprint,
                read_only=active_session.read_only,
                allow_writes=active_session.allow_writes,
                store=mcp_session_store,
                on_toolset_changed=_on_http_toolset_changed,
            ) as sess_ctx:
                response = await run_in_threadpool(handle_payload, payload)
                pending_notifications = list(sess_ctx.pending_notifications)
        else:
            response = await run_in_threadpool(handle_payload, payload)
    finally:
        _ACTIVE_FIXED_TOOLSET.reset(tok_fixed)
        _IN_MCP_REQUEST.reset(tok_in)
        reset_active_mcp_toolset(toolset_token)

    # Create a persistent session on successful `initialize` when sessions are enabled and none was supplied.
    if (
        is_init_request
        and active_session is None
        and sessions_enabled
        and isinstance(response, dict)
        and isinstance(response.get("result"), dict)
    ):
        srv_cfg = get_api_server_config()
        eff_allow_writes = bool(srv_cfg.get("allow_writes", False))
        active_scopes = get_active_api_scopes()
        eff_read_only = not (eff_allow_writes and any(s in active_scopes for s in ("write", "nodemap:write")))
        created_session = await run_in_threadpool(
            mcp_session_store.create,
            toolset=active_toolset,
            repo=get_active_repo_name(),
            protocol_version=str(response["result"].get("protocolVersion") or LATEST_PROTOCOL_VERSION),
            auth_fingerprint=caller_fingerprint,
            read_only=eff_read_only,
            allow_writes=eff_allow_writes,
            fixed_toolset=fixed_toolset,
        )
        resp_headers[SESSION_ID_HEADER] = created_session.session_id

    elapsed_ms = (time.monotonic() - started) * 1000.0
    if response is None:
        logger.info("MCP[%s] %s -> 202 (%.1f ms)", active_toolset, summary, elapsed_ms)
        return Response(status_code=202, headers=resp_headers)

    if pending_notifications and "text/event-stream" in accept_header:
        frames = [f"data: {_dump(note)}\n\n" for note in pending_notifications]
        frames.append(f"data: {_dump(response)}\n\n")
        logger.info("MCP[%s] %s -> sse+list_changed (%.1f ms)", active_toolset, summary, elapsed_ms)
        return Response(
            content="".join(frames).encode("utf-8"),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **resp_headers},
        )

    is_err = (
        isinstance(response, dict)
        and (
            "error" in response
            or (isinstance(response.get("result"), dict) and response["result"].get("isError"))
        )
    )
    logger.info("MCP[%s] %s -> %s (%.1f ms)", active_toolset, summary, "error" if is_err else "ok", elapsed_ms)
    return JSONResponse(
        response,
        status_code=400 if is_envelope_error(response) else 200,
        headers=resp_headers,
    )


async def _mcp_get_impl(request: Request, *, fixed_toolset: str | None = None) -> Response:
    """Server-to-client SSE notification stream (`GET /api/mcp*`) for stateful sessions."""
    if not _sessions_enabled():
        return JSONResponse(
            _error(None, -32000, "Method not allowed: stateless MCP server, use POST."),
            status_code=405,
            headers={"Allow": "POST"},
        )
    accept_header = (request.headers.get("accept") or "").lower()
    if "text/event-stream" not in accept_header:
        return JSONResponse(
            _error(None, INVALID_REQUEST, "GET /api/mcp requires Accept: text/event-stream."),
            status_code=406,
        )
    raw_session_id = request.headers.get("mcp-session-id")
    if not raw_session_id or not validate_session_id(raw_session_id):
        return JSONResponse(
            _error(None, INVALID_REQUEST, f"Missing or invalid {SESSION_ID_HEADER} header."),
            status_code=400,
        )
    caller_fingerprint = current_auth_fingerprint()
    session, sess_status = await run_in_threadpool(
        mcp_session_store.verify_and_touch,
        raw_session_id,
        auth_fingerprint=caller_fingerprint,
    )
    if sess_status != "ok" or session is None:
        return _session_error_response(sess_status)
    if fixed_toolset is not None and session.toolset != fixed_toolset:
        return JSONResponse(
            _error(
                None,
                INVALID_REQUEST,
                f"Session toolset {session.toolset!r} conflicts with fixed {fixed_toolset!r} endpoint.",
            ),
            status_code=400,
        )

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    _SESSION_SUBSCRIBERS.subscribe(session.session_id, loop, queue)

    async def _stream():
        seen_version = session.toolset_version
        last_write = time.monotonic()
        try:
            # Flush an immediate SSE priming comment so GZipMiddleware/proxies deliver 200 OK headers right away.
            yield b": connected\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=_SSE_POLL_INTERVAL_SECONDS)
                except TimeoutError:
                    if await request.is_disconnected():
                        break
                    cur = await run_in_threadpool(mcp_session_store.get, session.session_id, touch=False)
                    if cur is None:
                        break
                    if cur.toolset_version > seen_version:
                        seen_version = cur.toolset_version
                        last_write = time.monotonic()
                        yield f"data: {_dump({'jsonrpc': '2.0', 'method': TOOLS_LIST_CHANGED_METHOD})}\n\n".encode()
                    elif (time.monotonic() - last_write) >= _SSE_KEEPALIVE_SECONDS:
                        last_write = time.monotonic()
                        yield b": keepalive\n\n"
                    continue
                if item is None:
                    break
                cur = await run_in_threadpool(mcp_session_store.get, session.session_id, touch=False)
                if cur is not None:
                    seen_version = max(seen_version, cur.toolset_version)
                last_write = time.monotonic()
                yield f"data: {_dump(item)}\n\n".encode()
        finally:
            _SESSION_SUBSCRIBERS.unsubscribe(session.session_id, loop, queue)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            SESSION_ID_HEADER: session.session_id,
        },
    )


async def _mcp_delete_impl(request: Request, *, fixed_toolset: str | None = None) -> Response:
    """Explicitly terminate and remove a stateful MCP session (`DELETE /api/mcp*`)."""
    if not _sessions_enabled():
        return JSONResponse(
            _error(None, -32000, "Method not allowed: stateless MCP server, use POST."),
            status_code=405,
            headers={"Allow": "POST"},
        )
    raw_session_id = request.headers.get("mcp-session-id")
    if not raw_session_id or not validate_session_id(raw_session_id):
        return JSONResponse(
            _error(None, INVALID_REQUEST, f"Missing or invalid {SESSION_ID_HEADER} header."),
            status_code=400,
        )
    caller_fingerprint = current_auth_fingerprint()
    if fixed_toolset is not None:
        existing = await run_in_threadpool(mcp_session_store.get, raw_session_id, touch=False)
        if existing is not None and existing.toolset != fixed_toolset:
            return JSONResponse(
                _error(
                    None,
                    INVALID_REQUEST,
                    f"Session toolset {existing.toolset!r} conflicts with fixed {fixed_toolset!r} endpoint.",
                ),
                status_code=400,
            )
    status = await run_in_threadpool(
        mcp_session_store.delete,
        raw_session_id,
        auth_fingerprint=caller_fingerprint,
    )
    if status == "deleted":
        _SESSION_SUBSCRIBERS.close_session(raw_session_id)
        return Response(status_code=204)
    return _session_error_response(status)


@router.post(MCP_PATH, include_in_schema=False)
async def mcp_post(request: Request) -> Response:
    """Streamable HTTP (`?toolset=all|core|nodemap` or `X-KI-Toolset`, stateful via `Mcp-Session-Id` or stateless)."""
    return await _mcp_post_impl(request)


@router.post(MCP_CORE_PATH, include_in_schema=False)
async def mcp_post_core(request: Request) -> Response:
    """Streamable HTTP pinned to the `core` (non-NodeMap) toolset."""
    return await _mcp_post_impl(request, fixed_toolset="core")


@router.post(MCP_NODEMAP_PATH, include_in_schema=False)
async def mcp_post_nodemap(request: Request) -> Response:
    """Streamable HTTP pinned to the `nodemap` toolset."""
    return await _mcp_post_impl(request, fixed_toolset="nodemap")


@router.get(MCP_PATH, include_in_schema=False)
async def mcp_get(request: Request) -> Response:
    """SSE notification stream for stateful MCP sessions."""
    return await _mcp_get_impl(request)


@router.get(MCP_CORE_PATH, include_in_schema=False)
async def mcp_get_core(request: Request) -> Response:
    """SSE notification stream for stateful sessions pinned to `core`."""
    return await _mcp_get_impl(request, fixed_toolset="core")


@router.get(MCP_NODEMAP_PATH, include_in_schema=False)
async def mcp_get_nodemap(request: Request) -> Response:
    """SSE notification stream for stateful sessions pinned to `nodemap`."""
    return await _mcp_get_impl(request, fixed_toolset="nodemap")


@router.delete(MCP_PATH, include_in_schema=False)
async def mcp_delete(request: Request) -> Response:
    """Terminate an active MCP session by `Mcp-Session-Id`."""
    return await _mcp_delete_impl(request)


@router.delete(MCP_CORE_PATH, include_in_schema=False)
async def mcp_delete_core(request: Request) -> Response:
    """Terminate an active `core`-pinned MCP session by `Mcp-Session-Id`."""
    return await _mcp_delete_impl(request, fixed_toolset="core")


@router.delete(MCP_NODEMAP_PATH, include_in_schema=False)
async def mcp_delete_nodemap(request: Request) -> Response:
    """Terminate an active `nodemap`-pinned MCP session by `Mcp-Session-Id`."""
    return await _mcp_delete_impl(request, fixed_toolset="nodemap")


@router.api_route(MCP_PATH, methods=_NOT_ALLOWED_METHODS, include_in_schema=False)
@router.api_route(MCP_CORE_PATH, methods=_NOT_ALLOWED_METHODS, include_in_schema=False)
@router.api_route(MCP_NODEMAP_PATH, methods=_NOT_ALLOWED_METHODS, include_in_schema=False)
async def mcp_method_not_allowed() -> Response:
    """Reject unsupported HTTP methods on `/api/mcp*`."""
    allow = "GET, POST, DELETE" if _sessions_enabled() else "POST"
    return JSONResponse(
        _error(None, -32000, f"Method not allowed: use {allow}."),
        status_code=405,
        headers={"Allow": allow},
    )


__all__ = [
    "LATEST_PROTOCOL_VERSION",
    "MCP_CORE_PATH",
    "MCP_NODEMAP_PATH",
    "MCP_PATH",
    "PROGRESS_INTERVAL_SECONDS",
    "SESSION_ID_HEADER",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOLS",
    "TOOLS_LIST_CHANGED_METHOD",
    "VALID_TOOLSETS",
    "McpError",
    "McpTool",
    "build_tool_registry",
    "call_tool",
    "clear_singleflight",
    "current_auth_fingerprint",
    "get_active_mcp_session",
    "get_active_mcp_toolset",
    "handle_message",
    "handle_payload",
    "handle_raw",
    "is_envelope_error",
    "is_in_mcp_request",
    "is_list_changed_supported",
    "mcp_session_context",
    "negotiate_protocol_version",
    "progress_emitter_context",
    "reset_active_mcp_toolset",
    "router",
    "set_active_mcp_toolset",
    "singleflight_stats",
    "visible_tools",
]
