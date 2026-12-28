"""Direct protocol tests for the MCP stdio server (in-process streams)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest

import helpers
from sydia_package_mcp import __version__
from sydia_package_mcp.control import validate_control
from sydia_package_mcp.protocol import (
    DEFAULT_PROTOCOL_VERSION,
    MAX_LINE_BYTES,
    RESOURCE_URI,
    RESOURCE_TEMPLATE,
    SERVER_NAME,
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPServer,
    serve_stdio,
)
from sydia_package_mcp.workspace import Workspace


def rpc(method: str, params=None, request_id=1, **extra) -> dict:
    msg = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        msg["params"] = params
    msg.update(extra)
    return msg


def tool_call(name: str, arguments, request_id=1) -> dict:
    return rpc("tools/call", {"name": name, "arguments": arguments}, request_id=request_id)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ws = Workspace(self.tmp)
        self.server = MCPServer(self.ws, log=lambda message: None)

    def tearDown(self):
        self._tmp.cleanup()

    def exchange(self, payload: bytes) -> tuple[list[dict], int]:
        out = io.BytesIO()
        code = serve_stdio(self.server, io.BytesIO(payload), out)
        raw = out.getvalue()
        self.assertTrue(raw == b"" or raw.endswith(b"\n"))
        responses = []
        for line in raw.split(b"\n"):
            if not line:
                continue
            decoded = line.decode("utf-8")
            msg = json.loads(decoded)
            self.assertIsInstance(msg, dict)
            self.assertEqual(msg["jsonrpc"], "2.0")
            self.assertIn("id", msg)
            self.assertTrue(("result" in msg) != ("error" in msg), msg)
            responses.append(msg)
        return responses, code

    def send(self, *messages: dict) -> tuple[list[dict], int]:
        payload = b"".join(json.dumps(m).encode("utf-8") + b"\n" for m in messages)
        return self.exchange(payload)

    def tool(self, name: str, arguments, request_id=1) -> dict:
        responses, code = self.send(tool_call(name, arguments, request_id))
        self.assertEqual(code, 0)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["id"], request_id)
        self.assertIn("result", responses[0], responses[0])
        return responses[0]["result"]

    # -- initialize / ping ---------------------------------------------------

    def test_initialize_negotiates_protocol_version(self):
        self.assertEqual(SUPPORTED_PROTOCOL_VERSIONS, ("2025-06-18", "2025-03-26", "2024-11-05"))
        cases = [
            ("2025-06-18", "2025-06-18"),
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("2025-11-25", DEFAULT_PROTOCOL_VERSION),
            ("1999-01-01", DEFAULT_PROTOCOL_VERSION),
            (None, DEFAULT_PROTOCOL_VERSION),
            (123, DEFAULT_PROTOCOL_VERSION),
        ]
        for requested, expected in cases:
            with self.subTest(requested=requested):
                params = {"capabilities": {}, "clientInfo": {"name": "unit-test", "version": "0.0"}}
                if requested is not None:
                    params["protocolVersion"] = requested
                responses, code = self.send(rpc("initialize", params, "init-1"))
                self.assertEqual(code, 0)
                self.assertEqual(len(responses), 1)
                result = responses[0]["result"]
                self.assertEqual(responses[0]["id"], "init-1")
                self.assertEqual(result["protocolVersion"], expected)
                self.assertEqual(
                    result["capabilities"],
                    {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
                )
                self.assertEqual(result["serverInfo"], {"name": SERVER_NAME, "version": __version__})
                self.assertEqual(SERVER_NAME, "sydia-package-mcp")

    def test_initialize_without_params_is_lenient(self):
        responses, _ = self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(responses[0]["result"]["protocolVersion"], DEFAULT_PROTOCOL_VERSION)

    def test_ping(self):
        responses, code = self.send(rpc("ping", request_id=7))
        self.assertEqual(code, 0)
        self.assertEqual(responses, [{"jsonrpc": "2.0", "id": 7, "result": {}}])

    def test_ids_are_echoed_with_type(self):
        responses, _ = self.send(rpc("ping", request_id="abc"), rpc("ping", request_id=0), rpc("ping", request_id=12345678901234567890))
        self.assertEqual([r["id"] for r in responses], ["abc", 0, 12345678901234567890])

    # -- tools/list ----------------------------------------------------------

    def test_tools_list(self):
        responses, _ = self.send(rpc("tools/list"))
        tools = responses[0]["result"]["tools"]
        self.assertEqual(
            [t["name"] for t in tools],
            ["validate_control", "create_package", "build_package", "inspect_deb", "list_packages"],
        )
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertIsInstance(tool["description"], str)
                self.assertGreater(len(tool["description"]), 20)
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertIs(schema["additionalProperties"], False)
                self.assertIsInstance(schema["properties"], dict)
                for required in schema.get("required", []):
                    self.assertIn(required, schema["properties"])
                for prop_name, prop in schema["properties"].items():
                    self.assertIn(prop["type"], ("string", "object", "integer", "number", "boolean", "array"))
                    if prop["type"] == "string":
                        self.assertIn("maxLength", prop)
                        self.assertGreaterEqual(prop.get("minLength", 0), 0)
                if tool["name"] == "validate_control":
                    self.assertEqual(schema["required"], ["control"])
                    self.assertEqual(set(schema["properties"]), {"control"})
                if tool["name"] == "create_package":
                    self.assertEqual(set(schema["required"]), {"directory", "control"})
                    self.assertEqual(set(schema["properties"]), {"directory", "control", "files"})
                    self.assertEqual(schema["properties"]["files"]["additionalProperties"]["type"], "string")
                if tool["name"] == "build_package":
                    self.assertEqual(set(schema["required"]), {"directory"})
                    self.assertEqual(set(schema["properties"]), {"directory", "output"})
                if tool["name"] == "inspect_deb":
                    self.assertEqual(set(schema["properties"]), {"path"})
                if tool["name"] == "list_packages":
                    self.assertEqual(schema.get("required", []), [])
                    self.assertEqual(set(schema["properties"]), {"directory"})
        # JSON-serializable and stable.
        self.assertEqual(tools, json.loads(json.dumps(tools)))

    # -- resources -----------------------------------------------------------

    def test_resources_list_and_read(self):
        responses, _ = self.send(rpc("resources/list", request_id=1), rpc("resources/read", {"uri": RESOURCE_URI}, request_id=2))
        listing = responses[0]["result"]["resources"]
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["uri"], RESOURCE_URI)
        self.assertEqual(listing[0]["uri"], "sydia-package://templates/control")
        self.assertEqual(listing[0]["mimeType"], "text/plain")
        contents = responses[1]["result"]["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["uri"], RESOURCE_URI)
        self.assertEqual(contents[0]["mimeType"], "text/plain")
        self.assertEqual(contents[0]["text"], RESOURCE_TEMPLATE)
        # The advertised template is itself a valid control file with no warnings.
        result = validate_control(RESOURCE_TEMPLATE)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["warnings"], [])

    def test_resources_read_errors(self):
        responses, _ = self.send(rpc("resources/read", {"uri": "sydia-package://nope"}, request_id=1))
        self.assertEqual(responses[0]["error"]["code"], -32002)
        self.assertIsNone(responses[0].get("result"))
        for params in ({}, {"uri": ""}, {"uri": 5}):
            responses, _ = self.send(rpc("resources/read", params, request_id=2))
            self.assertEqual(responses[0]["error"]["code"], -32602, params)

    # -- notifications -------------------------------------------------------

    def test_notifications_get_no_reply_and_loop_continues(self):
        payload = (
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
            + b"\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/whatever", "params": {"x": 1}}).encode()
            + b"\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": [1, 2, 3]}).encode()
            + b"\n"
            + json.dumps(rpc("ping", request_id=5)).encode()
            + b"\n"
        )
        responses, code = self.exchange(payload)
        self.assertEqual(code, 0)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["id"], 5)

    def test_blank_lines_and_eof(self):
        payload = b"\n   \n\t\r\n" + json.dumps(rpc("ping", request_id=1)).encode() + b"\n\n\n"
        responses, code = self.exchange(payload)
        self.assertEqual(code, 0)
        self.assertEqual(len(responses), 1)
        responses, code = self.exchange(b"")
        self.assertEqual((responses, code), ([], 0))
        responses, code = self.exchange(b"\n\n   \n")
        self.assertEqual((responses, code), ([], 0))

    # -- JSON-RPC errors -----------------------------------------------------

    def test_parse_errors(self):
        cases = [b"not json\n", b"{bad\n", b'{"jsonrpc": "2.0",\n', b"\xff\xfe\n", b'{"a": "\xff"}\n', b"[" * 5000 + b"\n"]
        for payload in cases:
            with self.subTest(payload=payload[:20]):
                responses, code = self.exchange(payload)
                self.assertEqual(code, 0)
                self.assertEqual(len(responses), 1)
                self.assertIsNone(responses[0]["id"])
                self.assertEqual(responses[0]["error"]["code"], -32700)
                self.assertNotIn("result", responses[0])

    def test_invalid_request_cases(self):
        cases = [
            b"[]\n",
            b"123\n",
            b'"hello"\n',
            b"null\n",
            b"{}\n",
            b'{"jsonrpc": "1.0", "id": 1, "method": "ping"}\n',
            b'{"id": 1, "method": "ping"}\n',
            b'{"jsonrpc": "2.0", "id": 1}\n',
            b'{"jsonrpc": "2.0", "id": 1, "method": 42}\n',
            b'{"jsonrpc": "2.0", "id": 1, "method": ""}\n',
            b'{"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"}\n',
            b'{"jsonrpc": "2.0", "id": [1], "method": "ping"}\n',
            b'{"jsonrpc": "2.0", "id": true, "method": "ping"}\n',
            b'{"jsonrpc": "2.0", "id": 1.5, "method": "ping"}\n',
        ]
        for payload in cases:
            with self.subTest(payload=payload[:60]):
                responses, code = self.exchange(payload)
                self.assertEqual(code, 0)
                self.assertEqual(len(responses), 1)
                self.assertEqual(responses[0]["error"]["code"], -32600, responses[0])
                self.assertIsNone(responses[0]["id"])

    def test_notification_with_bad_jsonrpc_version_gets_error(self):
        # Structurally invalid messages are not valid notifications: they get id null errors.
        responses, _ = self.exchange(b'{"jsonrpc": "1.0", "method": "notifications/initialized"}\n')
        self.assertEqual(responses[0]["error"]["code"], -32600)
        self.assertIsNone(responses[0]["id"])

    def test_null_id_is_treated_as_a_request(self):
        responses, _ = self.exchange(b'{"jsonrpc": "2.0", "id": null, "method": "ping"}\n')
        self.assertEqual(responses, [{"jsonrpc": "2.0", "id": None, "result": {}}])

    def test_unknown_method(self):
        responses, _ = self.send(rpc("does/not/exist", request_id=9))
        self.assertEqual(responses[0]["error"]["code"], -32601)
        self.assertIn("does/not/exist", responses[0]["error"]["message"])
        self.assertEqual(responses[0]["id"], 9)

    def test_non_object_params(self):
        responses, _ = self.exchange(b'{"jsonrpc": "2.0", "id": 3, "method": "ping", "params": [1, 2]}\n')
        self.assertEqual(responses[0]["error"]["code"], -32602)
        self.assertEqual(responses[0]["id"], 3)
        # A notification with bad params is still unanswered.
        responses, _ = self.exchange(b'{"jsonrpc": "2.0", "method": "ping", "params": [1, 2]}\n')
        self.assertEqual(responses, [])

    def test_tools_call_structural_errors(self):
        cases = [
            {},
            {"name": ""},
            {"name": 5},
            {"name": "no_such_tool", "arguments": {}},
            {"name": "validate_control", "arguments": []},
            {"name": "validate_control", "arguments": "x"},
            {"name": "__proto__", "arguments": {}},
        ]
        for params in cases:
            with self.subTest(params=params):
                responses, _ = self.send(rpc("tools/call", params, request_id=4))
                self.assertEqual(responses[0]["error"]["code"], -32602, responses[0])
                self.assertEqual(responses[0]["id"], 4)

    def test_missing_arguments_defaults_to_empty_object(self):
        responses, _ = self.send(rpc("tools/call", {"name": "list_packages"}, request_id=1))
        result = responses[0]["result"]
        self.assertNotIn("isError", result)
        self.assertEqual(result["structuredContent"], {"directory": "dist", "packages": [], "count": 0})

    # -- line bounds ---------------------------------------------------------

    def test_line_at_limit_is_accepted_and_over_limit_is_rejected(self):
        prefix = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"'
        suffix = b'"}}'
        pad_len = MAX_LINE_BYTES - len(prefix) - len(suffix)
        at_limit = prefix + b"x" * pad_len + suffix
        self.assertEqual(len(at_limit), MAX_LINE_BYTES)
        over_limit = prefix + b"x" * (pad_len + 1) + suffix
        self.assertEqual(len(over_limit), MAX_LINE_BYTES + 1)

        # Oversized line, followed by a normal request: parse error for the first, result for the second.
        responses, code = self.exchange(over_limit + b"\n" + json.dumps(rpc("ping", request_id=2)).encode() + b"\n")
        self.assertEqual(code, 0)
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertIsNone(responses[0]["id"])
        self.assertIn("exceeds", responses[0]["error"]["message"])
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

        responses, code = self.exchange(at_limit + b"\n")
        self.assertEqual(code, 0)
        self.assertEqual(responses, [{"jsonrpc": "2.0", "id": 1, "result": {}}])

    def test_oversized_line_without_trailing_newline_then_eof(self):
        over = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + b"x" * (MAX_LINE_BYTES + 10) + b'"}}'
        responses, code = self.exchange(over)
        self.assertEqual(code, 0)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["error"]["code"], -32700)

    def test_error_in_one_message_does_not_stop_the_loop(self):
        payload = b"{bad\n" + json.dumps(rpc("nope")).encode() + b"\n" + json.dumps(rpc("ping", request_id=3)).encode() + b"\n"
        responses, code = self.exchange(payload)
        self.assertEqual(code, 0)
        self.assertEqual([r["error"]["code"] if "error" in r else None for r in responses[:2]], [-32700, -32601])
        self.assertEqual(responses[2], {"jsonrpc": "2.0", "id": 3, "result": {}})

    # -- tool argument validation (isError results) --------------------------

    def assert_tool_error(self, name: str, arguments, needle: str = ""):
        result = self.tool(name, arguments)
        self.assertIs(result.get("isError"), True, result)
        self.assertNotIn("structuredContent", result)
        self.assertEqual(result["content"][0]["type"], "text")
        text = result["content"][0]["text"]
        self.assertIsInstance(text, str)
        self.assertGreater(len(text), 0)
        if needle:
            self.assertIn(needle, text)
        return result

    def assert_tool_ok(self, name: str, arguments) -> dict:
        result = self.tool(name, arguments)
        self.assertNotIn("isError", result, result)
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertIsInstance(result["structuredContent"], dict)
        return result["structuredContent"]

    def test_validate_control_tool(self):
        ok = self.assert_tool_ok("validate_control", {"control": helpers.VALID_CONTROL})
        self.assertTrue(ok["valid"])
        self.assertEqual(ok["fields"]["package"], "com.example.hello")

        bad = self.assert_tool_ok("validate_control", {"control": "Package: Bad Name\n"})
        self.assertFalse(bad["valid"])
        self.assertTrue(bad["errors"])

        empty = self.assert_tool_ok("validate_control", {"control": ""})
        self.assertFalse(empty["valid"])

        self.assert_tool_error("validate_control", {}, "control")
        self.assert_tool_error("validate_control", {"control": 123}, "string")
        self.assert_tool_error("validate_control", {"control": "x" * 300000}, "too long")
        self.assert_tool_error("validate_control", {"control": "x", "extra": 1}, "unknown argument")

    def test_argument_validation_errors(self):
        cases = [
            ("create_package", {"control": helpers.VALID_CONTROL}, "directory"),
            ("create_package", {"directory": "pkg"}, "control"),
            ("create_package", {"directory": "", "control": helpers.VALID_CONTROL}, "empty"),
            ("create_package", {"directory": 5, "control": helpers.VALID_CONTROL}, "string"),
            ("create_package", {"directory": "pkg", "control": 5}, "string"),
            ("create_package", {"directory": "pkg", "control": "x" * 300000}, "too long"),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "files": []}, "object"),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "files": {"a.txt": 5}}, "string"),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "files": {"../x": "x"}}, ".."),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "files": {"/abs": "x"}}, "relative"),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "files": {"a\x00b": "x"}}, "control"),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "files": {"a.txt": "x" * (4 * 1024 * 1024 + 1)}}, "too large"),
            ("create_package", {"directory": "pkg", "control": helpers.VALID_CONTROL, "bogus": 1}, "unknown argument"),
            ("create_package", {"directory": "a\x00b", "control": helpers.VALID_CONTROL}, "control"),
            ("create_package", {"directory": "a\nb", "control": helpers.VALID_CONTROL}, "control"),
            ("build_package", {}, "directory"),
            ("build_package", {"directory": "pkg", "output": 5}, "string"),
            ("build_package", {"directory": "pkg", "output": ""}, "empty"),
            ("build_package", {"directory": "pkg", "output": "a\x7fb.deb"}, "control"),
            ("build_package", {"directory": "pkg", "extra": True}, "unknown argument"),
            ("build_package", {"directory": 7}, "string"),
            ("inspect_deb", {}, "path"),
            ("inspect_deb", {"path": ""}, "empty"),
            ("inspect_deb", {"path": "a\x01b"}, "control"),
            ("inspect_deb", {"path": "x" * 5000}, "too long"),
            ("inspect_deb", {"path": "a.deb", "mode": "fast"}, "unknown argument"),
            ("list_packages", {"directory": 5}, "string"),
            ("list_packages", {"directory": ""}, "empty"),
            ("list_packages", {"nope": 1}, "unknown argument"),
        ]
        for name, arguments, needle in cases:
            with self.subTest(name=name, arguments=str(arguments)[:60]):
                self.assert_tool_error(name, arguments, needle)

    def test_tool_runtime_failures_are_is_error_results(self):
        # Paths escaping the workspace.
        self.assert_tool_error("build_package", {"directory": "../outside"}, "outside the workspace")
        self.assert_tool_error("create_package", {"directory": "../outside", "control": helpers.VALID_CONTROL}, "outside the workspace")
        self.assert_tool_error("inspect_deb", {"path": "/etc/passwd"}, "outside the workspace")
        self.assert_tool_error("inspect_deb", {"path": "../outside.deb"}, "outside the workspace")
        self.assert_tool_error("list_packages", {"directory": ".."}, "outside the workspace")
        # Missing paths inside the workspace.
        self.assert_tool_error("build_package", {"directory": "missing"}, "does not exist")
        self.assert_tool_error("inspect_deb", {"path": "missing.deb"}, "does not exist")
        self.assert_tool_error("list_packages", {"directory": "missing"}, "does not exist")
        # Validation failures.
        self.assert_tool_error("create_package", {"directory": "pkg", "control": "Package: X\n"}, "invalid")
        self.assert_tool_error("build_package", {"directory": "."}, "control")
        # Workspace root refused for create_package.
        self.assert_tool_error("create_package", {"directory": ".", "control": helpers.VALID_CONTROL}, "workspace root")
        # Nothing was created by the failing calls.
        self.assertEqual(os.listdir(self.ws.root), [])

    def test_end_to_end_tools_in_process(self):
        created = self.assert_tool_ok(
            "create_package",
            {
                "directory": "hello",
                "control": helpers.VALID_CONTROL,
                "files": {"Library/Hello/hello.txt": "hello\n"},
            },
        )
        self.assertEqual(created["directory"], "hello")
        self.assertTrue(created["validation"]["valid"])

        built = self.assert_tool_ok("build_package", {"directory": "hello"})
        self.assertEqual(built["path"], "dist/com.example.hello_1.0.0_iphoneos-arm64.deb")
        self.assertEqual(built["sha256"], helpers.sha256_hex(helpers.read_bytes(os.path.join(self.ws.root, built["path"]))))

        inspected = self.assert_tool_ok("inspect_deb", {"path": built["path"]})
        self.assertEqual(inspected["sha256"], built["sha256"])
        self.assertEqual(inspected["fields"]["package"], "com.example.hello")
        self.assertIn("./Library/Hello/hello.txt", inspected["files"])

        listed = self.assert_tool_ok("list_packages", {})
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["packages"][0]["sha256"], built["sha256"])

        # Custom output inside the workspace.
        custom = self.assert_tool_ok("build_package", {"directory": "hello", "output": "artifacts/custom.deb"})
        self.assertEqual(custom["path"], "artifacts/custom.deb")
        self.assertEqual(custom["sha256"], built["sha256"])

        self.assert_tool_error("build_package", {"directory": "hello", "output": "../escape.deb"}, "outside the workspace")
        self.assert_tool_error("inspect_deb", {"path": "not-a-deb.deb"}, "does not exist")
        with open(os.path.join(self.ws.root, "junk.deb"), "wb") as fh:
            fh.write(b"junk")
        self.assert_tool_error("inspect_deb", {"path": "junk.deb"}, "not an ar archive")

    def test_server_logs_only_through_callback(self):
        messages: list[str] = []
        server = MCPServer(self.ws, log=messages.append)
        out = io.BytesIO()
        serve_stdio(server, io.BytesIO(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'), out)
        self.assertEqual(out.getvalue(), b"")
        self.assertEqual(len(messages), 1)
        self.assertIn("initialized", messages[0])


if __name__ == "__main__":
    unittest.main()
