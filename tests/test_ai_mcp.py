"""tests/test_ai_mcp.py - MCP JSON-RPC 2.0 server (`api/mcp.py`, `POST /api/mcp`, `api/mcp_stdio.py`) tests."""
from __future__ import annotations

import asyncio
import copy
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from api import mcp, mcp_stdio
from api.app import create_app
from api.config import get_active_repo_name
from api.routers import v1 as v1_router
from core import config as core_config
from tests import test_ai_api as _rest_tests

REPO_ROOT = Path(__file__).resolve().parent.parent
_ALLOWED_TYPES = {"string", "integer", "boolean", "array", "number", "object"}


def _v1_get_routes() -> list[APIRoute]:
    return [r for r in v1_router.router.routes if isinstance(r, APIRoute) and "GET" in r.methods]


def _v1_readonly_tool_routes() -> list[APIRoute]:
    readonly_pairs = {
        (e["method"], e["path"])
        for e in v1_router._ENDPOINT_CATALOG
        if e.get("mcp", e["method"] == "GET") and not e.get("scope")
    }
    return [
        r
        for r in v1_router.router.routes
        if isinstance(r, APIRoute) and any((m, r.path) in readonly_pairs for m in r.methods)
    ]


class _McpFixture(_rest_tests.TestAiApiEndpoints):
    """Reuses the `/api/v1/*` git + MockDB fixture; the inherited REST tests are not collected here."""

    def rpc(
        self,
        method: str,
        params: dict | None = None,
        *,
        msg_id=1,
        headers: dict | None = None,
        toolset: str | None = None,
    ):
        body: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            body["params"] = params
        path = f"{mcp.MCP_PATH}?toolset={toolset}" if toolset else mcp.MCP_PATH
        return self.client.post(path, json=body, headers={**self.auth, **(headers or {})})

    def call(
        self,
        name: str,
        arguments: dict | None = None,
        *,
        headers: dict | None = None,
        toolset: str | None = None,
    ) -> dict:
        r = self.rpc("tools/call", {"name": name, "arguments": arguments or {}}, headers=headers, toolset=toolset)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertNotIn("error", body, body)
        return body["result"]

    def assertToolOk(self, result: dict) -> dict:
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]

    def assertToolError(self, result: dict, status: int) -> dict:
        self.assertTrue(result["isError"], result)
        err = result["structuredContent"]["error"]
        self.assertEqual(err["status"], status, result)
        self.assertTrue(result["content"][0]["text"].startswith(f"HTTP {status}:"))
        return err


# Keep the inherited REST tests out of this module's test collection.
for _name in [n for n in dir(_rest_tests.TestAiApiEndpoints) if n.startswith("test_")]:
    setattr(_McpFixture, _name, None)


class TestMcpProtocol(_McpFixture):
    def test_initialize_negotiation_notifications_and_ping(self) -> None:
        for requested, expected in (
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("2025-06-18", "2025-06-18"),
            ("1999-01-01", mcp.LATEST_PROTOCOL_VERSION),
            (None, mcp.LATEST_PROTOCOL_VERSION),
        ):
            params = {"capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}
            if requested:
                params["protocolVersion"] = requested
            r = self.rpc("initialize", params)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-type"], "application/json")
            res = r.json()["result"]
            self.assertEqual(res["protocolVersion"], expected)
            self.assertEqual(res["capabilities"], {"tools": {"listChanged": True}})
            self.assertEqual(res["serverInfo"]["name"], mcp.SERVER_NAME)
            self.assertIn("get_capabilities", res["instructions"])
            self.assertIn("mcp-session-id", {k.lower() for k in r.headers})
            self.assertTrue(r.headers["mcp-session-id"])

        bad = self.rpc("initialize", {"protocolVersion": 20250326})
        self.assertEqual(bad.json()["error"]["code"], mcp.INVALID_PARAMS)

        for note in ("notifications/initialized", "notifications/cancelled", "notifications/progress"):
            r = self.client.post(
                mcp.MCP_PATH, json={"jsonrpc": "2.0", "method": note, "params": {"requestId": 1}}, headers=self.auth
            )
            self.assertEqual(r.status_code, 202, note)
            self.assertEqual(r.content, b"")

        # A notification never executes or answers, even for a request-only method
        with patch.object(mcp, "call_tool") as call_tool:
            r = self.client.post(
                mcp.MCP_PATH, json={"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "list_repos"}}, headers=self.auth
            )
            self.assertEqual(r.status_code, 202)
            call_tool.assert_not_called()

        r_ping = self.rpc("ping", msg_id="abc")
        self.assertEqual(r_ping.json(), {"jsonrpc": "2.0", "id": "abc", "result": {}})

        # Client responses (to server requests this server never sends) are accepted silently
        r_resp = self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 9, "result": {}}, headers=self.auth)
        self.assertEqual(r_resp.status_code, 202)

    def test_protocol_version_header(self) -> None:
        ok = self.rpc("ping", headers={"MCP-Protocol-Version": "2025-03-26"})
        self.assertEqual(ok.status_code, 200)
        bad = self.rpc("ping", headers={"MCP-Protocol-Version": "1.0"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["error"]["code"], mcp.INVALID_REQUEST)

    def test_jsonrpc_envelope_errors(self) -> None:
        post = lambda content: self.client.post(  # noqa: E731
            mcp.MCP_PATH, content=content, headers={**self.auth, "Content-Type": "application/json"}
        )
        r = post(b"{not json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid JSON."}})
        self.assertEqual(post(b"\xff\xfe\x00garbage").json()["error"]["code"], mcp.PARSE_ERROR)
        nested = post(b"[" * 200_000)  # RecursionError in the decoder is a parse error, not a 500
        self.assertEqual(nested.status_code, 400)
        self.assertEqual(nested.json()["error"]["code"], mcp.PARSE_ERROR)

        for payload, code, status in (
            ({"id": 1, "method": "ping"}, mcp.INVALID_REQUEST, 200),  # id is usable -> plain JSON-RPC error
            ({"jsonrpc": "1.0", "method": "ping"}, mcp.INVALID_REQUEST, 400),
            ({"jsonrpc": "2.0", "id": None, "method": "ping"}, mcp.INVALID_REQUEST, 400),
            ({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}, mcp.INVALID_REQUEST, 400),
            ({"jsonrpc": "2.0", "id": True, "method": "ping"}, mcp.INVALID_REQUEST, 400),
            ({"jsonrpc": "2.0", "id": 1}, mcp.INVALID_REQUEST, 200),
            ({"jsonrpc": "2.0", "id": 1, "method": 5}, mcp.INVALID_REQUEST, 200),
            ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": "x"}, mcp.INVALID_REQUEST, 200),
            ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}, mcp.INVALID_PARAMS, 200),
            ({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, mcp.METHOD_NOT_FOUND, 200),
            ({"jsonrpc": "2.0", "id": 1, "method": "prompts/list"}, mcp.METHOD_NOT_FOUND, 200),
            ("just a string", mcp.INVALID_REQUEST, 400),
            ([], mcp.INVALID_REQUEST, 400),
        ):
            r = post(json.dumps(payload).encode())
            self.assertEqual(r.status_code, status, payload)
            self.assertEqual(r.json()["error"]["code"], code, payload)
        self.assertEqual(post(json.dumps({"id": 7, "method": "ping"}).encode()).json()["id"], 7)

        # Internal dispatcher failures surface as -32603 without leaking details
        with patch.dict(mcp._METHODS, {"ping": lambda _p: 1 / 0}):
            r = self.rpc("ping")
            self.assertEqual(r.json()["error"], {"code": mcp.INTERNAL_ERROR, "message": "Internal error"})

    def test_batches_and_body_limit(self) -> None:
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "nope"},
        ]
        r = self.client.post(mcp.MCP_PATH, json=batch, headers=self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([m["id"] for m in r.json()], [1, 2])
        self.assertEqual(r.json()[1]["error"]["code"], mcp.METHOD_NOT_FOUND)

        only_notes = [{"jsonrpc": "2.0", "method": "notifications/initialized"}] * 2
        self.assertEqual(self.client.post(mcp.MCP_PATH, json=only_notes, headers=self.auth).status_code, 202)

        # One batch (one rate-limit hit) runs at most one tool; context never leaks between items
        call = lambda i, repo: {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "list_refs", "arguments": {"kind": "repos", "repo": repo}}}  # noqa: E731
        two_calls = self.client.post(mcp.MCP_PATH, json=[call(1, "man-pages"), call(2, "linux")], headers=self.auth)
        self.assertEqual(two_calls.status_code, 400)
        self.assertIn("one tools/call", two_calls.json()["error"]["message"])
        mixed = self.client.post(
            mcp.MCP_PATH,
            json=[call(1, "man-pages"), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}],
            headers=self.auth,
        ).json()
        self.assertEqual(mixed[0]["result"]["structuredContent"]["active"], "man-pages")
        self.assertEqual(len(mixed[1]["result"]["tools"]), len(mcp.visible_tools()))
        self.assertEqual(get_active_repo_name(), "linux")

        too_big = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(mcp.MAX_BATCH_SIZE + 1)]
        r_big = self.client.post(mcp.MCP_PATH, json=too_big, headers=self.auth)
        self.assertEqual(r_big.status_code, 400)
        self.assertEqual(r_big.json()["error"]["code"], mcp.INVALID_REQUEST)

        huge = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + b"x" * mcp.MAX_BODY_BYTES + b'"}}'
        r_huge = self.client.post(mcp.MCP_PATH, content=huge, headers={**self.auth, "Content-Type": "application/json"})
        self.assertEqual(r_huge.status_code, 413)

    def test_get_delete_and_other_methods_are_405(self) -> None:
        for path in (mcp.MCP_PATH, mcp.MCP_CORE_PATH, mcp.MCP_NODEMAP_PATH):
            for method in ("PUT", "PATCH"):
                r = self.client.request(method, path, headers={**self.auth, "Accept": "text/event-stream"})
                self.assertEqual(r.status_code, 405, (path, method))
                self.assertEqual(r.headers["allow"], "GET, POST, DELETE")
            # GET and DELETE require Mcp-Session-Id when sessions are enabled
            r_get = self.client.get(path, headers={**self.auth, "Accept": "text/event-stream"})
            self.assertEqual(r_get.status_code, 400, path)
            r_get_no_sse = self.client.get(path, headers={**self.auth, "Accept": "application/json"})
            self.assertEqual(r_get_no_sse.status_code, 406, path)
            r_del = self.client.delete(path, headers=self.auth)
            self.assertEqual(r_del.status_code, 400, path)
            # Auth still runs first
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.delete(path).status_code, 401)

        # When sessions are disabled, GET and DELETE return 405 with Allow: POST
        cfg = core_config.get_config()
        orig = copy.deepcopy(cfg["api"].get("mcp_sessions"))
        try:
            cfg["api"].setdefault("mcp_sessions", {})["enabled"] = False
            for path in (mcp.MCP_PATH, mcp.MCP_CORE_PATH, mcp.MCP_NODEMAP_PATH):
                for method in ("GET", "DELETE", "PUT", "PATCH"):
                    r = self.client.request(method, path, headers={**self.auth, "Accept": "text/event-stream"})
                    self.assertEqual(r.status_code, 405, (path, method))
                    self.assertEqual(r.headers["allow"], "POST")
        finally:
            cfg["api"]["mcp_sessions"] = orig


class TestMcpTools(_McpFixture):
    def test_tools_list_schema_validity_and_v1_parity(self) -> None:
        r = self.rpc("tools/list", {})
        self.assertEqual(r.status_code, 200)
        tools = r.json()["result"]["tools"]
        self.assertNotIn("nextCursor", r.json()["result"])
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        # Consolidated MCP catalog (43 total: 36 core + 5 nodemap + 2 shared toolset/invoke)
        self.assertTrue(35 <= len(mcp.TOOLS) <= 44, len(mcp.TOOLS))
        self.assertEqual(names, [t.name for t in mcp.visible_tools()])

        # REST catalog parity remains 100% intact
        routes = _v1_get_routes()
        catalog_get = {e["path"] for e in v1_router._ENDPOINT_CATALOG if e["method"] == "GET"}
        self.assertEqual(catalog_get, {route.path for route in routes})

        banned_facets = {
            "minLength",
            "maxLength",
            "minItems",
            "maxItems",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "pattern",
            "$ref",
            "$defs",
        }

        def assert_no_bloat(obj: object, loc: str) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    self.assertNotIn(k, banned_facets, f"{loc}.{k}")
                    if k == "format" and v == "enum":
                        self.assertNotIn("enum", obj, f"redundant format:enum at {loc}")
                    assert_no_bloat(v, f"{loc}.{k}")
            elif isinstance(obj, list):
                for i, v in enumerate(obj):
                    assert_no_bloat(v, f"{loc}[{i}]")

        for tool_spec in mcp.TOOLS.values():
            tool = tool_spec.describe()
            self.assertRegex(tool["name"], r"^[a-z][a-z0-9_]*$")
            self.assertTrue(tool["description"])
            self.assertNotIn("repository feature", tool["description"].lower(), tool["name"])
            self.assertNotIn("(REST twin:", tool["description"], tool["name"])
            # Concise 1-4 word titles
            self.assertLessEqual(len(tool["title"].split()), 4, tool["title"])
            if tool_spec.required_scope is None:
                self.assertEqual(
                    tool["annotations"],
                    {
                        "title": tool["title"],
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": False,
                    },
                )
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(schema["properties"]["repo"], {"type": "string"})
            self.assertTrue(set(schema.get("required", [])) <= set(schema["properties"]), tool["name"])
            self.assertNotIn("repo", schema.get("required", []))
            assert_no_bloat(schema, tool["name"])
            for key, prop in schema["properties"].items():
                self.assertIn(prop.get("type"), _ALLOWED_TYPES, f"{tool['name']}.{key}: {prop}")
                self.assertNotIn("title", prop)
                self.assertNotIn("anyOf", prop)
                if key in ("version", "arch"):
                    self.assertNotIn("description", prop, f"{tool['name']}.{key}")
                if prop["type"] == "array":
                    self.assertIn(prop["items"].get("type"), ("string", "integer", "object"), f"{tool['name']}.{key}")

        by_name = {t["name"]: t["inputSchema"] for t in self.rpc("tools/list", {}, toolset="all").json()["result"]["tools"]}
        fs = by_name["get_file_slice"]
        self.assertNotIn("get_nodemap_source", by_name)
        self.assertEqual(fs["properties"]["path"], {"type": "string", "description": "Repository-relative path."})
        self.assertIn("symbol", fs["properties"])
        self.assertEqual(fs["properties"]["limit"]["default"], 100)
        self.assertNotIn("default", fs["properties"]["version"])
        self.assertEqual(by_name["grep_code"]["properties"]["mode"]["enum"], ["fixed", "regex"])
        self.assertEqual(by_name["grep_code"]["properties"]["path"]["type"], "array")
        self.assertEqual(by_name["list_refs"]["properties"]["order"]["default"], "desc")
        self.assertEqual(by_name["query_cves"]["properties"]["kind"]["enum"], ["cna", "commit", "text"])
        self.assertEqual(by_name["query_cves"]["properties"]["state"]["enum"], ["affected", "possibly", "fixed", "unaffected"])
        self.assertEqual(by_name["query_cves"]["properties"]["include_unaffected"]["type"], "boolean")
        self.assertEqual(by_name["query_cves"]["properties"]["include_unaffected"]["default"], False)

        # Duplicate REST aliases stay omitted from MCP schemas
        for tool_name, omitted_keys in (
            ("resolve_file_target", ("from_file",)),
            ("search_mail", ("page",)),
            ("preview_nodemap_canvas", ("expand", "layout")),
        ):
            props = by_name[tool_name]["properties"]
            for alias_key in omitted_keys:
                self.assertNotIn(alias_key, props, f"{tool_name}.{alias_key}")

        # Slimmed preview_nodemap_canvas schema: authorable keys only, zero webapp UI state keys, permissive round-trip
        pnc = by_name["preview_nodemap_canvas"]["properties"]
        self.assertIn("draft_id", pnc)
        for obj_list_key in ("nodes", "edges", "groups", "tours"):
            self.assertNotIn("single string", pnc[obj_list_key].get("description", ""), obj_list_key)
        node_item = pnc["nodes"]["items"]
        self.assertTrue(node_item["additionalProperties"])
        self.assertIn("source", node_item["properties"]["type"]["enum"])
        self.assertIn("struct", node_item["properties"]["type"]["enum"])
        self.assertIn("kconfig", node_item["properties"]["type"]["enum"])
        self.assertIn("commit", node_item["properties"]["type"]["enum"])
        self.assertIn("mail", node_item["properties"]["type"]["enum"])
        self.assertIn("group", node_item["properties"]["type"]["enum"])
        node_data = node_item["properties"]["data"]
        self.assertTrue(node_data["additionalProperties"])
        self.assertIn("commitHash", node_data["properties"])
        edge_item = pnc["edges"]["items"]
        self.assertTrue(edge_item["additionalProperties"])
        self.assertEqual(sorted(edge_item["required"]), ["from", "to"])
        self.assertEqual(edge_item["properties"]["style"]["enum"], ["solid", "dashed", "dotted"])
        group_item = pnc["groups"]["items"]
        self.assertTrue(group_item["additionalProperties"])
        for container_props in (
            node_item["properties"],
            node_data["properties"],
            edge_item["properties"],
            group_item["properties"],
        ):
            for ui_key in mcp._NODEMAP_ADVERTISED_EXCLUDED_KEYS:
                self.assertNotIn(ui_key, container_props, f"UI state key leaked: {ui_key}")
        tour_item = pnc["tours"]["items"]
        self.assertIn("id", tour_item["properties"])
        self.assertIn("title", tour_item["properties"])
        step_item = tour_item["properties"]["steps"]["items"]
        self.assertIn("title", step_item["properties"])
        self.assertIn("caption", step_item["properties"])
        self.assertIn("nodeIds", step_item["properties"])

        bad_cursor = self.rpc("tools/list", {"cursor": "page-2"})
        self.assertEqual(bad_cursor.json()["error"]["code"], mcp.INVALID_PARAMS)

    def test_capabilities_advertise_mcp(self) -> None:
        rest = self.client.get("/api/v1/capabilities", headers=self.auth).json()
        self.assertEqual(rest["mcp"]["endpoint"], "/api/mcp")
        self.assertEqual(rest["mcp"]["protocol_versions"], list(mcp.SUPPORTED_PROTOCOL_VERSIONS))
        self.assertEqual(rest["mcp"]["tools"], len(mcp.visible_tools()))
        self.assertTrue(rest["read_only"])
        self.assertEqual(rest["scopes"], ["read"])
        self.assertEqual(rest["active_repo"], "linux")
        self.assertIn({"method": "POST", "path": "/api/mcp"}, [{k: e[k] for k in ("method", "path")} for e in rest["endpoints"]])

        # MCP compact output deduplicates active_repo, mcp.read_only, and active repo features in repositories[]
        via_mcp = self.assertToolOk(self.call("get_capabilities"))
        self.assertEqual(via_mcp["mcp"]["endpoint"], "/api/mcp")
        self.assertEqual(via_mcp["mcp"]["tools"], len(mcp.visible_tools()))
        self.assertEqual(via_mcp["mcp"]["toolset"], "core")
        self.assertEqual(rest["mcp"]["toolset"], "core")
        self.assertEqual(rest["mcp"]["toolsets"], ["all", "core", "nodemap"])
        self.assertNotIn("read_only", via_mcp["mcp"])
        self.assertTrue(via_mcp["read_only"])
        self.assertEqual(via_mcp["repo"], "linux")
        self.assertNotIn("active_repo", via_mcp)
        self.assertNotIn("endpoints", via_mcp)
        linux_entry = next(r for r in via_mcp["repositories"] if r["repo"] == "linux")
        self.assertNotIn("features", linux_entry)
        man_entry = next(r for r in via_mcp["repositories"] if r["repo"] == "man-pages")
        self.assertIn("features", man_entry)

        via_mcp_full = self.assertToolOk(self.call("get_capabilities", {"include_endpoints": True, "include_status": True, "verbose": True}))
        self.assertGreaterEqual(len(via_mcp_full["endpoints"]), 20)
        self.assertIn("status", via_mcp_full)
        self.assertEqual(via_mcp_full["active_repo"], "linux")
        self.assertTrue(via_mcp_full["mcp"]["read_only"])

    def test_tool_calls_return_structured_content(self) -> None:
        sl = self.assertToolOk(self.call("get_file_slice", {"path": "kernel/foo.c", "start_line": 1, "limit": 3}))
        self.assertTrue(sl["truncated"])
        self.assertEqual((sl["start_line"], sl["end_line"], sl["total_lines"]), (1, 3, 8))
        self.assertIn("foo_helper", sl["content"])

        # Lax scalar coercion mirrors query-string semantics; a bare string fills a list parameter
        grep = self.assertToolOk(self.call("grep_code", {"q": "foo_helper", "path": "kernel/", "limit": "10"}))
        self.assertEqual(grep["matches"][0]["path"], "kernel/foo.c")
        grep_list = self.assertToolOk(self.call("grep_code", {"q": "foo_helper", "path": ["kernel/"]}))
        self.assertEqual(grep_list["matches"][0]["path"], "kernel/foo.c")

        tree = self.assertToolOk(self.call("get_tree", {"limit": 2}))
        self.assertTrue(tree["truncated"])

        with patch.object(v1_router._pahole_service, "get_struct_layout", return_value={"struct": "foo", "size": 4}):
            self.assertEqual(self.assertToolOk(self.call("inspect_struct", {"name": "foo"}))["size"], 4)

        # Non-object payloads are wrapped under `result` (structuredContent is always an object)
        self.assertEqual(mcp._tool_success([1, 2])["structuredContent"], {"result": [1, 2]})

    def test_repo_override_header_default_and_no_context_leak(self) -> None:
        self.assertEqual(self.assertToolOk(self.call("list_refs", {"kind": "repos"}))["active"], "linux")
        over = self.assertToolOk(self.call("list_refs", {"kind": "repos", "repo": "man-pages"}))
        self.assertEqual(over["active"], "man-pages")
        self.assertEqual(self.assertToolOk(self.call("list_refs", {"kind": "repos"}))["active"], "linux")

        # X-KI-Repo / ?repo= set the request default; the `repo` argument overrides it per call
        hdr = {"X-KI-Repo": "man-pages"}
        self.assertEqual(self.assertToolOk(self.call("get_capabilities", headers=hdr))["repo"], "man-pages")
        self.assertEqual(self.assertToolOk(self.call("list_refs", {"kind": "repos", "repo": "linux"}, headers=hdr))["active"], "linux")
        r_qs = self.client.post(
            f"{mcp.MCP_PATH}?repo=man-pages",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_refs", "arguments": {"kind": "repos"}}},
            headers=self.auth,
        )
        self.assertEqual(r_qs.json()["result"]["structuredContent"]["active"], "man-pages")

        # Direct in-process calls restore the caller's context, also when the handler raises
        self.assertEqual(get_active_repo_name(), "linux")
        mcp.call_tool("list_refs", {"kind": "repos", "repo": "man-pages"})
        self.assertEqual(get_active_repo_name(), "linux")
        with patch.object(v1_router._pahole_service, "get_struct_layout", side_effect=RuntimeError("boom")):
            mcp.call_tool("inspect_struct", {"name": "foo"})
        self.assertEqual(get_active_repo_name(), "linux")

        unknown = self.call("list_refs", {"kind": "repos", "repo": "no-such-repo"})
        self.assertIn("Unknown repository", self.assertToolError(unknown, 404)["detail"])
        self.assertToolError(self.call("list_refs", {"kind": "repos", "repo": 5}), 422)
        for blank in ("", "   "):
            self.assertToolError(self.call("list_refs", {"kind": "repos", "repo": blank}), 422)

    def test_concurrent_repo_overrides_are_isolated(self) -> None:
        real_catalog = v1_router.projects_catalog
        barrier = threading.Barrier(4, timeout=10)

        def slow_catalog(*args, **kwargs):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return real_catalog(*args, **kwargs)

        repos = ["linux", "man-pages", "man-pages", "linux"]

        async def run() -> list[dict]:
            transport = httpx.ASGITransport(app=self.client.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                reqs = [
                    client.post(
                        mcp.MCP_PATH,
                        json={"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "list_refs", "arguments": {"kind": "repos", "repo": repo}}},
                        headers=self.auth,
                    )
                    for i, repo in enumerate(repos)
                ]
                return [r.json() for r in await asyncio.gather(*reqs)]

        with patch.object(v1_router, "projects_catalog", side_effect=slow_catalog):
            results = asyncio.run(run())
        self.assertEqual([r["result"]["structuredContent"]["active"] for r in results], repos)
        self.assertEqual(get_active_repo_name(), "linux")

    def test_callpath_aliases_and_job_states(self) -> None:
        with patch("api.routers.v1.callpath_state", return_value={"state": "done", "result": {"paths": [["main_entry", "foo_helper"]]}}) as st:
            res = self.assertToolOk(self.call("get_callgraph", {"function": "main_entry", "to": "foo_helper", "max_depth": 3}))
            self.assertEqual(res["paths"], [["main_entry", "foo_helper"]])
            self.assertEqual(st.call_args.args[1:3], ("main_entry", "foo_helper"))
            self.assertEqual(st.call_args.kwargs["max_depth"], 3)

        with patch("api.routers.v1.callpath_state", return_value={"state": "building", "progress": {"done": 1}}):
            building = self.assertToolOk(self.call("get_callgraph", {"function": "a", "to": "b"}))
            self.assertEqual(building["state"], "building")
            self.assertIn("retry_after_ms", building)
        with patch("api.routers.v1.callpath_state", return_value={"state": "failed", "error": "oops"}):
            self.assertIn("oops", self.assertToolError(self.call("get_callgraph", {"function": "a", "to": "b"}), 500)["detail"])

    def test_argument_validation_and_handler_errors(self) -> None:
        # Empty get_file_slice (neither path nor symbol) -> 422
        self.assertToolError(self.call("get_file_slice", {}), 422)
        cases = [
            ("get_file_slice", {"path": "kernel/foo.c", "limit": 0}, "limit"),
            ("get_file_slice", {"path": "kernel/foo.c", "limit": 501}, "limit"),
            ("get_file_slice", {"path": "kernel/foo.c", "start_line": "abc"}, "start_line"),
            ("get_file_slice", {"path": ""}, "path"),
            ("get_file_slice", {"path": "x" * 513}, "path"),
            ("get_file_slice", {"path": "kernel/foo.c", "bogus": 1}, "bogus"),
            ("grep_code", {"q": "foo", "mode": "glob"}, "mode"),
            ("grep_code", {"q": "foo", "path": [1]}, "path"),
            ("get_symbol_definition", {"ast_id": "x"}, "ast_id"),
            ("search_symbols", {"q": 123}, "q"),
        ]
        for name, args, field in cases:
            err = self.assertToolError(self.call(name, args), 422)
            self.assertEqual(err["detail"][0]["loc"][0], field, (name, args, err))

        # Handler HTTPExceptions (400) become tool errors
        self.assertToolError(self.call("get_symbol_definition", {"name": "bad;ident"}), 400)
        self.assertToolError(self.call("grep_code", {"q": "foo", "path": "../secret"}), 400)
        self.assertToolError(self.call("lookup_kbuild_objects", {"mode": "conditions", "path": []}), 400)

        # Unexpected handler failures are tool errors without internals
        with patch.object(v1_router._pahole_service, "get_struct_layout", side_effect=RuntimeError("secret internals")):
            with self.assertLogs("api.mcp", level=logging.ERROR):
                err = self.call("inspect_struct", {"name": "foo"})
        self.assertEqual(self.assertToolError(err, 500)["detail"], "Internal server error")
        self.assertNotIn("secret internals", json.dumps(err))

        # Unknown tools, missing names, and non-object arguments are protocol errors
        for params in ({"name": "drop_tables"}, {"arguments": {}}, {"name": "list_refs", "arguments": [1]}, {"name": 7}):
            r = self.rpc("tools/call", params)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["error"]["code"], mcp.INVALID_PARAMS, params)
        # Omitted arguments mean {}
        r = self.rpc("tools/call", {"name": "list_refs"})
        self.assertFalse(r.json()["result"]["isError"])

    def test_disabled_features_return_tool_errors(self) -> None:
        for name, args in (
            ("search_kconfig", {"q": "NET"}),
            ("get_kconfig_symbol", {"symbol_name": "NET"}),
            ("eval_kconfig", {"symbol": ["NET"]}),
            ("lookup_maintainers", {"q": "net"}),
            ("query_cves", {}),
            ("inspect_struct", {"name": "foo"}),
            ("get_callgraph", {"function": "foo"}),
            ("get_callgraph", {"function": "a", "to": "b"}),
            ("query_kapi", {"catalog": "summary"}),
            ("compare_revisions", {"version_a": "v3.0", "version_b": "master", "kind": "kconfig"}),
        ):
            err = self.assertToolError(self.call(name, {**args, "repo": "man-pages"}), 403)
            self.assertIn("disabled", err["detail"], name)
        # The same tools pass the feature gate on the kernel repository
        with patch("api.routers.v1.callpath_state", return_value={"state": "done", "result": {"paths": []}}):
            self.assertToolOk(self.call("get_callgraph", {"function": "a", "to": "b"}))

    def test_no_write_tools_exist_even_with_writes_enabled(self) -> None:
        removed = ('create_nodemap_canvas', 'replace_nodemap_canvas', 'delete_nodemap_canvas', 'mutate_nodemap_canvas', 'expand_nodemap_graph', 'layout_nodemap_canvas', 'attach_nested_nodemap', 'group_nodemap_nodes')
        # 1. Default (`core`): removed canvas-write tools and nodemap tools are absent from core; `all` exposes nodemap
        default_names = {t["name"] for t in self.rpc("tools/list", {}).json()["result"]["tools"]}
        self.assertNotIn("preview_nodemap_canvas", default_names)
        all_names = {t["name"] for t in self.rpc("tools/list", {}, toolset="all").json()["result"]["tools"]}
        self.assertIn("preview_nodemap_canvas", all_names)
        for name in removed:
            self.assertNotIn(name, default_names)
            self.assertNotIn(name, all_names)
            self.assertNotIn(name, mcp.TOOLS)
            r = self.rpc("tools/call", {"name": name, "arguments": {}})
            self.assertEqual(r.json()["error"]["code"], mcp.INVALID_PARAMS)

        # 2. Stateless preview works via MCP in read-only mode (compact export omits canvas + export_content)
        prev = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "name": "MCP Preview",
                    "version": "v3.0",
                    "ops": [
                        {
                            "op": "add_nodes",
                            "hydrate": True,
                            "nodes": [{"id": "n1", "type": "struct", "data": {"name": "foo", "hint": "include/linux/foo.h"}}],
                        }
                    ],
                    "export_format": "dot",
                },
                toolset="nodemap",
            )
        )
        self.assertEqual(prev["node_count"], 1)
        self.assertIn("digraph NodeMap", prev["export"])
        self.assertNotIn("export_content", prev)
        self.assertNotIn("canvas", prev)

        # Opt-in include_canvas=True returns canvas with empty UI defaults stripped unless verbose=True;
        # omitting export_format defaults to Mermaid preview + draft_id + webapp_url in one call.
        prev_default = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "name": "MCP Preview",
                    "version": "v3.0",
                    "nodes": [{"id": "n1", "type": "struct", "data": {"name": "foo", "hint": "include/linux/foo.h"}}],
                },
                toolset="nodemap",
            )
        )
        self.assertEqual(prev_default["export_format"], "mermaid")
        self.assertTrue(prev_default["export"].startswith(("flowchart", "graph")))
        self.assertTrue(prev_default["draft_id"].startswith("draft_"))
        self.assertIn(prev_default["draft_id"], prev_default["webapp_url"])
        self.assertNotIn("canvas", prev_default)

        prev_c = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "name": "MCP Preview",
                    "version": "v3.0",
                    "nodes": [{"id": "n1", "type": "struct", "data": {"name": "foo", "hint": "include/linux/foo.h"}}],
                    "include_canvas": True,
                },
                toolset="nodemap",
            )
        )
        self.assertEqual(prev_c["export_format"], "mermaid")
        n0 = prev_c["canvas"]["nodes"][0]
        for ui_key in ("color", "bgColor", "customTitle", "locks", "layerId"):
            self.assertNotIn(ui_key, n0)
        for data_ui_key in ("collapsed", "hiddenItems", "fieldLocks", "typeOverrides", "collapsedGuards"):
            self.assertNotIn(data_ui_key, n0["data"])
        self.assertNotIn("settings", prev_c["canvas"])

        prev_v = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "name": "MCP Preview",
                    "version": "v3.0",
                    "nodes": [{"id": "n1", "type": "struct", "data": {"name": "foo", "hint": "include/linux/foo.h"}}],
                    "export_format": "dot",
                    "include_canvas": True,
                    "verbose": True,
                },
                toolset="nodemap",
            )
        )
        self.assertNotIn("export_content", prev_v)
        self.assertIn("canvas", prev_v)
        self.assertIn("locks", prev_v["canvas"]["nodes"][0])
        self.assertIn("collapsed", prev_v["canvas"]["nodes"][0]["data"])

        # 3. Writes enabled + nodemap:write scope: still no extra tools, nothing requires a write scope
        cfg = core_config.get_config()
        cfg["api"]["allow_writes"] = True
        cfg["api"]["keys"] = {
            "reader": {"key": "mcp-read-token", "scopes": ["read"]},
            "writer": {"key": "mcp-write-token", "scopes": ["read", "nodemap:write"]},
        }
        client = TestClient(create_app())

        def rpc_with(token: str, method: str, params: dict | None = None, *, toolset: str | None = None):
            path = f"{mcp.MCP_PATH}?toolset={toolset}" if toolset else mcp.MCP_PATH
            return client.post(
                path,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={"Authorization": f"Bearer {token}"},
            ).json()

        read_tools = {t["name"]: t for t in rpc_with("mcp-read-token", "tools/list", toolset="all")["result"]["tools"]}
        write_tools = {t["name"]: t for t in rpc_with("mcp-write-token", "tools/list", toolset="all")["result"]["tools"]}
        self.assertEqual(set(read_tools), set(write_tools))
        self.assertEqual(set(read_tools), set(mcp.TOOLS))
        self.assertFalse([n for n, t in mcp.TOOLS.items() if t.required_scope])
        for name, tool in write_tools.items():
            self.assertTrue(tool["annotations"]["readOnlyHint"], name)
            self.assertFalse(tool["annotations"]["destructiveHint"], name)
        for name in removed:
            self.assertNotIn(name, write_tools)
            r = rpc_with("mcp-write-token", "tools/call", {"name": name, "arguments": {}})
            self.assertEqual(r["error"]["code"], mcp.INVALID_PARAMS)
        for name in ("preview_nodemap_canvas", "inspect_nodemap_hierarchy",
                     "get_nodemap_canvas", "get_nodemap_struct"):
            self.assertIn(name, read_tools)
        for removed_nm in ("list_nodemap_canvases", "nest_nodemap_canvas", "group_nodemap_canvas",
                           "get_nodemap_hierarchy", "export_nodemap_canvas", "get_nodemap_source"):
            self.assertNotIn(removed_nm, read_tools)

        for token in ("mcp-read-token", "mcp-write-token"):
            caps = rpc_with(token, "tools/call", {"name": "get_capabilities", "arguments": {}})["result"]["structuredContent"]
            self.assertTrue(caps["read_only"])
            self.assertEqual(caps["mcp"]["tools"], len(mcp.visible_tools()))
            self.assertEqual(caps["mcp"]["toolset"], "core")

    def test_nested_nodemap_stateless_tools_readonly_server_canvases_and_projection(self) -> None:
        canvas_dir = Path(self._tmp.name) / "canvases"
        (canvas_dir / "linux").mkdir(parents=True)
        cfg = core_config.get_config()
        cfg["api"]["allow_writes"] = True
        cfg["api"]["nodemap_canvas_dir"] = str(canvas_dir)
        cfg["api"]["keys"] = {"writer": {"key": "mcp-write-token", "scopes": ["read", "nodemap:write"]}}
        client = TestClient(create_app())

        def call(name: str, arguments: dict) -> dict:
            r = client.post(
                mcp.MCP_NODEMAP_PATH,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                headers={"Authorization": "Bearer mcp-write-token"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["result"]

        def note(nid: str) -> dict:
            return {"id": nid, "type": "note", "x": 0, "y": 0, "w": 200, "h": 100, "data": {"text": nid}}

        def doc(nodes: list, edges: list | None = None) -> dict:
            return {"schema": "kip-nodemap-canvas", "version": 1, "nodes": nodes, "edges": edges or []}

        def files() -> list:
            return sorted(p.name for p in canvas_dir.rglob("*") if p.is_file())

        # nest via preview_nodemap_canvas ops: stateless inline canvas, nothing saved to disk
        nested = self.assertToolOk(call("preview_nodemap_canvas", {
            "canvas": doc([note("a")]),
            "ops": [{"op": "nest", "name": "Kid", "node": {"id": "sub"}}],
            "hydrate": False,
            "include_canvas": True,
        }))
        self.assertEqual(nested["nest_ops"][0]["node_id"], "sub")
        sub = {n["id"]: n for n in nested["canvas"]["nodes"]}["sub"]["data"]
        self.assertEqual(sub["summary"]["nodes"], 0)
        self.assertIn("canvas", sub)
        self.assertNotIn("preview", sub)
        second = self.assertToolOk(call("preview_nodemap_canvas", {
            "canvas": nested["canvas"],
            "ops": [{"op": "nest", "path": ["sub"], "child": doc([note("leaf")]), "node": {"id": "sub2"}}],
            "hydrate": False,
            "include_canvas": True,
        }))
        self.assertEqual(second["nested_depth"], 2)
        with_prev = self.assertToolOk(call("preview_nodemap_canvas", {
            "canvas": doc([note("a")]),
            "ops": [{"op": "nest", "node": {"id": "s"}}],
            "hydrate": False,
            "include_preview": True,
            "include_canvas": True,
        }))
        self.assertIn("preview", {n["id"]: n for n in with_prev["canvas"]["nodes"]}["s"]["data"])

        # group via preview_nodemap_canvas ops
        grouped = self.assertToolOk(call("preview_nodemap_canvas", {
            "canvas": doc([note("a"), note("b"), note("c")], [{"id": "ab", "from": "a", "to": "b"}, {"id": "bc", "from": "b", "to": "c"}]),
            "ops": [{"op": "group", "node_ids": ["a", "b"], "node": {"id": "grp"}}],
            "hydrate": False,
            "include_canvas": True,
        }))
        self.assertEqual(sorted(grouped["nest_ops"][0]["moved_node_ids"]), ["a", "b"])
        self.assertEqual(grouped["nest_ops"][0]["rewired_edge_ids"], ["bc"])
        gnodes = {n["id"]: n for n in grouped["canvas"]["nodes"]}
        self.assertEqual(sorted(n["id"] for n in gnodes["grp"]["data"]["canvas"]["nodes"]), ["a", "b"])
        self.assertToolError(call("preview_nodemap_canvas", {"canvas": doc([note("a")]), "ops": [{"op": "group", "node_ids": []}]}), 422)
        self.assertToolError(call("preview_nodemap_canvas", {"canvas": doc([note("a")]), "ops": [{"op": "group", "node_ids": ["zz"]}]}), 422)

        # strict validation: ports on nested nodes and unknown node types inside nested canvases are rejected
        ported = doc([note("b"), {"id": "n", "type": "nodemap", "data": {}}], [{"from": "b", "to": "n", "toField": "x"}])
        self.assertToolError(call("preview_nodemap_canvas", {"canvas": ported}), 422)
        bad_inner = doc([{"id": "n", "type": "nodemap", "data": {"canvas": doc([{"id": "q", "type": "bogus"}])}}])
        self.assertToolError(call("preview_nodemap_canvas", {"canvas": bad_inner}), 422)
        self.assertToolError(call("preview_nodemap_canvas", {"canvas": doc([note("a")]), "ops": [{"op": "nest", "child": bad_inner}]}), 422)

        # preview: nested summaries kept, preview geometry only with include_preview (also in compact output)
        chain = doc([{"id": "n1", "type": "nodemap", "x": 0, "y": 0, "w": 300, "h": 200, "data": {"canvas": doc([note("x")])}}])
        prev = self.assertToolOk(call("preview_nodemap_canvas", {"canvas": chain, "hydrate": False, "include_canvas": True}))
        pdata = prev["canvas"]["nodes"][0]["data"]
        self.assertEqual(pdata["canvas"]["nodes"][0]["id"], "x")
        self.assertEqual(pdata["summary"]["nodes"], 1)
        self.assertNotIn("preview", pdata)
        prev2 = self.assertToolOk(call("preview_nodemap_canvas", {"canvas": chain, "hydrate": False, "include_preview": True, "include_canvas": True}))
        self.assertIn("preview", prev2["canvas"]["nodes"][0]["data"])

        # inline hierarchy
        hier = self.assertToolOk(call("inspect_nodemap_hierarchy", {"canvas": chain}))
        self.assertEqual(hier["nested_depth"], 1)
        self.assertToolError(call("inspect_nodemap_hierarchy", {"depth": 3}), 422)
        self.assertToolError(call("inspect_nodemap_hierarchy", {"canvas": chain, "depth": 99}), 422)
        self.assertEqual(files(), [])

        # read-only access to pre-existing on-disk canvases (reference-style chain p -> q, plus a missing ref)
        (canvas_dir / "linux" / "q.json").write_text(json.dumps({"id": "q", "name": "Q", "canvas": doc([note("qn")])}), encoding="utf-8")
        p_nodes = [
            note("pn"),
            {"id": "rq", "type": "nodemap", "x": 0, "y": 300, "w": 300, "h": 200, "data": {"canvasId": "q"}},
            {"id": "rg", "type": "nodemap", "x": 0, "y": 600, "w": 300, "h": 200, "data": {"canvasId": "gone"}},
        ]
        (canvas_dir / "linux" / "p.json").write_text(json.dumps({"id": "p", "name": "P", "canvas": doc(p_nodes)}), encoding="utf-8")
        snapshot = {f.name: f.read_text() for f in (canvas_dir / "linux").iterdir()}
        listed = self.assertToolOk(call("get_nodemap_canvas", {}))
        self.assertEqual(sorted(i["id"] for i in listed["items"]), ["p", "q"])
        got = self.assertToolOk(call("get_nodemap_canvas", {"canvas_id": "p"}))
        gdata = {n["id"]: n for n in got["canvas"]["nodes"]}
        self.assertEqual(gdata["rq"]["data"]["canvas"]["nodes"][0]["id"], "qn")
        self.assertNotIn("preview", gdata["rq"]["data"])
        self.assertNotIn("canvasId", gdata["rq"]["data"])
        self.assertTrue(any(w["code"] == "missing_reference" for w in got["warnings"]))
        self.assertNotIn("nested_maps", got)
        got_p = self.assertToolOk(call("get_nodemap_canvas", {"canvas_id": "p", "include_preview": True}))
        self.assertIn("preview", {n["id"]: n for n in got_p["canvas"]["nodes"]}["rq"]["data"])
        hier_saved = self.assertToolOk(call("inspect_nodemap_hierarchy", {"canvas_id": "p", "depth": 3}))
        self.assertNotIn("invalid_targets", hier_saved)
        self.assertToolError(call("inspect_nodemap_hierarchy", {"canvas_id": "p", "depth": 99}), 422)
        exported = self.assertToolOk(call("get_nodemap_canvas", {"canvas_id": "p", "format": "json"}))
        self.assertIn("content", exported)
        exported_mmd = self.assertToolOk(call("get_nodemap_canvas", {"canvas_id": "p", "format": "mermaid", "direction": "TB"}))
        self.assertEqual(exported_mmd["format"], "mermaid")
        exported_p = self.assertToolOk(call("get_nodemap_canvas", {"canvas_id": "p", "format": "json", "include_preview": True}))
        self.assertIn("preview", {n["id"]: n for n in json.loads(exported_p["content"])["nodes"]}["rq"]["data"])
        self.assertEqual({f.name: f.read_text() for f in (canvas_dir / "linux").iterdir()}, snapshot)

    def test_p1_p2_mcp_tools_readonly_posts_and_p3_exclusion(self) -> None:
        # 1. Read-only POST MCP tools remain visible in tools/list (`all` for nodemap, `core` for watch) and callable when allow_writes=False
        tools = {t["name"]: t for t in self.rpc("tools/list", {}, toolset="all").json()["result"]["tools"]}
        for ro_post_tool in ("preview_nodemap_canvas", "inspect_nodemap_hierarchy", "check_watched_changes"):
            self.assertIn(ro_post_tool, tools)
            self.assertTrue(tools[ro_post_tool]["annotations"]["readOnlyHint"])
            self.assertFalse(tools[ro_post_tool]["annotations"]["destructiveHint"])

        # 2. P3 REST-only endpoints (mcp=False) are strictly excluded from TOOLS, tools/list, and tools/call
        for p3_tool in ("get_compile_commands", "get_codebase_treemap", "run_checkpatch_tool"):
            self.assertNotIn(p3_tool, mcp.TOOLS)
            self.assertNotIn(p3_tool, tools)
            r_p3 = self.rpc("tools/call", {"name": p3_tool, "arguments": {}})
            self.assertEqual(r_p3.status_code, 200)
            self.assertEqual(r_p3.json()["error"]["code"], mcp.INVALID_PARAMS)

        # 3. Call consolidated P1 and P2 MCP tools (including read-only POST tools)
        with patch("webapp.backend.services.kapi_service.summary", return_value={
            "version": "v3.0", "arch": "x86_64", "counts": {"syscalls": 300},
        }):
            ksum = self.assertToolOk(self.call("query_kapi", {"catalog": "summary", "arch": "x86_64"}))
            self.assertEqual(ksum["repo"], "linux")
            self.assertEqual(ksum["counts"]["syscalls"], 300)

        with patch("webapp.backend.services.mailing_list_service.mailing_list_service.search", return_value={
            "total": 1, "results": [{"message_id": "m1@example.com", "subject": "[PATCH] test"}],
        }):
            ms = self.assertToolOk(self.call("search_mail", {"q": "test", "filter": "patch"}))
            self.assertEqual(ms["repo"], "linux")
            self.assertEqual(ms["results"][0]["message_id"], "m1@example.com")

        with patch("webapp.backend.services.mailing_list_service.mailing_list_service.search", return_value={
            "available": False, "degraded": True, "total": 0, "results": [], "error": "Foreign SQLite query failed",
        }):
            ms_err = self.call("search_mail", {"q": "ext3"})
            self.assertTrue(ms_err.get("isError"))
            self.assertIn("Foreign SQLite query failed", ms_err["structuredContent"]["error"])

        with patch.object(v1_router._kconfig_service, "get_graph", return_value={
            "symbol": "FOO_BAR", "nodes": [{"id": "FOO_BAR"}], "edges": [],
        }):
            kg = self.assertToolOk(self.call("get_kconfig_symbol", {"symbol_name": "FOO_BAR", "mode": "graph"}))
            self.assertEqual(kg["repo"], "linux")
            self.assertEqual(kg["symbol"], "FOO_BAR")

        with patch("webapp.backend.services.pahole_compare.compare", return_value={
            "struct": "foo", "a": {"size": 4}, "b": {"size": 8},
        }):
            scmp = self.assertToolOk(self.call("inspect_struct", {"name": "foo", "mode": "compare", "version_a": "v3.0", "version_b": "master"}))
            self.assertEqual(scmp["repo"], "linux")
            self.assertEqual(scmp["b"]["size"], 8)

        with patch.object(v1_router._maintainer_service, "match_maintainers", return_value={
            "version": "v3.0", "sections": [{"name": "FOO SUBSYSTEM"}], "recipients": [{"email": "alice@example.com"}],
        }):
            # Multi-path lookup_maintainers (bare string or list)
            mt_list = self.assertToolOk(self.call("lookup_maintainers", {"path": ["kernel/foo.c", "include/linux/foo.h"]}))
            self.assertEqual(mt_list["paths"], ["kernel/foo.c", "include/linux/foo.h"])
            # Patch mode via consolidated lookup_maintainers
            mp_post = self.assertToolOk(
                self.call(
                    "lookup_maintainers",
                    {"mode": "patch", "patch_text": "--- a/kernel/foo.c\n+++ b/kernel/foo.c\n", "path": ["kernel/foo.c"]},
                )
            )
            self.assertEqual(mp_post["repo"], "linux")
            self.assertEqual(mp_post["recipients"][0]["email"], "alice@example.com")

        # Read-only POST tool check_watched_changes (accepts `from` and `to` aliases)
        w_res = self.assertToolOk(
            self.call(
                "check_watched_changes",
                {
                    "from": "v3.0",
                    "to": "master",
                    "items": [{"key": "w1", "type": "file", "path": "kernel/foo.c"}],
                },
            )
        )
        self.assertEqual(w_res["repo"], "linux")
        self.assertEqual(w_res["items"][0]["status"], "same")

        btags = self.assertToolOk(self.call("list_refs", {"kind": "branch_tags", "branch": "master"}))
        self.assertEqual(btags["repo"], "linux")
        self.assertIn("v3.0", btags["tags"])

    def test_preview_nodemap_canvas_strict_validation_errors(self) -> None:
        # Unknown node type ("file" instead of "source") -> actionable isError: true
        err_type = self.assertToolError(
            self.call("preview_nodemap_canvas", {"nodes": [{"id": "n1", "type": "file", "data": {"path": "kernel/foo.c"}}]}, toolset="nodemap"),
            422,
        )
        self.assertEqual(err_type["detail"][0]["loc"], ["nodes", 0, "type"])
        self.assertIn("source", err_type["detail"][0]["msg"])

        # Misplaced top-level node fields outside `data` -> actionable isError: true
        for misplaced_key, misplaced_val in (
            ("symbol", "FOO_BAR"),
            ("commit_hash", "deadbeef"),
            ("mid", "m1@example.com"),
            ("name", "foo"),
        ):
            err_mis = self.assertToolError(
                self.call("preview_nodemap_canvas", {"nodes": [{"id": "n1", "type": "struct", misplaced_key: misplaced_val}]}, toolset="nodemap"),
                422,
            )
            self.assertEqual(err_mis["detail"][0]["loc"], ["nodes", 0, misplaced_key])
            self.assertIn("data", err_mis["detail"][0]["msg"])

        # Invalid data field for node type (e.g., commit_hash inside commit.data instead of commitHash)
        err_data = self.assertToolError(
            self.call("preview_nodemap_canvas", {"nodes": [{"id": "n1", "type": "commit", "data": {"commit_hash": "deadbeef"}}]}, toolset="nodemap"),
            422,
        )
        self.assertEqual(err_data["detail"][0]["loc"], ["nodes", 0, "data", "commit_hash"])
        self.assertIn("commitHash", err_data["detail"][0]["msg"])

        # Invalid groups[] / tours[] fields -> actionable isError: true
        err_grp = self.assertToolError(
            self.call("preview_nodemap_canvas", {"groups": [{"id": "g1", "title": "Core", "bogus_group": 1}]}, toolset="nodemap"),
            422,
        )
        self.assertEqual(err_grp["detail"][0]["loc"], ["groups", 0, "bogus_group"])

        err_tour_id = self.assertToolError(
            self.call("preview_nodemap_canvas", {"tours": [{"title": "Missing ID", "steps": []}]}, toolset="nodemap"),
            422,
        )
        self.assertEqual(err_tour_id["detail"][0]["loc"], ["tours", 0, "id"])

        err_tour_step = self.assertToolError(
            self.call("preview_nodemap_canvas", {"tours": [{"id": "t1", "title": "Walk", "steps": [{"title": "S1", "nodes": ["n1"]}]}]}, toolset="nodemap"),
            422,
        )
        self.assertEqual(err_tour_step["detail"][0]["loc"], ["tours", 0, "steps", 0, "nodes"])

        # Strict validation also covers ops[] payloads
        err_ops = self.assertToolError(
            self.call(
                "preview_nodemap_canvas",
                {"ops": [{"op": "add_nodes", "nodes": [{"id": "n1", "type": "file", "name": "foo"}]}]},
                toolset="nodemap",
            ),
            422,
        )
        self.assertEqual(err_ops["detail"][0]["loc"], ["ops", 0, "nodes", 0, "type"])

    def test_mcp_compact_projections_preserve_rest_defaults(self) -> None:
        # 1. get_mail_message: compact omits raw, heavy headers, duplicate commit_message/review_trailers
        sample_mail = {
            "available": True,
            "message_id": "m1@example.com",
            "subject": "[PATCH] foo",
            "headers": {
                "from": "Alice <alice@example.com>",
                "to": "lkml@vger.kernel.org",
                "cc": "Bob <bob@example.com>",
                "date": "Mon, 1 Jan 2024 00:00:00 +0000",
                "subject": "[PATCH] foo",
                "message-id": "<m1@example.com>",
                "in-reply-to": "<m0@example.com>",
                "references": "<m0@example.com>",
                "arc-seal": "i=1; ...",
                "dkim-signature": "v=1; ...",
                "received": "from mail.example.com ...",
                "authentication-results": "dkim=pass",
                "x-gm-message-state": "xyz",
                "x-google-dkim-signature": "abc",
                "x-received": "by 2002:...",
            },
            "raw": "From: Alice ...\n\nBody text",
            "body": "Body text",
            "commit_message": "Body text",
            "diffstat": "1 file changed",
            "diff": "--- a/foo.c\n+++ b/foo.c\n",
            "trailers": [{"tag": "Signed-off-by", "value": "Alice"}],
            "review_trailers": [{"tag": "Signed-off-by", "value": "Alice"}],
        }
        with patch("webapp.backend.services.mailing_list_service.mailing_list_service.get_message", return_value=sample_mail):
            rest_mail = self.client.get("/api/v1/mail/message?mid=m1@example.com", headers=self.auth).json()
            self.assertIn("raw", rest_mail)
            self.assertIn("dkim-signature", rest_mail["headers"])
            self.assertEqual(rest_mail["commit_message"], "Body text")

            mcp_mail = self.assertToolOk(self.call("get_mail", {"mid": "m1@example.com"}))
            self.assertNotIn("raw", mcp_mail)
            self.assertNotIn("commit_message", mcp_mail)
            self.assertNotIn("review_trailers", mcp_mail)
            self.assertEqual(
                set(mcp_mail["headers"].keys()),
                {"from", "to", "cc", "date", "subject", "message-id", "in-reply-to", "references"},
            )
            self.assertEqual(mcp_mail["body"], "Body text")
            self.assertEqual(mcp_mail["trailers"], [{"tag": "Signed-off-by", "value": "Alice"}])

            mcp_mail_raw = self.assertToolOk(
                self.call("get_mail", {"mid": "m1@example.com", "include_raw": True})
            )
            self.assertIn("raw", mcp_mail_raw)
            self.assertNotIn("headers", mcp_mail_raw)
            self.assertNotIn("body", mcp_mail_raw)

            mcp_mail_hdrs = self.assertToolOk(
                self.call("get_mail", {"mid": "m1@example.com", "include_headers": "all"})
            )
            self.assertNotIn("raw", mcp_mail_hdrs)
            self.assertIn("dkim-signature", mcp_mail_hdrs["headers"])

            mcp_mail_verbose = self.assertToolOk(
                self.call("get_mail", {"mid": "m1@example.com", "include_raw": True, "include_headers": "all", "verbose": True})
            )
            self.assertIn("raw", mcp_mail_verbose)
            self.assertIn("dkim-signature", mcp_mail_verbose["headers"])
            self.assertEqual(mcp_mail_verbose["body"], "Body text")

        # 2. get_kconfig_symbol: deduplicates help, prompt/prompts, declarations, and compiled_files
        sample_kc = {
            "version": "v3.0",
            "arch": "x86_64",
            "name": "FOO_BAR",
            "type": 1,
            "type_name": "bool",
            "prompt": "Foo Bar support",
            "prompts": ["Foo Bar support"],
            "help": "Enable foo bar.",
            "file_path": "Kconfig",
            "line_s": 1,
            "line_e": 5,
            "definition": {
                "file_path": "Kconfig",
                "line_s": 1,
                "line_e": 5,
                "prompt": "Foo Bar support",
                "help": "Enable foo bar.",
            },
            "declarations": [{"file_path": "Kconfig", "line_s": 1, "line_e": 5}],
            "definitions": [
                {"file_path": "Kconfig", "line_s": 1, "line_e": 5, "prompt": "Foo Bar support", "help": "Enable foo bar."}
            ],
            "kbuild": [{"path": "kernel/foo.c", "target_obj": "foo.o", "exists": True}],
            "compiled_files": [{"file_path": "kernel/foo.c", "target_obj": "foo.o"}],
        }
        with patch.object(v1_router._kconfig_service, "get_symbol_detail", return_value=sample_kc):
            rest_kc = self.client.get("/api/v1/kconfig/symbol/FOO_BAR", headers=self.auth).json()
            self.assertIn("prompts", rest_kc)
            self.assertIn("compiled_files", rest_kc)
            self.assertEqual(rest_kc["definition"]["help"], "Enable foo bar.")

            mcp_kc = self.assertToolOk(self.call("get_kconfig_symbol", {"symbol_name": "FOO_BAR"}))
            self.assertEqual(mcp_kc["help"], "Enable foo bar.")
            self.assertEqual(mcp_kc["prompt"], "Foo Bar support")
            self.assertNotIn("prompts", mcp_kc)
            self.assertNotIn("declarations", mcp_kc)
            self.assertNotIn("compiled_files", mcp_kc)
            self.assertNotIn("help", mcp_kc["definition"])
            self.assertNotIn("help", mcp_kc["definitions"][0])

            mcp_kc_v = self.assertToolOk(self.call("get_kconfig_symbol", {"symbol_name": "FOO_BAR", "verbose": True}))
            self.assertIn("prompts", mcp_kc_v)
            self.assertIn("compiled_files", mcp_kc_v)
            self.assertEqual(mcp_kc_v["definition"]["help"], "Enable foo bar.")

        # 3. get_nodemap_struct, get_struct_layout, get_tree: omit null/false/0/empty/internal defaults unless verbose
        rest_nm = self.client.get("/api/v1/nodemap/struct?name=foo&path=include/linux/foo.h", headers=self.auth).json()
        self.assertIn("bits", rest_nm["items"][0])
        mcp_nm = self.assertToolOk(self.call("get_nodemap_struct", {"name": "foo", "path": "include/linux/foo.h"}, toolset="nodemap"))
        self.assertNotIn("outer_conds", mcp_nm)
        self.assertNotIn("bits", mcp_nm["items"][0])
        self.assertNotIn("array", mcp_nm["items"][0])
        self.assertNotIn("conds", mcp_nm["items"][0])
        mcp_nm_v = self.assertToolOk(
            self.call("get_nodemap_struct", {"name": "foo", "path": "include/linux/foo.h", "verbose": True}, toolset="nodemap")
        )
        self.assertIn("bits", mcp_nm_v["items"][0])

        sample_layout = {
            "version": "v3.0",
            "struct_name": "struct foo",
            "total_size": 4,
            "members": [
                {
                    "name": "a",
                    "type": "int",
                    "size": 4,
                    "alignment": 4,
                    "estimated": False,
                    "offset": 0,
                    "padding_before": 0,
                    "cacheline_idx": 0,
                    "cacheline_offset": 0,
                    "crosses_cacheline": False,
                    "bitfield_width": None,
                    "bit_offset": None,
                }
            ],
        }
        with patch.object(v1_router._pahole_service, "get_struct_layout", return_value=sample_layout):
            rest_sl = self.client.get("/api/v1/struct?name=foo", headers=self.auth).json()
            self.assertIn("bitfield_width", rest_sl["members"][0])
            mcp_sl = self.assertToolOk(self.call("inspect_struct", {"name": "foo"}))
            m0 = mcp_sl["members"][0]
            for dropped in ("estimated", "padding_before", "crosses_cacheline", "bitfield_width", "bit_offset"):
                self.assertNotIn(dropped, m0)
            self.assertEqual(m0["offset"], 0)
            mcp_sl_v = self.assertToolOk(self.call("inspect_struct", {"name": "foo", "verbose": True}))
            self.assertIn("bitfield_width", mcp_sl_v["members"][0])

        rest_tree = self.client.get("/api/v1/tree?path=kernel", headers=self.auth).json()
        self.assertIn("s_stat_label", rest_tree["entries"][0])
        mcp_tree = self.assertToolOk(self.call("get_tree", {"path": "kernel"}))
        f0 = mcp_tree["entries"][0]
        for dropped in ("fid", "ftype", "s_stat", "e_stat", "s_stat_label"):
            self.assertNotIn(dropped, f0)
        mcp_tree_v = self.assertToolOk(self.call("get_tree", {"path": "kernel", "verbose": True}))
        self.assertIn("s_stat_label", mcp_tree_v["entries"][0])

        # 4. Duplicate REST aliases remain accepted on REST while rejected on MCP
        with patch("webapp.backend.services.pahole_compare.compare", return_value={"struct": "foo"}):
            self.assertEqual(
                self.client.get("/api/v1/struct/compare?struct=foo&a=v3.0&b=master", headers=self.auth).status_code,
                200,
            )
        self.assertToolError(self.call("inspect_struct", {"struct": "foo", "a": "v3.0", "b": "master"}), 422)

    def test_server_instructions_and_catalog_size_budget(self) -> None:
        res = self.rpc("initialize", {"protocolVersion": mcp.SUPPORTED_PROTOCOL_VERSIONS[0], "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}}).json()["result"]
        instructions = res["instructions"]
        for needle in ("get_capabilities", "preview_nodemap_canvas", "hydrate", "verbose=false", "include_canvas",
                       "export_format", "draft_id"):
            self.assertIn(needle, instructions)

        def size(obj) -> int:
            return len(json.dumps(obj, separators=(",", ":")).encode())

        tools = self.rpc("tools/list", {}, toolset="all").json()["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        # Slimmed consolidated catalog stays well under half of the legacy 81 KB surface
        self.assertLess(size({"tools": tools}), 48_000)
        self.assertLess(size(by_name["preview_nodemap_canvas"]), 6_500)
        # `repo` is documented once in the server instructions, not on every tool
        self.assertEqual(by_name["get_file_slice"]["inputSchema"]["properties"]["repo"], {"type": "string"})
        data = by_name["preview_nodemap_canvas"]["inputSchema"]["properties"]["nodes"]["items"]["properties"]["data"]
        self.assertIn("symbol name [path", data["description"])
        self.assertIn("path", data["properties"])
        for prop in data["properties"].values():
            self.assertNotIn("maxLength", prop)
            self.assertNotIn("description", prop)
        self.assertIn("NodeMap", by_name["preview_nodemap_canvas"]["description"])

    def test_preview_nodemap_canvas_hydrates_symbol_path_and_mail_subject(self) -> None:
        from webapp.backend.services import nodemap_canvas_service as ncs

        detail = {
            "definition": {"ast_id": 11, "file": "fs/ext2/super.c", "type_name": "function"},
            "definitions": [
                {"ast_id": 11, "file": "fs/ext2/super.c", "type_name": "function"},
                {"ast_id": 22, "file": "fs/ext3/super.c", "type_name": "function"},
            ],
        }
        message = {"available": True, "subject": "[PATCH] ext2: mark as deprecated", "tid": 42}
        with patch.object(ncs._symbol_service, "get_symbol_detail", return_value=detail) as sym, patch(
            "webapp.backend.services.mailing_list_service.mailing_list_service.get_message", return_value=message
        ), patch("webapp.backend.services.mailing_list_service.mailing_list_service.get_thread",
                 return_value={"available": True, "tid": 7, "messages": [{"subject": "Remove ext3 filesystem driver"}]}):
            out = self.assertToolOk(self.call("preview_nodemap_canvas", {
                "nodes": [
                    {"id": "s1", "type": "symbol", "data": {"name": "ext3_fill_super", "path": "fs/ext3/super.c"}},
                    {"id": "m1", "type": "mail", "data": {"mid": "<x@y>"}},
                    {"id": "m2", "type": "mail", "data": {"tid": 7}},
                ],
                "include_canvas": True,
                "verbose": True,
            }, toolset="nodemap"))
            self.assertIn("fs/ext3/super.c", [c.kwargs.get("from_file") for c in sym.call_args_list])
        nodes = {n["id"]: n for n in out["canvas"]["nodes"]}
        self.assertEqual(nodes["s1"]["data"]["astId"], 22)  # the named definition file wins
        self.assertEqual(nodes["s1"]["data"]["kind"], "func")
        self.assertNotIn("path", nodes["s1"]["data"])  # consumed by hydration, not a stored card field
        self.assertEqual(nodes["m1"]["data"]["subject"], "[PATCH] ext2: mark as deprecated")
        self.assertEqual(nodes["m1"]["data"]["tid"], 42)
        self.assertEqual(nodes["m1"]["title"], "[PATCH] ext2: mark as deprecated")
        self.assertEqual(nodes["m2"]["data"]["subject"], "Remove ext3 filesystem driver")

    def test_preview_nodemap_canvas_compact_output_reimports_identically(self) -> None:
        nodes = [
            {"id": "s1", "type": "struct", "data": {"name": "inode", "path": "include/linux/fs.h"}},
            {"id": "y1", "type": "symbol", "data": {"name": "ext2_fill_super", "kind": "func"}},
            {"id": "m1", "type": "mail", "data": {"mid": "abc@x", "subject": "ext2: mark as deprecated"}},
            {"id": "c1", "type": "commit", "data": {"commitHash": "abcdef123456"}},
            {"id": "src", "type": "source", "data": {"path": "fs/ext2/super.c", "mode": "range", "start": 10, "end": 20}},
            {"id": "k1", "type": "kconfig", "data": {"symbol": "EXT2_FS"}},
            {"id": "n1", "type": "note", "customTitle": "Hello", "title": "Hello", "data": {"text": "hi"}},
            {"id": "d1", "type": "diff", "data": {"commitHash": "abcdef123456"}},
            {"id": "h1", "type": "history", "data": {"path": "fs/ext2/super.c"}},
            {"id": "kp", "type": "kapi", "data": {}},
            {"id": "dc", "type": "doc", "data": {"path": "Documentation/filesystems/ext2.rst"}},
            {"id": "mt", "type": "maintainer", "data": {"query": "EXT2"}},
            {"id": "cv", "type": "cve", "data": {"cveId": "CVE-2024-1"}},
            {"id": "af", "type": "note", "autoFit": True, "scale": 1.5, "w": 300, "h": 200, "data": {"text": "x"}},
            {"id": "big", "type": "struct", "autoFit": True, "baseW": 2000, "baseH": 1500, "w": 2000, "h": 1500,
             "data": {"name": "task_struct"}},
            {"id": "g1", "type": "group", "title": "G"},
        ]
        edges = [
            {"id": "e1", "from": "s1", "to": "y1"},
            {"id": "e2", "from": "y1", "to": "m1", "label": "x", "style": "dashed"},
            {"id": "e3", "from": "m1", "to": "c1", "arrow": "both", "curve": "straight", "fromSide": "left"},
        ]
        args = {"nodes": nodes, "edges": edges, "hydrate": False}
        full = self.assertToolOk(self.call("preview_nodemap_canvas", {**args, "include_canvas": True, "verbose": True}, toolset="nodemap"))["canvas"]
        compact = self.assertToolOk(self.call("preview_nodemap_canvas", {**args, "include_canvas": True}, toolset="nodemap"))["canvas"]
        self.assertNotIn("settings", compact)
        no_layout = self.assertToolOk(self.call("preview_nodemap_canvas", {**args, "auto_layout": "none", "include_canvas": True}, toolset="nodemap"))["canvas"]
        self.assertNotIn("viewport", no_layout)
        full_b = len(json.dumps(full, separators=(",", ":")))
        compact_b = len(json.dumps(compact, separators=(",", ":")))
        self.assertLess(compact_b, full_b * 0.45)
        by_id = {n["id"]: n for n in compact["nodes"]}
        self.assertEqual(by_id["n1"]["customTitle"], "Hello")  # the rename lock stays
        self.assertNotIn("scale", by_id["s1"])
        self.assertNotIn("baseW", by_id["s1"])
        self.assertEqual(by_id["af"]["scale"], 1.5)  # an autoFit node keeps its base size
        self.assertIn("baseW", by_id["af"])
        self.assertEqual({k for k in compact["edges"][0]}, {"id", "from", "to"})
        self.assertEqual(compact["edges"][2]["fromSide"], "left")

        # JSON export in the same call: minified and compacted, still the importable document
        exp = self.assertToolOk(self.call("preview_nodemap_canvas", {**args, "export_format": "json"}, toolset="nodemap"))
        self.assertNotIn("canvas", exp)
        self.assertEqual(json.loads(exp["export"]), compact)
        both = self.assertToolOk(self.call("preview_nodemap_canvas", {**args, "export_format": "mermaid", "include_canvas": True}, toolset="nodemap"))
        self.assertIn("canvas", both)
        self.assertTrue(both["export"].startswith(("flowchart", "graph")))

        # Round trip through the webapp importer itself: identical normalized canvases
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        model = Path(__file__).resolve().parent.parent / "webapp/frontend/js/views/nodemap/canvas_model.js"
        script = (
            "const fs = await import('node:fs'); const assert = (await import('node:assert/strict')).default;"
            f"const {{ normalizeCanvas }} = await import({json.dumps(model.as_uri())});"
            "const { full, compact } = JSON.parse(fs.readFileSync(0, 'utf8'));"
            "const a = normalizeCanvas(full), b = normalizeCanvas(compact);"
            "assert.ok(a && b); assert.deepEqual(b, a); console.log('ok', a.nodes.length);"
        )
        proc = subprocess.run([node_bin, "--input-type=module", "-e", script], input=json.dumps({"full": full, "compact": compact}),
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertIn(f"ok {len(nodes)}", proc.stdout)

    def test_nodemap_hydration_maintainer_commit_source_mail_fast_paths(self) -> None:
        from webapp.backend.services import nodemap_canvas_service as ncs

        with (
            patch.object(ncs._maintainer_service, "resolve_subsystems_for_file", return_value=[{"sec_id": 77, "name": "VFS"}]) as m_sub,
            patch.object(ncs._maintainer_service, "get_overview", return_value={"sections": [{"sec_id": 88, "name": "EXT2 FILESYSTEM"}]}),
            patch.object(ncs._git_service, "get_commit_subject", return_value="vfs: close fd safely") as m_subj,
            patch.object(ncs._git_service, "get_commit_detail", side_effect=AssertionError("should not call get_commit_detail")),
            patch.object(ncs.nodemap_service, "get_source", side_effect=AssertionError("should not read range source")),
            patch("webapp.backend.services.mailing_list_service.mailing_list_service.resolve_tid", return_value=99) as m_tid,
            patch.object(ncs._symbol_service, "get_symbol_detail", side_effect=AssertionError("should skip already-resolved symbol")),
        ):
            res = self.assertToolOk(
                self.call(
                    "preview_nodemap_canvas",
                    {
                        "nodes": [
                            {"id": "mt1", "type": "maintainer", "data": {"path": "fs/open.c"}},
                            {"id": "mt2", "type": "maintainer", "data": {"query": "EXT2"}},
                            {"id": "c1", "type": "commit", "data": {"commitHash": "abcdef123456"}},
                            {"id": "src1", "type": "source", "data": {"path": "fs/open.c", "mode": "range", "start": 10, "end": 30}},
                            {"id": "m1", "type": "mail", "data": {"mid": "<msg@lore>", "subject": "Already known"}},
                            {"id": "y1", "type": "symbol", "data": {"name": "filp_close", "kind": "func", "astId": 123}},
                        ],
                        "include_canvas": True,
                        "verbose": True,
                    },
                    toolset="nodemap",
                )
            )
            m_sub.assert_called_once()
            m_subj.assert_called_once_with("abcdef123456")
            m_tid.assert_called_once_with("msg@lore")

        by_id = {n["id"]: n for n in res["canvas"]["nodes"]}
        self.assertEqual(by_id["mt1"]["data"]["secId"], 77)
        self.assertEqual(by_id["mt1"]["data"]["title"], "VFS")
        self.assertEqual(by_id["mt1"]["title"], "VFS")
        self.assertEqual(by_id["mt2"]["data"]["secId"], 88)
        self.assertEqual(by_id["mt2"]["title"], "EXT2 FILESYSTEM")
        self.assertEqual(by_id["c1"]["data"]["subject"], "vfs: close fd safely")
        self.assertEqual(by_id["m1"]["data"]["tid"], 99)

    def test_mcp_http_with_oauth_access_token_and_scope_visibility(self) -> None:
        from api.oauth import oauth_manager

        with tempfile.TemporaryDirectory() as tmp:
            oauth_dir = Path(tmp) / "oauth-data"
            with patch.dict(
                os.environ,
                {
                    "API_OAUTH_ENABLED": "1",
                    "API_OAUTH_ISSUER": "https://kernelinfo.org",
                    "API_OAUTH_DATA_DIR": str(oauth_dir),
                    "API_ALLOW_WRITES": "1",
                    "API_KEYS": json.dumps(
                        {
                            "ro_user": {"key": "ro-secret-key", "scopes": ["read"]},
                            "rw_user": {"key": "rw-secret-key", "scopes": ["read", "nodemap:write"]},
                        }
                    ),
                },
            ):
                core_config.reset_config()
                core_config.init_config(self.cfg_path)

                ro_token, _ = oauth_manager.issue_access_token(
                    issuer="https://kernelinfo.org",
                    sub="ro_user",
                    aud="https://kernelinfo.org/api/mcp",
                    client_id="claude-web",
                    scopes=["read"],
                    ttl=3600,
                )
                rw_token, _ = oauth_manager.issue_access_token(
                    issuer="https://kernelinfo.org",
                    sub="rw_user",
                    aud="https://kernelinfo.org/api/mcp",
                    client_id="claude-web",
                    scopes=["read", "nodemap:write"],
                    ttl=3600,
                )

                # No tool requires a write scope: both tokens see the identical read-only tool set (default `core`, `all` includes nodemap)
                def names_for(token: str, msg_id: int, *, toolset: str | None = None) -> set[str]:
                    path = f"{mcp.MCP_PATH}?toolset={toolset}" if toolset else mcp.MCP_PATH
                    r = self.client.post(
                        path,
                        json={"jsonrpc": "2.0", "id": msg_id, "method": "tools/list"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    self.assertEqual(r.status_code, 200)
                    return {t["name"] for t in r.json()["result"]["tools"]}

                ro_names, rw_names = names_for(ro_token, 1), names_for(rw_token, 3)
                self.assertEqual(ro_names, rw_names)
                self.assertIn("get_capabilities", ro_names)
                self.assertNotIn("preview_nodemap_canvas", ro_names)
                all_ro = names_for(ro_token, 11, toolset="all")
                all_rw = names_for(rw_token, 12, toolset="all")
                self.assertEqual(all_ro, all_rw)
                self.assertIn("preview_nodemap_canvas", all_ro)
                self.assertIn("inspect_nodemap_hierarchy", all_ro)
                self.assertNotIn("create_nodemap_canvas", all_rw)

                # OAuth discovery and bearer token work identically on /api/mcp/core and /api/mcp/nodemap
                for suffix, expected_in, expected_out in (
                    ("/api/mcp/core", "get_capabilities", "preview_nodemap_canvas"),
                    ("/api/mcp/nodemap", "preview_nodemap_canvas", "get_capabilities"),
                ):
                    prm = self.client.get(f"/.well-known/oauth-protected-resource{suffix}")
                    self.assertEqual(prm.status_code, 200)
                    self.assertEqual(prm.json()["resource"], f"https://kernelinfo.org{suffix}")
                    unauth = self.client.post(suffix, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
                    self.assertEqual(unauth.status_code, 401)
                    self.assertIn(f"/.well-known/oauth-protected-resource{suffix}", unauth.headers["www-authenticate"])
                    scoped_tok, _ = oauth_manager.issue_access_token(
                        issuer="https://kernelinfo.org",
                        sub="ro_user",
                        aud=f"https://kernelinfo.org{suffix}",
                        client_id="claude-web",
                        scopes=["read"],
                        ttl=3600,
                    )
                    r_ts = self.client.post(
                        suffix,
                        json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
                        headers={"Authorization": f"Bearer {scoped_tok}"},
                    )
                    self.assertEqual(r_ts.status_code, 200)
                    ts_names = {t["name"] for t in r_ts.json()["result"]["tools"]}
                    self.assertIn(expected_in, ts_names)
                    self.assertNotIn(expected_out, ts_names)

                for token, msg_id in ((ro_token, 2), (rw_token, 4)):
                    r_call = self.client.post(
                        mcp.MCP_PATH,
                        json={
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "method": "tools/call",
                            "params": {"name": "create_nodemap_canvas", "arguments": {"name": "Blocked"}},
                        },
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    self.assertEqual(r_call.status_code, 200)
                    self.assertEqual(r_call.json()["error"]["code"], mcp.INVALID_PARAMS)
            core_config.reset_config()
            core_config.init_config(self.cfg_path)

    def test_get_merge_window_mcp_parity_and_validation(self) -> None:
        from webapp.backend.services import insights_service as ins_svc, release_service as rs_svc

        g = lambda *a: _rest_tests._git(self.linux_dir, *a)
        g("checkout", "-q", "-b", "rc1-feat")
        (self.linux_dir / "kernel/foo.c").write_text("int foo_rc1 = 1;\n", encoding="utf-8")
        g("add", "kernel/foo.c")
        g("commit", "-q", "-m", "rc1 feat")
        g("checkout", "-q", "master")
        g("merge", "-q", "--no-ff", "-m", "Merge tag 'foo-rc1'\n\nPull foo from Alice Dev:\n  rc1\n", "rc1-feat")
        g("tag", "v3.1-rc1")

        g("checkout", "-q", "-b", "rc2-feat")
        (self.linux_dir / "kernel/foo.c").write_text("int foo_rc2 = 2;\n", encoding="utf-8")
        g("add", "kernel/foo.c")
        g("commit", "-q", "-m", "rc2 feat")
        g("checkout", "-q", "master")
        g("merge", "-q", "--no-ff", "-m", "Merge tag 'foo-rc2'\n\nPull foo2 from Alice Dev:\n  rc2\n", "rc2-feat")
        g("tag", "v3.1-rc2")
        g("tag", "v3.0.1", "v3.0")
        rs_svc.clear_caches()
        self.addCleanup(rs_svc.clear_caches)

        with patch.object(ins_svc, "_job", lambda name, fn, ck, wait: {"state": "done", "result": fn(lambda *a, **k: None)}):
            rest_r = self.client.get("/api/v1/insights/merge-window?version=v3.1-rc1", headers=self.auth)
            self.assertEqual(rest_r.status_code, 200, rest_r.text)
            rest_body = rest_r.json()
            mcp_res = self.assertToolOk(self.call("get_release_insights", {"kind": "merge_window", "version": "v3.1-rc1", "limit": 100}))
            self.assertEqual(mcp_res, rest_body)
            self.assertTrue(mcp_res["in_progress"])
            self.assertEqual(mcp_res["cycle_target"], "v3.1")
            self.assertEqual(mcp_res["start_tag"], "v3.0")
            self.assertEqual(mcp_res["end_tag"], "v3.1-rc2")
            self.assertEqual(mcp_res["latest_rc"], "v3.1-rc2")
            self.assertEqual([p["ref"] for p in mcp_res["pulls"]], ["foo-rc2", "foo-rc1"])

            # Stable tag rejected with 400
            err_stable = self.assertToolError(self.call("get_release_insights", {"kind": "merge_window", "version": "v3.0.1"}), 400)
            self.assertIn("unreleased cycle", err_stable["detail"])

            # Tagging final v3.1 turns v3.1-rc1 into a historical -rc (rejected with 400)
            g("tag", "v3.1", "v3.1-rc2")
            rs_svc.clear_caches()
            err_hist = self.assertToolError(self.call("get_release_insights", {"kind": "merge_window", "version": "v3.1-rc1"}), 400)
            self.assertIn("unreleased cycle", err_hist["detail"])
            ok_final = self.assertToolOk(self.call("get_release_insights", {"kind": "merge_window", "version": "v3.1"}))
            self.assertFalse(ok_final["in_progress"])
            self.assertEqual(ok_final["release"], "v3.1")
            self.assertEqual(ok_final["end_tag"], "v3.1")

    def test_get_release_stats_mcp_parity_and_metrics(self) -> None:
        from webapp.backend.services import insights_service as ins_svc, release_service as rs_svc

        g = lambda *a: _rest_tests._git(self.linux_dir, *a)
        (self.linux_dir / "arch/x86").mkdir(parents=True, exist_ok=True)
        (self.linux_dir / "arch/x86/Kconfig").write_text("config MCP_FOO\n\tbool \"MCP foo\"\n", encoding="utf-8")
        g("add", "arch/x86/Kconfig")
        g("commit", "-q", "--author", "Alice Dev <alice@redhat.com>", "-m", "add mcp kconfig")
        g("tag", "v3.1")
        rs_svc.clear_caches()
        self.addCleanup(rs_svc.clear_caches)

        tools = {t["name"]: t["inputSchema"] for t in self.rpc("tools/list", {}).json()["result"]["tools"]}
        rs_schema = tools["get_release_insights"]["properties"]
        self.assertEqual(rs_schema["metric"]["enum"], ["commits", "lines_changed", "lines_added", "lines_removed", "kconfig_added"])
        self.assertEqual(rs_schema["compute_on_the_fly"]["type"], "boolean")
        self.assertEqual(rs_schema["verbose"]["type"], "boolean")

        with patch.object(ins_svc, "_job", lambda name, fn, ck, wait: {"state": "done", "result": fn(lambda *a, **k: None)}):
            for m in ("commits", "lines_changed", "lines_added", "lines_removed", "kconfig_added"):
                rest_r = self.client.get(
                    f"/api/v1/insights/release-stats?version=v3.1&metric={m}&compute_on_the_fly=true",
                    headers=self.auth,
                )
                self.assertEqual(rest_r.status_code, 200, rest_r.text)
                rest_body = rest_r.json()
                mcp_verbose = self.assertToolOk(
                    self.call("get_release_insights", {"kind": "stats", "version": "v3.1", "metric": m, "compute_on_the_fly": True, "verbose": True})
                )
                self.assertEqual(mcp_verbose, rest_body)

                mcp_compact = self.assertToolOk(
                    self.call("get_release_insights", {"kind": "stats", "version": "v3.1", "metric": m, "compute_on_the_fly": True})
                )
                self.assertEqual(mcp_compact["metric"], m)
                self.assertTrue(mcp_compact["compute_on_the_fly"])
                self.assertEqual(mcp_compact["top"]["authors"], rest_body["top"]["authors"])
                self.assertEqual(mcp_compact["employers"], rest_body["employers"])
                self.assertEqual(set(mcp_compact["available_metrics"][0].keys()), {"key", "label"})

        self.assertToolError(self.call("get_release_insights", {"kind": "stats", "version": "v3.1", "metric": "invalid"}), 422)

    def test_toolset_endpoints_query_param_and_enforcement(self) -> None:
        default_r = self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=self.auth)
        all_r = self.client.post(f"{mcp.MCP_PATH}?toolset=all", json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"}, headers=self.auth)
        core_r = self.client.post(mcp.MCP_CORE_PATH, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=self.auth)
        nm_r = self.client.post(mcp.MCP_NODEMAP_PATH, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=self.auth)
        self.assertEqual((default_r.status_code, all_r.status_code, core_r.status_code, nm_r.status_code), (200, 200, 200, 200))

        default_names = {t["name"] for t in default_r.json()["result"]["tools"]}
        all_names = {t["name"] for t in all_r.json()["result"]["tools"]}
        core_names = {t["name"] for t in core_r.json()["result"]["tools"]}
        nm_names = {t["name"] for t in nm_r.json()["result"]["tools"]}

        # Default /api/mcp resolves to `core`
        self.assertEqual(default_names, core_names)
        self.assertEqual(len(all_names), 42)
        self.assertEqual(len(core_names), 38)
        self.assertEqual(len(nm_names), 6)

        # Shared toolset management + invoke bridge are available in both core and nodemap; all other tools are disjoint
        self.assertEqual(core_names & nm_names, {"manage_toolset", "invoke_tool"})
        self.assertEqual(core_names | nm_names, all_names)
        self.assertEqual(
            nm_names,
            {
                "manage_toolset",
                "invoke_tool",
                "get_nodemap_struct",
                "get_nodemap_canvas",
                "preview_nodemap_canvas",
                "inspect_nodemap_hierarchy",
            },
        )
        self.assertNotIn("get_nodemap_source", all_names)
        for essential in ("get_capabilities", "get_mail", "get_commit", "get_file_slice", "grep_code", "search_mail", "search_symbols"):
            self.assertIn(essential, core_names)
        self.assertNotIn("preview_nodemap_canvas", core_names)

        # ?toolset= query parameter and X-KI-Toolset header parity on /api/mcp
        for ts, expected in (("all", all_names), ("core", core_names), ("nodemap", nm_names)):
            r = self.client.post(
                f"{mcp.MCP_PATH}?toolset={ts}",
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
                headers=self.auth,
            )
            self.assertEqual(r.status_code, 200, ts)
            self.assertEqual({t["name"] for t in r.json()["result"]["tools"]}, expected)
            rh = self.client.post(
                mcp.MCP_PATH,
                json={"jsonrpc": "2.0", "id": 14, "method": "tools/list"},
                headers={**self.auth, "X-KI-Toolset": ts},
            )
            self.assertEqual(rh.status_code, 200, ts)
            self.assertEqual({t["name"] for t in rh.json()["result"]["tools"]}, expected)

        # Config override `api.mcp_toolset = "all"` changes default when query/header omitted
        cfg = core_config.get_config()
        orig_ts = cfg.get("api", {}).get("mcp_toolset")
        try:
            cfg.setdefault("api", {})["mcp_toolset"] = "all"
            r_cfg_all = self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 15, "method": "tools/list"}, headers=self.auth)
            self.assertEqual({t["name"] for t in r_cfg_all.json()["result"]["tools"]}, all_names)
            caps_all = self.assertToolOk(self.call("get_capabilities"))
            self.assertEqual(caps_all["mcp"]["toolset"], "all")
        finally:
            if orig_ts is None:
                cfg.get("api", {}).pop("mcp_toolset", None)
            else:
                cfg["api"]["mcp_toolset"] = orig_ts

        # Unknown or conflicting toolset returns HTTP 400
        bad_ts = self.client.post(
            f"{mcp.MCP_PATH}?toolset=unknown",
            json={"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
            headers=self.auth,
        )
        self.assertEqual(bad_ts.status_code, 400)
        self.assertEqual(bad_ts.json()["error"]["code"], mcp.INVALID_REQUEST)
        conflict = self.client.post(
            f"{mcp.MCP_CORE_PATH}?toolset=nodemap",
            json={"jsonrpc": "2.0", "id": 6, "method": "tools/list"},
            headers=self.auth,
        )
        self.assertEqual(conflict.status_code, 400)

        # Toolset boundary enforcement on tools/call
        blocked_nm = self.client.post(
            mcp.MCP_CORE_PATH,
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "preview_nodemap_canvas", "arguments": {}}},
            headers=self.auth,
        )
        self.assertEqual(blocked_nm.status_code, 200)
        self.assertEqual(blocked_nm.json()["error"]["code"], mcp.INVALID_PARAMS)
        self.assertIn("core", blocked_nm.json()["error"]["message"])

        blocked_core = self.client.post(
            mcp.MCP_NODEMAP_PATH,
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "get_tree", "arguments": {}}},
            headers=self.auth,
        )
        self.assertEqual(blocked_core.status_code, 200)
        self.assertEqual(blocked_core.json()["error"]["code"], mcp.INVALID_PARAMS)
        self.assertIn("nodemap", blocked_core.json()["error"]["message"])

        # Allowed call on /api/mcp/nodemap works standalone
        ok_nm = self.client.post(
            mcp.MCP_NODEMAP_PATH,
            json={"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "get_nodemap_struct", "arguments": {"name": "foo", "path": "include/linux/foo.h"}}},
            headers=self.auth,
        )
        self.assertEqual(ok_nm.status_code, 200)
        self.assertFalse(ok_nm.json()["result"]["isError"])

        # Security parity: auth required, no CORS, excluded from OpenAPI
        openapi_paths = self.client.get("/api/openapi.json", headers=self.auth).json()["paths"]
        for path in (mcp.MCP_CORE_PATH, mcp.MCP_NODEMAP_PATH):
            self.assertNotIn(path, openapi_paths)
            self.assertEqual(self.client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code, 401)
            r_org = self.client.post(
                path,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={**self.auth, "Origin": "https://evil.example"},
            )
            self.assertEqual(r_org.status_code, 200)
            self.assertNotIn("access-control-allow-origin", {k.lower() for k in r_org.headers})

    def test_consolidated_tool_dispatch_modes(self) -> None:
        # 1. list_refs: versions, branches, branch_tags, repos, status
        self.assertIn("versions", self.assertToolOk(self.call("list_refs", {"kind": "versions"})))
        self.assertIn("branches", self.assertToolOk(self.call("list_refs", {"kind": "branches"})))
        self.assertIn("tags", self.assertToolOk(self.call("list_refs", {"kind": "branch_tags", "branch": "master"})))
        self.assertIn("repositories", self.assertToolOk(self.call("list_refs", {"kind": "repos"})))
        self.assertIn("repo", self.assertToolOk(self.call("list_refs", {"kind": "status"})))

        # 2. get_symbol_definition: include=["hover", "scope", "ast"] + context_lines + direct ast_id
        with patch.object(
            v1_router._symbol_service,
            "get_symbol_detail",
            return_value={"definition": {"ast_id": 7, "file_path": "kernel/foo.c", "line_s": 2, "line_e": 3}},
        ), patch.object(
            v1_router.hover_service, "hover", return_value={"signature": "int foo_helper(void)"}
        ), patch.object(
            v1_router._symbol_service, "get_ast_tree", return_value={"ast_id": 7, "children": []}
        ), patch(
            "webapp.backend.services.scope_service.scope_service.resolve", return_value={"kind": "local", "name": "x"}
        ):
            sym = self.assertToolOk(
                self.call(
                    "get_symbol_definition",
                    {
                        "name": "foo_helper",
                        "from_file": "kernel/foo.c",
                        "line": 2,
                        "include": ["hover", "scope", "ast"],
                        "context_lines": 1,
                    },
                )
            )
            self.assertEqual(sym["hover"]["signature"], "int foo_helper(void)")
            self.assertEqual(sym["scope"]["kind"], "local")
            self.assertEqual(sym["ast"]["ast_id"], 7)
            self.assertIn("source_context", sym)
            self.assertIn("foo_helper", sym["source_context"]["content"])
            # Direct ast_id lookup without name
            ast_only = self.assertToolOk(self.call("get_symbol_definition", {"ast_id": 7, "depth": 2}))
            self.assertEqual(ast_only["ast_id"], 7)

        # 3. inspect_struct: layout, compare, history
        with patch.object(v1_router._pahole_service, "get_struct_layout", return_value={"struct": "foo", "total_size": 8}), patch(
            "webapp.backend.services.pahole_compare.compare", return_value={"struct": "foo", "delta": 4}
        ), patch(
            "webapp.backend.services.pahole_compare.history_state",
            return_value={"state": "done", "result": {"struct": "foo", "releases": []}},
        ):
            self.assertEqual(self.assertToolOk(self.call("inspect_struct", {"name": "foo", "mode": "layout"}))["total_size"], 8)
            self.assertEqual(
                self.assertToolOk(self.call("inspect_struct", {"name": "foo", "mode": "compare", "version_a": "v3.0", "version_b": "master"}))["delta"],
                4,
            )
            self.assertEqual(self.assertToolOk(self.call("inspect_struct", {"name": "foo", "mode": "history"}))["struct"], "foo")
            self.assertToolError(self.call("inspect_struct", {"name": "foo", "mode": "compare"}), 400)

        # 4. get_commit: include=["diff", "relations", "released"] in one call
        with patch.object(v1_router._git_service, "get_commit_detail", return_value={"hash": "abc1234", "subject": "init"}), patch.object(
            v1_router._git_service, "get_commit_diff", return_value={"commit_hash": "abc1234", "files": [{"path": "kernel/foo.c"}]}
        ), patch.object(
            v1_router, "_relations_one", return_value={"commit": "abc1234", "fixes": []}
        ), patch.object(
            v1_router._git_service, "get_commit_linked_emails", return_value=[]
        ), patch.object(
            v1_router, "_released_one", return_value={"first_tag": "v3.0"}
        ):
            cm = self.assertToolOk(self.call("get_commit", {"commit_hash": "abc1234", "include": ["diff", "relations", "released"]}))
            self.assertEqual(cm["hash"], "abc1234")
            self.assertEqual(cm["diff"]["files"][0]["path"], "kernel/foo.c")
            self.assertEqual(cm["relations"]["commit"], "abc1234")
            self.assertEqual(cm["released"]["first_tag"], "v3.0")

        # 5. get_file_history: file, lines, symbol
        with patch.object(v1_router._git_service, "get_file_history", return_value={"commits": [{"hash": "c1"}]}), patch(
            "webapp.backend.services.history_service.history_service.get_change_commits",
            return_value={"commits": [{"hash": "c2"}]},
        ), patch(
            "webapp.backend.services.history_service.history_service.get_symbol_history",
            return_value={"symbol": "foo_helper", "releases": []},
        ):
            self.assertEqual(self.assertToolOk(self.call("get_file_history", {"path": "kernel/foo.c"}))["commits"][0]["hash"], "c1")
            self.assertEqual(self.assertToolOk(self.call("get_file_history", {"path": "kernel/foo.c", "line_s": 1, "line_e": 3}))["commits"][0]["hash"], "c2")
            self.assertEqual(self.assertToolOk(self.call("get_file_history", {"path": "kernel/foo.c", "name": "foo_helper"}))["symbol"], "foo_helper")

        # 6. compare_revisions: tree, file, blobs, kconfig, kapi, man
        with patch.object(v1_router._diff_service, "get_versions_diff", return_value={"files": [{"path": "kernel/foo.c"}]}), patch.object(
            v1_router._diff_service, "get_file_diff", return_value={"path": "kernel/foo.c", "hunks": []}
        ), patch.object(
            v1_router._diff_service, "get_blob_diff", return_value={"hunks": [{"old": 1}]}
        ), patch.object(
            v1_router._diff_service, "get_kconfig_diff", return_value={"added": ["FOO"]}
        ), patch(
            "webapp.backend.services.kapi_diff_service.diff", return_value={"state": "done", "result": {"syscalls": []}}
        ), patch.object(
            v1_router.man_service, "diff", return_value={"entries": [{"name": "read", "path": "man2/read.2"}]}
        ):
            self.assertEqual(self.assertToolOk(self.call("compare_revisions", {"version_a": "v3.0", "version_b": "master"}))["changes"][0]["path"], "kernel/foo.c")
            self.assertEqual(self.assertToolOk(self.call("compare_revisions", {"version_a": "v3.0", "version_b": "master", "kind": "file", "path": "kernel/foo.c"}))["path"], "kernel/foo.c")
            self.assertEqual(self.assertToolOk(self.call("compare_revisions", {"version_a": "v3.0", "version_b": "master", "kind": "blobs", "path_a": "kernel/foo.c", "path_b": "include/linux/foo.h"}))["hunks"][0]["old"], 1)
            self.assertEqual(self.assertToolOk(self.call("compare_revisions", {"version_a": "v3.0", "version_b": "master", "kind": "kconfig"}))["added"], ["FOO"])
            self.assertIn("syscalls", self.assertToolOk(self.call("compare_revisions", {"version_a": "v3.0", "version_b": "master", "kind": "kapi"})))
            self.assertEqual(self.assertToolOk(self.call("compare_revisions", {"version_a": "v3.0", "version_b": "master", "kind": "man"}))["entries"][0]["name"], "read")

        # 7. query_kapi: all 7 catalogs
        with patch("webapp.backend.services.kapi_service.summary", return_value={"counts": {"syscalls": 1}}), patch(
            "webapp.backend.services.kapi_service.syscalls", return_value={"state": "done", "result": {"syscalls": [{"name": "read"}]}}
        ), patch(
            "webapp.backend.services.kapi_service.exports", return_value={"state": "done", "result": {"exports": [{"symbol": "foo"}]}}
        ), patch(
            "webapp.backend.services.kapi_service.params", return_value={"state": "done", "result": {"params": [{"name": "quiet"}]}}
        ), patch(
            "webapp.backend.services.kapi_service.tracepoints", return_value={"state": "done", "result": {"tracepoints": [{"name": "sched_switch"}]}}
        ), patch(
            "webapp.backend.services.kapi_service.modules", return_value={"state": "done", "result": {"modules": [{"modname": "ext4"}]}}
        ), patch(
            "webapp.backend.services.device_index_service.index_state",
            return_value={"state": "done", "result": {"entries": [{"bus": "pci", "table": "t", "path": "p", "line": 1, "text": "x"}]}},
        ), patch("webapp.backend.services.device_index_service.fmt_id", return_value="pci:v00001234"):
            for cat, key in (
                ("summary", "counts"),
                ("syscalls", "syscalls"),
                ("exports", "exports"),
                ("params", "params"),
                ("tracepoints", "tracepoints"),
                ("modules", "modules"),
                ("devices", "entries"),
            ):
                res = self.assertToolOk(self.call("query_kapi", {"catalog": cat}))
                self.assertIn(key, res, cat)

        # 8. get_mail: message, thread, merged
        with patch("webapp.backend.services.mailing_list_service.mailing_list_service.get_message", return_value={"available": True, "subject": "hi"}), patch(
            "webapp.backend.services.mailing_list_service.mailing_list_service.get_thread", return_value={"available": True, "messages": [{"mid": "m1"}]}
        ), patch("api.routers.mail.merged_commits", return_value={"commits": [{"hash": "c9"}]}):
            self.assertEqual(self.assertToolOk(self.call("get_mail", {"mode": "message", "mid": "m1"}))["subject"], "hi")
            self.assertEqual(self.assertToolOk(self.call("get_mail", {"mode": "thread", "tid": 1}))["messages"][0]["mid"], "m1")
            self.assertEqual(self.assertToolOk(self.call("get_mail", {"mode": "merged", "mid": "m1"}))["commits"][0]["hash"], "c9")

        # 9. query_cves: catalog, record, report
        with patch.object(v1_router.cve_service, "catalog", return_value={"total": 1, "cves": [{"cve_id": "CVE-2024-0001"}]}), patch.object(
            v1_router.cve_service, "record", return_value={"cve_id": "CVE-2024-0001", "state": "fixed"}
        ), patch.object(
            v1_router.cve_service, "report", return_value={"state": "done", "result": {"cves": [{"cve_id": "CVE-2024-0001", "state": "affected"}]}}
        ):
            self.assertEqual(self.assertToolOk(self.call("query_cves", {"mode": "catalog"}))["cves"][0]["cve_id"], "CVE-2024-0001")
            self.assertEqual(self.assertToolOk(self.call("query_cves", {"mode": "record", "cve_id": "CVE-2024-0001"}))["state"], "fixed")
            self.assertEqual(self.assertToolOk(self.call("query_cves", {"mode": "report"}))["cves"][0]["cve_id"], "CVE-2024-0001")

        # 9b. query_cves unaffected status & include_unaffected flag across record, catalog, and report
        with patch.object(
            v1_router.cve_service,
            "record",
            side_effect=lambda cid, rel="": {"id": cid, "status": "unaffected" if rel == "v3.0" else "unfixed"},
        ), patch.object(
            v1_router.cve_service,
            "catalog",
            side_effect=lambda q="", kind="", version="", year=None, include_unaffected=False, offset=0, limit=50000: {
                "total": 2 if include_unaffected else 1,
                "counts": {"unaffected": 1},
                "cves": (
                    [{"id": "CVE-2024-0001", "status": "unfixed"}, {"id": "CVE-2024-0002", "status": "unaffected"}]
                    if include_unaffected
                    else [{"id": "CVE-2024-0001", "status": "unfixed"}]
                ),
            },
        ), patch.object(
            v1_router.cve_service,
            "report",
            side_effect=lambda ver, wait=0.0, include_unaffected=False: {
                "state": "done",
                "result": {
                    "release": ver,
                    "counts": {"affected": 1, "possibly": 0, "fixed": 0, "unfixed": 1, "unaffected": 1, "fixed_here": 0},
                    "cves": (
                        [{"id": "CVE-2024-0001", "state": "affected"}, {"id": "CVE-2024-0002", "state": "unaffected"}]
                        if include_unaffected
                        else [{"id": "CVE-2024-0001", "state": "affected"}]
                    ),
                },
            },
        ):
            rec_out = self.assertToolOk(self.call("query_cves", {"mode": "record", "cve_id": "CVE-2024-0002", "version": "v3.0"}))
            self.assertEqual(rec_out["status"], "unaffected")
            cat_def = self.assertToolOk(self.call("query_cves", {"mode": "catalog", "version": "v3.0"}))
            self.assertEqual([c["id"] for c in cat_def["cves"]], ["CVE-2024-0001"])
            cat_inc = self.assertToolOk(self.call("query_cves", {"mode": "catalog", "version": "v3.0", "include_unaffected": True}))
            self.assertEqual([c["id"] for c in cat_inc["cves"]], ["CVE-2024-0001", "CVE-2024-0002"])
            rep_def = self.assertToolOk(self.call("query_cves", {"mode": "report", "version": "v3.0"}))
            self.assertEqual([c["id"] for c in rep_def["cves"]], ["CVE-2024-0001"])
            rep_inc = self.assertToolOk(self.call("query_cves", {"mode": "report", "version": "v3.0", "include_unaffected": True}))
            self.assertEqual([c["id"] for c in rep_inc["cves"]], ["CVE-2024-0001", "CVE-2024-0002"])

        # 10. Kconfig consolidated modes (eval/solve, kbuild objects/conditions, kconfig_symbol history)
        with patch.object(v1_router._kconfig_service, "autosolve", return_value={"solvable": True, "changes": []}), patch.object(
            v1_router._kconfig_service, "build_conditions", return_value={"conditions": {"kernel/foo.c": "y"}}
        ), patch("webapp.backend.services.history_service.history_service.get_kconfig_history", return_value={"symbol": "FOO", "releases": []}):
            self.assertTrue(self.assertToolOk(self.call("eval_kconfig", {"mode": "solve", "symbol": "FOO", "value": "y"}))["solvable"])
            self.assertEqual(
                self.assertToolOk(self.call("lookup_kbuild_objects", {"mode": "conditions", "path": ["kernel/foo.c"]}))["conditions"]["kernel/foo.c"],
                "y",
            )
            self.assertEqual(self.assertToolOk(self.call("get_kconfig_symbol", {"symbol_name": "FOO", "mode": "history"}))["symbol"], "FOO")

        # 11. lookup_maintainers person modes (profile/developers/credits)
        with patch.object(v1_router._maintainer_service, "get_person_profile", return_value={"name": "Alice"}), patch.object(
            v1_router._maintainer_service, "get_developers", return_value={"developers": [{"name": "Alice"}]}
        ), patch.object(v1_router._maintainer_service, "get_credits", return_value={"entries": [{"name": "Bob"}]}):
            self.assertEqual(self.assertToolOk(self.call("lookup_maintainers", {"mode": "profile", "person_id_or_email": "alice@example.com"}))["name"], "Alice")
            self.assertEqual(self.assertToolOk(self.call("lookup_maintainers", {"mode": "developers"}))["developers"][0]["name"], "Alice")
            self.assertEqual(self.assertToolOk(self.call("lookup_maintainers", {"mode": "credits"}))["entries"][0]["name"], "Bob")

    def test_nodemap_draft_lifecycle_and_roundtrip_ui_state(self) -> None:
        from api.nodemap_drafts import nodemap_draft_store

        nodemap_draft_store.clear()
        self.addCleanup(nodemap_draft_store.clear)

        # 1. Create draft with include_canvas=False -> returns draft_id + webapp_url + mermaid export + counts, no canvas JSON
        step1 = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "name": "Draft Flow",
                    "nodes": [
                        {"id": "a", "type": "note", "data": {"text": "A"}},
                        {"id": "b", "type": "note", "data": {"text": "B"}},
                        {"id": "c", "type": "note", "data": {"text": "C"}},
                    ],
                    "hydrate": False,
                    "include_canvas": False,
                },
                toolset="nodemap",
            )
        )
        draft_id = step1["draft_id"]
        self.assertTrue(draft_id.startswith("draft_"))
        self.assertEqual(step1["export_format"], "mermaid")
        self.assertIn(draft_id, step1["webapp_url"])
        self.assertNotIn("canvas", step1)
        self.assertEqual((step1["node_count"], step1["edge_count"], step1["group_count"]), (3, 0, 0))

        # 2. Incremental ops on draft_id (connect + group + nest) without echoing canvas JSON
        step2 = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "draft_id": draft_id,
                    "ops": [
                        {"op": "connect", "from": "a", "to": "b", "label": "calls"},
                        {"op": "connect", "from": "b", "to": "c"},
                        {"op": "group", "node_ids": ["a", "b"], "name": "AB Sub", "node": {"id": "sub_ab"}},
                        {"op": "nest", "name": "Empty Kid", "node": {"id": "kid"}},
                    ],
                    "hydrate": False,
                    "include_canvas": False,
                },
                toolset="nodemap",
            )
        )
        self.assertEqual(step2["draft_id"], draft_id)
        self.assertNotIn("canvas", step2)
        self.assertEqual(step2["nested_count"], 2)
        self.assertEqual(step2["nested_depth"], 1)
        self.assertEqual([op["op"] for op in step2["nest_ops"]], ["group", "nest"])

        # 3. Inspect hierarchy directly from draft_id
        hier = self.assertToolOk(self.call("inspect_nodemap_hierarchy", {"draft_id": draft_id}, toolset="nodemap"))
        self.assertEqual(hier["source"]["kind"], "draft")
        self.assertEqual(hier["source"]["draft_id"], draft_id)
        self.assertEqual(hier["nested_count"], 2)

        # 4. Export directly from get_nodemap_canvas(draft_id=...) and preview_nodemap_canvas(draft_id=...)
        mmd = self.assertToolOk(self.call("get_nodemap_canvas", {"draft_id": draft_id, "format": "mermaid", "direction": "TB"}, toolset="nodemap"))
        self.assertEqual(mmd["format"], "mermaid")
        self.assertEqual(mmd["draft_id"], draft_id)

        final = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {"draft_id": draft_id, "export_format": "json", "include_canvas": True, "hydrate": False},
                toolset="nodemap",
            )
        )
        self.assertEqual(final["draft_id"], draft_id)
        self.assertIn("canvas", final)
        self.assertEqual(final["export_format"], "json")
        self.assertIn("sub_ab", {n["id"] for n in final["canvas"]["nodes"]})

        # 5. Mutually exclusive draft_id + canvas -> 422; unknown/expired draft_id -> structured 404
        self.assertToolError(
            self.call("preview_nodemap_canvas", {"draft_id": draft_id, "canvas": final["canvas"]}, toolset="nodemap"),
            422,
        )
        self.assertToolError(
            self.call("inspect_nodemap_hierarchy", {"draft_id": draft_id, "canvas": final["canvas"]}, toolset="nodemap"),
            422,
        )
        missing_err = self.assertToolError(self.call("preview_nodemap_canvas", {"draft_id": "draft_missing"}, toolset="nodemap"), 404)
        self.assertEqual(missing_err["detail"]["code"], "draft_not_found")
        missing_hier = self.assertToolError(self.call("inspect_nodemap_hierarchy", {"draft_id": "draft_missing"}, toolset="nodemap"), 404)
        self.assertEqual(missing_hier["detail"]["code"], "draft_not_found")

        # 6. Round-tripped full webapp canvas with UI-state keys (stripped from advertised schema) still validates & hydrates
        webapp_roundtrip = self.assertToolOk(
            self.call(
                "preview_nodemap_canvas",
                {
                    "nodes": [
                        {
                            "id": "s1",
                            "type": "struct",
                            "autoFit": True,
                            "baseW": 320,
                            "baseH": 200,
                            "hideHeader": False,
                            "scale": 1.0,
                            "data": {
                                "name": "foo",
                                "hint": "include/linux/foo.h",
                                "showTypes": True,
                                "showGuards": True,
                                "collapsed": {"a": False},
                                "typeOverrides": {},
                                "collapsedGuards": {},
                                "hiddenItems": {},
                                "fieldLocks": {},
                                "disableKconfigEngine": False,
                            },
                        },
                        {"id": "n2", "type": "note", "data": {"text": "note"}},
                    ],
                    "edges": [
                        {"id": "e1", "from": "s1", "to": "n2", "waypoints": [{"x": 10, "y": 20}], "callSite": {"line": 1}},
                    ],
                },
                toolset="nodemap",
            )
        )
        self.assertEqual(webapp_roundtrip["node_count"], 2)
        self.assertEqual(webapp_roundtrip["edge_count"], 1)

    def test_nodemap_draft_store_ttl_lru_and_thread_safety(self) -> None:
        from api.nodemap_drafts import NodemapDraftStore

        now = [1000.0]
        store = NodemapDraftStore(max_entries=3, ttl_seconds=60.0, clock=lambda: now[0])

        d1 = store.create({"nodes": [{"id": "1"}]}, repo="linux", version="v3.0", name="D1")
        d2 = store.create({"nodes": [{"id": "2"}]}, repo="linux", version="v3.0", name="D2")
        d3 = store.create({"nodes": [{"id": "3"}]}, repo="linux", version="v3.0", name="D3")
        # Touch d1 so d2 becomes the LRU victim
        got1 = store.get(d1.draft_id)
        self.assertIsNotNone(got1)
        # Deep-copy isolation: mutating returned dict does not mutate stored draft
        got1.canvas["nodes"].append({"id": "mutated"})
        self.assertEqual(len(store.get(d1.draft_id).canvas["nodes"]), 1)

        d4 = store.create({"nodes": [{"id": "4"}]}, repo="linux", version="v3.0", name="D4")
        self.assertEqual(store.size(), 3)
        self.assertIsNone(store.get(d2.draft_id))  # LRU evicted
        self.assertIsNotNone(store.get(d1.draft_id))
        self.assertIsNotNone(store.get(d3.draft_id))
        self.assertIsNotNone(store.get(d4.draft_id))

        # TTL expiration
        now[0] += 30.0
        self.assertIsNotNone(store.get(d4.draft_id))  # refreshes d4 updated_at to 1030
        now[0] += 35.0  # 1065: d1/d3 (1000) expired, d4 (1030) still alive
        self.assertIsNone(store.get(d1.draft_id))
        self.assertIsNone(store.get(d3.draft_id))
        self.assertIsNotNone(store.get(d4.draft_id))
        self.assertEqual(store.size(), 1)

        # Multi-threaded concurrent create/get/put safety
        conc = NodemapDraftStore(max_entries=32, ttl_seconds=60.0)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(15):
                    dr = conc.create({"nodes": [{"id": f"{idx}_{step}"}]}, repo="linux", version="v3.0")
                    fetched = conc.get(dr.draft_id)
                    if fetched is not None:
                        conc.put(dr.draft_id, {"nodes": [*fetched.canvas["nodes"], {"id": "x"}]}, repo="linux", version="v3.0")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertLessEqual(conc.size(), 32)

    def test_dynamic_feature_filtering_per_repo_and_mcp_default_limits(self) -> None:
        # 1. Dynamic tools/list filtering on feature-restricted `man-pages` repo (both X-KI-Repo and ?repo=)
        r_hdr = self.client.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**self.auth, "X-KI-Repo": "man-pages"},
        )
        r_qs = self.client.post(
            f"{mcp.MCP_PATH}?repo=man-pages",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=self.auth,
        )
        self.assertEqual((r_hdr.status_code, r_qs.status_code), (200, 200))
        man_names = {t["name"] for t in r_hdr.json()["result"]["tools"]}
        self.assertEqual(man_names, {t["name"] for t in r_qs.json()["result"]["tools"]})
        self.assertLess(len(man_names), len(mcp.TOOLS))
        # Discovery + man + compare + core file/symbol tools remain visible
        for kept in ("get_capabilities", "list_refs", "lookup_man", "compare_revisions", "get_file_slice", "grep_code"):
            self.assertIn(kept, man_names)
        # Disabled kernel-only features are omitted
        for hidden in (
            "search_kconfig",
            "get_kconfig_symbol",
            "eval_kconfig",
            "query_kapi",
            "lookup_maintainers",
            "query_cves",
            "inspect_struct",
            "get_callgraph",
            "preview_nodemap_canvas",
        ):
            self.assertNotIn(hidden, man_names)

        # 2. Lowered MCP-only default limits while REST /api/v1/* defaults stay untouched
        linux_tools = {t["name"]: t["inputSchema"]["properties"] for t in self.rpc("tools/list", {}, toolset="all").json()["result"]["tools"]}
        expected_defaults = {
            "get_file_slice": 100,
            "get_file_outline": 100,
            "get_tree": 50,
            "get_file_imports": 50,
            "get_file_blame": 50,
            "get_symbol_references": 50,
            "grep_code": 50,
            "get_callgraph": 50,
            "query_kapi": 50,
            "get_mail": 50,
            "compare_revisions": 50,
            "list_refs": 50,
            "search_files": 25,
            "search_symbols": 25,
            "query_commits": 25,
            "get_commit": 25,
            "get_file_history": 25,
            "search_kconfig": 25,
            "search_mail": 25,
            "lookup_maintainers": 25,
            "query_cves": 25,
            "get_nodemap_canvas": 25,
        }
        for tname, expected_lim in expected_defaults.items():
            self.assertEqual(linux_tools[tname]["limit"]["default"], expected_lim, tname)

        # Runtime check: MCP default limit vs REST default limit
        mcp_tree = self.assertToolOk(self.call("get_tree", {}))
        rest_tree = self.client.get("/api/v1/tree", headers=self.auth).json()
        self.assertEqual(mcp_tree["limit"], 50)
        self.assertEqual(rest_tree["limit"], 200)

        # Max limit (500) still accepted on MCP
        mcp_tree_max = self.assertToolOk(self.call("get_tree", {"limit": 500}))
        self.assertEqual(mcp_tree_max["limit"], 500)

    def test_timeout_alignment_singleflight_progress_and_routing(self) -> None:
        import time as _time
        from api.config import get_api_server_config
        from db_engine.errors import QueryTimeoutError

        # 1. Default 60-90s aligned timeout configuration & env overrides
        cfg = get_api_server_config()
        self.assertTrue(60 <= cfg["query_timeout_seconds"] <= 90)
        self.assertGreaterEqual(cfg["client_timeout_seconds"], cfg["query_timeout_seconds"])
        with patch.dict(os.environ, {"API_QUERY_TIMEOUT_SECONDS": "65", "API_CLIENT_TIMEOUT_SECONDS": "95"}):
            env_cfg = get_api_server_config()
            self.assertEqual(env_cfg["query_timeout_seconds"], 65)
            self.assertEqual(env_cfg["client_timeout_seconds"], 95)

        caps = self.assertToolOk(self.call("get_capabilities", {}))
        self.assertIn("timeouts", caps["mcp"])
        self.assertEqual(caps["mcp"]["timeouts"]["query_timeout_seconds"], cfg["query_timeout_seconds"])
        self.assertEqual(caps["mcp"]["timeouts"]["client_timeout_seconds"], cfg["client_timeout_seconds"])

        # 2. Structured 504 timeout error when server ceiling is exceeded or QueryTimeoutError raised
        def _slow_tree(*_a, **_kw):
            _time.sleep(0.5)
            return {"version": "v3.0", "entries": []}

        with patch.object(mcp, "_query_timeout_seconds", return_value=0.05), patch.object(
            v1_router._fs_service, "get_tree", side_effect=_slow_tree
        ):
            mcp.clear_singleflight()
            err = self.assertToolError(self.call("get_tree", {"path": "slow_case"}), 504)
            self.assertEqual(err["detail"]["code"], "query_timeout")
            self.assertEqual(err["detail"]["tool"], "get_tree")

        def _db_timeout_tree(*_a, **_kw):
            raise QueryTimeoutError("max_statement_time exceeded")

        with patch.object(v1_router._fs_service, "get_tree", side_effect=_db_timeout_tree):
            mcp.clear_singleflight()
            err_db = self.assertToolError(self.call("get_tree", {"path": "db_timeout_case"}), 504)
            self.assertEqual(err_db["detail"]["code"], "query_timeout")

        # 3. Singleflight coalescing of concurrent identical calls
        mcp.clear_singleflight()
        calls_seen = 0
        started_evt = threading.Event()
        release_evt = threading.Event()

        def _coalesced_tree(*_a, **_kw):
            nonlocal calls_seen
            calls_seen += 1
            started_evt.set()
            release_evt.wait(timeout=5.0)
            return {"version": "v3.0", "entries": [{"name": "a.c"}]}

        results: list[dict[str, Any]] = []
        with patch.object(v1_router._fs_service, "get_tree", side_effect=_coalesced_tree):
            t1 = threading.Thread(target=lambda: results.append(mcp.call_tool("get_tree", {"path": "sf_dir"})))
            t2 = threading.Thread(target=lambda: results.append(mcp.call_tool("get_tree", {"path": "sf_dir"})))
            t1.start()
            self.assertTrue(started_evt.wait(timeout=3.0))
            t2.start()
            _time.sleep(0.08)
            release_evt.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(calls_seen, 1)
        self.assertEqual(len(results), 2)
        self.assertFalse(results[0]["isError"])
        self.assertFalse(results[1]["isError"])
        self.assertEqual(results[0]["structuredContent"], results[1]["structuredContent"])
        self.assertGreaterEqual(mcp.singleflight_stats()["coalesced_total"], 1)

        # 4. Progress notifications over stdio and SSE Streamable HTTP
        def _progress_tree(*_a, **_kw):
            _time.sleep(0.12)
            return {"version": "v3.0", "entries": []}

        with patch.object(mcp, "PROGRESS_INTERVAL_SECONDS", 0.03), patch.object(
            v1_router._fs_service, "get_tree", side_effect=_progress_tree
        ):
            mcp.clear_singleflight()
            out_buf = io.BytesIO()
            req_line = (
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "get_tree", "arguments": {"path": "prog_stdio"}, "_meta": {"progressToken": "tok-1"}},
                })
                + "\n"
            ).encode("utf-8")
            mcp_stdio.serve([req_line], out_buf)
            stdio_frames = [json.loads(ln) for ln in out_buf.getvalue().decode("utf-8").splitlines() if ln]
            prog_frames = [f for f in stdio_frames if f.get("method") == "notifications/progress"]
            resp_frames = [f for f in stdio_frames if f.get("id") == 99]
            self.assertGreaterEqual(len(prog_frames), 1)
            self.assertEqual(prog_frames[0]["params"]["progressToken"], "tok-1")
            self.assertEqual(len(resp_frames), 1)
            self.assertFalse(resp_frames[0]["result"]["isError"])

            mcp.clear_singleflight()
            sse_resp = self.client.post(
                mcp.MCP_PATH,
                json={
                    "jsonrpc": "2.0",
                    "id": 100,
                    "method": "tools/call",
                    "params": {"name": "get_tree", "arguments": {"path": "prog_sse"}, "_meta": {"progressToken": "tok-sse"}},
                },
                headers={**self.auth, "Accept": "text/event-stream"},
            )
            self.assertEqual(sse_resp.status_code, 200)
            self.assertIn("text/event-stream", sse_resp.headers.get("content-type", ""))
            sse_events = [
                json.loads(line[len("data: "):])
                for line in sse_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            self.assertTrue(any(e.get("method") == "notifications/progress" and e["params"]["progressToken"] == "tok-sse" for e in sse_events))
            self.assertTrue(any(e.get("id") == 100 and not e["result"]["isError"] for e in sse_events))

        # 5. Consolidated get_file_slice (line slice + symbol span) and get_nodemap_source removed
        by_sym = self.assertToolOk(self.call("get_file_slice", {"path": "include/linux/foo.h", "symbol": "foo", "context": 1}))
        self.assertEqual(by_sym["symbol"]["name"], "foo")
        self.assertIn("content", by_sym)
        removed_call = self.rpc("tools/call", {"name": "get_nodemap_source", "arguments": {"path": "kernel/foo.c"}}).json()
        self.assertEqual(removed_call["error"]["code"], mcp.INVALID_PARAMS)

        # 6. get_symbol_definition honors context_lines with ast_id without returning raw AST subtree
        with patch.object(
            v1_router._symbol_service,
            "get_definition_by_ast_id",
            return_value={
                "version": "v3.0",
                "ast_id": 7,
                "name": "foo_helper",
                "type_name": "function",
                "file_path": "kernel/foo.c",
                "line": 2,
                "line_s": 2,
                "line_e": 3,
                "definition": {"ast_id": 7, "file": "kernel/foo.c", "line_s": 2, "line_e": 3},
            },
        ), patch.object(v1_router._symbol_service, "get_ast_tree") as ast_spy:
            res_ctx = self.assertToolOk(self.call("get_symbol_definition", {"ast_id": 7, "context_lines": 1}))
            self.assertIn("source_context", res_ctx)
            self.assertNotIn("ast", res_ctx)
            self.assertNotIn("children", res_ctx)
            ast_spy.assert_not_called()

        # 7. Batched get_mail (thread include_body/include_diff + max_bytes, multi-mids message)
        from api.routers import mail as mail_router

        with patch.object(
            mail_router.mailing_list_service,
            "get_thread",
            return_value={
                "available": True,
                "tid": 77,
                "total": 2,
                "messages": [
                    {"num": 1, "message_id": "m1@k.org", "subject": "[PATCH 0/1] cover"},
                    {"num": 2, "message_id": "m2@k.org", "subject": "[PATCH 1/1] fix"},
                ],
            },
        ), patch.object(
            mail_router.mailing_list_service,
            "get_messages_batch",
            return_value={
                "available": True,
                "requested": 2,
                "total": 2,
                "missing": [],
                "messages": [
                    {"available": True, "num": 1, "message_id": "m1@k.org", "body": "Cover " + ("A" * 500), "diff": None},
                    {"available": True, "num": 2, "message_id": "m2@k.org", "body": "Fix body", "diff": "+" * 600},
                ],
            },
        ):
            th = self.assertToolOk(
                self.call(
                    "get_mail",
                    {"mode": "thread", "tid": 77, "include_body": True, "include_diff": True, "max_bytes": 256},
                )
            )
            self.assertEqual(len(th["messages"]), 2)
            self.assertTrue(th["messages"][0].get("body_truncated"))
            self.assertLessEqual(len(th["messages"][0]["body"].encode("utf-8")), 256)
            self.assertTrue(th["messages"][1].get("diff_truncated"))
            self.assertLessEqual(len(th["messages"][1]["diff"].encode("utf-8")), 256)

            batch_msg = self.assertToolOk(self.call("get_mail", {"mode": "message", "mids": ["m1@k.org", "m2@k.org"]}))
            self.assertEqual(batch_msg["mode"], "batch")
            self.assertEqual(batch_msg["total"], 2)

        # 8. lookup_man auto-routes to man-pages when repo is omitted (even when active repo is linux)
        res_man = self.assertToolOk(self.call("lookup_man", {"version": "man-pages-6.10", "name": "read"}))
        self.assertEqual(res_man["repo"], "man-pages")

        # 9. query_commits(include_body=True) & get_commit(include=["merged_commits"])
        with patch.object(
            v1_router,
            "run_commit_query",
            return_value={
                "version": "",
                "has_more": False,
                "commits": [
                    {
                        "commit_hash": "a" * 40,
                        "subject": "Merge tag 'vfs-7.4-rc1.sync_close'",
                        "body": "Merge rationale body.",
                    }
                ],
            },
        ) as qc_mock:
            qc = self.assertToolOk(
                self.call("query_commits", {"q": "vfs-7.4-rc1.sync_close", "include_body": True})
            )
        self.assertTrue(qc_mock.call_args.kwargs.get("include_body"))
        self.assertEqual(qc_mock.call_args.kwargs.get("text"), "vfs-7.4-rc1.sync_close")
        self.assertEqual(qc["commits"][0]["body"], "Merge rationale body.")

        with (
            patch.object(
                v1_router._git_service,
                "get_commit_detail",
                return_value={"commit_hash": "f" * 40, "subject": "Merge tag 'x'", "is_merge": True},
            ),
            patch.object(
                v1_router._git_service,
                "get_merged_commits",
                return_value={
                    "commit_hash": "f" * 40,
                    "is_merge": True,
                    "total": 1,
                    "limit": 25,
                    "offset": 0,
                    "truncated": False,
                    "commits": [{"commit_hash": "1" * 40, "subject": "feat", "is_merge": False, "summary": "rationale"}],
                },
            ),
        ):
            cm_merged = self.assertToolOk(
                self.call("get_commit", {"commit_hash": "f" * 40, "include": ["merged_commits"]})
            )
            self.assertTrue(cm_merged["merged_commits"]["is_merge"])
            self.assertEqual(cm_merged["merged_commits"]["commits"][0]["commit_hash"], "1" * 40)

        # 10. get_mail compact projection preserves pull_request metadata and supports subthread=True
        pr_msg = {
            "available": True,
            "tid": 1143961,
            "sid": 6577450,
            "subject": "[GIT PULL 19/19 for v7.4] vfs sync_close",
            "is_patch": False,
            "is_pull": True,
            "patch_version": 1,
            "body": "Full PR body",
            "commit_message": "Full PR body",
            "pull_request": {"url": "git://git.kernel.org/vfs", "tag": "vfs-7.4-rc1.sync_close"},
            "headers": {"from": "Christian <brauner@kernel.org>"},
            "raw": "raw",
        }
        with patch(
            "webapp.backend.services.mailing_list_service.mailing_list_service.get_message",
            return_value=pr_msg,
        ), patch(
            "webapp.backend.services.mailing_list_service.mailing_list_service.get_thread",
            return_value={
                "available": True,
                "tid": 1143961,
                "sid": 6577450,
                "subthread": True,
                "total": 1,
                "thread_total": 47,
                "messages": [{"num": 1, "sid": 6577450, "message_id": "pr@brauner", "subject": "[GIT PULL 19/19]"}],
            },
        ) as gt_mock:
            gm_pr = self.assertToolOk(self.call("get_mail", {"mode": "message", "mid": "pr@brauner"}))
            self.assertTrue(gm_pr["is_pull"])
            self.assertFalse(gm_pr["is_patch"])
            self.assertEqual(gm_pr["pull_request"]["tag"], "vfs-7.4-rc1.sync_close")

            gm_sub = self.assertToolOk(self.call("get_mail", {"mode": "thread", "tid": 1143961, "mid": "pr@brauner", "subthread": True}))
            self.assertTrue(gm_sub["subthread"])
            self.assertEqual(gm_sub["sid"], 6577450)
            self.assertTrue(gt_mock.call_args.kwargs.get("subthread"))

    def test_single_call_mail_thread_and_get_commit_mcp_deduplication(self) -> None:
        from api.routers import mail as mail_router

        # 1. get_mail(mode="thread") single-call options: include_merged, strip_quotes, max_total_bytes
        thread_payload = {
            "available": True,
            "tid": 99,
            "total": 4,
            "messages": [
                {"num": 1, "message_id": "c@k.org", "subject": "[PATCH 0/2] series", "is_patch": False, "is_cover": True},
                {"num": 2, "message_id": "p1@k.org", "subject": "[PATCH 1/2] one", "is_patch": True, "is_cover": False},
                {"num": 3, "message_id": "r1@k.org", "subject": "Re: [PATCH 1/2] one", "is_patch": False, "is_cover": False},
                {"num": 4, "message_id": "p2@k.org", "subject": "[PATCH 2/2] two", "is_patch": True, "is_cover": False},
            ],
        }
        batch_payload = {
            "available": True,
            "requested": 4,
            "total": 4,
            "missing": [],
            "messages": [
                {"available": True, "num": 1, "message_id": "c@k.org", "is_patch": False, "is_cover": True, "body": "Cover > kept quote line\nCover body.", "diff": None},
                {"available": True, "num": 2, "message_id": "p1@k.org", "is_patch": True, "is_cover": False, "body": "Patch 1 > keep\nCommit msg 1.", "diff": "+int x = 1;"},
                {
                    "available": True,
                    "num": 3,
                    "message_id": "r1@k.org",
                    "is_patch": False,
                    "is_cover": False,
                    "body": "On Mon, Jan 1, 2024, Alice <a@k.org> wrote:\n> +int x = 1;\n> quoted line\n\nLooks good!\nReviewed-by: Bob <bob@k.org>",
                    "diff": None,
                },
                {"available": True, "num": 4, "message_id": "p2@k.org", "is_patch": True, "is_cover": False, "body": "B" * 400, "diff": "+" * 300},
            ],
        }
        merged_payload = {
            "mid": "",
            "tid": 99,
            "source": "db",
            "commits": [
                {"hash": "aa" * 20, "subject": "one", "relation": "patch", "patch_idx": 1, "patch_total": 2, "message_id": "p1@k.org"},
                {"hash": "bb" * 20, "subject": "two", "relation": "patch", "patch_idx": 2, "patch_total": 2, "message_id": "p2@k.org"},
            ],
            "series": {"total": 2, "merged": 2, "first_release": "v3.1"},
        }
        with patch.object(mail_router.mailing_list_service, "get_thread", return_value=thread_payload), patch.object(
            mail_router.mailing_list_service, "get_messages_batch", return_value=batch_payload
        ), patch("api.routers.mail.merged_commits", return_value=merged_payload):
            # All-in-one series call without max_total_bytes truncation
            full_th = self.assertToolOk(
                self.call(
                    "get_mail",
                    {
                        "mode": "thread",
                        "tid": 99,
                        "include_body": True,
                        "include_diff": True,
                        "include_merged": True,
                        "strip_quotes": True,
                    },
                )
            )
            self.assertEqual(full_th["merged"]["series"], {"total": 2, "merged": 2, "first_release": "v3.1"})
            self.assertEqual([c["patch_idx"] for c in full_th["merged"]["commits"]], [1, 2])
            # Cover letter and patches keep full bodies/diffs (including `>` lines)
            self.assertIn("> kept quote line", full_th["messages"][0]["body"])
            self.assertIn("> keep", full_th["messages"][1]["body"])
            self.assertEqual(full_th["messages"][1]["diff"], "+int x = 1;")
            # Non-patch reply has attribution and `>` lines stripped while keeping commentary & trailers
            self.assertEqual(full_th["messages"][2]["body"], "Looks good!\nReviewed-by: Bob <bob@k.org>")

            # Cumulative max_total_bytes budget caps total returned body/diff bytes and sets truncated=True
            capped_th = self.assertToolOk(
                self.call(
                    "get_mail",
                    {
                        "mode": "thread",
                        "tid": 99,
                        "include_body": True,
                        "include_diff": True,
                        "strip_quotes": True,
                        "max_total_bytes": 256,
                    },
                )
            )
            self.assertTrue(capped_th["truncated"])
            self.assertEqual(capped_th["max_total_bytes"], 256)
            total_payload_bytes = sum(
                len((m.get("body") or "").encode("utf-8")) + len((m.get("diff") or "").encode("utf-8"))
                for m in capped_th["messages"]
            )
            self.assertLessEqual(total_payload_bytes, 256)

        # 2. get_commit MCP payload deduplication while REST /api/v1/commits/{hash} stays backward-compatible
        sample_detail = {
            "commit_id": 1,
            "commit_hash": "a" * 40,
            "subject": "mm: fix leak",
            "message": "Fix leak.\n",
            "author": {"person_id": 10, "name": "Alice", "email": "alice@k.org"},
            "author_name": "Alice",
            "author_email": "alice@k.org",
            "author_date": 1700000000,
            "committer": {"person_id": 11, "name": "Bob", "email": "bob@k.org"},
            "committer_name": "Bob",
            "committer_email": "bob@k.org",
            "committer_date": 1700000100,
            "parents": ["b" * 40],
            "files": [{"change_type": "M", "file": "mm/page_alloc.c"}],
            "is_merge": False,
            "trailers": [{"person_id": 12, "name": "Carol", "email": "carol@k.org", "role_type": 3, "role_name": "Reviewed-by"}],
            "contributors": [{"name": "Carol", "email": "carol@k.org", "roles": ["Reviewed-by"], "role_types": [3]}],
            "linked_emails": [{"message_id": "p1@k.org", "thread_id": 99, "relation": "patch", "patch_idx": 1}],
        }
        sample_rel = {
            "commit": "a" * 40,
            "fixes": [],
            "index": {"state": "done", "database": True, "released": {"released": True, "first_release": "v3.1"}},
            "released": {"released": True, "first_tag": "v3.1-rc1", "first_release": "v3.1"},
            "linked_emails": [{"message_id": "p1@k.org", "thread_id": 99, "relation": "patch", "patch_idx": 1}],
        }
        sample_released = {"commit": "a" * 40, "released": True, "first_tag": "v3.1-rc1", "first_release": "v3.1", "indexed": True}
        with patch.object(v1_router._git_service, "get_commit_detail", return_value=sample_detail), patch.object(
            v1_router, "_relations_one", return_value=copy.deepcopy(sample_rel)
        ), patch.object(
            v1_router._git_service, "get_commit_linked_emails", return_value=list(sample_detail["linked_emails"])
        ), patch.object(
            v1_router, "_released_one", return_value=sample_released
        ):
            # REST retains all legacy fields
            rest_cm = self.client.get(f"/api/v1/commits/{'a' * 40}", headers=self.auth).json()
            self.assertEqual(rest_cm["author_name"], "Alice")
            self.assertEqual(rest_cm["author_email"], "alice@k.org")
            self.assertIn("contributors", rest_cm)
            rest_rel = self.client.get(f"/api/v1/commits/{'a' * 40}/relations", headers=self.auth).json()
            self.assertIn("released", rest_rel)
            self.assertIn("linked_emails", rest_rel)

            # MCP deduplicates redundant author_name/email, committer_name/email, contributors, relations.released/index.released, and relations.linked_emails
            mcp_cm = self.assertToolOk(
                self.call("get_commit", {"commit_hash": "a" * 40, "include": ["relations", "released"]})
            )
            self.assertEqual(mcp_cm["author"], {"person_id": 10, "name": "Alice", "email": "alice@k.org"})
            self.assertNotIn("author_name", mcp_cm)
            self.assertNotIn("author_email", mcp_cm)
            self.assertNotIn("committer_name", mcp_cm)
            self.assertNotIn("committer_email", mcp_cm)
            self.assertIn("trailers", mcp_cm)
            self.assertNotIn("contributors", mcp_cm)
            self.assertEqual(mcp_cm["released"]["first_release"], "v3.1")
            self.assertNotIn("released", mcp_cm["relations"])
            self.assertNotIn("released", mcp_cm["relations"]["index"])
            self.assertNotIn("linked_emails", mcp_cm["relations"])
            self.assertEqual(len(mcp_cm["linked_emails"]), 1)

            # verbose=True preserves the full uncompacted response
            mcp_cm_v = self.assertToolOk(
                self.call("get_commit", {"commit_hash": "a" * 40, "include": ["relations", "released"], "verbose": True})
            )
            self.assertEqual(mcp_cm_v["author_name"], "Alice")
            self.assertIn("contributors", mcp_cm_v)
            self.assertIn("released", mcp_cm_v["relations"])
            self.assertIn("linked_emails", mcp_cm_v["relations"])

    def test_mail_budget_hints_file_slice_400_and_compact_commit_diff(self) -> None:
        from api.routers import mail as mail_router

        # 1. get_mail(mode="thread") defaults to 49152 bytes and emits subthread hint for non-root mid
        multi_thread = {
            "available": True,
            "tid": 888,
            "total": 3,
            "messages": [
                {"num": 1, "tid": 888, "sid": 100, "message_id": "root@k.org", "subject": "[GIT PULL 00/02] top", "is_pull": True},
                {"num": 2, "tid": 888, "sid": 200, "message_id": "pr1@k.org", "subject": "[GIT PULL 01/02] s1", "is_pull": True},
                {"num": 3, "tid": 888, "sid": 300, "message_id": "pr2@k.org", "subject": "[GIT PULL 02/02] s2", "is_pull": True},
            ],
        }
        big_batch = {
            "available": True,
            "requested": 3,
            "total": 3,
            "missing": [],
            "messages": [
                {"available": True, "num": 1, "message_id": "root@k.org", "is_pull": True, "is_patch": False, "is_cover": False, "body": "A" * 28000, "diff": None},
                {"available": True, "num": 2, "message_id": "pr1@k.org", "is_pull": True, "is_patch": False, "is_cover": False, "body": "B" * 28000, "diff": None},
                {"available": True, "num": 3, "message_id": "pr2@k.org", "is_pull": True, "is_patch": False, "is_cover": False, "body": "C" * 28000, "diff": None},
            ],
        }
        with patch.object(mail_router.mailing_list_service, "get_thread", return_value=multi_thread), patch.object(
            mail_router.mailing_list_service, "get_messages_batch", return_value=big_batch
        ):
            def_cap = self.assertToolOk(self.call("get_mail", {"mode": "thread", "mid": "pr2@k.org", "include_body": True}))
            self.assertTrue(def_cap["truncated"])
            self.assertTrue(def_cap["budget_truncated"])
            self.assertEqual(def_cap["max_total_bytes"], 49152)
            self.assertGreaterEqual(def_cap["truncated_count"], 1)
            self.assertLessEqual(def_cap["total_bytes"], 49152)
            self.assertIn("subthread=true", def_cap["hint"])
            self.assertIn("sid=300", def_cap["hint"])

            # Explicit max_total_bytes override allows full 84000 bytes without budget truncation
            ovr_cap = self.assertToolOk(
                self.call("get_mail", {"mode": "thread", "mid": "pr2@k.org", "include_body": True, "max_total_bytes": 100000})
            )
            self.assertFalse(ovr_cap["truncated"])
            self.assertEqual(ovr_cap["max_total_bytes"], 100000)
            self.assertNotIn("hint", ovr_cap)

        # 2. get_mail(mode="message") with include_merged=True and thread-shape hints + mode="merged" mid scoping
        msg_detail = {
            "available": True,
            "num": 3,
            "tid": 888,
            "sid": 300,
            "thread_total": 3,
            "subthread_total": 2,
            "is_root": False,
            "subject": "Re: [GIT PULL 02/02] s2",
            "author": "pr-tracker-bot@kernel.org",
            "message_id": "bot2@kernel.org",
            "is_pull": False,
            "is_patch": False,
            "is_cover": False,
            "patch_version": 1,
            "patch_idx": 0,
            "patch_total": 0,
            "body": "has been merged",
            "headers": {"from": "pr-tracker-bot@kernel.org", "subject": "Re: [GIT PULL 02/02] s2"},
        }
        merged_res = {
            "mid": "bot2@kernel.org",
            "tid": 888,
            "source": "pr_tracker_bot",
            "commits": [{"hash": "c" * 40, "subject": "Merge s2", "relation": "pull", "patch_idx": 0, "patch_total": 0}],
            "series": {"total": 1, "merged": 1, "first_release": "v7.4"},
        }
        with patch.object(mail_router.mailing_list_service, "get_message", return_value=msg_detail), patch(
            "api.routers.mail.merged_commits", return_value=merged_res
        ) as m_mock:
            gm_m = self.assertToolOk(self.call("get_mail", {"mode": "message", "mid": "bot2@kernel.org", "include_merged": True}))
            self.assertFalse(gm_m["is_pull"])
            self.assertFalse(gm_m["is_patch"])
            self.assertEqual((gm_m["patch_idx"], gm_m["patch_total"]), (0, 0))
            self.assertEqual((gm_m["thread_total"], gm_m["subthread_total"], gm_m["is_root"]), (3, 2, False))
            self.assertEqual(gm_m["merged"]["commits"][0]["hash"], "c" * 40)
            self.assertTrue(m_mock.call_args.kwargs.get("scope_to_mid"))

            gm_mrg = self.assertToolOk(self.call("get_mail", {"mode": "merged", "mid": "bot2@kernel.org"}))
            self.assertEqual(gm_mrg["commits"][0]["hash"], "c" * 40)
            self.assertTrue(m_mock.call_args.kwargs.get("scope_to_mid"))

        # 3. get_file_slice honors explicit start_line + end_line up to 400 lines (and keeps limit=100 default when omitted)
        long_file = "\n".join(f"line_{i}" for i in range(1, 501))
        with patch.object(v1_router._fs_service, "get_file", return_value={"version": "v3.0", "content": long_file}):
            s350 = self.assertToolOk(self.call("get_file_slice", {"path": "kernel/long.c", "start_line": 1, "end_line": 350}))
            self.assertEqual((s350["start_line"], s350["end_line"]), (1, 350))
            self.assertFalse(s350["truncated"])

            s450 = self.assertToolOk(self.call("get_file_slice", {"path": "kernel/long.c", "start_line": 1, "end_line": 450}))
            self.assertEqual((s450["start_line"], s450["end_line"]), (1, 400))
            self.assertTrue(s450["truncated"])

            s_def = self.assertToolOk(self.call("get_file_slice", {"path": "kernel/long.c", "start_line": 1}))
            self.assertEqual((s_def["start_line"], s_def["end_line"]), (1, 100))
            self.assertTrue(s_def["truncated"])

            s_lim = self.assertToolOk(self.call("get_file_slice", {"path": "kernel/long.c", "start_line": 1, "end_line": 350, "limit": 50}))
            self.assertEqual((s_lim["start_line"], s_lim["end_line"]), (1, 50))
            self.assertTrue(s_lim["truncated"])

        # 4. get_commit(include=["diff"]) compact unified projection vs verbose=True + merged_commits include_body
        sample_detail = {
            "commit_id": 1,
            "commit_hash": "d" * 40,
            "subject": "mm: compact diff",
            "message": "Compact diff.\n",
            "author": {"person_id": 10, "name": "Alice", "email": "alice@k.org"},
            "author_date": 1700000000,
            "committer": {"person_id": 11, "name": "Bob", "email": "bob@k.org"},
            "committer_date": 1700000100,
            "parents": ["e" * 40],
            "files": [{"change_type": "M", "file": "mm/a.c"}],
            "files_truncated": False,
            "is_merge": True,
        }
        sample_diff = {
            "commit_hash": "d" * 40,
            "parent_hash": "e" * 40,
            "is_merge": True,
            "context": 3,
            "additions": 1,
            "deletions": 1,
            "truncated": False,
            "files": [
                {
                    "path": "mm/a.c",
                    "old_path": "mm/a.c",
                    "status": "M",
                    "additions": 1,
                    "deletions": 1,
                    "binary": False,
                    "truncated": False,
                    "hunks": [
                        {
                            "old_start": 10,
                            "old_count": 3,
                            "new_start": 10,
                            "new_count": 3,
                            "heading": " void foo(void)",
                            "lines": [
                                [" ", 10, 10, "int a = 0;"],
                                ["-", 11, None, "return a;"],
                                ["+", None, 11, "return a + 1;"],
                            ],
                        }
                    ],
                }
            ],
        }
        with patch.object(v1_router._git_service, "get_commit_detail", return_value=sample_detail), patch.object(
            v1_router._git_service, "get_commit_diff", return_value=sample_diff
        ), patch.object(
            v1_router._git_service,
            "get_merged_commits",
            return_value={
                "commit_hash": "d" * 40,
                "is_merge": True,
                "total": 1,
                "limit": 25,
                "offset": 0,
                "truncated": False,
                "commits": [{"commit_hash": "1" * 40, "subject": "s", "summary": "sum", "body": "Full bounded body"}],
            },
        ) as gmc_mock:
            compact_cm = self.assertToolOk(
                self.call("get_commit", {"commit_hash": "d" * 40, "include": ["diff", "merged_commits"], "include_body": True})
            )
            self.assertTrue(gmc_mock.call_args.kwargs.get("include_body"))
            self.assertEqual(compact_cm["merged_commits"]["commits"][0]["body"], "Full bounded body")
            self.assertNotIn("files", compact_cm)
            df0 = compact_cm["diff"]["files"][0]
            self.assertEqual((df0["path"], df0["status"], df0["additions"], df0["deletions"], df0["truncated"]), ("mm/a.c", "M", 1, 1, False))
            self.assertNotIn("old_path", df0)
            self.assertEqual(
                df0["hunks"][0],
                {"header": "@@ -10,3 +10,3 @@ void foo(void)", "lines": " int a = 0;\n-return a;\n+return a + 1;"},
            )

            # path filter keeps top-level files since diff.files is scoped
            filtered_cm = self.assertToolOk(
                self.call("get_commit", {"commit_hash": "d" * 40, "include": ["diff"], "path": "mm/a.c"})
            )
            self.assertIn("files", filtered_cm)

            # verbose=True retains top-level files and full 4-element line arrays
            verbose_cm = self.assertToolOk(
                self.call("get_commit", {"commit_hash": "d" * 40, "include": ["diff"], "verbose": True})
            )
            self.assertIn("files", verbose_cm)
            self.assertIsInstance(verbose_cm["diff"]["files"][0]["hunks"][0]["lines"], list)
            self.assertEqual(verbose_cm["diff"]["files"][0]["hunks"][0]["lines"][1], ["-", 11, None, "return a;"])

            # REST /api/v1/commits/{hash}/diff continues returning structured 4-element line arrays
            rest_diff = self.client.get(f"/api/v1/commits/{'d' * 40}/diff", headers=self.auth).json()
            self.assertEqual(rest_diff["files"][0]["hunks"][0]["lines"][1], ["-", 11, None, "return a;"])

    def test_man_pages_default_version_direct_page_and_compact_capabilities(self) -> None:
        # 1. Non-linux repo (man-pages) resolves to its own latest tag instead of linux 'v3.0'
        sl = self.assertToolOk(self.call("get_file_slice", {"repo": "man-pages", "path": "man2/read.2"}))
        self.assertEqual(sl["repo"], "man-pages")
        self.assertEqual(sl["version"], "man-pages-6.10")
        self.assertIn(".TH READ 2", sl["content"])

        tree = self.assertToolOk(self.call("get_tree", {"repo": "man-pages"}))
        self.assertEqual(tree["repo"], "man-pages")
        self.assertEqual(tree["version"], "man-pages-6.10")

        grep = self.assertToolOk(self.call("grep_code", {"repo": "man-pages", "q": "file descriptor"}))
        self.assertEqual(grep["repo"], "man-pages")
        self.assertEqual(grep["version"], "man-pages-6.10")

        # 2. lookup_man returns full page content directly when name/section resolves uniquely
        direct_man = self.assertToolOk(self.call("lookup_man", {"name": "read", "section": "2"}))
        self.assertEqual(direct_man["repo"], "man-pages")
        self.assertEqual(direct_man["mode"], "page")
        self.assertEqual(direct_man["version"], "man-pages-6.10")
        self.assertEqual(direct_man["path"], "man2/read.2")
        self.assertIn("doc", direct_man)

        # Ambiguous multi-section match preserves mode='resolve' with disambiguation matches
        with patch("webapp.backend.services.man_service.matching_pages", return_value=[
            {"name": "stat", "section": "2", "path": "man2/stat.2"},
            {"name": "stat", "section": "3type", "path": "man3type/stat.3type"},
        ]):
            ambig = self.assertToolOk(self.call("lookup_man", {"name": "read"}))
        self.assertEqual(ambig["mode"], "resolve")
        self.assertEqual(len(ambig["matches"]), 2)

        # Explicit path continues returning mode='page' without version
        by_path = self.assertToolOk(self.call("lookup_man", {"path": "man2/read.2"}))
        self.assertEqual(by_path["mode"], "page")
        self.assertEqual(by_path["version"], "man-pages-6.10")

        # 3. get_capabilities(include_status=True) omits db.tables, caps recent, and surfaces latest_indexed/latest_rc
        fake_versions = {
            "versions": [
                {"vname": "v3.0", "ref_type": 1, "indexed": True},
                {"vname": "v7.3", "ref_type": 1, "indexed": True},
                {"vname": "v7.4-rc6", "ref_type": 1, "indexed": True},
            ]
        }
        recent_20 = [{"version": f"v6.{i}", "commit": f"{i:012x}", "finished_at": 100 + i} for i in range(20)]

        def fake_status(*, include_tables: bool = True):
            res = {
                "repository": "linux",
                "catalog": {"tags": 30, "parsed": 20, "parsing": 0, "git_only": 10},
                "parsing": [],
                "recent": list(recent_20),
                "available": True,
            }
            if include_tables:
                res["db"] = {"tables": [{"name": f"t_{i}", "rows_estimate": i, "data_mb": 1.0, "index_mb": 0.5} for i in range(88)], "total_mb": 132.0}
            return res

        with (
            patch("webapp.backend.routers.versions.get_versions", return_value=fake_versions),
            patch.object(v1_router, "ingest_status", side_effect=fake_status) as m_ing,
            patch.object(v1_router, "get_repo_status", side_effect=lambda: fake_status(include_tables=True)),
        ):
            compact = self.assertToolOk(self.call("get_capabilities", {"include_status": True}))
            self.assertEqual(m_ing.call_args.kwargs.get("include_tables"), False)
            self.assertEqual(compact["latest_indexed"], "v7.4-rc6")
            self.assertEqual(compact["latest_rc"], "v7.4-rc6")
            self.assertEqual(compact["status"]["latest_indexed"], "v7.4-rc6")
            self.assertEqual(compact["status"]["latest_rc"], "v7.4-rc6")
            self.assertNotIn("db", compact["status"])
            self.assertEqual(len(compact["status"]["recent"]), 5)

            verbose = self.assertToolOk(self.call("get_capabilities", {"include_status": True, "verbose": True}))
            self.assertEqual(len(verbose["status"]["db"]["tables"]), 88)
            self.assertEqual(len(verbose["status"]["recent"]), 20)

        # 4. Tightened MCP descriptions stay concise and informative
        descs = {t["name"]: t["description"] for t in self.rpc("tools/list", {}).json()["result"]["tools"]}
        self.assertIn("search_mail", descs["query_commits"])
        self.assertIn("latest branch/RC", descs["query_commits"])
        self.assertIn("unique", descs["lookup_man"])
        self.assertIn("latest release/ref", descs["get_file_slice"])
        self.assertIn("latest release/ref", descs["get_file_history"])


class TestMcpSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cfg = copy.deepcopy(core_config._ACTIVE_CONFIG)
        self._orig_cfg_path = core_config._LOADED_CONFIG_PATH
        core_config.reset_config()
        self._orig_env = dict(os.environ)
        self._tmp = tempfile.TemporaryDirectory()
        self._repo_dir = Path(self._tmp.name) / "linux"
        self._repo_dir.mkdir()
        self._cfg_path = Path(self._tmp.name) / "config.json"

    def tearDown(self) -> None:
        core_config.reset_config()
        os.environ.clear()
        os.environ.update(self._orig_env)
        core_config._ACTIVE_CONFIG = copy.deepcopy(self._orig_cfg)
        core_config._LOADED_CONFIG_PATH = self._orig_cfg_path
        self._tmp.cleanup()

    def _client(self, api_section: dict) -> TestClient:
        self._cfg_path.write_text(
            json.dumps(
                {
                    "workspace": {"auto_detect_repos": False},
                    "repositories": [{"name": "linux", "path": str(self._repo_dir), "default": True}],
                    "api": api_section,
                }
            ),
            encoding="utf-8",
        )
        core_config.init_config(self._cfg_path)
        return TestClient(create_app())

    @staticmethod
    def _ping(client: TestClient, headers: dict | None = None):
        return client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers or {})

    def test_auth_required_with_bearer_and_x_api_key(self) -> None:
        client = self._client({"keys": {"agent": "mcp-secret"}})
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"X-API-Key": "wrong"}, {"Authorization": "mcp-secret"}):
            r = self._ping(client, headers)
            self.assertEqual(r.status_code, 401, headers)
            self.assertEqual(r.json(), {"detail": "Invalid or missing API key"})
            self.assertEqual(r.headers["www-authenticate"], "Bearer")
            self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(self._ping(client, {"Authorization": "Bearer mcp-secret"}).status_code, 200)
        self.assertEqual(self._ping(client, {"X-API-Key": "mcp-secret"}).status_code, 200)

        # Fails closed without keys
        closed = self._client({"keys": []})
        self.assertEqual(self._ping(closed, {"Authorization": "Bearer anything"}).status_code, 401)

    def test_no_cors_and_not_in_openapi(self) -> None:
        client = self._client({"keys": ["k"]})
        hdrs = {"Authorization": "Bearer k", "Origin": "https://evil.example"}
        r = self._ping(client, hdrs)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("access-control-allow-origin", {k.lower() for k in r.headers})
        pre = client.options(mcp.MCP_PATH, headers={**hdrs, "Access-Control-Request-Method": "POST"})
        self.assertEqual(pre.status_code, 405)
        self.assertNotIn("access-control-allow-origin", {k.lower() for k in pre.headers})
        self.assertNotIn(mcp.MCP_PATH, client.get("/api/openapi.json", headers=hdrs).json()["paths"])

    def test_progressive_lockout_covers_mcp(self) -> None:
        client = self._client(
            {
                "keys": {"agent": "good"},
                "auth_lockout": {"max_failures": 3, "failure_window_seconds": 60, "base_lockout_seconds": 30, "max_lockout_seconds": 60},
            }
        )
        for _ in range(3):
            self.assertEqual(self._ping(client, {"X-API-Key": "bad"}).status_code, 401)
        locked = self._ping(client, {"X-API-Key": "good"})
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(int(locked.headers["retry-after"]), 30)
        # The lockout is per IP across the whole service
        self.assertEqual(client.get("/api/v1/capabilities", headers={"X-API-Key": "good"}).status_code, 429)

    def test_rate_limit_is_shared_by_mcp_and_rest(self) -> None:
        client = self._client({"keys": {"agent": "good"}, "rate_limit": {"max_requests": 2, "window_seconds": 60}})
        hdrs = {"Authorization": "Bearer good"}
        self.assertEqual(self._ping(client, hdrs).status_code, 200)
        self.assertEqual(client.get("/api/v1/capabilities", headers=hdrs).status_code, 200)
        limited = self._ping(client, hdrs)
        self.assertEqual(limited.status_code, 429)
        self.assertGreaterEqual(int(limited.headers["retry-after"]), 1)

    def test_request_logs_redact_secrets(self) -> None:
        secret = "mcp-super-secret-token-42"
        client = self._client({"keys": {"bot": secret}})
        with self.assertLogs("api.request", level=logging.INFO) as cm:
            ok = self._ping(client, {"Authorization": f"Bearer {secret}"})
            bad = self._ping(client, {"X-API-Key": "mcp-wrong-secret"})
            leaked = client.post(f"{mcp.MCP_PATH}?token={secret}", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"X-API-Key": secret})
        self.assertEqual((ok.status_code, bad.status_code, leaked.status_code), (200, 401, 200))
        joined = "\n".join(cm.output)
        self.assertIn(mcp.MCP_PATH, joined)
        self.assertNotIn(secret, joined)
        self.assertNotIn("mcp-wrong-secret", joined)
        self.assertIn("key=bot", joined)


class TestMcpStdio(unittest.TestCase):
    def test_serve_newline_framing(self) -> None:
        lines = [
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}\n',
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n',
            b"\n",
            b"   \r\n",
            b"{broken\n",
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n',
            b'[{"jsonrpc":"2.0","id":3,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/cancelled"}]\n',
            b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"get_file_slice","arguments":{}}}\n',
            b"[" * 200_000 + b"\n",
        ]
        out = io.BytesIO()
        mcp_stdio.serve(lines, out)
        raw = out.getvalue()
        self.assertTrue(raw.endswith(b"\n"))
        frames = [json.loads(line) for line in raw.decode("utf-8").split("\n") if line]
        self.assertEqual(len(frames), 6)
        self.assertEqual(frames[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(frames[1]["error"]["code"], mcp.PARSE_ERROR)
        self.assertEqual(len(frames[2]["result"]["tools"]), len(mcp.visible_tools(frozenset({"read"}))))
        self.assertEqual(frames[3], [{"jsonrpc": "2.0", "id": 3, "result": {}}])
        self.assertTrue(frames[4]["result"]["isError"])
        self.assertEqual(frames[5]["error"]["code"], mcp.PARSE_ERROR)

    def test_oversized_lines_are_rejected_and_skipped(self) -> None:
        limit = 64
        stream = io.BytesIO(
            b"x" * 200
            + b"\n"
            + b"   "
            + b"y" * 200
            + b"\n"
            + b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
            + b"tail-without-newline"
        )
        lines = list(mcp_stdio.read_lines(stream, limit))
        self.assertEqual(len(lines), 4)
        self.assertEqual(len(lines[0]), limit + 1)
        self.assertEqual(len(lines[1]), limit + 1)
        self.assertEqual(json.loads(lines[2]), {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        with patch.object(mcp, "MAX_BODY_BYTES", limit):
            out = io.BytesIO()
            mcp_stdio.serve(lines, out)
        frames = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(frames[0]["error"]["code"], mcp.INVALID_REQUEST)
        # Leading whitespace on an oversized line must still trigger INVALID_REQUEST (-32600), not PARSE_ERROR (-32700)
        self.assertEqual(frames[1]["error"]["code"], mcp.INVALID_REQUEST)
        self.assertEqual(frames[2]["result"], {})
        self.assertEqual(frames[3]["error"]["code"], mcp.PARSE_ERROR)

    def test_encode_frame_is_single_line(self) -> None:
        frame = mcp_stdio.encode_frame({"jsonrpc": "2.0", "id": 1, "result": {"text": "a\nb c"}})
        self.assertEqual(frame.count(b"\n"), 1)
        self.assertTrue(frame.endswith(b"\n"))
        self.assertEqual(json.loads(frame)["result"]["text"], "a\nb c")

    def test_subprocess_stdout_carries_only_jsonrpc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "linux"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "master"], cwd=repo, check=True)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "database": {"engine": "mock", "ssh_tunnel": {"enabled": False}},
                        "workspace": {"auto_detect_repos": False},
                        "repositories": [
                            {"name": "linux", "path": str(repo), "default": True},
                            {"name": "other", "path": str(repo)},
                        ],
                        "api": {"keys": ["unused-for-stdio"]},
                    }
                ),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith(("DB_", "MYSQL_", "KIP_", "API_"))}
            env.update({"DB_ENGINE": "mock", "PYTHONWARNINGS": "always", "PYTHONUNBUFFERED": "1"})
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_refs", "arguments": {"kind": "repos"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_refs", "arguments": {"kind": "repos", "repo": "linux"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "ping"},
            ]
            stdin = "".join(json.dumps(m) + "\n" for m in messages) + "not-json\n"
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "api" / "mcp_stdio.py"), "-c", str(cfg), "--repo", "other"],
                input=stdin.encode(),
                capture_output=True,
                env=env,
                cwd=tmp,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace")[-2000:])
            lines = proc.stdout.decode("utf-8").splitlines()
            frames = [json.loads(line) for line in lines]  # every stdout line is JSON
            self.assertTrue(all(f.get("jsonrpc") == "2.0" for f in frames))
            self.assertEqual([f["id"] for f in frames], [1, 2, 3, 4, 5, None])
            self.assertEqual(frames[0]["result"]["protocolVersion"], "2024-11-05")
            self.assertEqual(len(frames[1]["result"]["tools"]), len(mcp.visible_tools(frozenset({"read"}))))
            self.assertEqual(frames[2]["result"]["structuredContent"]["active"], "other")  # --repo default
            self.assertEqual(frames[3]["result"]["structuredContent"]["active"], "linux")  # per-call override
            self.assertEqual(frames[5]["error"]["code"], mcp.PARSE_ERROR)
            self.assertIn(b"Loaded configuration", proc.stderr)  # logging went to stderr

            bad = subprocess.run(
                [sys.executable, str(REPO_ROOT / "api" / "mcp_stdio.py"), "-c", str(cfg), "--repo", "nope"],
                input=b"", capture_output=True, env=env, cwd=tmp, timeout=120,
            )
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(bad.stdout, b"")
            self.assertIn(b"Unknown repository", bad.stderr)

    def test_allow_writes_flag_overrides_env_disable_and_restores_state(self) -> None:
        from api.config import get_api_server_config

        with patch.dict(os.environ, {"API_ALLOW_WRITES": "0", "KIP_API_ALLOW_WRITES": "0"}):
            self.assertFalse(get_api_server_config()["allow_writes"])
            out = io.BytesIO()
            mcp_stdio.serve([b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'], out, allow_writes=True, toolset="all")
            frame = json.loads(out.getvalue().decode("utf-8").strip())
            names = {t["name"] for t in frame["result"]["tools"]}
            # --allow-writes exposes no extra tools: no tool is write-scoped any more
            self.assertNotIn("create_nodemap_canvas", names)
            self.assertIn("preview_nodemap_canvas", names)
            self.assertEqual(names, set(mcp.TOOLS))
            # Cleanly restored on exit
            self.assertFalse(get_api_server_config()["allow_writes"])

    def test_stdio_toolset_flag_and_subprocess(self) -> None:
        self.assertEqual(mcp_stdio.parse_args([]).toolset, "core")
        self.assertEqual(mcp_stdio.parse_args(["--toolset", "core"]).toolset, "core")
        self.assertEqual(mcp_stdio.parse_args(["--toolset", "nodemap"]).toolset, "nodemap")
        self.assertEqual(mcp_stdio.parse_args(["--toolset", "all"]).toolset, "all")

        # In-process serve() enforces toolset and restores default on exit
        out_core = io.BytesIO()
        mcp_stdio.serve(
            [
                b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
                b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"preview_nodemap_canvas","arguments":{}}}\n',
            ],
            out_core,
            toolset="core",
        )
        frames_core = [json.loads(line) for line in out_core.getvalue().decode("utf-8").splitlines() if line]
        core_names = {t["name"] for t in frames_core[0]["result"]["tools"]}
        self.assertIn("get_capabilities", core_names)
        self.assertNotIn("preview_nodemap_canvas", core_names)
        self.assertEqual(frames_core[1]["error"]["code"], mcp.INVALID_PARAMS)
        self.assertEqual(mcp.get_active_mcp_toolset(), "core")

        # Subprocess with --toolset nodemap
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "linux"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "master"], cwd=repo, check=True)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "database": {"engine": "mock", "ssh_tunnel": {"enabled": False}},
                        "workspace": {"auto_detect_repos": False},
                        "repositories": [{"name": "linux", "path": str(repo), "default": True}],
                        "api": {"keys": ["unused"]},
                    }
                ),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith(("DB_", "MYSQL_", "KIP_", "API_"))}
            env.update({"DB_ENGINE": "mock", "PYTHONUNBUFFERED": "1"})
            stdin = (
                '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
                '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_tree","arguments":{}}}\n'
            )
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "api" / "mcp_stdio.py"), "-c", str(cfg), "--toolset", "nodemap"],
                input=stdin.encode(),
                capture_output=True,
                env=env,
                cwd=tmp,
                timeout=120,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace")[-2000:])
            frames = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line]
            nm_names = {t["name"] for t in frames[0]["result"]["tools"]}
            self.assertIn("preview_nodemap_canvas", nm_names)
            self.assertNotIn("get_tree", nm_names)
            self.assertEqual(frames[1]["error"]["code"], mcp.INVALID_PARAMS)

    def test_stdio_dynamic_toolset_switching_and_list_changed_notification(self) -> None:
        """Stdio advertises listChanged:true, switches toolsets dynamically, and emits notifications/tools/list_changed."""
        lines = [
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}\n',
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n',
            b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"manage_toolset","arguments":{"toolset":"nodemap"}}}\n',
            b'{"jsonrpc":"2.0","id":4,"method":"tools/list"}\n',
            b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"manage_toolset","arguments":{"toolset":"all"}}}\n',
            b'{"jsonrpc":"2.0","id":6,"method":"tools/list"}\n',
        ]
        out = io.BytesIO()
        mcp_stdio.serve(lines, out, toolset="core")
        frames = [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines() if line]
        # Expect 6 responses + 2 notifications/tools/list_changed frames = 8 frames
        self.assertEqual(len(frames), 8, frames)
        self.assertTrue(frames[0]["result"]["capabilities"]["tools"]["listChanged"])
        core_names = {t["name"] for t in frames[1]["result"]["tools"]}
        self.assertNotIn("preview_nodemap_canvas", core_names)
        self.assertIn("manage_toolset", core_names)
        self.assertIn("invoke_tool", core_names)

        # Notification emitted on core -> nodemap switch
        self.assertEqual(frames[2], {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        self.assertEqual(frames[3]["id"], 3)
        sw1 = frames[3]["result"]["structuredContent"]
        self.assertEqual(sw1["active_toolset"], "nodemap")
        self.assertTrue(sw1["changed"])
        self.assertTrue(sw1["list_changed_sent"])
        self.assertIn("preview_nodemap_canvas", sw1["added_tools"])

        nm_names = {t["name"] for t in frames[4]["result"]["tools"]}
        self.assertIn("preview_nodemap_canvas", nm_names)
        self.assertNotIn("get_tree", nm_names)

        # Notification emitted on nodemap -> all switch
        self.assertEqual(frames[5], {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        self.assertEqual(frames[6]["id"], 5)
        self.assertEqual(frames[6]["result"]["structuredContent"]["active_toolset"], "all")

        all_names = {t["name"] for t in frames[7]["result"]["tools"]}
        self.assertIn("preview_nodemap_canvas", all_names)
        self.assertIn("get_tree", all_names)
        # Active toolset is cleanly restored after serve() exits
        self.assertEqual(mcp.get_active_mcp_toolset(), "core")


class TestMcpStatefulSessionsAndFallback(_McpFixture):
    """Stateful Streamable HTTP sessions, multi-worker SQLite store, auth isolation, SSE, and on-demand fallback."""

    def test_stateful_http_lifecycle_switching_sse_and_delete(self) -> None:
        # 1. initialize creates a persistent session and advertises listChanged:true
        r_init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.assertEqual(r_init.status_code, 200)
        sid = r_init.headers.get("mcp-session-id")
        self.assertTrue(sid)
        self.assertTrue(r_init.json()["result"]["capabilities"]["tools"]["listChanged"])

        sess_hdrs = {**self.auth, "Mcp-Session-Id": sid}

        # 2. Initial tools/list in session uses default `core`
        r_list1 = self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=sess_hdrs)
        self.assertEqual(r_list1.status_code, 200)
        self.assertEqual(r_list1.headers.get("mcp-session-id"), sid)
        names1 = {t["name"] for t in r_list1.json()["result"]["tools"]}
        self.assertNotIn("preview_nodemap_canvas", names1)
        self.assertIn("manage_toolset", names1)
        self.assertIn("invoke_tool", names1)

        # 3. Switching core -> nodemap with Accept: text/event-stream emits notifications/tools/list_changed + response
        r_sw_sse = self.client.post(
            mcp.MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "manage_toolset", "arguments": {"toolset": "nodemap"}},
            },
            headers={**sess_hdrs, "Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(r_sw_sse.status_code, 200)
        self.assertTrue(r_sw_sse.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(r_sw_sse.headers.get("mcp-session-id"), sid)
        sse_frames = [
            json.loads(line[len("data: "):])
            for line in r_sw_sse.text.splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(len(sse_frames), 2, sse_frames)
        self.assertEqual(sse_frames[0], {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        sw_res = sse_frames[1]["result"]["structuredContent"]
        self.assertEqual(sw_res["active_toolset"], "nodemap")
        self.assertEqual(sw_res["previous_toolset"], "core")
        self.assertTrue(sw_res["changed"])
        self.assertTrue(sw_res["list_changed_sent"])
        self.assertIn("preview_nodemap_canvas", sw_res["added_tools"])

        # 4. Subsequent tools/list reflects nodemap toolset
        r_list2 = self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, headers=sess_hdrs)
        names2 = {t["name"] for t in r_list2.json()["result"]["tools"]}
        self.assertIn("preview_nodemap_canvas", names2)
        self.assertNotIn("get_tree", names2)

        # 5. Explicit per-request ?toolset=core overrides this request only without mutating session
        r_override = self.client.post(
            f"{mcp.MCP_PATH}?toolset=core",
            json={"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
            headers=sess_hdrs,
        )
        self.assertIn("get_tree", {t["name"] for t in r_override.json()["result"]["tools"]})
        r_still_nm = self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 6, "method": "tools/list"}, headers=sess_hdrs)
        self.assertNotIn("get_tree", {t["name"] for t in r_still_nm.json()["result"]["tools"]})

        # 6. Switching nodemap -> all with Accept: application/json stays clean JSON
        r_sw_json = self.client.post(
            mcp.MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "manage_toolset", "arguments": {"toolset": "all"}},
            },
            headers={**sess_hdrs, "Accept": "application/json"},
        )
        self.assertEqual(r_sw_json.status_code, 200)
        self.assertTrue(r_sw_json.headers["content-type"].startswith("application/json"))
        self.assertEqual(r_sw_json.json()["result"]["structuredContent"]["active_toolset"], "all")

        # 7. Invalid toolset name returns structured 422 tool error
        r_bad_ts = self.client.post(
            mcp.MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "manage_toolset", "arguments": {"toolset": "bogus"}},
            },
            headers=sess_hdrs,
        )
        self.assertEqual(r_bad_ts.status_code, 200)
        self.assertTrue(r_bad_ts.json()["result"]["isError"])
        self.assertEqual(r_bad_ts.json()["result"]["structuredContent"]["error"]["status"], 422)

        # 8. Fixed endpoints advertise listChanged:false and reject switching away
        r_fixed_init = self.client.post(
            mcp.MCP_CORE_PATH,
            json={"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {}},
            headers=self.auth,
        )
        self.assertFalse(r_fixed_init.json()["result"]["capabilities"]["tools"]["listChanged"])
        fixed_sid = r_fixed_init.headers.get("mcp-session-id")
        r_fixed_sw = self.client.post(
            mcp.MCP_CORE_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "manage_toolset", "arguments": {"toolset": "nodemap"}},
            },
            headers={**self.auth, "Mcp-Session-Id": fixed_sid},
        )
        self.assertTrue(r_fixed_sw.json()["result"]["isError"])
        self.assertEqual(r_fixed_sw.json()["result"]["structuredContent"]["error"]["status"], 400)
        # Pinned session stays pinned even if replayed on /api/mcp
        r_fixed_replay = self.client.post(
            mcp.MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {"name": "manage_toolset", "arguments": {"toolset": "nodemap"}},
            },
            headers={**self.auth, "Mcp-Session-Id": fixed_sid},
        )
        self.assertTrue(r_fixed_replay.json()["result"]["isError"])
        self.assertEqual(r_fixed_replay.json()["result"]["structuredContent"]["error"]["status"], 400)

        # 9. Malformed and unknown session IDs
        r_malformed = self.client.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
            headers={**self.auth, "Mcp-Session-Id": "bad id with spaces"},
        )
        self.assertEqual(r_malformed.status_code, 400)
        r_unknown = self.client.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 12, "method": "ping"},
            headers={**self.auth, "Mcp-Session-Id": "nonexistent-session-token"},
        )
        self.assertEqual(r_unknown.status_code, 404)

        # 10. DELETE /api/mcp invalidates session (204), subsequent POST/DELETE return 404
        r_del = self.client.delete(mcp.MCP_PATH, headers=sess_hdrs)
        self.assertEqual(r_del.status_code, 204)
        self.assertEqual(
            self.client.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 13, "method": "ping"}, headers=sess_hdrs).status_code,
            404,
        )
        self.assertEqual(self.client.delete(mcp.MCP_PATH, headers=sess_hdrs).status_code, 404)

    def test_get_sse_stream_delivers_list_changed_and_closes_on_delete(self) -> None:
        r_init = self.rpc("initialize", {})
        sid = r_init.headers["mcp-session-id"]
        sess_hdrs = {**self.auth, "Mcp-Session-Id": sid}

        received: list[dict] = []

        def _trigger_switch_and_delete() -> None:
            import time as _time

            _time.sleep(0.08)
            self.client.post(
                mcp.MCP_PATH,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "manage_toolset", "arguments": {"toolset": "nodemap"}},
                },
                headers=sess_hdrs,
            )
            _time.sleep(0.08)
            self.client.delete(mcp.MCP_PATH, headers=sess_hdrs)

        t = threading.Thread(target=_trigger_switch_and_delete, daemon=True)
        with patch.object(mcp, "_SSE_POLL_INTERVAL_SECONDS", 0.05):
            t.start()
            with self.client.stream("GET", mcp.MCP_PATH, headers={**sess_hdrs, "Accept": "text/event-stream"}) as resp:
                self.assertEqual(resp.status_code, 200)
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        received.append(json.loads(line[len("data: "):]))
            t.join(timeout=5.0)
        self.assertIn({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}, received)

    def test_session_ttl_expiry_and_multi_worker_store_persistence(self) -> None:
        from api.mcp_sessions import McpSessionStore, compute_auth_fingerprint

        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            store_a = McpSessionStore(store_dir=tmp, clock=lambda: now[0])
            store_b = McpSessionStore(store_dir=tmp, clock=lambda: now[0])
            try:
                fp = compute_auth_fingerprint(principal_id="worker-key", scopes={"read"}, allow_writes=False)
                # Created in Worker A
                created = store_a.create(
                    toolset="core",
                    repo="linux",
                    protocol_version="2025-06-18",
                    auth_fingerprint=fp,
                    ttl_seconds=60,
                    max_sessions=3,
                )
                # Readable and mutable in independent Worker B pointing at same SQLite store
                loaded_b, st_b = store_b.verify_and_touch(created.session_id, auth_fingerprint=fp, ttl_seconds=60)
                self.assertEqual(st_b, "ok")
                assert loaded_b is not None
                self.assertEqual(loaded_b.toolset, "core")
                updated_b, changed, up_st = store_b.update_toolset(
                    created.session_id, "nodemap", auth_fingerprint=fp, ttl_seconds=60
                )
                self.assertEqual((up_st, changed), ("ok", True))
                assert updated_b is not None
                self.assertEqual(updated_b.toolset_version, 1)

                # Visible immediately back in Worker A
                reloaded_a = store_a.get(created.session_id)
                assert reloaded_a is not None
                self.assertEqual(reloaded_a.toolset, "nodemap")
                self.assertEqual(reloaded_a.toolset_version, 1)

                # Sliding TTL refreshes expiration on touch
                now[0] += 40.0
                touched, st_t = store_a.verify_and_touch(created.session_id, auth_fingerprint=fp, ttl_seconds=60)
                self.assertEqual(st_t, "ok")
                assert touched is not None
                self.assertAlmostEqual(touched.expires_at, 1100.0)

                # Advance past expiry -> expired (returns None / "expired")
                now[0] += 61.0
                expired_sess, st_exp = store_b.verify_and_touch(created.session_id, auth_fingerprint=fp, ttl_seconds=60)
                self.assertIsNone(expired_sess)
                self.assertEqual(st_exp, "expired")

                # Max sessions LRU eviction
                s1 = store_a.create(toolset="core", repo="linux", protocol_version="2025-06-18", auth_fingerprint=fp, ttl_seconds=300, max_sessions=2)
                now[0] += 1.0
                s2 = store_a.create(toolset="core", repo="linux", protocol_version="2025-06-18", auth_fingerprint=fp, ttl_seconds=300, max_sessions=2)
                now[0] += 1.0
                s3 = store_a.create(toolset="core", repo="linux", protocol_version="2025-06-18", auth_fingerprint=fp, ttl_seconds=300, max_sessions=2)
                self.assertIsNone(store_b.get(s1.session_id))
                self.assertIsNotNone(store_b.get(s2.session_id))
                self.assertIsNotNone(store_b.get(s3.session_id))

                # Corrupt SQLite file is unlinked and recreated cleanly on next open
                db_file = Path(store_a.location)
                store_a.close()
                store_b.close()
                db_file.write_bytes(b"not a valid sqlite3 database file" * 16)
                store_c = McpSessionStore(store_dir=tmp, clock=lambda: now[0])
                try:
                    recovered = store_c.create(
                        toolset="core",
                        repo="linux",
                        protocol_version="2025-06-18",
                        auth_fingerprint=fp,
                        ttl_seconds=60,
                    )
                    self.assertIsNotNone(store_c.get(recovered.session_id))
                finally:
                    store_c.close()
            finally:
                store_a.close()
                store_b.close()

        # Also verify end-to-end HTTP TTL expiration returns 404
        fake_now = [2000.0]
        orig_clock = mcp.mcp_session_store._clock
        orig_ttl = core_config.get_config()["api"]["mcp_sessions"]["ttl_seconds"]
        try:
            mcp.mcp_session_store._clock = lambda: fake_now[0]
            core_config.get_config()["api"]["mcp_sessions"]["ttl_seconds"] = 10
            r_init = self.rpc("initialize", {})
            sid = r_init.headers["mcp-session-id"]
            fake_now[0] += 15.0
            r_exp = self.client.post(
                mcp.MCP_PATH,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={**self.auth, "Mcp-Session-Id": sid},
            )
            self.assertEqual(r_exp.status_code, 404)
        finally:
            mcp.mcp_session_store._clock = orig_clock
            core_config.get_config()["api"]["mcp_sessions"]["ttl_seconds"] = orig_ttl

    def test_multi_app_worker_http_session_sharing(self) -> None:
        """Two independent create_app() TestClient instances share MCP session state via SQLite."""
        client_w1 = TestClient(create_app())
        client_w2 = TestClient(create_app())
        r_init = client_w1.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers=self.auth,
        )
        sid = r_init.headers["mcp-session-id"]
        hdrs = {**self.auth, "Mcp-Session-Id": sid}
        # Switch on Worker 2
        r_sw = client_w2.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "manage_toolset", "arguments": {"toolset": "nodemap"}}},
            headers=hdrs,
        )
        self.assertEqual(r_sw.status_code, 200)
        self.assertEqual(r_sw.json()["result"]["structuredContent"]["active_toolset"], "nodemap")
        # Read on Worker 1 -> sees nodemap
        r_list = client_w1.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=hdrs)
        self.assertIn("preview_nodemap_canvas", {t["name"] for t in r_list.json()["result"]["tools"]})
        # Delete on Worker 2 -> 404 on Worker 1
        self.assertEqual(client_w2.delete(mcp.MCP_PATH, headers=hdrs).status_code, 204)
        self.assertEqual(
            client_w1.post(mcp.MCP_PATH, json={"jsonrpc": "2.0", "id": 4, "method": "ping"}, headers=hdrs).status_code,
            404,
        )

    def test_auth_and_oauth_scope_isolation_and_write_ceiling(self) -> None:
        from api.oauth import oauth_manager

        cfg = core_config.get_config()
        orig_keys = copy.deepcopy(cfg["api"].get("keys"))
        orig_writes = cfg["api"].get("allow_writes")
        try:
            cfg["api"]["keys"] = {
                "user_a": {"key": "secret-a", "scopes": ["read"]},
                "user_b": {"key": "secret-b", "scopes": ["read"]},
            }
            client = TestClient(create_app())
            hdr_a = {"Authorization": "Bearer secret-a"}
            hdr_b = {"Authorization": "Bearer secret-b"}

            sid_a = client.post(
                mcp.MCP_PATH,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                headers=hdr_a,
            ).headers["mcp-session-id"]

            # Principal B cannot POST, GET, or DELETE Principal A's session (403)
            self.assertEqual(
                client.post(
                    mcp.MCP_PATH,
                    json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    headers={**hdr_b, "Mcp-Session-Id": sid_a},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.get(
                    mcp.MCP_PATH,
                    headers={**hdr_b, "Mcp-Session-Id": sid_a, "Accept": "text/event-stream"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.delete(mcp.MCP_PATH, headers={**hdr_b, "Mcp-Session-Id": sid_a}).status_code,
                403,
            )
            # Session remains intact for Principal A
            self.assertEqual(
                client.post(
                    mcp.MCP_PATH,
                    json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
                    headers={**hdr_a, "Mcp-Session-Id": sid_a},
                ).status_code,
                200,
            )

            # Synthetic write-scoped tool cannot be discovered or invoked via manage_toolset / invoke_tool by read-only caller
            fake_write_tool = copy.replace(mcp.TOOLS["get_tree"], name="_synthetic_write_tool", required_scope="nodemap:write", toolsets=frozenset({"nodemap"}))
            with patch.dict(mcp.TOOLS, {"_synthetic_write_tool": fake_write_tool}):
                r_desc = client.post(
                    mcp.MCP_PATH,
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "manage_toolset", "arguments": {"tools": ["_synthetic_write_tool"]}},
                    },
                    headers={**hdr_a, "Mcp-Session-Id": sid_a},
                )
                self.assertTrue(r_desc.json()["result"]["isError"])
                self.assertEqual(r_desc.json()["result"]["structuredContent"]["error"]["status"], 403)

                r_inv = client.post(
                    mcp.MCP_PATH,
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "invoke_tool", "arguments": {"name": "_synthetic_write_tool", "arguments": {}}},
                    },
                    headers={**hdr_a, "Mcp-Session-Id": sid_a},
                )
                self.assertTrue(r_inv.json()["result"]["isError"])
                self.assertEqual(r_inv.json()["result"]["structuredContent"]["error"]["status"], 403)
        finally:
            cfg["api"]["keys"] = orig_keys
            cfg["api"]["allow_writes"] = orig_writes

        # OAuth isolation across clients/scopes + seamless token refresh for same (sub, client_id, scopes)
        with tempfile.TemporaryDirectory() as tmp:
            oauth_dir = Path(tmp) / "oauth-data"
            with patch.dict(
                os.environ,
                {
                    "API_OAUTH_ENABLED": "1",
                    "API_OAUTH_ISSUER": "https://kernelinfo.org",
                    "API_OAUTH_DATA_DIR": str(oauth_dir),
                    "API_ALLOW_WRITES": "1",
                    "API_KEYS": json.dumps(
                        {
                            "alice": {"key": "alice-k", "scopes": ["read", "nodemap:write"]},
                            "bob": {"key": "bob-k", "scopes": ["read"]},
                        }
                    ),
                },
            ):
                core_config.reset_config()
                core_config.init_config(self.cfg_path)
                tok_alice_1, _ = oauth_manager.issue_access_token(
                    issuer="https://kernelinfo.org", sub="alice", aud="https://kernelinfo.org/api/mcp",
                    client_id="client-1", scopes=["read"], ttl=3600,
                )
                tok_alice_refreshed, _ = oauth_manager.issue_access_token(
                    issuer="https://kernelinfo.org", sub="alice", aud="https://kernelinfo.org/api/mcp",
                    client_id="client-1", scopes=["read"], ttl=3600,
                )
                tok_alice_rw, _ = oauth_manager.issue_access_token(
                    issuer="https://kernelinfo.org", sub="alice", aud="https://kernelinfo.org/api/mcp",
                    client_id="client-1", scopes=["read", "nodemap:write"], ttl=3600,
                )
                tok_bob, _ = oauth_manager.issue_access_token(
                    issuer="https://kernelinfo.org", sub="bob", aud="https://kernelinfo.org/api/mcp",
                    client_id="client-1", scopes=["read"], ttl=3600,
                )
                sid_alice = self.client.post(
                    mcp.MCP_PATH,
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    headers={"Authorization": f"Bearer {tok_alice_1}"},
                ).headers["mcp-session-id"]
                # Refreshed token for same (sub, client_id, scopes) succeeds
                self.assertEqual(
                    self.client.post(
                        mcp.MCP_PATH,
                        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                        headers={"Authorization": f"Bearer {tok_alice_refreshed}", "Mcp-Session-Id": sid_alice},
                    ).status_code,
                    200,
                )
                # Different scopes or different subject are rejected with 403
                self.assertEqual(
                    self.client.post(
                        mcp.MCP_PATH,
                        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
                        headers={"Authorization": f"Bearer {tok_alice_rw}", "Mcp-Session-Id": sid_alice},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(
                        mcp.MCP_PATH,
                        json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
                        headers={"Authorization": f"Bearer {tok_bob}", "Mcp-Session-Id": sid_alice},
                    ).status_code,
                    403,
                )
            core_config.reset_config()
            core_config.init_config(self.cfg_path)

    def test_core_on_demand_schema_discovery_and_invoke_tool_fallback(self) -> None:
        """From a default `core` connection (even stateless), inspect nodemap schemas and invoke nodemap tools directly."""
        # 1. Inspect current core toolset + unloaded toolsets summary
        info = self.assertToolOk(self.call("manage_toolset", {}))
        self.assertEqual(info["active_toolset"], "core")
        self.assertFalse(info["session_active"])
        self.assertIn("nodemap", info["unloaded_toolsets"])
        self.assertIn("preview_nodemap_canvas", info["unloaded_toolsets"]["nodemap"])

        # 2. Stateless switching fails cleanly with 400 + actionable hint
        err_sw = self.assertToolError(self.call("manage_toolset", {"toolset": "nodemap"}), 400)
        self.assertEqual(err_sw["detail"]["code"], "stateless_session")

        # 3. On-demand schema discovery for `nodemap` toolset from `core` excludes already-loaded core tools unless include_loaded=True
        desc = self.assertToolOk(self.call("manage_toolset", {"describe_toolset": "nodemap"}))
        schema_by_name = {s["name"]: s for s in desc["schemas"]}
        self.assertEqual(
            set(schema_by_name),
            {"get_nodemap_struct", "get_nodemap_canvas", "preview_nodemap_canvas", "inspect_nodemap_hierarchy"},
        )
        self.assertNotIn("manage_toolset", schema_by_name)
        self.assertNotIn("invoke_tool", schema_by_name)
        self.assertNotIn("tools", desc)
        self.assertIn("inputSchema", schema_by_name["preview_nodemap_canvas"])

        desc_with_loaded = self.assertToolOk(
            self.call("manage_toolset", {"describe_toolset": "nodemap", "include_loaded": True})
        )
        self.assertIn("manage_toolset", {s["name"] for s in desc_with_loaded["schemas"]})
        self.assertIn("invoke_tool", {s["name"] for s in desc_with_loaded["schemas"]})

        desc_one = self.assertToolOk(self.call("manage_toolset", {"tools": "get_nodemap_struct"}))
        self.assertEqual([s["name"] for s in desc_one["schemas"]], ["get_nodemap_struct"])

        # 4. Invoke nodemap tools directly from `core` without switching toolsets or reloading tools/list
        preview = self.assertToolOk(
            self.call(
                "invoke_tool",
                {
                    "name": "preview_nodemap_canvas",
                    "arguments": {
                        "name": "On-Demand Preview",
                        "version": "v3.0",
                        "ops": [
                            {
                                "op": "add_nodes",
                                "hydrate": True,
                                "nodes": [{"id": "n1", "type": "struct", "data": {"name": "foo", "hint": "include/linux/foo.h"}}],
                            }
                        ],
                        "export_format": "dot",
                    },
                },
            )
        )
        self.assertEqual(preview["node_count"], 1)
        self.assertIn("digraph NodeMap", preview["export"])

        struct_res = self.assertToolOk(
            self.call(
                "invoke_tool",
                {
                    "name": "get_nodemap_struct",
                    "arguments": {"name": "foo", "path": "include/linux/foo.h"},
                },
            )
        )
        self.assertEqual(struct_res["name"], "foo")

        # 5. Error handling: unknown tool (404), recursive invoke_tool (400), disabled repo feature (403), invalid args (422)
        self.assertToolError(self.call("invoke_tool", {"name": "does_not_exist", "arguments": {}}), 404)
        self.assertToolError(self.call("invoke_tool", {"name": "invoke_tool", "arguments": {"name": "get_tree"}}), 400)
        self.assertToolError(
            self.call("invoke_tool", {"name": "get_callgraph", "arguments": {"function": "a", "to": "b"}, "repo": "man-pages"}),
            403,
        )
        self.assertToolError(
            self.call("invoke_tool", {"name": "preview_nodemap_canvas", "arguments": {"export_format": "invalid_fmt"}}),
            422,
        )
        self.assertToolError(self.call("manage_toolset", {"tools": ["does_not_exist"]}), 404)
        self.assertToolError(self.call("manage_toolset", {"tools": ["get_callgraph"], "repo": "man-pages"}), 403)

    def test_capabilities_metadata_stateful_vs_stateless_and_disabled(self) -> None:
        # 1. REST /api/v1/capabilities reports stateful support + stateless_fallback
        rest_caps = self.client.get("/api/v1/capabilities", headers=self.auth).json()
        self.assertFalse(rest_caps["mcp"]["stateless"])
        self.assertTrue(rest_caps["mcp"]["stateless_fallback"])
        self.assertTrue(rest_caps["mcp"]["list_changed"])
        self.assertEqual(rest_caps["mcp"]["session"]["header"], "Mcp-Session-Id")
        self.assertTrue(rest_caps["mcp"]["session"]["enabled"])
        self.assertFalse(rest_caps["mcp"]["session"]["active"])
        self.assertTrue(rest_caps["mcp"]["session"]["delete_supported"])

        # 2. Stateless MCP call (no Mcp-Session-Id) reports stateless=True, session.active=False
        stateless_caps = self.assertToolOk(self.call("get_capabilities", {}))
        self.assertTrue(stateless_caps["mcp"]["stateless"])
        self.assertTrue(stateless_caps["mcp"]["stateless_fallback"])
        self.assertFalse(stateless_caps["mcp"]["session"]["active"])

        # 3. Stateful MCP session reports stateless=False, session.active=True, and reflects switched toolset/tools count
        sid = self.rpc("initialize", {}).headers["mcp-session-id"]
        hdrs = {**self.auth, "Mcp-Session-Id": sid}
        stateful_caps = self.client.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_capabilities", "arguments": {}}},
            headers=hdrs,
        ).json()["result"]["structuredContent"]
        self.assertFalse(stateful_caps["mcp"]["stateless"])
        self.assertTrue(stateful_caps["mcp"]["session"]["active"])
        self.assertTrue(stateful_caps["mcp"]["list_changed"])
        self.assertEqual(stateful_caps["mcp"]["toolset"], "core")
        self.assertEqual(stateful_caps["mcp"]["tools"], len(mcp.visible_tools(toolset="core")))

        self.client.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "manage_toolset", "arguments": {"toolset": "all"}}},
            headers=hdrs,
        )
        all_caps = self.client.post(
            mcp.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_capabilities", "arguments": {}}},
            headers=hdrs,
        ).json()["result"]["structuredContent"]
        self.assertEqual(all_caps["mcp"]["toolset"], "all")
        self.assertEqual(all_caps["mcp"]["tools"], len(mcp.visible_tools(toolset="all")))

        # 4. Sessions disabled: initialize omits Mcp-Session-Id and sets listChanged=False; REST reports stateless=True
        cfg = core_config.get_config()
        orig = copy.deepcopy(cfg["api"].get("mcp_sessions"))
        try:
            cfg["api"].setdefault("mcp_sessions", {})["enabled"] = False
            r_dis = self.rpc("initialize", {})
            self.assertFalse(r_dis.json()["result"]["capabilities"]["tools"]["listChanged"])
            self.assertNotIn("mcp-session-id", {k.lower() for k in r_dis.headers})
            rest_dis = self.client.get("/api/v1/capabilities", headers=self.auth).json()
            self.assertTrue(rest_dis["mcp"]["stateless"])
            self.assertFalse(rest_dis["mcp"]["list_changed"])
            self.assertFalse(rest_dis["mcp"]["session"]["enabled"])
        finally:
            cfg["api"]["mcp_sessions"] = orig

    def test_compare_revisions_and_insights_removals_and_commit_filters(self) -> None:
        # 1. compare_revisions(kind="tree") with change_type/group_by + kind="maintainers" + kind="kconfig"
        with patch.object(v1_router._diff_service, "get_versions_diff", return_value={
            "v1": "v3.0",
            "v2": "master",
            "summary": {"added_count": 1, "removed_count": 1, "modified_count": 0, "renamed_count": 0, "unchanged_count": 0},
            "removed_dirs": [{"dir": "drivers/old", "removed_files": 1}],
            "changes": [
                {"type": "added", "file_path": "drivers/new/a.c"},
                {"type": "deleted", "file_path": "drivers/old/b.c"},
            ],
        }), patch.object(v1_router._diff_service, "get_maintainers_diff", return_value={
            "v1": "v3.0",
            "v2": "master",
            "summary": {"removed": 1, "added": 0, "renamed": 1, "changed": 0, "files_removed_sections": 0},
            "removed": [{"name": "OLD SUB", "status": "Maintained", "files": ["drivers/old/"], "maintainers": []}],
            "added": [],
            "renamed": [{"kind": "renamed", "old_name": "GOOGLE FIRMWARE", "new_name": "COREBOOT FIRMWARE", "reasons": ["shared_patterns"], "files_before": [], "files_after": []}],
            "changed": [],
        }), patch.object(v1_router._diff_service, "get_kconfig_diff", return_value={
            "v1": "v3.0",
            "v2": "master",
            "summary": {"added": 1, "removed": 2, "changed": 0},
            "added": ["A1"],
            "removed": ["R1", "R2"],
            "changed": [],
            "symbols": [
                {"name": "A1", "change": "added", "before": [], "after": [{"file": "Kconfig", "prompt": "A1"}]},
                {"name": "R1", "change": "removed", "before": [{"file": "Kconfig", "prompt": "R1"}], "after": []},
                {"name": "R2", "change": "removed", "before": [{"file": "Kconfig", "prompt": "R2"}], "after": []},
            ],
            "files": [],
            "unindexed_files": [],
        }):
            tree_rem = self.assertToolOk(self.call("compare_revisions", {
                "version_a": "v3.0", "version_b": "master", "kind": "tree", "change_type": "removed", "path": "drivers/old",
            }))
            self.assertEqual(tree_rem["total"], 1)
            self.assertEqual(tree_rem["changes"][0]["file_path"], "drivers/old/b.c")

            maint = self.assertToolOk(self.call("compare_revisions", {
                "version_a": "v3.0", "version_b": "master", "kind": "maintainers", "change": "removed",
            }))
            self.assertEqual([x["name"] for x in maint["removed"]], ["OLD SUB"])

            kc = self.assertToolOk(self.call("compare_revisions", {
                "version_a": "v3.0", "version_b": "master", "kind": "kconfig", "change": "removed", "limit": 1, "offset": 1,
            }))
            self.assertEqual(kc["total"], 2)
            self.assertEqual(kc["removed"], ["R2"])

        # 2. get_release_insights(kind="removals") + compact MCP projection (commits capped to 5 unless verbose=True)
        long_commits = [{"commit_hash": f"{i:040x}", "subject": f"rm {i}"} for i in range(8)]
        long_dirs = [{"dir": f"drivers/old/d{i}", "removed_files": 1} for i in range(12)]
        fake_rem = {
            "state": "done",
            "result": {
                "version_a": "v3.0",
                "version_b": "v3.1-rc1",
                "commit_a": "1" * 40,
                "commit_b": "2" * 40,
                "summary": {"removed_subsystems": 1, "removed_parts_subsystems": 0, "renamed_or_moved": 1},
                "removed_subsystems": [{
                    "name": "OLD SUB",
                    "deleted_files_count": 12,
                    "lines_removed": 300,
                    "removed_dirs": long_dirs,
                    "commits": long_commits,
                    "deleted_files": ["drivers/old/d0/a.c"],
                }],
                "removed_parts": [],
                "renamed_or_moved": [{"kind": "renamed", "old_name": "A", "new_name": "B"}],
            },
        }
        with patch("webapp.backend.services.insights_service.release_removals", return_value=fake_rem):
            compact = self.assertToolOk(self.call("get_release_insights", {
                "kind": "removals", "version": "v3.1-rc1",
            }))
            self.assertEqual(len(compact["removed_subsystems"][0]["commits"]), 5)
            self.assertEqual(compact["removed_subsystems"][0]["commits_total"], 8)
            self.assertEqual(len(compact["removed_subsystems"][0]["removed_dirs"]), 10)
            self.assertNotIn("deleted_files", compact["removed_subsystems"][0])

            full = self.assertToolOk(self.call("get_release_insights", {
                "kind": "removals", "version_a": "v3.0", "version_b": "v3.1-rc1", "include_files": True, "verbose": True,
            }))
            self.assertEqual(len(full["removed_subsystems"][0]["commits"]), 8)
            self.assertEqual(full["removed_subsystems"][0]["deleted_files"], ["drivers/old/d0/a.c"])

        # 3. query_commits MCP exposes diff_filter & sort
        with patch("api.routers.v1.run_commit_query", return_value={
            "version": "v3.0", "page": 1, "limit": 25, "total": 1, "has_more": False, "range": "v2.6..v3.0",
            "commits": [{"commit_hash": "e" * 40, "subject": "drop x", "lines_removed": 25}],
        }) as mock_cq:
            qc = self.assertToolOk(self.call("query_commits", {
                "range": "v2.6..v3.0", "diff_filter": "D", "merges": "none", "sort": "lines_removed",
            }))
            self.assertEqual(qc["commits"][0]["lines_removed"], 25)
            self.assertEqual(mock_cq.call_args.kwargs["diff_filter"], "D")
            self.assertEqual(mock_cq.call_args.kwargs["sort"], "lines_removed")


if __name__ == "__main__":
    unittest.main()
