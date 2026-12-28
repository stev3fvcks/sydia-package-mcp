"""End-to-end MCP tests: spawn ``python3 -m sydia_package_mcp`` over real pipes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

import helpers
from sydia_package_mcp import __version__
from sydia_package_mcp.control import validate_control

TIMEOUT = 30


class StdioClient:
    """Minimal newline-delimited JSON-RPC client around a subprocess."""

    def __init__(self, env: dict[str, str], cwd: str):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "sydia_package_mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
        self.stdout_lines: list[str] = []
        self._next_id = 0

    def new_id(self):
        self._next_id += 1
        return self._next_id

    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text.encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def send(self, message: dict) -> None:
        self.send_raw(json.dumps(message, ensure_ascii=False))

    def read_response(self) -> dict:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
            raise AssertionError(f"server closed stdout unexpectedly; stderr:\n{stderr}")
        decoded = line.decode("utf-8")
        self.stdout_lines.append(decoded)
        if not decoded.endswith("\n"):
            raise AssertionError(f"stdout line is not newline terminated: {decoded!r}")
        msg = json.loads(decoded)  # every stdout line must be valid JSON
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "id" not in msg:
            raise AssertionError(f"stdout line is not a JSON-RPC 2.0 response: {decoded!r}")
        if ("result" in msg) == ("error" in msg):
            raise AssertionError(f"response must carry exactly one of result/error: {decoded!r}")
        return msg

    def request(self, method: str, params=None, request_id=None) -> dict:
        if request_id is None:
            request_id = self.new_id()
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        response = self.read_response()
        if response["id"] != request_id:
            raise AssertionError(f"response id {response['id']!r} does not match request id {request_id!r}")
        return response

    def notify(self, method: str, params=None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def tool(self, name: str, arguments):
        response = self.request("tools/call", {"name": name, "arguments": arguments})
        if "result" not in response:
            raise AssertionError(f"tools/call {name} returned an error: {response}")
        return response["result"]

    def close(self) -> tuple[int, bytes]:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            code = self.proc.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=TIMEOUT)
            raise AssertionError("server did not exit after stdin EOF")
        stderr = self.proc.stderr.read() if self.proc.stderr else b""
        if self.proc.stderr is not None:
            self.proc.stderr.close()
        if self.proc.stdout is not None:
            remainder = self.proc.stdout.read()
            if remainder:
                for line in remainder.decode("utf-8").splitlines():
                    self.stdout_lines.append(line + "\n")
            self.proc.stdout.close()
        return code, stderr


class McpEndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = os.path.realpath(self._tmp.name)
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = helpers.SRC_DIR + (os.pathsep + self.env["PYTHONPATH"] if self.env.get("PYTHONPATH") else "")
        self.env["SYDIA_PACKAGE_WORKSPACE"] = self.tmp
        self.env.pop("SOURCE_DATE_EPOCH", None)

    def tearDown(self):
        self._tmp.cleanup()

    def assert_all_stdout_valid_jsonrpc(self, client: StdioClient):
        for line in client.stdout_lines:
            msg = json.loads(line)
            self.assertIsInstance(msg, dict)
            self.assertEqual(msg["jsonrpc"], "2.0")

    def test_full_session(self):
        client = StdioClient(self.env, helpers.REPO_ROOT)
        try:
            # 1. initialize
            init = client.request(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "sydia-e2e", "version": "1.0.0"},
                },
            )
            result = init["result"]
            self.assertEqual(result["protocolVersion"], "2025-03-26")
            self.assertEqual(
                result["capabilities"],
                {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
            )
            self.assertEqual(result["serverInfo"], {"name": "sydia-package-mcp", "version": __version__})

            # 2. notifications/initialized must not produce a reply: the next line is the ping reply.
            client.notify("notifications/initialized")
            client.notify("notifications/something-unknown", {"a": 1})
            ping = client.request("ping")
            self.assertEqual(ping["result"], {})

            # 3. tools/list: five tools with valid object schemas.
            listed = client.request("tools/list")["result"]["tools"]
            self.assertEqual(
                [t["name"] for t in listed],
                ["validate_control", "create_package", "build_package", "inspect_deb", "list_packages"],
            )
            for tool in listed:
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertIs(schema["additionalProperties"], False)
                self.assertIsInstance(schema["properties"], dict)
                for req in schema.get("required", []):
                    self.assertIn(req, schema["properties"])
                self.assertTrue(tool["description"])

            # 4. resources
            resources = client.request("resources/list")["result"]["resources"]
            self.assertEqual([r["uri"] for r in resources], ["sydia-package://templates/control"])
            read = client.request("resources/read", {"uri": "sydia-package://templates/control"})["result"]["contents"][0]
            self.assertEqual(read["uri"], "sydia-package://templates/control")
            self.assertEqual(read["mimeType"], "text/plain")
            template_check = validate_control(read["text"])
            self.assertTrue(template_check["valid"], template_check["errors"])
            self.assertEqual(template_check["warnings"], [])

            # 5. validate_control: valid, invalid (successful validation), failing args (isError).
            good = client.tool("validate_control", {"control": helpers.VALID_CONTROL})
            self.assertNotIn("isError", good)
            self.assertTrue(good["structuredContent"]["valid"])
            self.assertEqual(json.loads(good["content"][0]["text"]), good["structuredContent"])

            bad = client.tool("validate_control", {"control": "Package: Bad Name\nVersion: 1.0\nArchitecture: all\nDescription: x\n"})
            self.assertNotIn("isError", bad)
            self.assertFalse(bad["structuredContent"]["valid"])
            self.assertTrue(bad["structuredContent"]["errors"])

            failing = client.tool("validate_control", {"control": 42})
            self.assertIs(failing.get("isError"), True)
            self.assertIn("string", failing["content"][0]["text"])
            self.assertNotIn("structuredContent", failing)
            missing = client.tool("validate_control", {})
            self.assertIs(missing.get("isError"), True)

            # 6. create_package
            files = {
                "Library/Application Support/HelloTweak/hello.txt": "Hello from Sydia\n",
                "usr/bin/hello": "#!/bin/sh\necho hello\n",
            }
            created = client.tool("create_package", {"directory": "hello-tweak", "control": helpers.VALID_CONTROL, "files": files})
            self.assertNotIn("isError", created, created)
            created_sc = created["structuredContent"]
            self.assertEqual(created_sc["directory"], "hello-tweak")
            self.assertEqual(created_sc["files"], sorted(files))
            self.assertTrue(created_sc["validation"]["valid"])
            self.assertEqual(json.loads(created["content"][0]["text"]), created_sc)
            self.assertTrue(os.path.isfile(os.path.join(self.tmp, "hello-tweak/control")))
            self.assertTrue(os.path.isfile(os.path.join(self.tmp, "hello-tweak/README.md")))
            self.assertTrue(os.path.isdir(os.path.join(self.tmp, "hello-tweak/scripts")))
            for rel, content in files.items():
                with open(os.path.join(self.tmp, "hello-tweak/layout", *rel.split("/")), "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), content)

            # 7. build_package (default output)
            built = client.tool("build_package", {"directory": "hello-tweak"})
            self.assertNotIn("isError", built, built)
            built_sc = built["structuredContent"]
            self.assertEqual(json.loads(built["content"][0]["text"]), built_sc)
            self.assertEqual(built_sc["path"], "dist/com.example.hello_1.0.0_iphoneos-arm64.deb")
            deb_path = os.path.join(self.tmp, "dist", "com.example.hello_1.0.0_iphoneos-arm64.deb")
            self.assertTrue(os.path.isfile(deb_path))
            with open(deb_path, "rb") as fh:
                raw = fh.read()
            self.assertEqual(raw[:8], b"!<arch>\n")
            self.assertEqual(built_sc["size"], len(raw))
            self.assertEqual(built_sc["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(built_sc["sha1"], hashlib.sha1(raw).hexdigest())
            self.assertEqual(built_sc["md5"], hashlib.md5(raw).hexdigest())
            self.assertEqual(built_sc["files"], sorted(files))
            self.assertEqual(built_sc["installed_size"], 1)
            self.assertEqual(built_sc["control"]["installed-size"], "1")
            self.assertEqual(built_sc["warnings"], [])

            # 8. inspect_deb roundtrip
            inspected = client.tool("inspect_deb", {"path": built_sc["path"]})
            self.assertNotIn("isError", inspected, inspected)
            info = inspected["structuredContent"]
            self.assertEqual(json.loads(inspected["content"][0]["text"]), info)
            self.assertEqual(info["sha256"], built_sc["sha256"])
            self.assertEqual(info["size"], built_sc["size"])
            self.assertEqual(info["members"], ["debian-binary", "control.tar.gz", "data.tar.gz"])
            self.assertEqual(info["scripts"], [])
            self.assertEqual(info["fields"]["package"], "com.example.hello")
            self.assertEqual(info["fields"]["version"], "1.0.0")
            self.assertEqual(info["fields"]["installed-size"], "1")
            self.assertEqual(info["fields"]["description"], "Hello synopsis\nFirst continuation line.\n.\nSecond paragraph.")
            self.assertEqual(info["control"], info["fields"])
            self.assertTrue(info["files_listed"])
            for rel in files:
                self.assertIn("./" + rel, info["files"])

            # 9. list_packages
            listing = client.tool("list_packages", {})
            self.assertNotIn("isError", listing, listing)
            packages = listing["structuredContent"]
            self.assertEqual(packages["directory"], "dist")
            self.assertEqual(packages["count"], 1)
            self.assertEqual(packages["packages"][0]["name"], "com.example.hello_1.0.0_iphoneos-arm64.deb")
            self.assertEqual(packages["packages"][0]["path"], built_sc["path"])
            self.assertEqual(packages["packages"][0]["sha256"], built_sc["sha256"])
            self.assertEqual(packages["packages"][0]["size"], built_sc["size"])

            # 10. tool failures are normal results with isError: true
            for name, arguments in (
                ("build_package", {"directory": "../outside"}),
                ("build_package", {"directory": "hello-tweak", "output": "/tmp/evil.deb"}),
                ("inspect_deb", {"path": "../outside.deb"}),
                ("inspect_deb", {"path": "missing.deb"}),
                ("create_package", {"directory": "hello-tweak", "control": helpers.VALID_CONTROL}),
                ("create_package", {"directory": ".", "control": helpers.VALID_CONTROL}),
                ("list_packages", {"directory": "nope"}),
            ):
                with self.subTest(tool=name, arguments=arguments):
                    failed = client.tool(name, arguments)
                    self.assertIs(failed.get("isError"), True, failed)
                    self.assertNotIn("structuredContent", failed)
                    self.assertIsInstance(failed["content"][0]["text"], str)
                    self.assertTrue(failed["content"][0]["text"])

            # 11. unknown tool -> JSON-RPC -32602
            unknown_tool = client.request("tools/call", {"name": "no_such_tool", "arguments": {}})
            self.assertEqual(unknown_tool["error"]["code"], -32602)

            # 12. unknown method -> JSON-RPC -32601
            unknown_method = client.request("does/not/exist", {"x": 1})
            self.assertEqual(unknown_method["error"]["code"], -32601)

            # 13. malformed input never crashes the loop
            client.send_raw("{this is not json")
            parse_error = client.read_response()
            self.assertIsNone(parse_error["id"])
            self.assertEqual(parse_error["error"]["code"], -32700)

            client.send_raw("[1, 2, 3]")
            invalid_request = client.read_response()
            self.assertIsNone(invalid_request["id"])
            self.assertEqual(invalid_request["error"]["code"], -32600)

            final_ping = client.request("ping")
            self.assertEqual(final_ping["result"], {})
        finally:
            code, stderr = client.close()

        self.assertEqual(code, 0)
        self.assert_all_stdout_valid_jsonrpc(client)
        text = stderr.decode("utf-8", "replace")
        self.assertIn("[sydia-package-mcp]", text)  # logging goes to stderr
        self.assertIn("listening on stdio", text)
        self.assertNotIn("Traceback", text)

    def test_eof_without_requests_exits_zero(self):
        client = StdioClient(self.env, helpers.REPO_ROOT)
        code, stderr = client.close()
        self.assertEqual(code, 0)
        self.assertEqual(client.stdout_lines, [])
        self.assertIn("[sydia-package-mcp]", stderr.decode("utf-8", "replace"))

    def test_initialize_protocol_fallbacks(self):
        client = StdioClient(self.env, helpers.REPO_ROOT)
        try:
            old = client.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            self.assertEqual(old["result"]["protocolVersion"], "2024-11-05")
            future = client.request("initialize", {"protocolVersion": "2099-01-01", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            self.assertEqual(future["result"]["protocolVersion"], "2024-11-05")
            newest = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            self.assertEqual(newest["result"]["protocolVersion"], "2025-06-18")
            missing = client.request("initialize", {})
            self.assertEqual(missing["result"]["protocolVersion"], "2024-11-05")
        finally:
            code, _ = client.close()
        self.assertEqual(code, 0)

    def test_workspace_defaults_to_cwd_when_env_is_unset(self):
        project_root = os.path.join(self.tmp, "cwd-workspace")
        helpers.make_project(os.path.join(project_root, "my-pkg"), files={"Library/demo.txt": "demo\n"})
        env = dict(self.env)
        env.pop("SYDIA_PACKAGE_WORKSPACE", None)
        client = StdioClient(env, project_root)
        try:
            init = client.request(
                "initialize",
                {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            )
            self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
            built = client.tool("build_package", {"directory": "my-pkg"})
            self.assertNotIn("isError", built, built)
            self.assertEqual(built["structuredContent"]["path"], "dist/com.example.hello_1.0.0_iphoneos-arm64.deb")
            self.assertTrue(os.path.isfile(os.path.join(project_root, "dist", "com.example.hello_1.0.0_iphoneos-arm64.deb")))
            # A path outside the cwd workspace is refused.
            escaped = client.tool("inspect_deb", {"path": os.path.join(self.tmp, "elsewhere.deb")})
            self.assertIs(escaped.get("isError"), True)
        finally:
            code, _ = client.close()
        self.assertEqual(code, 0)

    def test_source_date_epoch_from_environment(self):
        helpers.make_project(os.path.join(self.tmp, "pkg"), files={"a.txt": "a"})
        env = dict(self.env)
        env["SOURCE_DATE_EPOCH"] = "1700000000"
        client = StdioClient(env, helpers.REPO_ROOT)
        try:
            client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            first = client.tool("build_package", {"directory": "pkg"})["structuredContent"]
            second = client.tool("build_package", {"directory": "pkg", "output": "dist/again.deb"})["structuredContent"]
        finally:
            code, _ = client.close()
        self.assertEqual(code, 0)
        self.assertEqual(first["sha256"], second["sha256"])

    def test_invalid_workspace_environment_fails_cleanly(self):
        env = dict(self.env)
        env["SYDIA_PACKAGE_WORKSPACE"] = os.path.join(self.tmp, "does-not-exist")
        proc = subprocess.run(
            [sys.executable, "-m", "sydia_package_mcp"],
            input=b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=helpers.REPO_ROOT,
            timeout=TIMEOUT,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, b"")  # stdout stays protocol-only even on startup failure
        self.assertIn(b"workspace root", proc.stderr)

    def test_version_flag(self):
        proc = subprocess.run(
            [sys.executable, "-m", "sydia_package_mcp", "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            cwd=helpers.REPO_ROOT,
            timeout=TIMEOUT,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.decode("utf-8").strip(), f"sydia-package-mcp {__version__}")


if __name__ == "__main__":
    unittest.main()
