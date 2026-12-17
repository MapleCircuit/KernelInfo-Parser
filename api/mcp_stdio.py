"""api/mcp_stdio.py - Local stdio transport for the KernelInfo-Parser MCP server.

Reads newline-delimited JSON-RPC 2.0 messages from stdin and writes one JSON-RPC response per line to
stdout, sharing the dispatcher and tool registry of `POST /api/mcp` (`api/mcp.py`) and the lifecycle
cleanup of the HTTP service (`api/app.py` `startup_resources()` / `shutdown_resources()`):

    python3 api/mcp_stdio.py [-c config.json] [--repo NAME] [--toolset {core,nodemap,all}]

stdout carries JSON-RPC frames only: file descriptor 1 is redirected to stderr before anything else is
imported, so logging, `print()`, warnings, and child processes all land on stderr.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="KernelInfo-Parser MCP server (stdio transport)")
    parser.add_argument("-c", "--config", type=str, default=None, help="Path to config.json file")
    parser.add_argument("--repo", type=str, default=None, help="Default repository for tool calls")
    parser.add_argument(
        "--toolset",
        type=str,
        choices=("core", "nodemap", "all"),
        default="core",
        help="MCP toolset profile to expose (core, nodemap, or all; default: core)",
    )
    parser.add_argument(
        "--allow-writes",
        dest="allow_writes",
        action="store_true",
        default=False,
        help="Enable write-scoped MCP tools (nodemap:write) for this stdio session",
    )
    return parser.parse_args(argv)


def claim_stdout() -> BinaryIO:
    """Reserve the real stdout for JSON-RPC frames and point fd 1 and `sys.stdout` at stderr."""
    sys.stdout.flush()
    frame_fd = os.dup(sys.stdout.fileno())
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    return os.fdopen(frame_fd, "wb")


def encode_frame(response: Any) -> bytes:
    """One newline-terminated JSON-RPC frame (compact JSON never contains a raw newline)."""
    return (json.dumps(response, ensure_ascii=False, separators=(",", ":"), default=str) + "\n").encode("utf-8")


def read_lines(stream: BinaryIO, limit: int) -> Iterator[bytes]:
    """Lines of `stream`; a line longer than `limit` bytes is yielded truncated to `limit + 1` and its rest skipped."""
    while True:
        line = stream.readline(limit + 1)
        if not line:
            return
        if len(line) > limit and not line.endswith(b"\n"):
            rest = line
            while rest and not rest.endswith(b"\n"):
                rest = stream.readline(limit + 1)
        yield line


def serve(
    lines: Iterable[bytes | str],
    out: BinaryIO,
    *,
    allow_writes: bool | None = None,
    toolset: str | None = None,
) -> None:
    """Dispatch each non-blank stdin line and write its response (notifications produce no output)."""
    from api.config import (
        get_api_server_config,
        get_default_mcp_toolset,
        reset_allow_writes_override,
        set_allow_writes_override,
    )
    from api.mcp import (
        INVALID_REQUEST,
        MAX_BODY_BYTES,
        handle_raw,
        mcp_session_context,
        progress_emitter_context,
        reset_active_mcp_toolset,
        set_active_mcp_toolset,
    )
    from api.security import reset_active_api_scopes, set_active_api_scopes
    from core.config import get_config

    out_lock = threading.Lock()

    def _write_frame(frame: Any) -> None:
        encoded = encode_frame(frame)
        with out_lock:
            out.write(encoded)
            out.flush()

    def _emit_tools_list_changed(_new_toolset: str) -> None:
        _write_frame({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    eff_toolset = toolset if toolset is not None else get_default_mcp_toolset()
    # Clear any ambient static override so `get_active_mcp_toolset()` follows the mutable stdio session.
    toolset_token = set_active_mcp_toolset(None, clear=True)
    override_token = set_allow_writes_override(bool(allow_writes)) if allow_writes is not None else None
    prev_cfg_allow: Any = None
    api_sec: dict[str, Any] | None = None
    if allow_writes is True:
        api_sec = get_config().setdefault("api", {})
        prev_cfg_allow = api_sec.get("allow_writes", False)
        api_sec["allow_writes"] = True

    writes_enabled = bool(get_api_server_config().get("allow_writes", False))
    active_scopes = frozenset({"read", "nodemap:write"}) if writes_enabled else frozenset({"read"})
    scope_token = set_active_api_scopes(active_scopes)

    try:
        with (
            mcp_session_context(
                mode="stdio",
                toolset=eff_toolset,
                read_only=not writes_enabled,
                allow_writes=writes_enabled,
                on_toolset_changed=_emit_tools_list_changed,
            ),
            progress_emitter_context(_write_frame),
        ):
            for line in lines:
                raw = line.rstrip(b"\r\n") if isinstance(line, (bytes, bytearray)) else line.rstrip("\r\n")
                if len(raw) > MAX_BODY_BYTES:
                    response: Any = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": INVALID_REQUEST, "message": "Message too large."},
                    }
                else:
                    text = raw.strip()
                    if not text:
                        continue
                    response = handle_raw(text)
                if response is not None:
                    _write_frame(response)
    finally:
        if api_sec is not None:
            api_sec["allow_writes"] = prev_cfg_allow
        reset_allow_writes_override(override_token)
        reset_active_api_scopes(scope_token)
        reset_active_mcp_toolset(toolset_token)


def _terminate(_signum: int, _frame: Any) -> None:
    raise SystemExit(0)


def main(argv: list[str] | None = None) -> int:
    out = claim_stdout()
    signal.signal(signal.SIGTERM, _terminate)
    args = parse_args(argv)
    if args.config:
        from api.config import apply_config_file

        try:
            apply_config_file(args.config)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    from api.app import shutdown_resources, startup_resources
    from api.config import (
        get_default_mcp_toolset,
        refresh_default_repo_dir,
        reset_active_repository,
        set_active_repository,
    )
    from api.mcp import MAX_BODY_BYTES
    from core.logging_setup import setup_api_logging

    raw_argv = sys.argv[1:] if argv is None else list(argv)
    explicit_toolset = any(a == "--toolset" or a.startswith("--toolset=") for a in raw_argv)

    token = None
    try:
        refresh_default_repo_dir()
        setup_api_logging(capture_stdio=False)
        if args.repo:
            token = set_active_repository(args.repo.strip())
            if token is None:
                print(f"Unknown repository: {args.repo!r}", file=sys.stderr)
                return 2
        startup_resources()
        serve(
            read_lines(sys.stdin.buffer, MAX_BODY_BYTES),
            out,
            allow_writes=True if args.allow_writes else None,
            toolset=args.toolset if explicit_toolset else get_default_mcp_toolset(),
        )
    except KeyboardInterrupt:
        pass
    finally:
        reset_active_repository(token)
        shutdown_resources()
        out.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
