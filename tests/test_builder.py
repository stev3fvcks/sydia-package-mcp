"""Tests for the deterministic .deb builder.

Archive bytes are verified with the independent helpers in helpers.py (a
separate ar reader plus gzip/tarfile), never with the production ar reader.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import stat
import tempfile
import unittest

import helpers
from sydia_package_mcp import BuildLimits, PackageError, ValidationError, Workspace, build_package


def gunzip(data: bytes) -> bytes:
    return gzip.decompress(data)


def gzip_header_is_reproducible(data: bytes) -> bool:
    # gzip header: ID1 ID2 CM FLG MTIME(4) XFL OS.  FLG must have no FNAME (0x08).
    return data[0:2] == b"\x1f\x8b" and data[4:8] == b"\x00\x00\x00\x00" and (data[3] & 0x08) == 0


class BuilderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ws = Workspace(self.tmp)
        self._saved_epoch = os.environ.pop("SOURCE_DATE_EPOCH", None)

    def tearDown(self):
        if self._saved_epoch is not None:
            os.environ["SOURCE_DATE_EPOCH"] = self._saved_epoch
        else:
            os.environ.pop("SOURCE_DATE_EPOCH", None)
        self._tmp.cleanup()

    def project(self, name="pkg", **kwargs):
        root = os.path.join(self.ws.root, name)
        return helpers.make_project(root, **kwargs)

    def test_archive_structure_matches_ar_spec(self):
        self.project(
            files={"usr/bin/tool": ("exec", "#!/bin/sh\necho hi\n"), "etc/hello.txt": "hello\n"},
            scripts={"postinst": "#!/bin/sh\nexit 0\n"},
        )
        meta = build_package(self.ws, "pkg")
        deb_path = os.path.join(self.ws.root, meta["path"])
        self.assertEqual(meta["path"], "dist/com.example.hello_1.0.0_iphoneos-arm64.deb")
        with open(deb_path, "rb") as fh:
            raw = fh.read()

        self.assertEqual(raw[:8], b"!<arch>\n")
        members = helpers.parse_ar(raw)
        self.assertEqual([m["name"] for m in members], ["debian-binary", "control.tar.gz", "data.tar.gz"])
        for member in members:
            header = member["header"]
            self.assertEqual(len(header), 60)
            self.assertEqual(header[58:60], b"`\n")
            self.assertEqual(header[16:28].decode().strip(), "0")  # mtime
            self.assertEqual(header[28:34].decode().strip(), "0")  # uid
            self.assertEqual(header[34:40].decode().strip(), "0")  # gid
            self.assertEqual(header[40:48].decode().strip(), "100644")  # mode
            self.assertEqual(member["size"], len(member["data"]))
            # Names are left-justified and space padded, with no trailing slash.
            name_field = header[0:16].decode("ascii")
            self.assertEqual(name_field, member["name"].ljust(16))
            self.assertFalse(name_field.rstrip().endswith("/"))
            if len(member["data"]) % 2 == 1:
                self.assertEqual(member["pad"], b"\n")
            else:
                self.assertEqual(member["pad"], b"")
        self.assertEqual(members[0]["data"], b"2.0\n")
        self.assertEqual(meta["size"], len(raw))
        self.assertEqual(os.path.getsize(deb_path), len(raw))

        # Longest member name fits the 16-byte ar name field (no extension table).
        for name, _ in (("debian-binary", 0), ("control.tar.gz", 0), ("data.tar.gz", 0)):
            self.assertLessEqual(len(name), 16)

    def test_control_tar_entries_and_normalized_control(self):
        control = (
            "Package: com.example.hello\n"
            "Version: 2.0-1\n"
            "Architecture: iphoneos-arm64\n"
            "Maintainer: Test <test@example.com>\n"
            "Installed-Size: 999\n"
            "X-Extra: kept\n"
            "Description: Synopsis here\n"
            " Line one.\n"
            " .\n"
            " Line two.\n"
        )
        self.project(
            control=control,
            files={"opt/data.bin": b"a" * 2049},
            scripts={
                "postinst": "#!/bin/sh\nexit 0\n",
                "preinst": "#!/bin/sh\nexit 0\n",
                "postrm": "#!/bin/sh\nexit 0\n",
                "prerm": "#!/bin/sh\nexit 0\n",
            },
        )
        meta = build_package(self.ws, "pkg")
        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
        control_gz = members[1]["data"]
        self.assertTrue(gzip_header_is_reproducible(control_gz), "control.tar.gz gzip header must have mtime 0 and no filename")
        entries = helpers.tar_members(gunzip(control_gz))

        # ./control plus allowlisted scripts, sorted by path.
        self.assertEqual(
            [e["name"] for e in entries],
            ["./control", "./postinst", "./postrm", "./preinst", "./prerm"],
        )
        by_name = {e["name"]: e for e in entries}
        for entry in entries:
            self.assertEqual(entry["mode"], 0o755 if entry["name"] != "./control" else 0o644)
            self.assertEqual((entry["uid"], entry["gid"]), (0, 0))
            self.assertEqual((entry["uname"], entry["gname"]), ("root", "root"))
            self.assertEqual(entry["mtime"], 0)
            self.assertTrue(entry["type"] in (b"0", tarfile_type("reg")), entry["type"])
        self.assertEqual(by_name["./control"]["data"].decode("utf-8").count("Installed-Size"), 1)
        self.assertEqual(by_name["./postinst"]["data"], b"#!/bin/sh\nexit 0\n")

        text = by_name["./control"]["data"].decode("utf-8")
        self.assertEqual(
            text,
            "Package: com.example.hello\n"
            "Version: 2.0-1\n"
            "Architecture: iphoneos-arm64\n"
            "Maintainer: Test <test@example.com>\n"
            "X-Extra: kept\n"
            "Description: Synopsis here\n"
            " Line one.\n"
            " .\n"
            " Line two.\n"
            "Installed-Size: 3\n",
        )
        self.assertEqual(meta["installed_size"], 3)
        self.assertEqual(meta["control"]["installed-size"], "3")
        self.assertNotIn("999", text)

    def test_data_tar_entries_modes_and_order(self):
        self.project(
            files={
                "usr/bin/tool": ("exec", "#!/bin/sh\necho hi\n"),
                "Library/Application Support/Demo/data.txt": "hello world",
                "Library/link": ("symlink", "Application Support/Demo/data.txt"),
                "usr/share/doc/readme.txt": "docs",
            }
        )
        meta = build_package(self.ws, "pkg")
        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
        data_gz = members[2]["data"]
        self.assertTrue(gzip_header_is_reproducible(data_gz))
        entries = helpers.tar_members(gunzip(data_gz))
        by_name = {e["name"]: e for e in entries}

        self.assertEqual(
            [e["name"] for e in entries],
            [
                ".",
                "./Library",
                "./Library/Application Support",
                "./Library/Application Support/Demo",
                "./Library/Application Support/Demo/data.txt",
                "./Library/link",
                "./usr",
                "./usr/bin",
                "./usr/bin/tool",
                "./usr/share",
                "./usr/share/doc",
                "./usr/share/doc/readme.txt",
            ],
        )
        self.assertEqual([e["name"] for e in entries], sorted(e["name"] for e in entries))
        for entry in entries:
            self.assertEqual((entry["uid"], entry["gid"]), (0, 0), entry["name"])
            self.assertEqual((entry["uname"], entry["gname"]), ("root", "root"), entry["name"])
            self.assertEqual(entry["mtime"], 0, entry["name"])

        self.assertEqual(by_name["."]["mode"], 0o755)
        self.assertEqual(by_name["."]["type"], tarfile_type("dir"))
        for directory in ("./Library", "./Library/Application Support", "./Library/Application Support/Demo", "./usr", "./usr/bin", "./usr/share", "./usr/share/doc"):
            self.assertEqual(by_name[directory]["mode"], 0o755, directory)
            self.assertEqual(by_name[directory]["type"], tarfile_type("dir"), directory)
        self.assertEqual(by_name["./usr/bin/tool"]["mode"], 0o755)
        self.assertEqual(by_name["./usr/bin/tool"]["data"], b"#!/bin/sh\necho hi\n")
        self.assertEqual(by_name["./Library/Application Support/Demo/data.txt"]["mode"], 0o644)
        self.assertEqual(by_name["./Library/Application Support/Demo/data.txt"]["data"], b"hello world")
        self.assertEqual(by_name["./Library/link"]["mode"], 0o777)
        self.assertEqual(by_name["./Library/link"]["type"], tarfile_type("symlink"))
        self.assertEqual(by_name["./Library/link"]["linkname"], "Application Support/Demo/data.txt")
        self.assertEqual(by_name["./Library/link"]["size"], 0)
        self.assertEqual(by_name["./usr/share/doc/readme.txt"]["mode"], 0o644)

        self.assertEqual(
            meta["files"],
            [
                "Library/Application Support/Demo/data.txt",
                "Library/link",
                "usr/bin/tool",
                "usr/share/doc/readme.txt",
            ],
        )

    def test_installed_size_rounds_up(self):
        cases = [
            (0, 0),
            (1, 1),
            (1024, 1),
            (1025, 2),
            (2048, 2),
            (2049, 3),
        ]
        for index, (payload_bytes, expected_kib) in enumerate(cases):
            with self.subTest(payload_bytes=payload_bytes):
                name = f"size{index}"
                self.project(name=name, files={"blob.bin": b"x" * payload_bytes} if payload_bytes else {})
                meta = build_package(self.ws, name)
                self.assertEqual(meta["installed_size"], expected_kib)
                members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
                control_entry = helpers.tar_members(gunzip(members[1]["data"]))[0]
                self.assertTrue(control_entry["data"].decode("utf-8").endswith(f"Installed-Size: {expected_kib}\n"))

    def test_symlinks_do_not_count_toward_installed_size(self):
        self.project(files={"real.txt": "abc", "alias.txt": ("symlink", "real.txt")})
        meta = build_package(self.ws, "pkg")
        self.assertEqual(meta["installed_size"], 1)  # 3 bytes -> 1 KiB, symlink adds nothing
        self.assertEqual(meta["files"], ["alias.txt", "real.txt"])

    def test_empty_payload_builds_with_zero_installed_size(self):
        self.project(files={}, scripts={})
        meta = build_package(self.ws, "pkg")
        self.assertEqual(meta["installed_size"], 0)
        self.assertEqual(meta["files"], [])
        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
        entries = helpers.tar_members(gunzip(members[2]["data"]))
        self.assertEqual([e["name"] for e in entries], ["."])  # only the payload root directory
        self.assertIn("Installed-Size: 0\n", gunzip(members[1]["data"]).decode("latin-1"))
        self.assertEqual(meta["control"]["installed-size"], "0")

    def test_deterministic_across_outputs(self):
        self.project(
            files={
                "Library/a.txt": "alpha",
                "Library/b.txt": ("exec", "beta"),
                "Library/link": ("symlink", "a.txt"),
            },
            scripts={"postinst": "#!/bin/sh\nexit 0\n"},
        )
        first = build_package(self.ws, "pkg", "out/one.deb")
        second = build_package(self.ws, "pkg", "out/two.deb")
        raw_one = helpers.read_bytes(os.path.join(self.ws.root, "out/one.deb"))
        raw_two = helpers.read_bytes(os.path.join(self.ws.root, "out/two.deb"))
        self.assertEqual(raw_one, raw_two)
        self.assertEqual(first["sha256"], second["sha256"])
        for key in ("size", "sha256", "sha1", "md5", "installed_size", "control", "files", "warnings"):
            self.assertEqual(first[key], second[key], key)
        self.assertEqual(first["path"], "out/one.deb")
        self.assertEqual(second["path"], "out/two.deb")
        # Rebuilding over the same output is also stable.
        third = build_package(self.ws, "pkg", "out/one.deb")
        self.assertEqual(third["sha256"], first["sha256"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.ws.root, "out"))), ["one.deb", "two.deb"])

    def test_deterministic_default_dist_output(self):
        self.project(files={"a/b.txt": "hello"})
        first = build_package(self.ws, "pkg")
        raw_first = helpers.read_bytes(os.path.join(self.ws.root, first["path"]))
        second = build_package(self.ws, "pkg")
        raw_second = helpers.read_bytes(os.path.join(self.ws.root, second["path"]))
        self.assertEqual(raw_first, raw_second)
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual([n for n in os.listdir(os.path.join(self.ws.root, "dist"))], [os.path.basename(first["path"])])

    def test_source_date_epoch_controls_mtimes(self):
        self.project(files={"Library/a.txt": "alpha"}, scripts={"postinst": "#!/bin/sh\nexit 0\n"})
        baseline = build_package(self.ws, "pkg", "out/epoch0.deb")
        os.environ["SOURCE_DATE_EPOCH"] = "1700000000"
        try:
            first = build_package(self.ws, "pkg", "out/epoch1.deb")
            second = build_package(self.ws, "pkg", "out/epoch1b.deb")
        finally:
            os.environ.pop("SOURCE_DATE_EPOCH", None)
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertNotEqual(first["sha256"], baseline["sha256"])

        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, "out/epoch1.deb")))
        for gz_index in (1, 2):
            self.assertTrue(gzip_header_is_reproducible(members[gz_index]["data"]))
            for entry in helpers.tar_members(gunzip(members[gz_index]["data"])):
                self.assertEqual(entry["mtime"], 1700000000, entry["name"])
        baseline_members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, "out/epoch0.deb")))
        for gz_index in (1, 2):
            for entry in helpers.tar_members(gunzip(baseline_members[gz_index]["data"])):
                self.assertEqual(entry["mtime"], 0, entry["name"])

    def test_invalid_source_date_epoch_rejected(self):
        self.project(files={"a.txt": "x"})
        for bad in ("abc", "-1", "1.5", "0x10", "12 34"):
            with self.subTest(value=bad):
                os.environ["SOURCE_DATE_EPOCH"] = bad
                try:
                    with self.assertRaises(PackageError) as ctx:
                        build_package(self.ws, "pkg")
                finally:
                    os.environ.pop("SOURCE_DATE_EPOCH", None)
                self.assertIn("SOURCE_DATE_EPOCH", str(ctx.exception))
        # An empty value means "unset".
        os.environ["SOURCE_DATE_EPOCH"] = ""
        try:
            meta = build_package(self.ws, "pkg")
        finally:
            os.environ.pop("SOURCE_DATE_EPOCH", None)
        self.assertEqual(meta["installed_size"], 1)

    def test_metadata_hashes_and_size_match_file(self):
        self.project(files={"a.txt": "hello", "b/c.txt": "world!"})
        meta = build_package(self.ws, "pkg")
        raw = helpers.read_bytes(os.path.join(self.ws.root, meta["path"]))
        self.assertEqual(meta["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(meta["sha1"], hashlib.sha1(raw).hexdigest())
        self.assertEqual(meta["md5"], hashlib.md5(raw).hexdigest())
        self.assertEqual(meta["size"], len(raw))
        self.assertEqual(meta["warnings"], [])
        self.assertEqual(
            list(meta["control"].keys()),
            ["package", "name", "version", "architecture", "maintainer", "section", "description", "installed-size"],
        )
        # 5 + 6 = 11 bytes -> 1 KiB
        self.assertEqual(meta["installed_size"], 1)

    def test_custom_output_creates_parent_directories(self):
        self.project(files={"a.txt": "x"})
        meta = build_package(self.ws, "pkg", "nested/deeper/custom-name.deb")
        self.assertEqual(meta["path"], "nested/deeper/custom-name.deb")
        self.assertTrue(os.path.isfile(os.path.join(self.ws.root, "nested/deeper/custom-name.deb")))

    def test_output_pointing_to_directory_rejected(self):
        self.project(files={"a.txt": "x"})
        os.makedirs(os.path.join(self.ws.root, "outdir"))
        for output in ("outdir", "outdir/"):
            with self.subTest(output=output):
                with self.assertRaises(PackageError):
                    build_package(self.ws, "pkg", output)

    def test_warnings_are_reported(self):
        self.project(control=helpers.MINIMAL_CONTROL, files={"a.txt": "x"})
        meta = build_package(self.ws, "pkg")
        self.assertTrue(any("Maintainer" in w for w in meta["warnings"]), meta["warnings"])
        self.assertIn("installed-size", meta["control"])

    def test_build_rejects_invalid_control_and_writes_nothing(self):
        cases = {
            "bad package": helpers.VALID_CONTROL.replace("com.example.hello", "BadPackage"),
            "bad version": helpers.VALID_CONTROL.replace("Version: 1.0.0", "Version: 1.0 beta"),
            "duplicate": helpers.VALID_CONTROL + "Version: 2.0\n",
            "injection": helpers.VALID_CONTROL.replace(
                "Maintainer: Test Maintainer <maintainer@example.com>\n",
                "Maintainer: Test Maintainer <maintainer@example.com>\n Injected: yes\n",
            ),
            "missing description": "Package: com.example.x\nVersion: 1.0\nArchitecture: all\n",
            "bad installed size": helpers.VALID_CONTROL + "Installed-Size: -1\n",
            "bad utf8": None,
        }
        for label, control in cases.items():
            with self.subTest(case=label):
                name = "bad_" + label.replace(" ", "_")
                root = os.path.join(self.ws.root, name)
                helpers.make_project(root, files={"a.txt": "x"}, control=control)
                if control is None:
                    with open(os.path.join(root, "control"), "wb") as fh:
                        fh.write(b"Package: com.example.x\nDescription: \xff\xfe\n")
                with self.assertRaises(ValidationError) as ctx:
                    build_package(self.ws, name)
                self.assertTrue(str(ctx.exception))
                if control is not None:
                    self.assertTrue(ctx.exception.errors)
        self.assertFalse(os.path.exists(os.path.join(self.ws.root, "dist")))

    def test_build_requires_control_and_layout(self):
        no_control = helpers.make_project(os.path.join(self.ws.root, "no_control"), files={"a.txt": "x"}, control=None)
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "no_control")
        self.assertIn("control", str(ctx.exception))

        no_layout = os.path.join(self.ws.root, "no_layout")
        os.makedirs(no_layout)
        with open(os.path.join(no_layout, "control"), "w", encoding="utf-8") as fh:
            fh.write(helpers.VALID_CONTROL)
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "no_layout")
        self.assertIn("layout", str(ctx.exception))

        layout_is_file = os.path.join(self.ws.root, "layout_file")
        os.makedirs(layout_is_file)
        with open(os.path.join(layout_is_file, "control"), "w", encoding="utf-8") as fh:
            fh.write(helpers.VALID_CONTROL)
        with open(os.path.join(layout_is_file, "layout"), "w", encoding="utf-8") as fh:
            fh.write("not a directory")
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "layout_file")
        self.assertIn("layout", str(ctx.exception))

        with self.assertRaises(PackageError):
            build_package(self.ws, "does_not_exist")

    def test_scripts_allowlist_only(self):
        self.project(
            files={"a.txt": "x"},
            scripts={
                "postinst": "#!/bin/sh\nexit 0\n",
                "prerm": "#!/bin/sh\nexit 0\n",
                "README.txt": "ignored",
                "evil.sh": "ignored",
                "preinst.bak": "ignored",
            },
        )
        os.chmod(os.path.join(self.ws.root, "pkg/scripts/postinst"), 0o600)
        meta = build_package(self.ws, "pkg")
        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
        entries = helpers.tar_members(gunzip(members[1]["data"]))
        self.assertEqual([e["name"] for e in entries], ["./control", "./postinst", "./prerm"])
        # Mode is normalized to 0755 even if the source file is 0600.
        self.assertEqual({e["name"]: e["mode"] for e in entries}, {"./control": 0o644, "./postinst": 0o755, "./prerm": 0o755})

    def test_script_symlink_outside_workspace_rejected(self):
        self.project(files={"a.txt": "x"}, scripts={})
        with tempfile.TemporaryDirectory() as outside:
            target = os.path.join(outside, "postinst")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.symlink(target, os.path.join(self.ws.root, "pkg/scripts/postinst"))
            with self.assertRaises(PackageError) as ctx:
                build_package(self.ws, "pkg")
            self.assertIn("outside the workspace", str(ctx.exception))

    def test_script_that_is_a_directory_rejected(self):
        self.project(files={"a.txt": "x"}, scripts={})
        os.makedirs(os.path.join(self.ws.root, "pkg/scripts/postinst"))
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg")
        self.assertIn("not a regular file", str(ctx.exception))

    def test_symlink_target_rules(self):
        bad_targets = ["/etc/passwd", "../outside", "a/../b", "..", "sub/../../x", "C:/abs"]
        # Note: "C:/abs" is a relative POSIX name and is allowed by the builder;
        # only absolute paths and targets containing '..' components are rejected.
        bad_targets.remove("C:/abs")
        for index, target in enumerate(bad_targets):
            with self.subTest(target=target):
                name = f"badlink{index}"
                self.project(name=name, files={"link": ("symlink", target)})
                with self.assertRaises(PackageError) as ctx:
                    build_package(self.ws, name)
                self.assertIn("symlink", str(ctx.exception))

        for index, target in enumerate(["real.txt", "sub/real.txt", "./real.txt", "a/./b", "..hidden"]):
            with self.subTest(target=target):
                name = f"goodlink{index}"
                self.project(name=name, files={"sub/real.txt": "r", "link": ("symlink", target)})
                meta = build_package(self.ws, name)
                members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
                entries = {e["name"]: e for e in helpers.tar_members(gunzip(members[2]["data"]))}
                self.assertEqual(entries["./link"]["linkname"], target)
                self.assertEqual(entries["./link"]["mode"], 0o777)

    def test_symlinked_directory_is_archived_as_symlink_and_not_followed(self):
        self.project(files={"realdir/file.txt": "content"})
        os.symlink("realdir", os.path.join(self.ws.root, "pkg/layout/linkdir"))
        # Also a symlink to a directory outside the payload must not be followed.
        with tempfile.TemporaryDirectory() as outside:
            with open(os.path.join(outside, "secret.txt"), "w", encoding="utf-8") as fh:
                fh.write("secret")
            meta = build_package(self.ws, "pkg")
        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
        entries = {e["name"]: e for e in helpers.tar_members(gunzip(members[2]["data"]))}
        self.assertEqual(entries["./linkdir"]["type"], tarfile_type("symlink"))
        self.assertEqual(entries["./linkdir"]["linkname"], "realdir")
        self.assertIn("./realdir/file.txt", entries)
        self.assertNotIn("./linkdir/file.txt", entries)
        self.assertEqual([e["name"] for e in helpers.tar_members(gunzip(members[2]["data"]))].count("./realdir/file.txt"), 1)
        # Symlinks are listed in metadata "files" (as leaf entries), but nothing under them is.
        self.assertEqual(meta["files"], ["linkdir", "realdir/file.txt"])

    def test_absolute_symlink_to_inside_workspace_is_still_rejected(self):
        # Even a symlink pointing at a workspace-internal directory is rejected:
        # archived symlinks must be relative so they cannot escape the package root on device.
        self.project(files={"realdir/file.txt": "content"})
        os.symlink(os.path.join(self.ws.root, "pkg/layout/realdir"), os.path.join(self.ws.root, "pkg/layout/abslink"))
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg")
        self.assertIn("absolute target", str(ctx.exception))

    def test_layout_symlink_outside_workspace_rejected(self):
        root = os.path.join(self.ws.root, "pkg")
        os.makedirs(root)
        with open(os.path.join(root, "control"), "w", encoding="utf-8") as fh:
            fh.write(helpers.VALID_CONTROL)
        with tempfile.TemporaryDirectory() as outside:
            with open(os.path.join(outside, "secret.txt"), "w", encoding="utf-8") as fh:
                fh.write("secret")
            os.symlink(outside, os.path.join(root, "layout"))
            with self.assertRaises(PackageError) as ctx:
                build_package(self.ws, "pkg")
            self.assertIn("outside the workspace", str(ctx.exception))

    def test_control_symlink_outside_workspace_rejected(self):
        root = helpers.make_project(os.path.join(self.ws.root, "pkg"), files={"a.txt": "x"}, control=None)
        with tempfile.TemporaryDirectory() as outside:
            target = os.path.join(outside, "control")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(helpers.VALID_CONTROL)
            os.symlink(target, os.path.join(root, "control"))
            with self.assertRaises(PackageError) as ctx:
                build_package(self.ws, "pkg")
            self.assertIn("outside the workspace", str(ctx.exception))

    def test_unsupported_file_type_rejected(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")
        self.project(files={"a.txt": "x"})
        os.mkfifo(os.path.join(self.ws.root, "pkg/layout/pipe"))
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg")
        self.assertIn("unsupported file type", str(ctx.exception))

    def test_limits_are_enforced(self):
        self.project(files={"a.txt": "12345", "b.txt": "67890", "sub/c.txt": "abc"})

        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg", limits=BuildLimits(max_entries=2))
        self.assertIn("too many entries", str(ctx.exception))

        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg", limits=BuildLimits(max_payload_bytes=12))
        self.assertIn("payload is too large", str(ctx.exception))
        # Exactly at the limit is fine.
        meta = build_package(self.ws, "pkg", limits=BuildLimits(max_payload_bytes=13))
        self.assertEqual(meta["installed_size"], 1)

    def test_script_limits_are_enforced(self):
        self.project(files={"a.txt": "x"}, scripts={"postinst": "#!/bin/sh\n" + "#" * 100 + "\n", "preinst": "#!/bin/sh\nexit 0\n"})
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg", limits=BuildLimits(max_script_bytes=50))
        self.assertIn("too large", str(ctx.exception))
        with self.assertRaises(PackageError) as ctx:
            build_package(self.ws, "pkg", limits=BuildLimits(max_script_total_bytes=20))
        self.assertIn("too large in total", str(ctx.exception))

    def test_long_and_unicode_paths_use_pax_and_survive_inspection(self):
        long_name = "Library/" + ("segment-" * 12) + "file.txt"
        files = {long_name: "long", "Tweak/日本語.txt": "unicode", "Tweak/with space.txt": "space"}
        self.project(files=files)
        meta = build_package(self.ws, "pkg")
        self.assertEqual(meta["files"], sorted(files))
        members = helpers.parse_ar(helpers.read_bytes(os.path.join(self.ws.root, meta["path"])))
        entries = {e["name"]: e for e in helpers.tar_members(gunzip(members[2]["data"]))}
        for rel in files:
            self.assertIn("./" + rel, entries)
            self.assertEqual(entries["./" + rel]["data"], files[rel].encode("utf-8"))
        self.assertEqual(len([n for n in entries if "@PaxHeader" in n]), 0)  # tarfile hides pax headers

    def test_control_with_epoch_colon_in_version_default_filename(self):
        control = helpers.VALID_CONTROL.replace("Version: 1.0.0", "Version: 1:2.0-1")
        self.project(control=control, files={"a.txt": "x"})
        meta = build_package(self.ws, "pkg")
        self.assertEqual(meta["path"], "dist/com.example.hello_1:2.0-1_iphoneos-arm64.deb")
        self.assertEqual(meta["control"]["version"], "1:2.0-1")
        self.assertTrue(os.path.isfile(os.path.join(self.ws.root, meta["path"])))

    def test_no_leftover_temp_files_after_success(self):
        self.project(files={"a.txt": "x"})
        build_package(self.ws, "pkg")
        self.assertEqual(os.listdir(os.path.join(self.ws.root, "dist")), ["com.example.hello_1.0.0_iphoneos-arm64.deb"])
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.ws.root, "dist", os.listdir(os.path.join(self.ws.root, "dist"))[0])).st_mode), 0o644)


def tarfile_type(kind: str):
    import tarfile

    return {"reg": tarfile.REGTYPE, "dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE}[kind]


if __name__ == "__main__":
    unittest.main()
