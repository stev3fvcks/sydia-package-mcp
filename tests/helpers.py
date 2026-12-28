"""Shared test helpers.

The ar reader/writer and tar helpers here are intentionally *independent* of
the production implementation, so builder tests verify the emitted bytes
rather than trusting the code under test.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import lzma
import os
import tarfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")

VALID_CONTROL = (
    "Package: com.example.hello\n"
    "Name: Hello\n"
    "Version: 1.0.0\n"
    "Architecture: iphoneos-arm64\n"
    "Maintainer: Test Maintainer <maintainer@example.com>\n"
    "Section: Tweaks\n"
    "Description: Hello synopsis\n"
    " First continuation line.\n"
    " .\n"
    " Second paragraph.\n"
)

MINIMAL_CONTROL = (
    "Package: com.example.minimal\n"
    "Version: 0.1\n"
    "Architecture: all\n"
    "Description: Minimal package\n"
)


# ---------------------------------------------------------------------------
# Independent ar reader / writer
# ---------------------------------------------------------------------------


def raw_ar_header(name: str, size_text: str, mode_text: str = "100644", magic: bytes = b"`\n") -> bytes:
    name_b = name.encode("ascii")
    assert len(name_b) <= 16
    header = (
        name_b.ljust(16, b" ")
        + b"0".ljust(12, b" ")
        + b"0".ljust(6, b" ")
        + b"0".ljust(6, b" ")
        + mode_text.encode("ascii").ljust(8, b" ")
        + size_text.encode("ascii").ljust(10, b" ")
        + magic
    )
    assert len(header) == 60
    return header


def build_ar(members: list[tuple[str, bytes]]) -> bytes:
    """Independent ar writer: ``[(name, data), ...]`` -> archive bytes."""

    out = bytearray(b"!<arch>\n")
    for name, data in members:
        out += raw_ar_header(name, str(len(data)))
        out += data
        if len(data) % 2:
            out += b"\n"
    return bytes(out)


def parse_ar(data: bytes) -> list[dict]:
    """Strict, independent ar parser used to check builder output."""

    assert data[:8] == b"!<arch>\n", "missing ar magic"
    pos = 8
    members: list[dict] = []
    while pos < len(data):
        assert pos + 60 <= len(data), f"truncated ar header at {pos}"
        header = data[pos : pos + 60]
        assert header[58:60] == b"`\n", "bad header magic"
        name = header[0:16].decode("ascii").rstrip(" ")
        mtime = header[16:28].decode("ascii").strip()
        uid = header[28:34].decode("ascii").strip()
        gid = header[34:40].decode("ascii").strip()
        mode = header[40:48].decode("ascii").strip()
        size_text = header[48:58].decode("ascii").strip()
        assert size_text.isdigit(), f"bad size field {size_text!r}"
        size = int(size_text)
        start = pos + 60
        end = start + size
        assert end <= len(data), f"truncated member {name!r}"
        payload = data[start:end]
        pad = b""
        if size % 2 == 1:
            assert end < len(data), f"missing padding byte after {name!r}"
            pad = data[end : end + 1]
            assert pad == b"\n", f"padding byte after {name!r} must be a newline"
            pos = end + 1
        else:
            pos = end
        members.append(
            {
                "name": name,
                "header": header,
                "mtime": mtime,
                "uid": uid,
                "gid": gid,
                "mode": mode,
                "size": size,
                "data": payload,
                "pad": pad,
            }
        )
    return members


# ---------------------------------------------------------------------------
# Compression / tar helpers
# ---------------------------------------------------------------------------


def gzip_bytes(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="") as fh:
        fh.write(data)
    return buf.getvalue()


def xz_bytes(data: bytes) -> bytes:
    return lzma.compress(data)


def tar_bytes(entries: list[dict]) -> bytes:
    """Build a tar archive from simple dict entries.

    Each entry: ``{"name", "data" (bytes), "mode" (int, default 0o644),
    "type" ("file" | "dir" | "symlink", default "file"), "linkname"}``.
    """

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for entry in entries:
            info = tarfile.TarInfo(entry["name"])
            kind = entry.get("type", "file")
            info.mode = entry.get("mode", 0o644)
            info.mtime = entry.get("mtime", 0)
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.size = 0
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = entry["linkname"]
                info.size = 0
                tar.addfile(info)
            else:
                data = entry.get("data", b"")
                info.type = tarfile.REGTYPE
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def tar_members(tar_data: bytes) -> list[dict]:
    """Read all members of an uncompressed tar with tarfile."""

    out: list[dict] = []
    with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:") as tar:
        for member in tar.getmembers():
            data = None
            if member.isreg():
                handle = tar.extractfile(member)
                data = handle.read() if handle is not None else None
            out.append(
                {
                    "name": member.name,
                    "mode": member.mode,
                    "uid": member.uid,
                    "gid": member.gid,
                    "uname": member.uname,
                    "gname": member.gname,
                    "mtime": member.mtime,
                    "type": member.type,
                    "size": member.size,
                    "linkname": member.linkname,
                    "data": data,
                }
            )
    return out


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# Project fixtures
# ---------------------------------------------------------------------------


def make_project(root: str, files: dict | None = None, scripts: dict | None = None, control: str | None = VALID_CONTROL) -> str:
    """Create a package project at *root*.

    *files* maps ``layout/``-relative paths to ``str``/``bytes`` content,
    ``("exec", content)`` for an executable file, or ``("symlink", target)``.
    *scripts* maps script names to text.  *control* of ``None`` skips writing
    the control file.
    """

    os.makedirs(root, exist_ok=True)
    if control is not None:
        with open(os.path.join(root, "control"), "w", encoding="utf-8", newline="") as fh:
            fh.write(control)
    layout = os.path.join(root, "layout")
    os.makedirs(layout, exist_ok=True)
    for rel, spec in (files or {}).items():
        dest = os.path.join(layout, *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if isinstance(spec, tuple) and spec[0] == "symlink":
            os.symlink(spec[1], dest)
        elif isinstance(spec, tuple) and spec[0] == "exec":
            content = spec[1]
            with open(dest, "wb") as fh:
                fh.write(content.encode("utf-8") if isinstance(content, str) else content)
            os.chmod(dest, 0o755)
        else:
            with open(dest, "wb") as fh:
                fh.write(spec.encode("utf-8") if isinstance(spec, str) else spec)
    if scripts is not None:
        scripts_dir = os.path.join(root, "scripts")
        os.makedirs(scripts_dir, exist_ok=True)
        for name, content in scripts.items():
            dest = os.path.join(scripts_dir, name)
            if isinstance(content, tuple) and content[0] == "symlink":
                os.symlink(content[1], dest)
            else:
                with open(dest, "wb") as fh:
                    fh.write(content.encode("utf-8") if isinstance(content, str) else content)
    return root


def make_deb(
    control_text: str,
    data_entries: list[dict] | None = None,
    scripts: dict[str, bytes] | None = None,
    *,
    control_compression: str = "gz",
    data_compression: str = "gz",
    control_name: str = "control",
    control_extra: list[dict] | None = None,
    data_member_name: str | None = None,
    control_member_name: str | None = None,
    slash_names: bool = False,
    debian_binary: bytes = b"2.0\n",
) -> bytes:
    """Hand-craft a .deb without using the production builder."""

    control_entries = [{"name": f"./{control_name}", "data": control_text.encode("utf-8"), "mode": 0o644}]
    for name, content in (scripts or {}).items():
        control_entries.append({"name": f"./{name}", "data": content, "mode": 0o755})
    control_entries.extend(control_extra or [])
    control_tar = tar_bytes(control_entries)

    def compress(payload: bytes, kind: str) -> bytes:
        if kind == "gz":
            return gzip_bytes(payload)
        if kind == "xz":
            return xz_bytes(payload)
        if kind == "none":
            return payload
        raise ValueError(kind)

    c_name = control_member_name or {"gz": "control.tar.gz", "xz": "control.tar.xz", "none": "control.tar"}[control_compression]
    d_name = data_member_name or {"gz": "data.tar.gz", "xz": "data.tar.xz", "none": "data.tar", "zst": "data.tar.zst", "bz2": "data.tar.bz2"}[data_compression]
    control_blob = compress(control_tar, control_compression)
    if data_compression in ("zst", "bz2"):
        data_blob = b"opaque-" + data_compression.encode() + b"-bytes"
    else:
        data_blob = compress(tar_bytes(data_entries or []), data_compression)

    if slash_names:
        db_name, c_name, d_name = "debian-binary/", c_name + "/", d_name + "/"
    else:
        db_name = "debian-binary"
    return build_ar([(db_name, debian_binary), (c_name, control_blob), (d_name, data_blob)])
