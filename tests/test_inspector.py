"""Tests for inspect_deb: our own builds, dpkg-deb-style archives, corrupt input, limits."""

from __future__ import annotations

import gzip
import hashlib
import lzma
import os
import tempfile
import unittest

import helpers
from sydia_package_mcp import InspectLimits, PackageError, Workspace, build_package, inspect_deb

DATA_ENTRIES = [
    {"name": "./", "type": "dir", "mode": 0o755},
    {"name": "./usr/", "type": "dir", "mode": 0o755},
    {"name": "./usr/bin/", "type": "dir", "mode": 0o755},
    {"name": "./usr/bin/hello", "data": b"#!/bin/sh\necho hello\n", "mode": 0o755},
    {"name": "./usr/share/", "type": "dir", "mode": 0o755},
    {"name": "./usr/share/hello.txt", "data": b"hello\n", "mode": 0o644},
]


class InspectorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ws = Workspace(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, rel: str, data: bytes) -> str:
        path = os.path.join(self.ws.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return rel

    # -- roundtrip ---------------------------------------------------------

    def test_roundtrip_on_our_own_deb(self):
        control = (
            "Package: com.example.roundtrip\n"
            "Name: Roundtrip\n"
            "Version: 1:2.3.4-5\n"
            "Architecture: iphoneos-arm64\n"
            "Maintainer: Test <test@example.com>\n"
            "Depiction: https://example.com/depiction\n"
            "Description: Roundtrip test\n"
            " Long description.\n"
            " .\n"
            " Second paragraph.\n"
        )
        root = os.path.join(self.ws.root, "pkg")
        helpers.make_project(
            root,
            control=control,
            files={
                "Library/Application Support/Demo/data.txt": "hello world",
                "usr/bin/tool": ("exec", "#!/bin/sh\nexit 0\n"),
                "Library/link": ("symlink", "Application Support/Demo/data.txt"),
                "Tweak/" + "long-" * 30 + "name.txt": "long",
            },
            scripts={"postinst": "#!/bin/sh\nexit 0\n", "prerm": "#!/bin/sh\nexit 0\n"},
        )
        meta = build_package(self.ws, "pkg")
        info = inspect_deb(self.ws, meta["path"])

        self.assertEqual(info["members"], ["debian-binary", "control.tar.gz", "data.tar.gz"])
        self.assertEqual(info["control"], meta["control"])
        self.assertEqual(info["fields"], meta["control"])
        self.assertEqual(info["fields"]["package"], "com.example.roundtrip")
        self.assertEqual(info["fields"]["version"], "1:2.3.4-5")
        self.assertEqual(info["fields"]["installed-size"], str(meta["installed_size"]))
        self.assertEqual(info["fields"]["description"], "Roundtrip test\nLong description.\n.\nSecond paragraph.")
        self.assertEqual(info["scripts"], ["postinst", "prerm"])
        self.assertTrue(info["files_listed"])
        self.assertEqual(info["warnings"], [])
        self.assertEqual(
            info["files"],
            [
                ".",
                "./Library",
                "./Library/Application Support",
                "./Library/Application Support/Demo",
                "./Library/Application Support/Demo/data.txt",
                "./Library/link",
                "./Tweak",
                "./Tweak/" + "long-" * 30 + "name.txt",
                "./usr",
                "./usr/bin",
                "./usr/bin/tool",
            ],
        )
        raw = helpers.read_bytes(os.path.join(self.ws.root, meta["path"]))
        self.assertEqual(info["size"], len(raw))
        self.assertEqual(info["size"], meta["size"])
        self.assertEqual(info["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(info["sha256"], meta["sha256"])

    def test_roundtrip_minimal_empty_payload(self):
        root = os.path.join(self.ws.root, "min")
        helpers.make_project(root, control=helpers.MINIMAL_CONTROL, files={})
        meta = build_package(self.ws, "min")
        info = inspect_deb(self.ws, meta["path"])
        self.assertEqual(info["scripts"], [])
        self.assertEqual(info["files"], ["."])
        self.assertTrue(info["files_listed"])
        self.assertEqual(info["fields"]["installed-size"], "0")

    # -- hand-crafted dpkg-deb-style archives --------------------------------

    def test_dpkg_style_trailing_slash_members_and_xz_control(self):
        deb = helpers.make_deb(
            helpers.VALID_CONTROL,
            DATA_ENTRIES,
            scripts={"postinst": b"#!/bin/sh\nexit 0\n"},
            control_compression="xz",
            data_compression="xz",
            slash_names=True,
        )
        self.write("dpkg-style.deb", deb)
        info = inspect_deb(self.ws, "dpkg-style.deb")
        self.assertEqual(info["members"], ["debian-binary", "control.tar.xz", "data.tar.xz"])
        self.assertEqual(info["fields"]["package"], "com.example.hello")
        self.assertEqual(info["fields"]["architecture"], "iphoneos-arm64")
        self.assertEqual(info["scripts"], ["postinst"])
        self.assertEqual(
            info["files"],
            [".", "./usr", "./usr/bin", "./usr/bin/hello", "./usr/share", "./usr/share/hello.txt"],
        )
        self.assertTrue(info["files_listed"])
        self.assertEqual(info["size"], len(deb))
        self.assertEqual(info["sha256"], helpers.sha256_hex(deb))

    def test_dpkg_style_trailing_slash_with_gzip_members(self):
        deb = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES, control_compression="gz", data_compression="gz", slash_names=True)
        self.write("slash-gz.deb", deb)
        info = inspect_deb(self.ws, "slash-gz.deb")
        self.assertEqual(info["members"], ["debian-binary", "control.tar.gz", "data.tar.gz"])
        self.assertEqual(info["files"][-1], "./usr/share/hello.txt")

    def test_uncompressed_tar_members(self):
        deb = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES, control_compression="none", data_compression="none")
        self.write("plain.deb", deb)
        info = inspect_deb(self.ws, "plain.deb")
        self.assertEqual(info["members"], ["debian-binary", "control.tar", "data.tar"])
        self.assertTrue(info["files_listed"])
        self.assertIn("./usr/bin/hello", info["files"])

    def test_bare_control_and_script_names_without_dot_slash(self):
        control_tar = helpers.tar_bytes(
            [
                {"name": "control", "data": helpers.VALID_CONTROL.encode("utf-8"), "mode": 0o644},
                {"name": "preinst", "data": b"#!/bin/sh\nexit 0\n", "mode": 0o755},
                {"name": "postrm", "data": b"#!/bin/sh\nexit 0\n", "mode": 0o755},
                {"name": "README", "data": b"ignore me", "mode": 0o644},
            ]
        )
        data_tar = helpers.tar_bytes([{"name": "./etc/", "type": "dir", "mode": 0o755}, {"name": "./etc/conf", "data": b"x"}])
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(control_tar)),
                ("data.tar.gz", helpers.gzip_bytes(data_tar)),
            ]
        )
        self.write("bare.deb", deb)
        info = inspect_deb(self.ws, "bare.deb")
        self.assertEqual(info["fields"]["package"], "com.example.hello")
        self.assertEqual(info["scripts"], ["preinst", "postrm"])
        # This hand-crafted data tar has no explicit "./" root entry; entries are listed as stored.
        self.assertEqual(info["files"], ["./etc", "./etc/conf"])

    def test_datatar_variants_and_unlisted_compressions(self):
        for compression, listed, expected_member in (
            ("gz", True, "data.tar.gz"),
            ("xz", True, "data.tar.xz"),
            ("none", True, "data.tar"),
            ("zst", False, "data.tar.zst"),
            ("bz2", False, "data.tar.bz2"),
        ):
            with self.subTest(compression=compression):
                deb = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES, control_compression="gz", data_compression=compression)
                rel = self.write(f"variant-{compression}.deb", deb)
                info = inspect_deb(self.ws, rel)
                self.assertIn(expected_member, info["members"])
                self.assertEqual(info["files_listed"], listed)
                if listed:
                    self.assertIn("./usr/bin/hello", info["files"])
                    self.assertEqual(info["warnings"], [])
                else:
                    self.assertEqual(info["files"], [])
                    self.assertEqual(len(info["warnings"]), 1)
                    self.assertIn(expected_member, info["warnings"][0])
                # Control metadata is available regardless of the data compression.
                self.assertEqual(info["fields"]["package"], "com.example.hello")

    def test_unknown_data_archive_compression_is_an_error(self):
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]))),
                ("data.tar.lzma", b"whatever"),
            ]
        )
        self.write("weird.deb", deb)
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, "weird.deb")
        self.assertIn("unsupported data archive", str(ctx.exception))

    # -- error cases ---------------------------------------------------------

    def assert_inspect_error(self, deb: bytes, needle: str, name: str = "bad.deb", limits=None):
        rel = self.write(name, deb)
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, rel, limits=limits)
        self.assertIn(needle, str(ctx.exception))
        return ctx.exception

    def test_control_tar_zst_rejected_with_clear_error(self):
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.zst", b"\x28\xb5\x2f\xfd fake zstd"),
                ("data.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([]))),
            ]
        )
        exc = self.assert_inspect_error(deb, "zstd")
        self.assertIn("control.tar.zst", str(exc))

    def test_missing_data_archive_rejected(self):
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]))),
            ]
        )
        self.assert_inspect_error(deb, "missing data archive")

    def test_missing_control_archive_rejected(self):
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("data.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([]))),
            ]
        )
        self.assert_inspect_error(deb, "missing control archive")

    def test_missing_debian_binary_and_bad_versions(self):
        control_blob = helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]))
        data_blob = helpers.gzip_bytes(helpers.tar_bytes([]))
        self.assert_inspect_error(helpers.build_ar([("control.tar.gz", control_blob), ("data.tar.gz", data_blob)]), "debian-binary")
        for bad in (b"3.0\n", b"2.1\n", b"", b"1.0\n", b"2.0"):
            with self.subTest(version=bad):
                deb = helpers.build_ar([("debian-binary", bad), ("control.tar.gz", control_blob), ("data.tar.gz", data_blob)])
                # "2.0" (no newline) starts with "2.0" and is accepted per spec; all others are rejected.
                if bad == b"2.0":
                    rel = self.write("ok20.deb", deb)
                    self.assertEqual(inspect_deb(self.ws, rel)["fields"]["package"], "com.example.hello")
                else:
                    self.assert_inspect_error(deb, "Debian binary package format", name=f"badver-{bad.hex() or 'empty'}.deb")

    def test_corrupt_ar_cases(self):
        good = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES)
        self.assert_inspect_error(b"not an ar archive at all", "not an ar archive", name="c1.deb")
        self.assert_inspect_error(b"", "not an ar archive", name="c2.deb")
        self.assert_inspect_error(b"!<arch>\nshort", "truncated member header", name="c3.deb")

        bad_magic = bytearray(good)
        bad_magic[8 + 58 : 8 + 60] = b"XX"
        self.assert_inspect_error(bytes(bad_magic), "header magic", name="c4.deb")

        # Truncated member: cut the archive in the middle of the last member's data.
        self.assert_inspect_error(good[:-10], "truncated ar member", name="c5.deb")

        # A missing padding byte after the final odd-sized member is tolerated
        # (GNU ar does the same); the archive still parses.
        odd = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES, scripts={"postinst": b"#!/bin/sh\nexit 0\n"})
        if len(odd) % 2 == 1:
            rel = self.write("odd-nopad.deb", odd[:-1])
            self.assertEqual(inspect_deb(self.ws, rel)["fields"]["package"], "com.example.hello")

    def test_bad_size_fields_and_oversized_members(self):
        def header_only(name, size_text):
            return b"!<arch>\n" + helpers.raw_ar_header(name, size_text)

        self.assert_inspect_error(header_only("debian-binary", "-5"), "invalid size field", name="s1.deb")
        self.assert_inspect_error(header_only("debian-binary", "abc"), "invalid size field", name="s2.deb")
        self.assert_inspect_error(header_only("debian-binary", ""), "invalid size field", name="s3.deb")
        exc = self.assert_inspect_error(header_only("data.tar.gz", "9999999999"), "member limit", name="s4.deb")
        self.assertIn("data.tar.gz", str(exc))
        # Just above the 2 GiB default cap is rejected even without the bytes present.
        self.assert_inspect_error(header_only("control.tar.gz", str(2 * 1024**3 + 1)), "member limit", name="s5.deb")
        # A smaller member limit also applies.
        self.assert_inspect_error(header_only("debian-binary", "100"), "member limit", name="s6.deb", limits=InspectLimits(max_member_bytes=50))

    def test_unsafe_member_names_rejected(self):
        for index, name in enumerate(["../evil", "a/b", "..", "/abs", "a..b", "x\\y"]):
            with self.subTest(name=name):
                deb = b"!<arch>\n" + helpers.raw_ar_header(name, "0")
                self.assert_inspect_error(deb, "member name", name=f"name{index}.deb")

    def test_too_many_members_rejected(self):
        members = [("debian-binary", b"2.0\n")] + [(f"m{i}", b"") for i in range(70)]
        self.assert_inspect_error(helpers.build_ar(members), "too many members", name="many.deb")

    def test_corrupt_compressed_streams(self):
        control_blob = helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]))
        data_blob = helpers.gzip_bytes(helpers.tar_bytes([]))
        # Bad gzip control archive.
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", b"this is not gzip"), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "cannot decompress 'control.tar.gz'", name="g1.deb")
        # Valid gzip, garbage tar.
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", gzip.compress(b"garbage" * 200)), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "invalid control tar archive", name="g2.deb")
        # Bad xz control archive.
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.xz", b"\xfd7zXZ\x00garbage"), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "cannot decompress 'control.tar.xz'", name="g3.deb")
        # Valid control, corrupt data gzip.
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", control_blob), ("data.tar.gz", b"not gzip")])
        self.assert_inspect_error(deb, "invalid data archive", name="g4.deb")
        # Valid gzip data that is not a tar.
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", control_blob), ("data.tar.gz", gzip.compress(b"x" * 5000))])
        self.assert_inspect_error(deb, "invalid data archive", name="g5.deb")
        # Truncated gzip data stream.
        truncated = data_blob[: len(data_blob) // 2]
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", control_blob), ("data.tar.gz", truncated)])
        self.assert_inspect_error(deb, "invalid data archive", name="g6.deb")

    def test_control_archive_content_errors(self):
        debian = ("debian-binary", b"2.0\n")
        data_blob = helpers.gzip_bytes(helpers.tar_bytes([]))
        # No ./control entry.
        deb = helpers.build_ar([debian, ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./postinst", "data": b"x"}]))), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "does not contain a 'control' file", name="cc1.deb")
        # ./control is a directory.
        deb = helpers.build_ar([debian, ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control/", "type": "dir"}]))), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "not a regular file", name="cc2.deb")
        # Malformed control (duplicate field).
        bad_control = (helpers.VALID_CONTROL + "Package: com.example.other\n").encode()
        deb = helpers.build_ar([debian, ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": bad_control}]))), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "malformed", name="cc3.deb")
        # Non-UTF-8 control.
        deb = helpers.build_ar([debian, ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": b"Package: \xff\xfe\n"}]))), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "not valid UTF-8", name="cc4.deb")
        # Non-regular control (symlink).
        symlink_tar = helpers.tar_bytes([{"name": "./control", "type": "symlink", "linkname": "etc/passwd"}])
        deb = helpers.build_ar([debian, ("control.tar.gz", helpers.gzip_bytes(symlink_tar)), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "not a regular file", name="cc5.deb")

    def test_symlinked_script_entry_is_not_listed(self):
        control_tar = helpers.tar_bytes(
            [
                {"name": "./control", "data": helpers.VALID_CONTROL.encode(), "mode": 0o644},
                {"name": "./postinst", "type": "symlink", "linkname": "elsewhere"},
                {"name": "./preinst", "type": "dir"},
                {"name": "./postrm", "data": b"#!/bin/sh\nexit 0\n", "mode": 0o755},
            ]
        )
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(control_tar)),
                ("data.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([]))),
            ]
        )
        rel = self.write("scripts.deb", deb)
        info = inspect_deb(self.ws, rel)
        self.assertEqual(info["scripts"], ["postrm"])

    # -- limits --------------------------------------------------------------

    def test_decompression_and_size_limits(self):
        control_blob = helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]))
        data_blob = helpers.gzip_bytes(helpers.tar_bytes([]))
        # A control.tar.gz that expands far beyond the cap (gzip bomb style).
        bomb = helpers.gzip_bytes(b"\0" * (2 * 1024 * 1024))
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.gz", bomb), ("data.tar.gz", data_blob)])
        exc = self.assert_inspect_error(deb, "decompression limit", name="bomb.deb", limits=InspectLimits(max_control_tar_bytes=4096))
        self.assertIn("control.tar.gz", str(exc))

        # xz bomb as well.
        xz_bomb = lzma.compress(b"\0" * (2 * 1024 * 1024))
        deb = helpers.build_ar([("debian-binary", b"2.0\n"), ("control.tar.xz", xz_bomb), ("data.tar.gz", data_blob)])
        self.assert_inspect_error(deb, "decompression limit", name="bombxz.deb", limits=InspectLimits(max_control_tar_bytes=4096))

        # Archive bigger than the configured cap.
        good = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES)
        self.assert_inspect_error(good, "archive is too large", name="big.deb", limits=InspectLimits(max_archive_bytes=100))

        # Control file itself too large for the configured cap.
        big_control = ("Package: com.example.big\nVersion: 1.0\nArchitecture: all\nDescription: x\n" + ("X-Fill: " + "a" * 100 + "\n") * 50).encode()
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": big_control}]))),
                ("data.tar.gz", data_blob),
            ]
        )
        self.assert_inspect_error(deb, "control file in package is too large", name="bigctl.deb", limits=InspectLimits(max_control_file_bytes=1024))

        # Too many entries in the control tar.
        many_controls = helpers.tar_bytes(
            [{"name": f"./extra{i}", "data": b"x"} for i in range(10)] + [{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]
        )
        deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(many_controls)),
                ("data.tar.gz", data_blob),
            ]
        )
        self.assert_inspect_error(deb, "control archive has too many entries", name="manyctl.deb", limits=InspectLimits(max_control_entries=5))

    def test_data_listing_limits(self):
        deb = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES)
        # 6 entries in DATA_ENTRIES; a limit of 5 must fail.
        rel = self.write("entries.deb", deb)
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, rel, limits=InspectLimits(max_data_entries=5))
        self.assertIn("more than 5 entries", str(ctx.exception))
        info = inspect_deb(self.ws, rel, limits=InspectLimits(max_data_entries=6))
        self.assertEqual(len(info["files"]), 6)

        # Decompressed data stream cap: valid gzip, but the tar stream is larger than the cap.
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, rel, limits=InspectLimits(max_data_stream_bytes=1024))
        self.assertIn("decompression limit", str(ctx.exception))

        # A gzip bomb in the data archive is cut off at the stream cap: a valid tar
        # whose single (highly compressible) member expands to 2 MiB.
        bomb_tar = helpers.tar_bytes([{"name": "./big-zero-file", "data": b"\0" * (2 * 1024 * 1024)}])
        bomb_deb = helpers.build_ar(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", helpers.gzip_bytes(helpers.tar_bytes([{"name": "./control", "data": helpers.VALID_CONTROL.encode()}]))),
                ("data.tar.gz", helpers.gzip_bytes(bomb_tar)),
            ]
        )
        rel2 = self.write("databomb.deb", bomb_deb)
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, rel2, limits=InspectLimits(max_data_stream_bytes=64 * 1024))
        self.assertIn("decompression limit", str(ctx.exception))

    # -- workspace confinement -----------------------------------------------

    def test_inspect_is_confined_to_workspace(self):
        with tempfile.TemporaryDirectory() as outside:
            outside_deb = os.path.join(outside, "outside.deb")
            with open(outside_deb, "wb") as fh:
                fh.write(helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES))
            # Absolute path outside the workspace.
            with self.assertRaises(PackageError) as ctx:
                inspect_deb(self.ws, outside_deb)
            self.assertIn("outside the workspace", str(ctx.exception))
            # Relative traversal.
            with self.assertRaises(PackageError) as ctx:
                inspect_deb(self.ws, "../" + os.path.basename(outside) + "/outside.deb")
            self.assertIn("outside the workspace", str(ctx.exception))
            # Symlink inside the workspace pointing at the outside file.
            os.symlink(outside_deb, os.path.join(self.ws.root, "sneaky.deb"))
            with self.assertRaises(PackageError) as ctx:
                inspect_deb(self.ws, "sneaky.deb")
            self.assertIn("outside the workspace", str(ctx.exception))

    def test_inspect_missing_and_directory_paths(self):
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, "nope.deb")
        self.assertIn("does not exist", str(ctx.exception))
        os.makedirs(os.path.join(self.ws.root, "adir"))
        with self.assertRaises(PackageError) as ctx:
            inspect_deb(self.ws, "adir")
        self.assertIn("not a regular file", str(ctx.exception))

    def test_symlink_to_a_deb_inside_workspace_is_allowed_via_realpath(self):
        deb = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES)
        self.write("real.deb", deb)
        os.symlink("real.deb", os.path.join(self.ws.root, "alias.deb"))
        info = inspect_deb(self.ws, "alias.deb")
        self.assertEqual(info["sha256"], helpers.sha256_hex(deb))

    def test_absolute_path_inside_workspace_is_allowed(self):
        deb = helpers.make_deb(helpers.VALID_CONTROL, DATA_ENTRIES)
        self.write("real.deb", deb)
        abs_path = os.path.join(self.ws.root, "real.deb")
        info = inspect_deb(self.ws, abs_path)
        self.assertEqual(info["fields"]["package"], "com.example.hello")


if __name__ == "__main__":
    unittest.main()
