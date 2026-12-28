"""Tests for workspace confinement, create_package and list_packages."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

import helpers
from sydia_package_mcp import (
    CreateLimits,
    PackageError,
    ValidationError,
    Workspace,
    WorkspaceError,
    build_package,
    create_package,
    list_packages,
)
from sydia_package_mcp.workspace import ENV_WORKSPACE


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = os.path.realpath(self._tmp.name)
        self.ws = Workspace(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def test_root_is_resolved_real_path(self):
        self.assertEqual(self.ws.root, self.tmp)
        os.makedirs(os.path.join(self.tmp, "real"))
        alias = os.path.join(self.tmp, "alias")
        os.symlink("real", alias)
        ws = Workspace(alias)
        self.assertEqual(ws.root, os.path.join(self.tmp, "real"))

    def test_root_from_environment_and_default(self):
        with mock.patch.dict(os.environ, {ENV_WORKSPACE: self.tmp}):
            self.assertEqual(Workspace().root, self.tmp)
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ENV_WORKSPACE, None)
                self.assertEqual(Workspace().root, self.tmp)
        finally:
            os.chdir(old_cwd)

    def test_invalid_roots_rejected(self):
        with self.assertRaises(WorkspaceError):
            Workspace(os.path.join(self.tmp, "missing"))
        file_path = os.path.join(self.tmp, "afile")
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write("x")
        with self.assertRaises(WorkspaceError):
            Workspace(file_path)
        with self.assertRaises(WorkspaceError):
            Workspace("")
        # A file given via the environment is rejected at startup.
        with mock.patch.dict(os.environ, {ENV_WORKSPACE: file_path}):
            with self.assertRaises(WorkspaceError):
                Workspace()

    def test_resolve_relative_and_absolute_inside(self):
        target = os.path.join(self.tmp, "a", "b")
        self.assertEqual(self.ws.resolve("a/b"), target)
        self.assertEqual(self.ws.resolve("a/./b/../b"), target)
        self.assertEqual(self.ws.resolve(target), target)
        self.assertEqual(self.ws.resolve("."), self.tmp)
        self.assertTrue(self.ws.contains(target))
        self.assertTrue(self.ws.contains(self.tmp))

    def test_resolve_rejects_escapes(self):
        for bad in ("../outside", "a/../../outside", "..", "/etc/passwd", "/tmp", "/"):
            with self.subTest(path=bad):
                with self.assertRaises(WorkspaceError) as ctx:
                    self.ws.resolve(bad)
                self.assertIn("outside the workspace", str(ctx.exception))

    def test_resolve_rejects_sibling_prefix_trick(self):
        # A sibling directory whose name merely starts with the workspace path.
        self.tmp = os.path.realpath(self._tmp.name)
        sibling = self.tmp + "-evil"
        os.makedirs(sibling, exist_ok=True)
        try:
            with self.assertRaises(WorkspaceError) as ctx:
                self.ws.resolve(os.path.join(sibling, "file"))
            self.assertIn("outside the workspace", str(ctx.exception))
            with self.assertRaises(WorkspaceError):
                self.ws.resolve("../" + os.path.basename(self.tmp) + "-evil/file")
        finally:
            os.rmdir(sibling)

    def test_resolve_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            os.symlink(outside, os.path.join(self.tmp, "escape-dir"))
            os.symlink(os.path.join(outside, "file"), os.path.join(self.tmp, "escape-file"))
            for bad in ("escape-dir", "escape-dir/file", "escape-file"):
                with self.subTest(path=bad):
                    with self.assertRaises(WorkspaceError) as ctx:
                        self.ws.resolve(bad)
                    self.assertIn("outside the workspace", str(ctx.exception))

    def test_resolve_allows_symlink_inside(self):
        os.makedirs(os.path.join(self.tmp, "real"))
        os.symlink("real", os.path.join(self.tmp, "alias"))
        self.assertEqual(self.ws.resolve("alias"), os.path.join(self.tmp, "real"))

    def test_resolve_rejects_bad_arguments(self):
        for bad in ("", "a\x00b", "a\nb", "a\tb", "a\x7fb", "x" * 5000, "\ud800"):
            with self.subTest(path=repr(bad)):
                with self.assertRaises(WorkspaceError):
                    self.ws.resolve(bad)
        with self.assertRaises(WorkspaceError):
            self.ws.resolve(123)  # type: ignore[arg-type]
        with self.assertRaises(WorkspaceError):
            self.ws.resolve(None)  # type: ignore[arg-type]

    def test_allow_root_false(self):
        self.assertEqual(self.ws.resolve(".", allow_root=True), self.tmp)
        for path in (".", self.tmp, "sub/.."):
            with self.subTest(path=path):
                with self.assertRaises(WorkspaceError) as ctx:
                    self.ws.resolve(path, allow_root=False)
                self.assertIn("workspace root", str(ctx.exception))

    def test_relative(self):
        os.makedirs(os.path.join(self.tmp, "a", "b"))
        self.assertEqual(self.ws.relative(os.path.join(self.tmp, "a", "b")), "a/b")
        self.assertEqual(self.ws.relative(self.tmp), ".")
        self.assertEqual(self.ws.relative("/somewhere/else"), "/somewhere/else")


class CreatePackageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ws = Workspace(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def test_create_then_build_and_inspect(self):
        files = {
            "Library/Application Support/Demo/config.txt": "enabled=1\n",
            "usr/bin/demo": "#!/bin/sh\nexit 0\n",
            "Tweak/unicode-✓.txt": "ok\n",
        }
        result = create_package(self.ws, "demo", helpers.VALID_CONTROL, files)
        self.assertEqual(result["directory"], "demo")
        self.assertEqual(result["files"], sorted(files))
        self.assertTrue(result["validation"]["valid"])
        self.assertEqual(result["control"]["package"], "com.example.hello")
        self.assertEqual(
            result["created"],
            [
                "demo/control",
                "demo/README.md",
                "demo/layout",
                "demo/layout/Library/Application Support/Demo/config.txt",
                "demo/layout/usr/bin/demo",
                "demo/layout/Tweak/unicode-✓.txt",
                "demo/scripts",
            ],
        )
        for rel in result["created"]:
            self.assertTrue(os.path.exists(os.path.join(self.ws.root, rel)), rel)
        self.assertTrue(os.path.isdir(os.path.join(self.ws.root, "demo/scripts")))
        self.assertEqual(os.listdir(os.path.join(self.ws.root, "demo/scripts")), [])

        self.assertEqual(helpers.read_text(os.path.join(self.ws.root, "demo/control")), helpers.VALID_CONTROL)
        readme = helpers.read_text(os.path.join(self.ws.root, "demo/README.md"))
        self.assertIn("build_package", readme)
        self.assertIn("com.example.hello", readme)
        self.assertIn("dist/", readme)
        for rel, content in files.items():
            self.assertEqual(helpers.read_text(os.path.join(self.ws.root, "demo/layout", *rel.split("/"))), content)

        meta = build_package(self.ws, "demo")
        self.assertEqual(meta["files"], sorted(files))
        info = helpers.read_bytes(os.path.join(self.ws.root, meta["path"]))
        self.assertTrue(info.startswith(b"!<arch>\n"))

    def test_create_without_files(self):
        result = create_package(self.ws, "empty-pkg", helpers.MINIMAL_CONTROL)
        self.assertEqual(result["files"], [])
        self.assertEqual(result["validation"]["warnings"], [w for w in result["validation"]["warnings"] if "Maintainer" in w])
        self.assertTrue(os.path.isdir(os.path.join(self.ws.root, "empty-pkg/layout")))
        meta = build_package(self.ws, "empty-pkg")
        self.assertEqual(meta["installed_size"], 0)
        self.assertEqual(meta["files"], [])

    def test_control_gets_trailing_newline(self):
        create_package(self.ws, "nonl", helpers.VALID_CONTROL.rstrip("\n"))
        self.assertTrue(helpers.read_text(os.path.join(self.ws.root, "nonl/control")).endswith("Second paragraph.\n"))

    def test_target_directory_rules(self):
        # Workspace root itself is refused.
        for bad in (".", "", self.ws.root, "sub/.."):
            with self.subTest(directory=bad):
                with self.assertRaises(PackageError):
                    create_package(self.ws, bad, helpers.VALID_CONTROL)
        self.assertEqual(os.listdir(self.ws.root), [])

        # Non-empty directory is refused and left untouched.
        os.makedirs(os.path.join(self.tmp, "taken"))
        with open(os.path.join(self.tmp, "taken", "keep.txt"), "w", encoding="utf-8") as fh:
            fh.write("keep")
        with self.assertRaises(PackageError) as ctx:
            create_package(self.ws, "taken", helpers.VALID_CONTROL)
        self.assertIn("not empty", str(ctx.exception))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "taken")), ["keep.txt"])

        # A regular file is refused.
        with open(os.path.join(self.tmp, "afile"), "w", encoding="utf-8") as fh:
            fh.write("x")
        with self.assertRaises(PackageError) as ctx:
            create_package(self.ws, "afile", helpers.VALID_CONTROL)
        self.assertIn("not a directory", str(ctx.exception))

        # An existing *empty* directory is accepted.
        os.makedirs(os.path.join(self.tmp, "existing-empty"))
        result = create_package(self.ws, "existing-empty", helpers.VALID_CONTROL, {"a.txt": "x"})
        self.assertEqual(result["directory"], "existing-empty")
        self.assertEqual(helpers.read_text(os.path.join(self.tmp, "existing-empty/layout/a.txt")), "x")

    def test_create_rejects_paths_outside_workspace(self):
        with tempfile.TemporaryDirectory() as outside:
            outside_real = os.path.realpath(outside)
            os.symlink(outside_real, os.path.join(self.tmp, "link-out"))
            for bad in (outside_real, os.path.join(outside_real, "pkg"), "../" + os.path.basename(outside_real) + "/pkg", "link-out/pkg"):
                with self.subTest(directory=bad):
                    with self.assertRaises(PackageError) as ctx:
                        create_package(self.ws, bad, helpers.VALID_CONTROL)
                    self.assertIn("outside the workspace", str(ctx.exception))
            self.assertEqual(os.listdir(outside_real), [])
        self.assertEqual(os.listdir(self.tmp), ["link-out"])

    def test_invalid_control_writes_nothing(self):
        bad_controls = [
            helpers.VALID_CONTROL.replace("com.example.hello", "Bad Name"),
            helpers.VALID_CONTROL + "Package: com.example.other\n",
            helpers.VALID_CONTROL.replace(
                "Maintainer: Test Maintainer <maintainer@example.com>\n",
                "Maintainer: Test Maintainer <maintainer@example.com>\n Injected: yes\n",
            ),
            "",
        ]
        for index, control in enumerate(bad_controls):
            with self.subTest(index=index):
                with self.assertRaises(ValidationError):
                    create_package(self.ws, f"bad{index}", control, {"a.txt": "x"})
                self.assertFalse(os.path.exists(os.path.join(self.tmp, f"bad{index}")))

    def test_invalid_file_paths_rejected_before_writing(self):
        bad_paths = [
            "",
            "/etc/passwd",
            "../escape.txt",
            "a/../b.txt",
            "a/./b.txt",
            "a//b.txt",
            "dir/",
            "..",
            ".",
            "back\\slash.txt",
            "ctrl\x01char.txt",
            "newline\nname.txt",
            "nul\x00name.txt",
            "x" * 1025,
        ]
        for index, bad in enumerate(bad_paths):
            with self.subTest(path=repr(bad)):
                name = f"pkgerr{index}"
                with self.assertRaises(PackageError):
                    create_package(self.ws, name, helpers.VALID_CONTROL, {"ok.txt": "fine", bad: "bad"})
                self.assertFalse(os.path.exists(os.path.join(self.tmp, name)), "nothing may be written on failure")
        self.assertEqual(sorted(os.listdir(self.tmp)), [])

    def test_file_content_must_be_text(self):
        with self.assertRaises(PackageError):
            create_package(self.ws, "pkg", helpers.VALID_CONTROL, {"a.txt": b"bytes"})  # type: ignore[dict-item]
        with self.assertRaises(PackageError):
            create_package(self.ws, "pkg", helpers.VALID_CONTROL, {"a.txt": "\ud800"})
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pkg")))

    def test_conflicting_file_and_directory_paths(self):
        with self.assertRaises(PackageError) as ctx:
            create_package(self.ws, "pkg", helpers.VALID_CONTROL, {"a": "file", "a/b.txt": "nested"})
        self.assertIn("conflicts", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pkg")))

    def test_create_limits(self):
        files = {"a.txt": "12345", "b.txt": "67890"}
        with self.assertRaises(PackageError) as ctx:
            create_package(self.ws, "pkg", helpers.VALID_CONTROL, files, limits=CreateLimits(max_files=1))
        self.assertIn("too many entries", str(ctx.exception))
        with self.assertRaises(PackageError) as ctx:
            create_package(self.ws, "pkg", helpers.VALID_CONTROL, files, limits=CreateLimits(max_file_bytes=3))
        self.assertIn("too large", str(ctx.exception))
        with self.assertRaises(PackageError) as ctx:
            create_package(self.ws, "pkg", helpers.VALID_CONTROL, files, limits=CreateLimits(max_total_bytes=8))
        self.assertIn("too large in total", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pkg")))

    def test_write_failure_rolls_back_new_directory(self):
        with mock.patch("builtins.open", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(PackageError) as ctx:
                create_package(self.ws, "pkg", helpers.VALID_CONTROL, {"a.txt": "x"})
        self.assertIn("No space left", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pkg")))

    def test_write_failure_leaves_preexisting_empty_directory_empty(self):
        os.makedirs(os.path.join(self.tmp, "pkg"))
        calls = {"n": 0}
        real_open = open

        def flaky_open(file, mode="r", *args, **kwargs):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise OSError(28, "No space left on device")
            return real_open(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=flaky_open):
            with self.assertRaises(PackageError):
                create_package(self.ws, "pkg", helpers.VALID_CONTROL, {"a.txt": "x"})
        self.assertEqual(os.listdir(os.path.join(self.tmp, "pkg")), [])


class ListPackagesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ws = Workspace(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def test_empty_default_dist(self):
        self.assertEqual(list_packages(self.ws), {"directory": "dist", "packages": [], "count": 0})

    def test_lists_built_debs_with_hashes(self):
        helpers.make_project(os.path.join(self.ws.root, "a"), control=helpers.VALID_CONTROL, files={"a.txt": "a"})
        helpers.make_project(
            os.path.join(self.ws.root, "b"),
            control=helpers.VALID_CONTROL.replace("com.example.hello", "com.example.second").replace("Version: 1.0.0", "Version: 2.0"),
            files={"b.txt": "b"},
        )
        meta_a = build_package(self.ws, "a")
        meta_b = build_package(self.ws, "b")
        # Noise that must be ignored: non-.deb file, directory ending in .deb, symlink ending in .deb.
        with open(os.path.join(self.ws.root, "dist", "notes.txt"), "w", encoding="utf-8") as fh:
            fh.write("ignore")
        os.makedirs(os.path.join(self.ws.root, "dist", "folder.deb"))
        os.symlink("notes.txt", os.path.join(self.ws.root, "dist", "link.deb"))

        result = list_packages(self.ws)
        self.assertEqual(result["directory"], "dist")
        self.assertEqual(result["count"], 2)
        by_name = {p["name"]: p for p in result["packages"]}
        self.assertEqual(sorted(by_name), sorted([os.path.basename(meta_a["path"]), os.path.basename(meta_b["path"])]))
        for meta in (meta_a, meta_b):
            entry = by_name[os.path.basename(meta["path"])]
            self.assertEqual(entry["path"], meta["path"])
            self.assertEqual(entry["size"], meta["size"])
            self.assertEqual(entry["sha256"], meta["sha256"])
            self.assertEqual(entry["sha256"], helpers.sha256_hex(helpers.read_bytes(os.path.join(self.ws.root, entry["path"]))))

    def test_explicit_directory_and_errors(self):
        os.makedirs(os.path.join(self.tmp, "elsewhere"))
        with open(os.path.join(self.tmp, "elsewhere", "one.deb"), "wb") as fh:
            fh.write(b"deb-bytes")
        result = list_packages(self.ws, "elsewhere")
        self.assertEqual(result["directory"], "elsewhere")
        self.assertEqual(
            result["packages"],
            [{"name": "one.deb", "path": "elsewhere/one.deb", "size": 9, "sha256": helpers.sha256_hex(b"deb-bytes")}],
        )

        root_listing = list_packages(self.ws, ".")
        self.assertEqual(root_listing["directory"], ".")
        self.assertEqual(root_listing["count"], 0)

        with self.assertRaises(PackageError) as ctx:
            list_packages(self.ws, "missing-dir")
        self.assertIn("does not exist", str(ctx.exception))

        with self.assertRaises(PackageError) as ctx:
            list_packages(self.ws, "elsewhere/one.deb")
        self.assertIn("not a directory", str(ctx.exception))

    def test_explicit_directory_outside_workspace_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            with self.assertRaises(PackageError) as ctx:
                list_packages(self.ws, outside)
            self.assertIn("outside the workspace", str(ctx.exception))
            with self.assertRaises(PackageError):
                list_packages(self.ws, "../" + os.path.basename(outside))

    def test_dist_symlink_outside_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            os.symlink(os.path.realpath(outside), os.path.join(self.tmp, "dist"))
            with self.assertRaises(PackageError) as ctx:
                list_packages(self.ws)
            self.assertIn("outside the workspace", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
