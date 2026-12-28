"""Model Context Protocol server over stdio: newline-delimited JSON-RPC 2.0.

One JSON object per line on stdin, one JSON object per line on stdout (not
Content-Length framing).  stdout carries protocol messages only; all logging
goes to stderr.  The loop never crashes on malformed input:

* blank lines are ignored;
* lines longer than 8 MiB are drained and answered with a -32700 parse error;
* invalid UTF-8 and invalid JSON become -32700 parse errors with id null;
* structurally invalid requests become -32600;
* unknown request methods become -32601; unknown notifications are ignored;
* EOF exits cleanly with status 0.
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any, BinaryIO, Callable, Optional

from . import __version__
from .tools import call_tool, has_tool, list_tools
from .workspace import Workspace, ensure_workspace

SERVER_NAME = "sydia-package-mcp"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_LINE_BYTES = 8 * 1024 * 1024

RESOURCE_URI = "sydia-package://templates/control"
RESOURCE_TEMPLATE = """\
Package: com.example.mytweak
Name: My Tweak
Version: 1.0.0
Architecture: iphoneos-arm64
Maintainer: Your Name <you@example.com>
Author: Your Name <you@example.com>
Section: Tweaks
Depiction: https://example.com/depiction/mytweak
Homepage: https://example.com/mytweak
Icon: https://example.com/icon.png
Description: Short one-line synopsis shown in package lists
 Longer description text. Every continuation line starts with one space.
 .
 A line containing only " ." starts a new paragraph.
 Installed-Size is added (or replaced) automatically when the package is built.
"""


def _encode(obj: dict[str, Any]) -> str:
    # ensure_ascii keeps output pure ASCII so arbitrary strings (even ones
    # containing lone surrogates) can always be written as UTF-8.
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def result_response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _valid_id(value: Any) -> bool:
    return value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


class MCPServer:
    """Stateful JSON-RPC dispatcher for one workspace."""

    def __init__(
        self,
        workspace: Workspace | str,
        *,
        version: str = __version__,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.workspace = ensure_workspace(workspace)
        self.version = version
        self.client_info: Optional[dict[str, Any]] = None
        self._log = log

    def log(self, message: str) -> None:
        if self._log is not None:
            self._log(f"[{SERVER_NAME}] {message}")
        else:
            print(f"[{SERVER_NAME}] {message}", file=sys.stderr, flush=True)

    # -- line handling -----------------------------------------------------

    def handle_line(self, raw: bytes) -> Optional[str]:
        """Handle one input line (without the trailing newline).

        Returns the serialized JSON-RPC response (no trailing newline) or
        ``None`` when no reply is due (blank line, notification).
        """

        stripped = bytes(raw).strip(b" \t\r\n")
        if not stripped:
            return None
        try:
            text = stripped.decode("utf-8")
        except UnicodeDecodeError as exc:
            return _encode(error_response(None, -32700, f"Parse error: invalid UTF-8 ({exc.reason})"))
        try:
            message = json.loads(text)
        except json.JSONDecodeError as exc:
            return _encode(error_response(None, -32700, f"Parse error: {exc.msg} (line {exc.lineno}, column {exc.colno})"))
        except (ValueError, RecursionError):
            return _encode(error_response(None, -32700, "Parse error: invalid JSON"))
        try:
            response = self._handle_message(message)
        except Exception as exc:  # last line of defence: never crash on a message
            traceback.print_exc(file=sys.stderr)
            return _encode(error_response(None, -32603, f"Internal error: {type(exc).__name__}"))
        return None if response is None else _encode(response)

    # -- JSON-RPC structure ------------------------------------------------

    def _handle_message(self, message: Any) -> Optional[dict[str, Any]]:
        if not isinstance(message, dict):
            return error_response(None, -32600, "Invalid Request: expected a JSON object")

        has_id = "id" in message
        request_id = message.get("id")
        if has_id and not _valid_id(request_id):
            return error_response(None, -32600, "Invalid Request: 'id' must be a string, an integer or null")

        # Invalid requests are answered with id null: the message is not a
        # well-formed request, so its id is not trusted (mirrors -32700).
        if message.get("jsonrpc") != "2.0":
            return error_response(None, -32600, "Invalid Request: 'jsonrpc' must be exactly '2.0'")

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return error_response(None, -32600, "Invalid Request: 'method' must be a non-empty string")

        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if not has_id:
                return None
            return error_response(request_id, -32602, "Invalid params: expected an object")

        if not has_id:
            # Valid notification: never answered, unknown ones are ignored.
            self._handle_notification(method, params)
            return None

        return self._dispatch(method, params, request_id)

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "notifications/initialized":
            self.log("client initialized")
        else:
            self.log(f"ignoring notification '{method}'")

    def _dispatch(self, method: str, params: dict[str, Any], request_id: Any) -> dict[str, Any]:
        try:
            if method == "initialize":
                return result_response(request_id, self._initialize(params))
            if method == "ping":
                return result_response(request_id, {})
            if method == "tools/list":
                return result_response(request_id, {"tools": list_tools()})
            if method == "tools/call":
                return self._tools_call(params, request_id)
            if method == "resources/list":
                return result_response(request_id, self._resources_list())
            if method == "resources/read":
                return self._resources_read(params, request_id)
            if method == "notifications/initialized":
                return result_response(request_id, {})
            return error_response(request_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return error_response(request_id, -32603, f"Internal error: {type(exc).__name__}")

    # -- methods -----------------------------------------------------------

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            protocol_version = requested
        else:
            protocol_version = DEFAULT_PROTOCOL_VERSION
        client_info = params.get("clientInfo")
        self.client_info = client_info if isinstance(client_info, dict) else None
        return {
            "protocolVersion": protocol_version,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {"name": SERVER_NAME, "version": self.version},
        }

    def _tools_call(self, params: dict[str, Any], request_id: Any) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return error_response(request_id, -32602, "Invalid params: 'name' must be a non-empty string")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return error_response(request_id, -32602, "Invalid params: 'arguments' must be an object")
        if not has_tool(name):
            return error_response(request_id, -32602, f"Unknown tool: {name}")
        return result_response(request_id, call_tool(self.workspace, name, arguments))

    def _resources_list(self) -> dict[str, Any]:
        return {
            "resources": [
                {
                    "uri": RESOURCE_URI,
                    "name": "control template",
                    "description": "Annotated example control file for a jailbreak package (valid deb822 text).",
                    "mimeType": "text/plain",
                }
            ]
        }

    def _resources_read(self, params: dict[str, Any], request_id: Any) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return error_response(request_id, -32602, "Invalid params: 'uri' must be a non-empty string")
        if uri != RESOURCE_URI:
            return error_response(request_id, -32002, f"Resource not found: {uri}")
        return result_response(
            request_id,
            {"contents": [{"uri": RESOURCE_URI, "mimeType": "text/plain", "text": RESOURCE_TEMPLATE}]},
        )


# ---------------------------------------------------------------------------
# stdio transport
# ---------------------------------------------------------------------------


def read_bounded_line(stream: BinaryIO, limit: int) -> tuple[bytes, str]:
    """Read one newline-terminated line of at most *limit* bytes.

    Returns ``(content, status)`` where status is ``"ok"``, ``"eof"`` or
    ``"too_long"``.  Oversized lines are drained up to the next newline (or
    EOF) without buffering them, so memory stays bounded.
    """

    raw = stream.readline(limit + 2)
    if raw == b"":
        return b"", "eof"
    if raw.endswith(b"\n"):
        content = raw[:-1]
        if len(content) <= limit:
            return content, "ok"
        # The newline was already consumed, so the next line is still intact.
        return b"", "too_long"
    if len(raw) <= limit:
        # Final line without a trailing newline, still within the limit.
        return raw, "ok"
    # Oversized and no newline seen yet: consume the remainder of the line in
    # bounded chunks so the stream is positioned at the next line.
    while True:
        chunk = stream.readline(65536)
        if not chunk or chunk.endswith(b"\n"):
            break
    return b"", "too_long"


def serve_stdio(server: MCPServer, stdin: BinaryIO, stdout: BinaryIO) -> int:
    """Run the JSON-RPC loop until EOF; returns the process exit code (0)."""

    too_long_message = _encode(
        error_response(None, -32700, f"Parse error: request line exceeds the {MAX_LINE_BYTES}-byte limit")
    )
    while True:
        try:
            content, status = read_bounded_line(stdin, MAX_LINE_BYTES)
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        except OSError as exc:
            server.log(f"stdin read error: {exc}")
            return 0
        if status == "eof":
            return 0
        if status == "too_long":
            line: Optional[str] = too_long_message
        else:
            try:
                line = server.handle_line(content)
            except Exception as exc:  # handle_line already guards; belt and braces
                traceback.print_exc(file=sys.stderr)
                line = _encode(error_response(None, -32603, f"Internal error: {type(exc).__name__}"))
        if line is None:
            continue
        try:
            stdout.write(line.encode("utf-8") + b"\n")
            stdout.flush()
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        except OSError as exc:
            server.log(f"stdout write error: {exc}")
            return 0
