"""api/mcp_tools.py - Consolidated MCP tool definitions, Pydantic models, and in-process handlers.

All REST `/api/v1/*` routes and response contracts stay untouched. This module defines the
consolidated MCP-only tool surface (dispatching in-process to `api/routers/v1.py` handlers and
`nodemap_canvas_service`) plus ephemeral `draft_id` handling for incremental NodeMap authoring.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from api.config import get_active_repo_name, require_feature, resolve_version
from api.nodemap_drafts import NodemapDraft, nodemap_draft_store, webapp_draft_url
from api.routers import v1 as v1_module
from api.routers.common import (
    DEFAULT_ARCH,
    DEFAULT_DEFINITION_ARCH,
    nodemap_canvas_service,
)
from api.routers.nodemap import (
    NodemapEdgeInput,
    NodemapGroupInput,
    NodemapNodeInput,
    NodemapTourInput,
    validate_nodemap_payload_strict,
)
from parser.git_ast.release_metrics import DEFAULT_METRIC, ReleaseMetric
from webapp.backend.services.nodemap_canvas_layout import export_canvas
from webapp.backend.services.nodemap_nesting import (
    HIERARCHY_DEPTH_DEFAULT,
    HIERARCHY_DEPTH_MAX,
)

# REST routes subsumed by consolidated MCP tools (not registered 1-to-1 on MCP; REST /api/v1/* untouched).
CONSOLIDATED_SUBSUMED_ROUTES: frozenset[str] = frozenset(
    {
        # Replaced by consolidated tools with new/enhanced handlers
        "get_capabilities",
        "list_repos",
        "list_branches",
        "get_branch_tags",
        "list_versions",
        "get_repo_status",
        "get_file_slice",
        "get_nodemap_source",
        "get_symbol_definition",
        "get_symbol_hover",
        "get_symbol_scope",
        "get_symbol_ast",
        "get_struct_layout",
        "compare_struct_layout",
        "get_struct_history",
        "get_callgraph",
        "get_callpath",
        "get_commit",
        "get_commit_diff",
        "get_commit_merged_by",
        "get_commit_merged_commits",
        "get_commit_relations",
        "get_commit_released",
        "get_file_history",
        "get_line_range_commits",
        "get_symbol_history",
        "get_revision_diff",
        "get_blob_diff",
        "get_maintainers_diff",
        "get_kconfig_diff",
        "get_kapi_diff",
        "get_man_diff",
        "get_kconfig_symbol",
        "get_kconfig_graph",
        "get_kconfig_symbol_history",
        "eval_kconfig",
        "solve_kconfig_symbol",
        "lookup_kbuild_objects",
        "get_kconfig_build_conditions",
        "get_kapi_summary",
        "list_kapi_syscalls",
        "lookup_kapi_exports",
        "list_kapi_params",
        "lookup_kapi_tracepoints",
        "lookup_kapi_modules",
        "lookup_kapi_devices",
        "get_mail_message",
        "get_mail_thread",
        "get_mail_merged_commits",
        "get_release_stats",
        "get_merge_window",
        "get_subsystem_health",
        "get_release_removals",
        "lookup_maintainers",
        "match_patch_maintainers",
        "get_maintainer_person",
        "lookup_cves",
        "get_cve_record",
        "get_release_cve_report",
        "get_nodemap_canvas",
        "list_nodemap_canvases",
        "export_nodemap_canvas",
        "get_nodemap_hierarchy",
        "preview_nodemap_canvas",
        "nest_nodemap_canvas",
        "group_nodemap_canvas",
        "inspect_nodemap_hierarchy",
    }
)


@dataclass(frozen=True)
class ConsolidatedToolSpec:
    """Declarative specification for one consolidated MCP tool."""

    name: str
    title: str
    description: str
    rest_path: str
    model: type[BaseModel]
    handler: Callable[..., Any]
    required_features: tuple[str, ...] = ()
    toolsets: frozenset[str] = frozenset({"core"})
    http_method: str = "GET"
    strict_nodemap: bool = False


def _unwrap_sub_response(res: Any) -> Any:
    """Decode a FastAPI `Response` returned by a sub-handler and strip redundant `"repo"`."""
    if isinstance(res, Response):
        raw = bytes(res.body or b"")
        try:
            body: Any = json.loads(raw) if raw else {}
        except ValueError:
            body = raw.decode("utf-8", errors="replace")
        if res.status_code >= 400:
            detail = body.get("detail", body) if isinstance(body, dict) else body
            raise HTTPException(status_code=res.status_code, detail=detail)
        res = body
    if isinstance(res, dict):
        return {k: v for k, v in res.items() if k != "repo"}
    return res


def _draft_not_found(draft_id: str, *, reason: str | None = None) -> HTTPException:
    msg = reason or f"Unknown or expired draft_id: {draft_id!r}. Pass inline `canvas` or start a new draft."
    return HTTPException(
        status_code=404,
        detail={"code": "draft_not_found", "draft_id": draft_id, "message": msg},
    )


def _load_draft_for_active_repo(draft_id: str) -> NodemapDraft:
    active_repo = get_active_repo_name()
    draft = nodemap_draft_store.get(draft_id, repo=active_repo)
    if draft is None:
        raise _draft_not_found(draft_id)
    return draft


# ------------------------------------------------------------------ 1. Discovery & Refs


class CapabilitiesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_endpoints: bool = Field(default=False, description="Include REST endpoint catalog.")
    include_status: bool = Field(default=False, description="Include repo ingest status.")
    verbose: bool = Field(default=False, description="Include full catalog/metadata.")


def _handle_get_capabilities(
    *,
    include_endpoints: bool = False,
    include_status: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    out = dict(v1_module.get_capabilities(include_endpoints=bool(include_endpoints or verbose)))
    if include_status:
        if verbose:
            raw_status = v1_module.get_repo_status()
        else:
            raw_status = v1_module._with_repo(v1_module.ingest_status(include_tables=False))
        st = dict(_unwrap_sub_response(raw_status))
        for key in ("latest_indexed", "latest_rc"):
            if out.get(key) is not None:
                st[key] = out[key]
        out["status"] = st
    return out


class ManageToolsetArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    toolset: Literal["core", "nodemap", "all"] | None = Field(
        default=None,
        description="Switch active session toolset (omit to inspect).",
    )
    describe_toolset: Literal["core", "nodemap", "all"] | None = Field(
        default=None,
        description="Return schemas for unloaded tools in this toolset.",
    )
    tools: list[str] | None = Field(
        default=None,
        description="Return full schemas for specific tool name(s).",
    )
    include_loaded: bool = Field(
        default=False,
        description="Also include already-loaded tool schemas when using `describe_toolset`.",
    )


def _handle_manage_toolset(
    *,
    toolset: Literal["core", "nodemap", "all"] | None = None,
    describe_toolset: Literal["core", "nodemap", "all"] | None = None,
    tools: list[str] | None = None,
    include_loaded: bool = False,
) -> dict[str, Any]:
    from api import mcp as mcp_mod

    return mcp_mod._execute_manage_toolset(
        toolset=toolset,
        describe_toolset=describe_toolset,
        tools=tools,
        include_loaded=include_loaded,
    )


class InvokeToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128, description="Registered tool name.")
    arguments: dict[str, Any] = Field(default_factory=dict, description="Tool input arguments.")


def _handle_invoke_tool(*, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    # Dispatched directly inside `api.mcp.call_tool()` to preserve exact inner tool result framing.
    raise HTTPException(status_code=500, detail=f"invoke_tool must be dispatched via call_tool: {name}")


class ListRefsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["versions", "branches", "branch_tags", "repos", "status"] = Field(
        default="versions",
        description="Ref catalog.",
    )
    q: str = Field(default="", max_length=128, description="Version substring filter.")
    include_rc: bool = Field(default=True, description="Include -rc tags.")
    indexed_only: bool = Field(default=False, description="Indexed revisions only.")
    order: Literal["desc", "asc"] = Field(default="desc")
    branch: str | None = Field(default=None, min_length=1, max_length=256, description="Branch (branch_tags).")
    source: str | None = Field(default=None, min_length=1, max_length=256, description="Source, e.g. history/stable.")
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_list_refs(
    *,
    kind: str = "versions",
    q: str = "",
    include_rc: bool = True,
    indexed_only: bool = False,
    order: str = "desc",
    branch: str | None = None,
    source: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    if kind == "repos":
        return v1_module.list_repos()
    if kind == "status":
        return v1_module.get_repo_status()
    if kind == "branches":
        return v1_module.list_branches(limit=limit, offset=offset)
    if kind == "branch_tags":
        return v1_module.get_branch_tags(branch=branch, source=source, limit=limit, offset=offset)
    return v1_module.list_versions(
        q=q,
        include_rc=include_rc,
        indexed_only=indexed_only,
        order=order,
        limit=limit,
        offset=offset,
    )


# ------------------------------------------------------------------ 1b. File slice (consolidated with nodemap/source)


class FileSliceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str | None = Field(default=None, min_length=1, max_length=512, description="Repository-relative path.")
    symbol: str | None = Field(default=None, min_length=1, max_length=256, description="Symbol span to slice.")
    kind: Literal["struct", "union", "function", "macro", "enum"] | None = Field(default=None, description="Symbol kind.")
    version: str | None = Field(default=None, max_length=256)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    context: int = Field(default=0, ge=0, le=200, description="Extra lines around symbol.")
    limit: int = Field(
        default=100,
        ge=1,
        le=500,
        description="Max lines to return (default 100 when end_line omitted; explicit start_line+end_line allows up to 400).",
    )

    @model_validator(mode="after")
    def _require_path_or_symbol(self) -> FileSliceArgs:
        if not self.path and not self.symbol:
            raise ValueError("Provide `path` or `symbol`.")
        return self


def _handle_get_file_slice(
    *,
    path: str | None = None,
    symbol: str | None = None,
    kind: str | None = None,
    version: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    context: int = 0,
    limit: int | None = 100,
) -> dict[str, Any]:
    if symbol:
        res = v1_module.get_nodemap_source(
            path=path,
            symbol=symbol,
            version=version,
            start=start_line,
            end=end_line,
            kind=kind,
            context=context,
        )
        out = dict(res)
        if "content" not in out and isinstance(out.get("lines"), list):
            out["content"] = "\n".join(out["lines"])
        return out
    if not path:
        raise HTTPException(status_code=400, detail="Provide `path` or `symbol`.")
    if limit is None:
        eff_limit = None if (start_line is not None and end_line is not None) else 100
    else:
        eff_limit = limit
    return v1_module.get_file_slice(
        path=path,
        version=version,
        start_line=start_line or 1,
        end_line=end_line,
        limit=eff_limit,
    )


# ------------------------------------------------------------------ 2. Symbols


class SymbolDefinitionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256, description="Symbol name (optional with ast_id or scope).")
    version: str | None = Field(default=None, max_length=256)
    arch: str = Field(default=DEFAULT_DEFINITION_ARCH, max_length=64)
    from_file: str | None = Field(default=None, max_length=512, description="Caller file for ranking/scope.")
    line: int | None = Field(default=None, ge=1, description="1-based line in from_file.")
    col: int | None = Field(default=None, ge=0, description="0-based column in from_file.")
    kind: Literal["type"] | None = Field(default=None, description="Restrict to type definitions.")
    ast_id: int | None = Field(default=None, ge=1, description="AST ID lookup (source context if context_lines set, else AST subtree).")
    depth: int = Field(default=3, ge=0, le=12, description="Max AST depth.")
    include: list[Literal["hover", "scope", "ast"]] | None = Field(
        default=None,
        description="Extra sections: hover, scope, ast.",
    )
    context_lines: int | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Include +/- N source lines around definition.",
    )


def _primary_def_location(res: dict[str, Any]) -> tuple[str | None, int | None, int | None, int | None]:
    defn = res.get("definition")
    if not isinstance(defn, dict):
        defs = res.get("definitions")
        defn = defs[0] if isinstance(defs, list) and defs and isinstance(defs[0], dict) else None
    if not isinstance(defn, dict):
        return None, None, None, None
    path = defn.get("file_path") or defn.get("file") or defn.get("path")
    line_s = defn.get("line_s") or defn.get("line")
    line_e = defn.get("line_e") or line_s
    aid = defn.get("ast_id")
    return (
        str(path) if path else None,
        int(line_s) if isinstance(line_s, int) and line_s >= 1 else None,
        int(line_e) if isinstance(line_e, int) and line_e >= 1 else None,
        int(aid) if isinstance(aid, int) and aid >= 1 else None,
    )


def _handle_get_symbol_definition(
    *,
    name: str | None = None,
    version: str | None = None,
    arch: str = DEFAULT_DEFINITION_ARCH,
    from_file: str | None = None,
    line: int | None = None,
    col: int | None = None,
    kind: str | None = None,
    ast_id: int | None = None,
    depth: int = 3,
    include: list[str] | None = None,
    context_lines: int | None = None,
) -> dict[str, Any]:
    inc = set(include or ())
    if not name:
        if ast_id is not None:
            if context_lines is not None or ("ast" not in inc and inc):
                from api.config import get_active_repo_name, resolve_version

                ver = resolve_version(version)
                out = {
                    "repo": get_active_repo_name(),
                    **v1_module._symbol_service.get_definition_by_ast_id(ver, ast_id, arch=arch),
                }
                def_path, line_s, line_e, _ = _primary_def_location(out)
                if "hover" in inc and out.get("name"):
                    hov = v1_module.get_symbol_hover(
                        name=out["name"],
                        version=ver,
                        arch=arch,
                        from_file=from_file,
                        line=line,
                        col=col,
                    )
                    out["hover"] = _unwrap_sub_response(hov)
                if "ast" in inc:
                    out["ast"] = _unwrap_sub_response(v1_module.get_symbol_ast(ast_id=ast_id, depth=depth))
                if context_lines is not None and def_path and line_s is not None:
                    end_l = (line_e if line_e is not None and line_e >= line_s else line_s) + context_lines
                    start_l = max(1, line_s - context_lines)
                    span_limit = min(500, end_l - start_l + 1)
                    try:
                        ctx = v1_module.get_file_slice(
                            path=def_path,
                            version=ver,
                            start_line=start_l,
                            end_line=end_l,
                            limit=span_limit,
                        )
                        out["source_context"] = _unwrap_sub_response(ctx)
                    except HTTPException:
                        pass
                return out
            return v1_module.get_symbol_ast(ast_id=ast_id, depth=depth)
        if "scope" in inc and from_file and line is not None:
            return v1_module.get_symbol_scope(
                path=from_file,
                line=line,
                col=col or 0,
                name=None,
                version=version,
                arch=arch,
            )
        raise HTTPException(
            status_code=400,
            detail="Provide `name`, `ast_id`, or `include=['scope']` with `from_file` and `line`.",
        )

    out = dict(
        v1_module.get_symbol_definition(
            name=name,
            version=version,
            arch=arch,
            from_file=from_file,
            line=line,
            col=col,
            kind=kind,
        )
    )
    if "hover" in inc:
        hov = v1_module.get_symbol_hover(
            name=name,
            version=version,
            arch=arch,
            from_file=from_file,
            line=line,
            col=col,
        )
        out["hover"] = _unwrap_sub_response(hov)
    if "scope" in inc:
        if not from_file or line is None:
            raise HTTPException(status_code=400, detail="`include=['scope']` requires `from_file` and `line`.")
        sc = v1_module.get_symbol_scope(
            path=from_file,
            line=line,
            col=col or 0,
            name=name,
            version=version,
            arch=arch,
        )
        out["scope"] = _unwrap_sub_response(sc)
    def_path, line_s, line_e, def_ast_id = _primary_def_location(out)
    if ast_id is not None and isinstance(out.get("definitions"), list):
        for cand in out["definitions"]:
            if isinstance(cand, dict) and cand.get("ast_id") == ast_id and cand.get("file") and cand.get("line_s"):
                def_path = str(cand["file"])
                line_s = int(cand["line_s"])
                line_e = int(cand.get("line_e") or line_s)
                def_ast_id = ast_id
                break
    if "ast" in inc:
        target_aid = ast_id or def_ast_id
        if target_aid is not None:
            out["ast"] = _unwrap_sub_response(v1_module.get_symbol_ast(ast_id=target_aid, depth=depth))
    if context_lines is not None and context_lines >= 0 and def_path and line_s is not None:
        end_l = (line_e if line_e is not None and line_e >= line_s else line_s) + context_lines
        start_l = max(1, line_s - context_lines)
        span_limit = min(500, end_l - start_l + 1)
        try:
            ctx = v1_module.get_file_slice(
                path=def_path,
                version=version,
                start_line=start_l,
                end_line=end_l,
                limit=span_limit,
            )
            out["source_context"] = _unwrap_sub_response(ctx)
        except HTTPException:
            pass
    return out


# ------------------------------------------------------------------ 3. Structs (Pahole)


class InspectStructArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=256, description="Struct/union name.")
    mode: Literal["layout", "compare", "history"] = Field(
        default="layout",
        description="layout, compare (version_a/version_b), or history.",
    )
    version: str | None = Field(default=None, max_length=256)
    version_a: str | None = Field(default=None, max_length=256, description="Base rev (compare).")
    version_b: str | None = Field(default=None, max_length=256, description="Target rev (compare).")
    include_rc: bool = Field(default=False, description="Include -rc (history).")
    verbose: bool = Field(default=False, description="Keep zero/default member fields.")


def _handle_inspect_struct(
    *,
    name: str,
    mode: str = "layout",
    version: str | None = None,
    version_a: str | None = None,
    version_b: str | None = None,
    include_rc: bool = False,
) -> Any:
    if mode == "compare":
        if not version_a or not version_b:
            raise HTTPException(status_code=400, detail="`mode='compare'` requires `version_a` and `version_b`.")
        return v1_module.compare_struct_layout(name=name, version_a=version_a, version_b=version_b)
    if mode == "history":
        return v1_module.get_struct_history(name=name, version=version, include_rc=include_rc)
    return v1_module.get_struct_layout(name=name, version=version)


# ------------------------------------------------------------------ 4. Callgraph & Callpath


class CallgraphArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    function: str = Field(..., min_length=1, max_length=256, description="Function (or start caller with `to`).")
    to: str | None = Field(default=None, min_length=1, max_length=256, description="Target callee for callpath.")
    version: str | None = Field(default=None, max_length=256)
    max_depth: int = Field(default=6, ge=1, le=10, description="Max chain depth.")
    k: int = Field(default=5, ge=1, le=20, description="Max chains.")
    exclude: str = Field(default="", max_length=512, description="CSV excluded functions.")
    indirect: bool = Field(default=False, description="Include ops-table calls.")
    arch: str = Field(default="", max_length=32)
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_get_callgraph(
    *,
    function: str,
    to: str | None = None,
    version: str | None = None,
    max_depth: int = 6,
    k: int = 5,
    exclude: str = "",
    indirect: bool = False,
    arch: str = "",
    limit: int = 50,
    offset: int = 0,
) -> Any:
    if to:
        return v1_module.get_callpath(
            src=function,
            dst=to,
            version=version,
            max_depth=max_depth,
            k=k,
            exclude=exclude,
            indirect=indirect,
            arch=arch,
        )
    return v1_module.get_callgraph(function=function, version=version, limit=limit, offset=offset)


# ------------------------------------------------------------------ 5. Commits & File History


class GetCommitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commit_hash: str = Field(..., min_length=1, max_length=256, description="Commit SHA/ref.")
    include: list[Literal["diff", "relations", "released", "merged_commits", "merged_by"]] | None = Field(
        default=None,
        description="Extra sections to bundle (merged_by: the mainline merge that brought the commit in, with its [GIT PULL] mail).",
    )
    context: int = Field(default=3, ge=0, le=20, description="Diff context lines.")
    path: str | None = Field(default=None, max_length=512, description="Filter diff path.")
    include_body: bool = Field(
        default=False,
        description="Include bounded commit bodies on merged_commits (<=2 KiB each, 48 KiB total cap).",
    )
    verbose: bool = Field(default=False, description="Skip compact projection (keeps structured diff line arrays and duplicate fields).")
    limit: int = Field(default=25, ge=1, le=200, description="Max diff files or merged_commits.")
    offset: int = Field(default=0, ge=0)


def _handle_get_commit(
    *,
    commit_hash: str,
    include: list[str] | None = None,
    context: int = 3,
    path: str | None = None,
    include_body: bool = False,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    inc = set(include or ())
    out = dict(v1_module.get_commit(commit_hash=commit_hash))
    if "diff" in inc:
        diff_res = v1_module.get_commit_diff(
            commit_hash=commit_hash,
            context=context,
            limit=limit,
            offset=offset,
            path=path,
        )
        out["diff"] = _unwrap_sub_response(diff_res)
    if "relations" in inc:
        out["relations"] = _unwrap_sub_response(v1_module.get_commit_relations(commit_hash=commit_hash))
    if "released" in inc:
        out["released"] = _unwrap_sub_response(v1_module.get_commit_released(commit_hash=commit_hash))
    if "merged_commits" in inc:
        mc_kwargs: dict[str, Any] = {"commit_hash": commit_hash, "limit": limit, "offset": offset}
        if include_body:
            mc_kwargs["include_body"] = True
        out["merged_commits"] = _unwrap_sub_response(
            v1_module.get_commit_merged_commits(**mc_kwargs)
        )
    if "merged_by" in inc:
        out["merged_by"] = _unwrap_sub_response(v1_module.get_commit_merged_by(commit_hash=commit_hash))
    return out


class FileHistoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    path: str = Field(..., min_length=1, max_length=512, description="Repository-relative path.")
    mode: Literal["auto", "file", "lines", "symbol"] = Field(
        default="auto",
        description="History mode (`lines`=git log -L, `symbol`=def releases).",
    )
    version: str | None = Field(default=None, max_length=256)
    from_rev: str | None = Field(default=None, alias="from", max_length=256, description="Base revision (lines mode).")
    to: str | None = Field(default=None, max_length=256, description="Target revision (lines mode).")
    line_s: int | None = Field(default=None, ge=1, description="Start line (lines mode).")
    line_e: int | None = Field(default=None, ge=1, description="End line (lines mode).")
    name: str | None = Field(default=None, max_length=256, description="Symbol name (symbol mode).")
    line: int | None = Field(default=None, ge=1, description="Definition line (symbol mode).")
    ast_id: int | None = Field(default=None, ge=1, description="AST ID (symbol mode).")
    include_rc: bool = Field(default=False, description="Include -rc releases (symbol mode).")
    branch: str | None = Field(default=None, max_length=128, description="Branch filter (symbol mode).")
    arch: str = Field(default=DEFAULT_DEFINITION_ARCH, max_length=64)
    limit: int = Field(default=25, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_get_file_history(
    *,
    path: str,
    mode: str = "auto",
    version: str | None = None,
    from_rev: str | None = None,
    to: str | None = None,
    line_s: int | None = None,
    line_e: int | None = None,
    name: str | None = None,
    line: int | None = None,
    ast_id: int | None = None,
    include_rc: bool = False,
    branch: str | None = None,
    arch: str = DEFAULT_DEFINITION_ARCH,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    eff = mode
    if eff == "auto":
        if name or ast_id is not None or line is not None:
            eff = "symbol"
        elif line_s is not None or line_e is not None or from_rev or to:
            eff = "lines"
        else:
            eff = "file"
    if eff == "symbol":
        return v1_module.get_symbol_history(
            path=path,
            name=name,
            line=line,
            ast_id=ast_id,
            include_rc=include_rc,
            branch=branch,
            version=version,
            arch=arch,
        )
    if eff == "lines":
        return v1_module.get_line_range_commits(
            path=path,
            to=to or version,
            from_rev=from_rev,
            line_s=line_s,
            line_e=line_e,
            limit=limit,
            offset=offset,
        )
    return v1_module.get_file_history(
        path=path,
        version=version,
        limit=min(limit, 200),
        offset=offset,
    )


# ------------------------------------------------------------------ 6. Revision Diffs


class CompareRevisionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_a: str = Field(..., min_length=1, max_length=256, description="Base Git revision.")
    version_b: str = Field(..., min_length=1, max_length=256, description="Target Git revision.")
    kind: Literal["tree", "file", "blobs", "maintainers", "kconfig", "kapi", "man"] = Field(
        default="tree",
        description="Diff kind (`blobs` compares path_a vs path_b).",
    )
    path: str | None = Field(default=None, max_length=512, description="File or dir prefix (tree/file/man).")
    path_a: str | None = Field(default=None, max_length=512, description="Path at version_a (blobs/man).")
    path_b: str | None = Field(default=None, max_length=512, description="Path at version_b (blobs/man).")
    arch: str = Field(default=DEFAULT_ARCH, max_length=64)
    kinds: str = Field(default="", max_length=256, description="Comma-separated KAPI kinds (kapi).")
    change_type: list[str] | None = Field(default=None, description="Tree change filter: added, removed, modified, renamed.")
    group_by: Literal["", "dir"] = Field(default="", description="Tree grouping (`dir`).")
    change: list[str] | None = Field(default=None, description="Delta filter (maintainers/kconfig).")
    q: str = Field(default="", max_length=256, description="Search filter (maintainers/kconfig/man).")
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_compare_revisions(
    *,
    version_a: str,
    version_b: str,
    kind: str = "tree",
    path: str | None = None,
    path_a: str | None = None,
    path_b: str | None = None,
    arch: str = DEFAULT_ARCH,
    kinds: str = "",
    change_type: list[str] | None = None,
    group_by: str = "",
    change: list[str] | None = None,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
) -> Any:
    if kind == "blobs":
        if not path_a or not path_b:
            raise HTTPException(status_code=400, detail="`kind='blobs'` requires `path_a` and `path_b`.")
        return v1_module.get_blob_diff(
            version_a=version_a,
            path_a=path_a,
            version_b=version_b,
            path_b=path_b,
        )
    if kind == "maintainers":
        require_feature("compare", "maintainers")()
        return v1_module.get_maintainers_diff(
            version_a=version_a,
            version_b=version_b,
            change=change,
            q=q,
            limit=limit,
            offset=offset,
        )
    if kind == "kconfig":
        require_feature("compare", "kconfig")()
        return v1_module.get_kconfig_diff(
            version_a=version_a,
            version_b=version_b,
            change=change,
            q=q,
            limit=limit,
            offset=offset,
        )
    if kind == "kapi":
        require_feature("kapi", "compare")()
        return v1_module.get_kapi_diff(version_a=version_a, version_b=version_b, arch=arch, kinds=kinds)
    if kind == "man":
        require_feature("man", "compare")()
        return v1_module.get_man_diff(
            version_a=version_a,
            version_b=version_b,
            path=path,
            path_a=path_a,
            path_b=path_b,
            q=q,
            limit=limit,
            offset=offset,
        )
    if kind == "file":
        if not path:
            raise HTTPException(status_code=400, detail="`kind='file'` requires `path`.")
        return v1_module.get_revision_diff(
            version_a=version_a,
            version_b=version_b,
            path=path,
            mode="file",
            limit=limit,
            offset=offset,
        )
    return v1_module.get_revision_diff(
        version_a=version_a,
        version_b=version_b,
        path=path or "",
        change_type=change_type,
        group_by=group_by,
        mode="tree",
        limit=limit,
        offset=offset,
    )


# ------------------------------------------------------------------ 7. Kconfig


class KconfigSymbolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol_name: str = Field(..., min_length=1, max_length=256, description="Kconfig symbol name (with or without CONFIG_).")
    mode: Literal["detail", "graph", "history"] = Field(
        default="detail",
        description="detail, dependency graph, or release history.",
    )
    include: list[Literal["usage", "graph", "history"]] | None = Field(
        default=None,
        description="Additional sections to bundle in detail mode.",
    )
    include_usage: bool = Field(default=False, description="Include source usage sites.")
    usage_limit: int = Field(default=50, ge=1, le=500)
    include_rc: bool = Field(default=False, description="Include -rc releases (history).")
    branch: str | None = Field(default=None, max_length=128, description="Branch filter (history).")
    version: str | None = Field(default=None, max_length=256)
    arch: str = Field(default=DEFAULT_ARCH, max_length=64)
    verbose: bool = Field(default=False, description="Include duplicated prompt/help/declaration fields.")


def _handle_get_kconfig_symbol(
    *,
    symbol_name: str,
    mode: str = "detail",
    include: list[str] | None = None,
    include_usage: bool = False,
    usage_limit: int = 50,
    include_rc: bool = False,
    branch: str | None = None,
    version: str | None = None,
    arch: str = DEFAULT_ARCH,
) -> dict[str, Any]:
    if mode == "graph":
        return v1_module.get_kconfig_graph(symbol=symbol_name, version=version, arch=arch)
    if mode == "history":
        return v1_module.get_kconfig_symbol_history(
            symbol=symbol_name,
            version=version,
            include_rc=include_rc,
            branch=branch,
        )
    inc = set(include or ())
    out = dict(
        v1_module.get_kconfig_symbol(
            symbol_name=symbol_name,
            version=version,
            arch=arch,
            include_usage=bool(include_usage or "usage" in inc),
            usage_limit=usage_limit,
        )
    )
    if "graph" in inc:
        out["graph"] = _unwrap_sub_response(
            v1_module.get_kconfig_graph(symbol=symbol_name, version=version, arch=arch)
        )
    if "history" in inc:
        out["history"] = _unwrap_sub_response(
            v1_module.get_kconfig_symbol_history(
                symbol=symbol_name,
                version=version,
                include_rc=include_rc,
                branch=branch,
            )
        )
    return out


class EvalKconfigArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["eval", "solve"] = Field(
        default="eval",
        description="eval symbols/paths or solve target value.",
    )
    symbol: list[str] = Field(default_factory=list, description="Kconfig symbol name(s). String or list.")
    path: list[str] = Field(default_factory=list, description="Source path(s) to evaluate Kbuild conditions (eval). String or list.")
    assign: list[str] = Field(default_factory=list, description="Symbol assignments `NAME=value`. String or list.")
    defconfig: str = Field(default="", max_length=256, description="Base defconfig path or preset (eval).")
    value: Literal["y", "m", "n"] = Field(default="y", description="Target value (solve).")
    version: str | None = Field(default=None, max_length=256)
    arch: str = Field(default=DEFAULT_ARCH, max_length=64)


def _handle_eval_kconfig(
    *,
    mode: str = "eval",
    symbol: list[str] | None = None,
    path: list[str] | None = None,
    assign: list[str] | None = None,
    defconfig: str = "",
    value: str = "y",
    version: str | None = None,
    arch: str = DEFAULT_ARCH,
) -> dict[str, Any]:
    syms = list(symbol or ())
    paths = list(path or ())
    assigns = list(assign or ())
    if mode == "solve":
        if len(syms) != 1 or not syms[0].strip():
            raise HTTPException(status_code=400, detail="`mode='solve'` requires exactly one `symbol`.")
        return v1_module.solve_kconfig_symbol(
            symbol=syms[0],
            value=value,
            assign=assigns,
            version=version,
            arch=arch,
        )
    return v1_module.eval_kconfig(
        symbol=syms,
        path=paths,
        assign=assigns,
        defconfig=defconfig,
        version=version,
        arch=arch,
    )


class KbuildObjectsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["objects", "conditions"] = Field(
        default="objects",
        description="Kbuild objects or path build conditions.",
    )
    path: list[str] = Field(default_factory=list, description="Source path(s). String or list.")
    module: list[str] = Field(default_factory=list, description="Kernel module name(s) (objects). String or list.")
    gates: bool = Field(default=False, description="Include module CONFIG gates (objects).")
    version: str | None = Field(default=None, max_length=256)
    arch: str = Field(default=DEFAULT_ARCH, max_length=64)


def _handle_lookup_kbuild_objects(
    *,
    mode: str = "objects",
    path: list[str] | None = None,
    module: list[str] | None = None,
    gates: bool = False,
    version: str | None = None,
    arch: str = DEFAULT_ARCH,
) -> Any:
    paths = [p for p in (path or ()) if p and p.strip()]
    mods = [m for m in (module or ()) if m and m.strip()]
    if mode == "conditions":
        if not paths:
            raise HTTPException(status_code=400, detail="`mode='conditions'` requires at least one `path`.")
        return v1_module.get_kconfig_build_conditions(path=paths, version=version, arch=arch)
    if len(paths) > 1:
        raise HTTPException(status_code=400, detail="Pass a single `path` in `objects` mode, or use `mode='conditions'`.")
    return v1_module.lookup_kbuild_objects(
        path=paths[0] if paths else "",
        module=mods,
        gates=gates,
        version=version,
        arch=arch,
    )


# ------------------------------------------------------------------ 8. KAPI


class QueryKapiArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog: Literal["summary", "syscalls", "exports", "params", "tracepoints", "modules", "devices"] = Field(
        default="summary",
        description="Kernel API catalog to query.",
    )
    name: str = Field(default="", max_length=128, description="Exact item name for detail lookup (exports/tracepoints/modules).")
    q: str = Field(default="", max_length=256, description="Search query filter.")
    abi: str = Field(default="", max_length=64, description="Syscall ABI filter (syscalls).")
    status: str = Field(default="", max_length=64, description="Syscall status filter (syscalls).")
    include_unnumbered: bool = Field(default=False, description="Include unnumbered syscalls (syscalls).")
    variant: str = Field(default="", max_length=64, description="EXPORT_SYMBOL variant filter (exports).")
    ns: str = Field(default="", max_length=128, description="Export namespace filter (exports).")
    kind: str = Field(default="", max_length=64, description="Parameter kind filter (params).")
    doc_line: int | None = Field(default=None, ge=1, description="kernel-parameters.txt line for doc lookup (params).")
    system: str = Field(default="", max_length=128, description="Tracepoint subsystem filter (tracepoints).")
    bus: str = Field(default="", max_length=64, description="Device bus filter (devices).")
    match: str = Field(default="", max_length=16384, description="lspci/lsusb/modalias text to match drivers (devices).")
    version: str | None = Field(default=None, max_length=256)
    arch: str = Field(default=DEFAULT_ARCH, max_length=64)
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_query_kapi(
    *,
    catalog: str = "summary",
    name: str = "",
    q: str = "",
    abi: str = "",
    status: str = "",
    include_unnumbered: bool = False,
    variant: str = "",
    ns: str = "",
    kind: str = "",
    doc_line: int | None = None,
    system: str = "",
    bus: str = "",
    match: str = "",
    version: str | None = None,
    arch: str = DEFAULT_ARCH,
    limit: int = 50,
    offset: int = 0,
) -> Any:
    if catalog == "summary":
        return v1_module.get_kapi_summary(version=version, arch=arch)
    if catalog == "syscalls":
        return v1_module.list_kapi_syscalls(
            q=q,
            abi=abi,
            status=status,
            include_unnumbered=include_unnumbered,
            version=version,
            arch=arch,
            limit=limit,
            offset=offset,
        )
    if catalog == "exports":
        return v1_module.lookup_kapi_exports(
            name=name,
            q=q,
            variant=variant,
            ns=ns,
            version=version,
            arch=arch,
            limit=limit,
            offset=offset,
        )
    if catalog == "params":
        return v1_module.list_kapi_params(
            q=q,
            kind=kind,
            doc_line=doc_line,
            version=version,
            arch=arch,
            limit=limit,
            offset=offset,
        )
    if catalog == "tracepoints":
        return v1_module.lookup_kapi_tracepoints(
            name=name,
            q=q,
            system=system,
            version=version,
            limit=limit,
            offset=offset,
        )
    if catalog == "modules":
        return v1_module.lookup_kapi_modules(
            name=name,
            q=q,
            version=version,
            arch=arch,
            limit=limit,
            offset=offset,
        )
    return v1_module.lookup_kapi_devices(
        bus=bus,
        q=q,
        match=match,
        version=version,
        arch=arch,
        limit=limit,
        offset=offset,
    )


# ------------------------------------------------------------------ 9. Mail


class GetMailArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["message", "thread", "merged"] = Field(
        default="message",
        description="message (by mid/mids/nums), thread (by tid/mid), or merged (mainline commits).",
    )
    mid: str = Field(default="", max_length=512, description="Message-ID or article number (message/thread/merged).")
    mids: list[str] | None = Field(default=None, max_length=50, description="Batch of Message-IDs or article numbers (message).")
    nums: list[int] | None = Field(default=None, max_length=50, description="Batch of article numbers (message).")
    tid: int = Field(default=0, ge=0, description="Thread ID (thread/merged).")
    sid: int = Field(default=0, ge=0, description="Subthread ID to scope thread results (thread).")
    subthread: bool = Field(default=False, description="Scope thread results to the subthread of `mid`/`sid` (thread; use for non-root `mid`).")
    include_versions: bool = Field(default=False, description="Include series versions (thread).")
    versions_only: bool = Field(default=False, description="Only series versions (thread).")
    include_body: bool = Field(default=False, description="Include message bodies (thread).")
    include_diff: bool = Field(default=False, description="Include patch diffs (thread).")
    include_merged: bool = Field(default=False, description="Include merged mainline commits and release summary (message/thread).")
    include_members: bool = Field(
        default=False,
        description="merged: also list the commits each pull-request merge brought in (paged by limit/offset).",
    )
    strip_quotes: bool = Field(default=False, description="Strip quoted reply text from non-patch replies (thread).")
    max_bytes: int | None = Field(default=None, ge=256, le=262144, description="Per-message byte cap for body/diff.")
    max_total_bytes: int | None = Field(
        default=None,
        ge=256,
        le=4194304,
        description="Cumulative byte budget across thread bodies/diffs (thread; defaults to 49152 / 48 KiB).",
    )
    include_raw: bool = Field(default=False, description="Include raw RFC822 text (message).")
    include_headers: Literal["essential", "all"] = Field(default="essential", description="Header set (message).")
    verbose: bool = Field(default=False, description="Skip compact projection.")
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_get_mail(
    *,
    mode: str = "message",
    mid: str = "",
    mids: list[str] | None = None,
    nums: list[int] | None = None,
    tid: int = 0,
    sid: int = 0,
    subthread: bool = False,
    include_versions: bool = False,
    versions_only: bool = False,
    include_body: bool = False,
    include_diff: bool = False,
    include_merged: bool = False,
    include_members: bool = False,
    strip_quotes: bool = False,
    max_bytes: int | None = None,
    max_total_bytes: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    if mode == "thread":
        thread_kwargs: dict[str, Any] = {
            "tid": tid,
            "mid": mid,
            "include_versions": include_versions,
            "versions_only": versions_only,
            "limit": limit,
            "offset": offset,
        }
        if sid:
            thread_kwargs["sid"] = sid
        if subthread:
            thread_kwargs["subthread"] = True
        if include_body:
            thread_kwargs["include_body"] = True
        if include_diff:
            thread_kwargs["include_diff"] = True
        if include_merged:
            thread_kwargs["include_merged"] = True
        if strip_quotes:
            thread_kwargs["strip_quotes"] = True
        if max_bytes is not None:
            thread_kwargs["max_bytes"] = max_bytes
        if max_total_bytes is not None:
            thread_kwargs["max_total_bytes"] = max_total_bytes
        return v1_module.get_mail_thread(**thread_kwargs)
    if mode == "merged":
        if include_members:
            return v1_module.get_mail_merged_commits(mid=mid, tid=tid, include_members=True, limit=limit, offset=offset)
        return v1_module.get_mail_merged_commits(mid=mid, tid=tid)
    has_batch = bool(mids) or bool(nums)
    if not mid.strip() and not has_batch:
        raise HTTPException(status_code=400, detail="`mode='message'` requires `mid`, `mids`, or `nums`.")
    msg_kwargs: dict[str, Any] = {"mid": mid}
    if mids:
        msg_kwargs["mids"] = mids
    if nums:
        msg_kwargs["nums"] = nums
    if max_bytes is not None:
        msg_kwargs["max_bytes"] = max_bytes
    if include_merged and not has_batch:
        msg_kwargs["include_merged"] = True
    return v1_module.get_mail_message(**msg_kwargs)


# ------------------------------------------------------------------ 10. Insights, Maintainers, CVEs


class ReleaseInsightsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["stats", "merge_window", "subsystems", "removals"] = Field(
        default="stats",
        description="Stats, merge-window PRs, subsystem health, or removals.",
    )
    version: str | None = Field(default=None, max_length=256)
    version_a: str | None = Field(default=None, max_length=256, description="Base rev override (removals).")
    version_b: str | None = Field(default=None, max_length=256, description="Target rev override (removals).")
    cycle: bool = Field(default=False, description="Whole cycle on -rc/latest (stats/removals).")
    metric: ReleaseMetric = Field(default=DEFAULT_METRIC, description="Ranking metric (stats).")  # type: ignore[assignment]
    compute_on_the_fly: bool = Field(default=False, description="Recompute from git (stats).")
    q: str = Field(default="", max_length=256, description="Search filter (merge_window/subsystems/removals).")
    section: str = Field(default="", max_length=256, description="Subsystem filter (merge_window/removals).")
    after_rc1: bool | None = Field(default=None, description="Filter PRs after/before -rc1 (merge_window).")
    window: int = Field(default=4, ge=1, le=12, description="Release window count (subsystems).")
    sec_id: int | None = Field(default=None, ge=1, description="Single MAINTAINERS section ID (subsystems).")
    flag: str = Field(default="", max_length=64, description="Risk flag filter (subsystems).")
    include_renamed: bool = Field(default=True, description="Include renamed/moved items (removals).")
    include_files: bool = Field(default=False, description="Include raw deleted file lists (removals).")
    limit: int | None = Field(default=None, ge=1, le=500, description="Max rows (default 25 for stats, 50 otherwise).")
    offset: int = Field(default=0, ge=0)
    verbose: bool = Field(default=False, description="Full metric metadata, role lists, or unclipped removals.")


def _handle_get_release_insights(
    *,
    kind: str = "stats",
    version: str | None = None,
    version_a: str | None = None,
    version_b: str | None = None,
    cycle: bool = False,
    metric: str = DEFAULT_METRIC,
    compute_on_the_fly: bool = False,
    q: str = "",
    section: str = "",
    after_rc1: bool | None = None,
    window: int = 4,
    sec_id: int | None = None,
    flag: str = "",
    include_renamed: bool = True,
    include_files: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> Any:
    if kind == "merge_window":
        require_feature("insights", "commits")()
        return v1_module.get_merge_window(
            version=version,
            q=q,
            section=section,
            after_rc1=after_rc1,
            limit=limit if limit is not None else 50,
            offset=offset,
        )
    if kind == "subsystems":
        require_feature("insights", "maintainers")()
        return v1_module.get_subsystem_health(
            version=version,
            window=window,
            sec_id=sec_id,
            q=q,
            flag=flag,
            limit=limit if limit is not None else 50,
            offset=offset,
        )
    if kind == "removals":
        require_feature("insights", "commits")()
        return v1_module.get_release_removals(
            version=version,
            version_a=version_a,
            version_b=version_b,
            cycle=cycle,
            q=q,
            section=section,
            include_renamed=include_renamed,
            include_files=include_files,
            limit=limit if limit is not None else 50,
            offset=offset,
        )
    require_feature("insights", "commits")()
    eff_limit = min(limit if limit is not None else 25, 200)
    return v1_module.get_release_stats(
        version=version,
        cycle=cycle,
        metric=metric,  # type: ignore[arg-type]
        compute_on_the_fly=compute_on_the_fly,
        limit=eff_limit,
    )


class LookupMaintainersArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "path", "section", "overview", "patch", "profile", "developers", "credits"] = Field(
        default="auto",
        description="Lookup mode (`patch`=get_maintainer.pl).",
    )
    path: list[str] | None = Field(default=None, description="File path(s) to match. String or list.")
    patch_text: str = Field(default="", max_length=5_000_000, description="Unified diff/patch text (patch mode).")
    section: str | None = Field(default=None, max_length=256, description="MAINTAINERS section name.")
    person_id_or_email: str | None = Field(default=None, max_length=256, description="Developer ID or email (profile mode).")
    q: str = Field(default="", max_length=256, description="Search query (overview/developers/credits).")
    role: str = Field(default="all", max_length=64, description="Role filter (developers).")
    sort: str = Field(default="activity", max_length=64, description="Sort order (developers).")
    version: str | None = Field(default=None, max_length=256)
    limit: int = Field(default=25, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_lookup_maintainers(
    *,
    mode: str = "auto",
    path: list[str] | None = None,
    patch_text: str = "",
    section: str | None = None,
    person_id_or_email: str | None = None,
    q: str = "",
    role: str = "all",
    sort: str = "activity",
    version: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    if mode in ("profile", "developers", "credits") or (mode == "auto" and person_id_or_email):
        return v1_module.get_maintainer_person(
            person_id_or_email=person_id_or_email,
            mode="profile" if mode == "auto" else mode,
            q=q,
            role=role,
            sort=sort,
            version=version,
            limit=limit,
            offset=offset,
        )
    if mode == "patch" or (mode == "auto" and patch_text.strip()):
        payload = v1_module.MaintainerMatchRequest(
            patch_text=patch_text,
            paths=list(path or ()),
            version=version,
        )
        return v1_module.match_patch_maintainers(payload)
    return v1_module.lookup_maintainers(
        path=path,
        section=section,
        q=q,
        version=version,
        limit=limit,
        offset=offset,
    )


class QueryCvesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["catalog", "record", "report"] = Field(
        default="catalog",
        description="catalog/file search, single cve_id record, or release report.",
    )
    q: str = Field(default="", max_length=256, description="Search query (catalog).")
    file_path: str = Field(default="", max_length=512, description="Repository-relative file path (catalog).")
    kind: Literal["", "cna", "commit", "text"] = Field(default="", description="Catalog search kind.")
    cve_id: str = Field(default="", max_length=64, description="CVE identifier, e.g. CVE-2024-1234 (record).")
    release: str = Field(default="", max_length=64, description="Release tag to evaluate state against (record; falls back to version).")
    state: Literal["", "affected", "possibly", "fixed", "unaffected"] = Field(default="", description="State filter (report).")
    cvss_op: str = Field(default="", max_length=16, description="CVSS comparator: gte/gt/lte/lt/eq (report).")
    cvss_score: float | None = Field(default=None, ge=0.0, le=10.0, description="CVSS score threshold (report).")
    version: str | None = Field(default=None, max_length=256)
    include_unaffected: bool = Field(
        default=False,
        description="Include CVEs unaffected at version.",
    )
    limit: int = Field(default=25, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


def _handle_query_cves(
    *,
    mode: str = "catalog",
    q: str = "",
    file_path: str = "",
    kind: str = "",
    cve_id: str = "",
    release: str = "",
    state: str = "",
    cvss_op: str = "",
    cvss_score: float | None = None,
    version: str | None = None,
    include_unaffected: bool = False,
    limit: int = 25,
    offset: int = 0,
) -> Any:
    eff = "record" if (mode == "record" or (mode == "catalog" and cve_id.strip())) else mode
    if eff == "record":
        if not cve_id.strip():
            raise HTTPException(status_code=400, detail="`mode='record'` requires `cve_id`.")
        target_rel = release.strip() or (version or "").strip()
        return v1_module.get_cve_record(cve_id=cve_id.strip(), release=target_rel)
    if eff == "report":
        require_feature("insights", "cve")()
        return v1_module.get_release_cve_report(
            version=version,
            state=state,
            cvss_op=cvss_op,
            cvss_score=cvss_score,
            include_unaffected=include_unaffected,
            limit=limit,
            offset=offset,
        )
    return v1_module.lookup_cves(
        q=q,
        file_path=file_path,
        version=version,
        kind=kind,
        include_unaffected=include_unaffected,
        limit=limit,
        offset=offset,
    )


# ------------------------------------------------------------------ 11. NodeMap (Consolidated + Drafts)


class GetNodemapCanvasArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canvas_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Server canvas ID (xor draft_id; omit both to list server canvases).",
    )
    draft_id: str | None = Field(default=None, min_length=1, max_length=64, description="Draft ID (xor canvas_id).")
    q: str = Field(default="", max_length=256, description="List filter (when omitting canvas_id and draft_id).")
    limit: int = Field(default=25, ge=1, le=500, description="List page size.")
    offset: int = Field(default=0, ge=0, description="List offset.")
    format: Literal["json", "mermaid", "dot"] | None = Field(
        default=None,
        description="Export format; omit for metadata + JSON.",
    )
    direction: Literal["LR", "RL", "TB", "TD", "BT"] = Field(default="LR", description="Graph direction.")
    include_preview: bool = Field(default=False, description="Keep nested preview geometry.")
    verbose: bool = Field(default=False, description="Keep default UI keys.")


def _handle_get_nodemap_canvas(
    *,
    canvas_id: str | None = None,
    draft_id: str | None = None,
    q: str = "",
    limit: int = 25,
    offset: int = 0,
    format: str | None = None,
    direction: str = "LR",
    include_preview: bool = False,
) -> dict[str, Any]:
    if canvas_id is not None and draft_id is not None:
        raise HTTPException(status_code=422, detail="Provide at most one of `canvas_id` or `draft_id`.")
    if canvas_id is None and draft_id is None:
        if format is not None:
            raise HTTPException(status_code=422, detail="`format` requires `canvas_id` or `draft_id`.")
        return v1_module.list_nodemap_canvases(q=q, limit=limit, offset=offset)
    if draft_id is not None:
        from webapp.backend.services.nodemap_nesting import annotate_nested

        draft = _load_draft_for_active_repo(draft_id)
        canvas = draft.canvas
        annotate_nested(canvas, include_preview=include_preview)
        url = webapp_draft_url(draft.version, draft.draft_id)
        if format:
            exported = export_canvas(canvas, format, direction=direction)
            return {
                "repo": draft.repo,
                "draft_id": draft.draft_id,
                "name": draft.name,
                "webapp_url": url,
                "format": exported["format"],
                "content": exported["content"],
            }
        return {
            "repo": draft.repo,
            "draft_id": draft.draft_id,
            "version": draft.version,
            "name": draft.name,
            "webapp_url": url,
            "node_count": len(canvas.get("nodes") or []),
            "edge_count": len(canvas.get("edges") or []),
            "canvas": canvas,
            "warnings": [],
        }
    assert canvas_id is not None
    if format:
        return v1_module.export_nodemap_canvas(
            canvas_id=canvas_id, format=format, direction=direction, include_preview=include_preview
        )
    return v1_module.get_nodemap_canvas(canvas_id=canvas_id, include_preview=include_preview)


class InspectNodemapHierarchyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canvas: dict[str, Any] | None = Field(default=None, description="Inline canvas (xor canvas_id/draft_id).")
    canvas_id: str | None = Field(default=None, min_length=1, max_length=64, description="Server canvas ID.")
    draft_id: str | None = Field(default=None, min_length=1, max_length=64, description="Draft ID.")
    depth: int = Field(default=HIERARCHY_DEPTH_DEFAULT, ge=1, le=HIERARCHY_DEPTH_MAX)


def _handle_inspect_nodemap_hierarchy(
    *,
    canvas: dict[str, Any] | None = None,
    canvas_id: str | None = None,
    draft_id: str | None = None,
    depth: int = HIERARCHY_DEPTH_DEFAULT,
) -> dict[str, Any]:
    provided = sum(1 for v in (canvas, canvas_id, draft_id) if v is not None)
    if provided != 1:
        raise HTTPException(
            status_code=422,
            detail="Provide exactly one of `canvas`, `canvas_id`, or `draft_id`.",
        )
    if draft_id is not None:
        draft = _load_draft_for_active_repo(draft_id)
        res = nodemap_canvas_service.inline_hierarchy(
            {"canvas": draft.canvas, "depth": depth},
            default_repo=get_active_repo_name(),
        )
        out = {"repo": get_active_repo_name(), **res}
        out["source"] = {"kind": "draft", "draft_id": draft.draft_id, "name": draft.name}
        return out
    active_repo = get_active_repo_name()
    res = nodemap_canvas_service.inline_hierarchy(
        {"canvas": canvas, "canvas_id": canvas_id, "depth": depth},
        default_repo=active_repo,
    )
    out = {"repo": active_repo, **res}
    if canvas_id is not None:
        saved_h = nodemap_canvas_service.canvas_hierarchy(canvas_id, depth=depth, repo=active_repo)
        if saved_h.get("parents") is not None:
            out["parents"] = saved_h["parents"]
        if saved_h.get("ancestors") is not None:
            out["ancestors"] = saved_h["ancestors"]
    return out


_STRUCTURAL_NODEMAP_OPS = frozenset({"nest", "group"})
_NEST_OP_KEYS = frozenset({"op", "action", "type", "child", "server_canvas_id", "path", "name", "node"})
_GROUP_OP_KEYS = frozenset({"op", "action", "type", "node_ids", "path", "name", "node"})
_ADDING_STANDARD_OPS = frozenset(
    {
        "upsert_nodes",
        "add_nodes",
        "add_node",
        "upsert_node",
        "upsert_groups",
        "add_group",
        "upsert_group",
        "annotate",
        "add_note",
        "expand",
    }
)


def _op_name(op: dict[str, Any]) -> str:
    return str(op.get("op") or op.get("action") or op.get("type") or "").strip().lower()


def validate_preview_with_structural_ops(args: dict[str, Any]) -> list[dict[str, Any]]:
    """Run strict NodeMap validation, allowing MCP `nest` and `group` ops inside `ops`."""
    raw_ops = args.get("ops")
    if not isinstance(raw_ops, list):
        return validate_nodemap_payload_strict(args)

    standard_ops: list[Any] = []
    errors: list[dict[str, Any]] = []
    for idx, raw_op in enumerate(raw_ops):
        if isinstance(raw_op, dict) and _op_name(raw_op) in _STRUCTURAL_NODEMAP_OPS:
            op_kind = _op_name(raw_op)
            loc: list[str | int] = ["ops", idx]
            allowed = _NEST_OP_KEYS if op_kind == "nest" else _GROUP_OP_KEYS
            for k in raw_op:
                if k not in allowed:
                    errors.append(
                        {
                            "loc": [*loc, k],
                            "msg": f"Unknown field {k!r} on `{op_kind}` op.",
                            "type": "extra_forbidden",
                        }
                    )
            if op_kind == "group":
                nids = raw_op.get("node_ids")
                if not isinstance(nids, list) or not nids or not all(isinstance(x, str) and x for x in nids):
                    errors.append(
                        {
                            "loc": [*loc, "node_ids"],
                            "msg": "`group` op requires non-empty list of string `node_ids`.",
                            "type": "value_error",
                        }
                    )
            else:
                if raw_op.get("child") is not None and raw_op.get("server_canvas_id"):
                    errors.append(
                        {
                            "loc": [*loc, "child"],
                            "msg": "Provide either `child` or `server_canvas_id`, not both.",
                            "type": "value_error",
                        }
                    )
                if raw_op.get("child") is not None:
                    child_errs = validate_nodemap_payload_strict({"child": raw_op["child"]})
                    for err in child_errs:
                        errors.append({**err, "loc": [*loc, *err.get("loc", [])]})
            if (
                "path" in raw_op
                and raw_op["path"] is not None
                and (not isinstance(raw_op["path"], list) or not all(isinstance(x, str) for x in raw_op["path"]))
            ):
                errors.append(
                    {"loc": [*loc, "path"], "msg": "`path` must be a list of node IDs.", "type": "list_type"}
                )
            if "node" in raw_op and raw_op["node"] is not None and not isinstance(raw_op["node"], dict):
                errors.append(
                    {"loc": [*loc, "node"], "msg": "`node` must be an object.", "type": "dict_type"}
                )
        else:
            standard_ops.append(raw_op)

    filtered_args = {**args, "ops": standard_ops}
    errors.extend(validate_nodemap_payload_strict(filtered_args))
    return errors


class PreviewNodemapCanvasArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Draft handle (xor `canvas`).",
    )
    name: str | None = Field(default=None, max_length=256)
    version: str | None = Field(default=None, max_length=256)
    nodes: list[NodemapNodeInput] = Field(default_factory=list)
    edges: list[NodemapEdgeInput] = Field(default_factory=list)
    groups: list[NodemapGroupInput] = Field(default_factory=list)
    ops: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Ops: add_node, upsert_nodes, update_node, remove_node, connect, disconnect, "
            "upsert_group, assign_group, add_note, upsert_tour, remove_tour, expand, nest, group."
        ),
    )
    settings: dict[str, Any] | None = None
    tours: list[NodemapTourInput] = Field(default_factory=list)
    canvas: dict[str, Any] | None = Field(
        default=None,
        description="Inline canvas JSON (xor `draft_id`).",
    )
    hydrate: bool = True
    auto_layout: str | None = Field(default="dag")
    export_format: Literal["mermaid", "dot", "json", "none"] = Field(
        default="mermaid",
        description="Inline export (`mermaid` default, `dot`, `json`, or `none`).",
    )
    direction: Literal["LR", "RL", "TB", "TD", "BT"] = "LR"
    include_preview: bool = Field(default=False, description="Keep nested preview geometry.")
    include_canvas: bool | None = Field(
        default=None,
        description="Return canvas JSON (default false when export_format != none).",
    )
    verbose: bool = Field(default=False, description="Keep default UI keys.")


def _count_groups(canvas: dict[str, Any]) -> int:
    nodes = canvas.get("nodes")
    if not isinstance(nodes, list):
        return 0
    return sum(1 for n in nodes if isinstance(n, dict) and n.get("type") == "group")


def _handle_preview_nodemap_canvas(
    *,
    draft_id: str | None = None,
    name: str | None = None,
    version: str | None = None,
    nodes: list[NodemapNodeInput] | None = None,
    edges: list[NodemapEdgeInput] | None = None,
    groups: list[NodemapGroupInput] | None = None,
    ops: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
    tours: list[NodemapTourInput] | None = None,
    canvas: dict[str, Any] | None = None,
    hydrate: bool = True,
    auto_layout: str | None = "dag",
    export_format: str | None = "mermaid",
    direction: str = "LR",
    include_preview: bool = False,
    _fields_set: set[str] | None = None,
) -> dict[str, Any]:
    if draft_id is not None and canvas is not None:
        raise HTTPException(status_code=422, detail="Provide either `draft_id` or `canvas`, not both.")

    active_repo = get_active_repo_name()
    existing_draft: NodemapDraft | None = None
    working_canvas: dict[str, Any] | None = canvas
    eff_name = name
    eff_version = version

    if draft_id is not None:
        existing_draft = _load_draft_for_active_repo(draft_id)
        working_canvas = existing_draft.canvas
        if not eff_name:
            eff_name = existing_draft.name
        if not eff_version:
            eff_version = existing_draft.version

    ver = resolve_version(eff_version)
    final_name = (eff_name or "Preview Canvas").strip()[:256] or "Preview Canvas"

    fields_set = _fields_set or set()
    raw_ops = list(ops or ())
    raw_nodes = [n.model_dump(by_alias=True, exclude_none=True) for n in (nodes or ())]
    raw_edges = [e.model_dump(by_alias=True, exclude_none=True) for e in (edges or ())]
    raw_groups = [g.model_dump(by_alias=True, exclude_none=True) for g in (groups or ())]
    raw_tours = [t.model_dump(by_alias=True, exclude_none=True) for t in (tours or ())]

    # Preserve existing node coordinates on incremental draft calls unless caller adds nodes or requests layout.
    eff_auto_layout: str | None = auto_layout
    if str(eff_auto_layout or "").strip().lower() in ("none", "false", "0", ""):
        eff_auto_layout = None
    elif existing_draft is not None and "auto_layout" not in fields_set:
        has_adding_ops = any(
            isinstance(op, dict) and _op_name(op) in _ADDING_STANDARD_OPS for op in raw_ops
        )
        if not (raw_nodes or raw_groups or has_adding_ops):
            eff_auto_layout = None

    eff_export_fmt = str(export_format or "").strip().lower()
    if eff_export_fmt in ("", "none"):
        eff_export_fmt = ""

    # No-op draft read/export fast-path: skip re-hydration and layout when no edits were passed.
    if (
        existing_draft is not None
        and working_canvas is not None
        and not (raw_nodes or raw_edges or raw_groups or raw_ops or raw_tours or settings is not None)
        and eff_auto_layout is None
        and "hydrate" not in fields_set
        and "name" not in fields_set
        and "version" not in fields_set
    ):
        done = nodemap_canvas_service._finish(working_canvas, include_preview=include_preview)
        working_canvas = done["canvas"]
        out_fast: dict[str, Any] = {
            "repo": active_repo,
            "version": ver,
            "name": final_name,
            "draft_id": existing_draft.draft_id,
            "webapp_url": webapp_draft_url(ver, existing_draft.draft_id),
            "node_count": len(working_canvas.get("nodes") or []),
            "edge_count": len(working_canvas.get("edges") or []),
            "group_count": _count_groups(working_canvas),
            "tour_count": len(working_canvas.get("tours") or []),
            "nested_count": int(done.get("nested_count") or 0),
            "nested_depth": int(done.get("nested_depth") or 0),
            "total_node_count": int(done.get("total_node_count") or len(working_canvas.get("nodes") or [])),
            "canvas": working_canvas,
            "warnings": [],
        }
        if eff_export_fmt:
            exported = export_canvas(working_canvas, eff_export_fmt, direction=direction)
            out_fast["export_format"] = exported["format"]
            out_fast["export"] = exported["content"]
        return out_fast

    # Split ops into ordered segments separated by structural `nest` / `group` ops.
    segments: list[tuple[str, Any]] = []
    pending_std: list[dict[str, Any]] = []
    for op in raw_ops:
        kind = _op_name(op) if isinstance(op, dict) else ""
        if kind in _STRUCTURAL_NODEMAP_OPS:
            if pending_std:
                segments.append(("std", pending_std))
                pending_std = []
            segments.append((kind, op))
        else:
            pending_std.append(op)
    if pending_std:
        segments.append(("std", pending_std))

    all_warnings: list[Any] = []
    nest_results: list[dict[str, Any]] = []
    preview_done: dict[str, Any] | None = None

    def _run_preview_step(
        step_ops: list[dict[str, Any]],
        *,
        first_step: bool,
        step_auto_layout: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": final_name,
            "version": ver,
            "hydrate": hydrate,
            "auto_layout": step_auto_layout,
            "direction": direction,
            "include_preview": include_preview,
        }
        if working_canvas is not None:
            payload["canvas"] = working_canvas
        if first_step:
            if raw_nodes:
                payload["nodes"] = raw_nodes
            if raw_edges:
                payload["edges"] = raw_edges
            if raw_groups:
                payload["groups"] = raw_groups
            if settings is not None:
                payload["settings"] = settings
            if raw_tours:
                payload["tours"] = raw_tours
        if step_ops:
            payload["ops"] = step_ops
        return nodemap_canvas_service.preview_canvas(payload, default_version=ver, default_repo=active_repo)

    # Always run an initial build step if there are top-level inputs, leading standard ops, or no structural ops at all.
    has_top_inputs = bool(raw_nodes or raw_edges or raw_groups or raw_tours or settings is not None)
    idx = 0
    if not segments:
        preview_done = _run_preview_step([], first_step=True, step_auto_layout=eff_auto_layout)
        working_canvas = preview_done["canvas"]
        all_warnings.extend(preview_done.get("warnings") or [])
    else:
        if segments[0][0] == "std":
            preview_done = _run_preview_step(segments[0][1], first_step=True, step_auto_layout=eff_auto_layout)
            working_canvas = preview_done["canvas"]
            all_warnings.extend(preview_done.get("warnings") or [])
            idx = 1
        elif has_top_inputs or working_canvas is None:
            preview_done = _run_preview_step([], first_step=True, step_auto_layout=eff_auto_layout)
            working_canvas = preview_done["canvas"]
            all_warnings.extend(preview_done.get("warnings") or [])

        while idx < len(segments):
            seg_kind, seg_val = segments[idx]
            idx += 1
            if seg_kind == "std":
                preview_done = _run_preview_step(seg_val, first_step=False, step_auto_layout=eff_auto_layout)
                working_canvas = preview_done["canvas"]
                all_warnings.extend(preview_done.get("warnings") or [])
            elif seg_kind == "nest":
                nest_payload = {
                    "canvas": working_canvas,
                    "path": seg_val.get("path") or [],
                    "version": ver,
                    "include_preview": include_preview,
                }
                if seg_val.get("child") is not None:
                    nest_payload["child"] = seg_val["child"]
                if seg_val.get("server_canvas_id") is not None:
                    nest_payload["server_canvas_id"] = seg_val["server_canvas_id"]
                if seg_val.get("name") is not None:
                    nest_payload["name"] = seg_val["name"]
                if seg_val.get("node") is not None:
                    nest_payload["node"] = seg_val["node"]
                res = nodemap_canvas_service.nest_canvas(nest_payload, default_version=ver, default_repo=active_repo)
                working_canvas = res["canvas"]
                all_warnings.extend(res.get("warnings") or [])
                nest_results.append({"op": "nest", "node_id": res["node_id"], "path": res["path"]})
                preview_done = res
            elif seg_kind == "group":
                group_payload = {
                    "canvas": working_canvas,
                    "node_ids": seg_val["node_ids"],
                    "path": seg_val.get("path") or [],
                    "version": ver,
                    "include_preview": include_preview,
                }
                if seg_val.get("name") is not None:
                    group_payload["name"] = seg_val["name"]
                if seg_val.get("node") is not None:
                    group_payload["node"] = seg_val["node"]
                res = nodemap_canvas_service.group_canvas(group_payload, default_version=ver, default_repo=active_repo)
                working_canvas = res["canvas"]
                all_warnings.extend(res.get("warnings") or [])
                nest_results.append(
                    {
                        "op": "group",
                        "node_id": res["node_id"],
                        "path": res["path"],
                        "moved_node_ids": res.get("moved_node_ids") or [],
                        "moved_edge_ids": res.get("moved_edge_ids") or [],
                        "rewired_edge_ids": res.get("rewired_edge_ids") or [],
                    }
                )
                preview_done = res

    assert working_canvas is not None
    assert preview_done is not None

    if existing_draft is not None:
        stored = nodemap_draft_store.put(
            existing_draft.draft_id,
            working_canvas,
            repo=active_repo,
            version=ver,
            name=final_name,
        )
    else:
        stored = nodemap_draft_store.create(
            working_canvas,
            repo=active_repo,
            version=ver,
            name=final_name,
        )

    out: dict[str, Any] = {
        "repo": active_repo,
        "version": ver,
        "name": final_name,
        "draft_id": stored.draft_id,
        "webapp_url": webapp_draft_url(ver, stored.draft_id),
        "node_count": len(working_canvas.get("nodes") or []),
        "edge_count": len(working_canvas.get("edges") or []),
        "group_count": _count_groups(working_canvas),
        "tour_count": len(working_canvas.get("tours") or []),
        "nested_count": int(preview_done.get("nested_count") or 0),
        "nested_depth": int(preview_done.get("nested_depth") or 0),
        "total_node_count": int(preview_done.get("total_node_count") or len(working_canvas.get("nodes") or [])),
        "canvas": working_canvas,
        "warnings": all_warnings,
    }
    if nest_results:
        out["nest_ops"] = nest_results
    if eff_export_fmt:
        exported = export_canvas(working_canvas, eff_export_fmt, direction=direction)
        out["export_format"] = exported["format"]
        out["export"] = exported["content"]
    return out


# ------------------------------------------------------------------ Consolidated Registry Specs


CONSOLIDATED_TOOL_SPECS: tuple[ConsolidatedToolSpec, ...] = (
    ConsolidatedToolSpec(
        name="get_capabilities",
        title="Capabilities",
        description="Repos, features, limits, timeouts, and MCP metadata.",
        rest_path="/api/v1/capabilities",
        model=CapabilitiesArgs,
        handler=_handle_get_capabilities,
        required_features=(),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="manage_toolset",
        title="Manage toolset",
        description="Inspect or switch active MCP toolset (core, nodemap, all), or fetch full schemas for non-loaded tools.",
        rest_path="/api/mcp",
        model=ManageToolsetArgs,
        handler=_handle_manage_toolset,
        required_features=(),
        toolsets=frozenset({"core", "nodemap"}),
    ),
    ConsolidatedToolSpec(
        name="invoke_tool",
        title="Invoke tool",
        description="Execute any registered MCP tool by name and arguments (fallback for non-loaded toolsets such as nodemap).",
        rest_path="/api/mcp",
        model=InvokeToolArgs,
        handler=_handle_invoke_tool,
        required_features=(),
        toolsets=frozenset({"core", "nodemap"}),
    ),
    ConsolidatedToolSpec(
        name="list_refs",
        title="List refs",
        description="List versions/tags, branches, branch tags, repos, or status.",
        rest_path="/api/v1/versions",
        model=ListRefsArgs,
        handler=_handle_list_refs,
        required_features=(),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_file_slice",
        title="File slice",
        description="Source line range of `path` (default limit 100; explicit `start_line`+`end_line` up to 400) or definition span of `symbol` with optional `context` (`version` defaults to active repo's latest release/ref).",
        rest_path="/api/v1/file",
        model=FileSliceArgs,
        handler=_handle_get_file_slice,
        required_features=(),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_symbol_definition",
        title="Symbol definition",
        description="Ranked symbol definition with optional hover, scope, AST, and source context.",
        rest_path="/api/v1/symbols/definition",
        model=SymbolDefinitionArgs,
        handler=_handle_get_symbol_definition,
        required_features=(),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="inspect_struct",
        title="Inspect struct",
        description="Pahole struct/union memory layout, diff, or release history.",
        rest_path="/api/v1/struct",
        model=InspectStructArgs,
        handler=_handle_inspect_struct,
        required_features=("pahole",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_callgraph",
        title="Callgraph",
        description="Function callers/callees or shortest call chains to `to`.",
        rest_path="/api/v1/callgraph",
        model=CallgraphArgs,
        handler=_handle_get_callgraph,
        required_features=("callgraph",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_commit",
        title="Commit detail",
        description="Commit metadata/files; optionally bundle diff (compact unified hunks unless verbose=true), relations, release tags, merged_commits, and merged_by (mainline merge + [GIT PULL]).",
        rest_path="/api/v1/commits/{commit_hash}",
        model=GetCommitArgs,
        handler=_handle_get_commit,
        required_features=("commits",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_file_history",
        title="File history",
        description="File commits, line-range log (`git log -L`), or symbol release history (`version` defaults to active repo's latest release/ref).",
        rest_path="/api/v1/history/file",
        model=FileHistoryArgs,
        handler=_handle_get_file_history,
        required_features=("commits",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="compare_revisions",
        title="Compare revisions",
        description="Diff revisions: tree, file, blobs, MAINTAINERS, Kconfig, KAPI, or man pages.",
        rest_path="/api/v1/diff",
        model=CompareRevisionsArgs,
        handler=_handle_compare_revisions,
        required_features=("compare",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_kconfig_symbol",
        title="Kconfig symbol",
        description="Kconfig symbol detail, dependency graph, or release history.",
        rest_path="/api/v1/kconfig/symbol/{symbol_name}",
        model=KconfigSymbolArgs,
        handler=_handle_get_kconfig_symbol,
        required_features=("kconfig",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="eval_kconfig",
        title="Evaluate Kconfig",
        description="Evaluate Kconfig symbols/paths or solve target symbol values.",
        rest_path="/api/v1/kconfig/eval",
        model=EvalKconfigArgs,
        handler=_handle_eval_kconfig,
        required_features=("kconfig",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="lookup_kbuild_objects",
        title="Kbuild objects",
        description="Kbuild objects for path/module or path compilation conditions.",
        rest_path="/api/v1/kconfig/kbuild",
        model=KbuildObjectsArgs,
        handler=_handle_lookup_kbuild_objects,
        required_features=("kconfig",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="query_kapi",
        title="Query KAPI",
        description="Query KAPI catalogs: summary, syscalls, exports, params, tracepoints, modules, devices.",
        rest_path="/api/v1/kapi/summary",
        model=QueryKapiArgs,
        handler=_handle_query_kapi,
        required_features=("kapi",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_mail",
        title="Get mail",
        description="LKML message(s) (thread-shape hints, optional include_merged), thread (48 KiB default cap with include_body/include_diff; subthread=true for non-root mid), or merged commits (by mid/tid; each commit's mainline merged_by, a [GIT PULL]'s merges, include_members lists their commits).",
        rest_path="/api/v1/mail/message",
        model=GetMailArgs,
        handler=_handle_get_mail,
        required_features=("mail",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_release_insights",
        title="Release insights",
        description="Release stats, merge-window PRs, subsystem health, or removals.",
        rest_path="/api/v1/insights/release-stats",
        model=ReleaseInsightsArgs,
        handler=_handle_get_release_insights,
        required_features=("insights",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="lookup_maintainers",
        title="Lookup maintainers",
        description="MAINTAINERS lookup by path/section/overview/patch, developer profiles, or CREDITS.",
        rest_path="/api/v1/maintainers",
        model=LookupMaintainersArgs,
        handler=_handle_lookup_maintainers,
        required_features=("maintainers",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="query_cves",
        title="Query CVEs",
        description="CVE catalog/file search, single record, or release report (excludes unaffected by default).",
        rest_path="/api/v1/cve",
        model=QueryCvesArgs,
        handler=_handle_query_cves,
        required_features=("cve",),
        toolsets=frozenset({"core"}),
    ),
    ConsolidatedToolSpec(
        name="get_nodemap_canvas",
        title="Get/list canvases",
        description="List server canvases (omit IDs), or read/export (json/mermaid/dot) a canvas or draft.",
        rest_path="/api/v1/nodemap/canvases/{canvas_id}",
        model=GetNodemapCanvasArgs,
        handler=_handle_get_nodemap_canvas,
        required_features=("nodemap",),
        toolsets=frozenset({"nodemap"}),
    ),
    ConsolidatedToolSpec(
        name="preview_nodemap_canvas",
        title="Preview canvas",
        description="Build, edit, nest, group, hydrate, and export a NodeMap canvas (`draft_id` or inline `canvas`).",
        rest_path="/api/v1/nodemap/preview",
        model=PreviewNodemapCanvasArgs,
        handler=_handle_preview_nodemap_canvas,
        required_features=("nodemap",),
        toolsets=frozenset({"nodemap"}),
        http_method="POST",
        strict_nodemap=True,
    ),
    ConsolidatedToolSpec(
        name="inspect_nodemap_hierarchy",
        title="Canvas hierarchy",
        description="Inspect nested NodeMap hierarchy tree and counts.",
        rest_path="/api/v1/nodemap/hierarchy",
        model=InspectNodemapHierarchyArgs,
        handler=_handle_inspect_nodemap_hierarchy,
        required_features=("nodemap",),
        toolsets=frozenset({"nodemap"}),
        http_method="POST",
        strict_nodemap=True,
    ),
)

__all__ = [
    "CONSOLIDATED_SUBSUMED_ROUTES",
    "CONSOLIDATED_TOOL_SPECS",
    "ConsolidatedToolSpec",
    "ValidationError",
    "validate_preview_with_structural_ops",
]
