"""Minimal, strict Unix ``ar`` archive reader and writer.

Debian ``.deb`` packages are ``ar`` archives with the member order
``debian-binary``, ``control.tar.*``, ``data.tar.*``.  Only plain names (no
GNU/BSD long-name extensions) are produced, and on read a single trailing
``/`` is accepted because dpkg-deb and other tools emit it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import PackageError

AR_MAGIC = b"!<arch>\n"
HEADER_SIZE = 60
MAX_MEMBERS = 64
#: Largest single member (and, in practice, largest archive) we will parse.
MAX_MEMBER_SIZE = 2 * 1024**3  # 2 GiB

_SIZE_RE = re.compile(r"^[0-9]+$")


@dataclass(frozen=True)
class ArMember:
    name: str
    data: bytes


def ar_header(name: str, size: int, mode: str = "100644") -> bytes:
    """Build the 60-byte ar member header for *name* and *size*."""

    try:
        name_bytes = name.encode("ascii")
    except UnicodeEncodeError:
        raise PackageError(f"ar member name must be ASCII: {name!r}") from None
    if not name_bytes or len(name_bytes) > 16 or any(b <= 0x20 or b >= 0x7F or b == 0x2F for b in name_bytes):
        raise PackageError(f"invalid ar member name: {name!r} (1-16 printable ASCII characters, no spaces or '/')")
    if size < 0:
        raise PackageError(f"invalid ar member size for {name!r}: {size}")
    size_text = str(size)
    if len(size_text) > 10:
        raise PackageError(f"ar member {name!r} is too large ({size} bytes; the ar size field holds at most 10 digits)")
    mode_bytes = mode.encode("ascii")
    if len(mode_bytes) > 8:
        raise PackageError(f"invalid ar member mode: {mode!r}")
    header = b"".join(
        (
            name_bytes.ljust(16, b" "),
            b"0".ljust(12, b" "),  # mtime: fixed 0 for reproducible output
            b"0".ljust(6, b" "),  # uid
            b"0".ljust(6, b" "),  # gid
            mode_bytes.ljust(8, b" "),  # mode
            size_text.encode("ascii").ljust(10, b" "),  # size
            b"`\n",  # header magic
        )
    )
    assert len(header) == HEADER_SIZE
    return header


def encode_ar(members: list[tuple[str, bytes]]) -> bytes:
    """Serialize ``(name, data)`` pairs into an ar archive.

    Members are written in the given order.  A single ``b"\\n"`` padding byte
    follows each member whose data length is odd; the padding is not counted
    in the member's size field.
    """

    chunks = [AR_MAGIC]
    for name, data in members:
        if not isinstance(data, (bytes, bytearray)):
            raise PackageError(f"ar member {name!r} data must be bytes")
        payload = bytes(data)
        chunks.append(ar_header(name, len(payload)))
        chunks.append(payload)
        if len(payload) & 1:
            chunks.append(b"\n")
    return b"".join(chunks)


def _member_name(header: bytes) -> str:
    try:
        raw = header[0:16].decode("ascii")
    except UnicodeDecodeError:
        raise PackageError("corrupt ar archive: member name is not ASCII") from None
    name = raw.rstrip(" ")
    if name.endswith("/"):
        # dpkg-deb style trailing slash; only a single trailing slash is valid.
        name = name[:-1]
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or ".." in name
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name)
    ):
        raise PackageError(f"corrupt ar archive: unsafe or invalid member name {raw.strip()!r}")
    return name


def read_ar(
    data: bytes,
    *,
    max_members: int = MAX_MEMBERS,
    max_member_size: int = MAX_MEMBER_SIZE,
) -> list[ArMember]:
    """Parse an ar archive with bounds checks on every header and member."""

    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise PackageError("ar archive data must be bytes")
    view = bytes(data)
    total = len(view)
    if total < len(AR_MAGIC) or view[: len(AR_MAGIC)] != AR_MAGIC:
        raise PackageError("not an ar archive (missing '!<arch>' magic)")
    members: list[ArMember] = []
    pos = len(AR_MAGIC)
    while pos < total:
        if len(members) >= max_members:
            raise PackageError(f"ar archive has too many members (limit {max_members})")
        if total - pos < HEADER_SIZE:
            raise PackageError(f"corrupt ar archive: truncated member header at offset {pos}")
        header = view[pos : pos + HEADER_SIZE]
        if header[58:60] != b"`\n":
            raise PackageError(f"corrupt ar archive: bad member header magic at offset {pos}")
        name = _member_name(header)
        try:
            size_field = header[48:58].decode("ascii")
        except UnicodeDecodeError:
            raise PackageError(f"corrupt ar archive: non-ASCII size field for member '{name}'") from None
        size_text = size_field.strip()
        if not _SIZE_RE.match(size_text):
            raise PackageError(f"corrupt ar archive: invalid size field for member '{name}'")
        size = int(size_text)
        if size > max_member_size:
            raise PackageError(
                f"ar member '{name}' declares {size} bytes, which exceeds the {max_member_size}-byte member limit"
            )
        data_start = pos + HEADER_SIZE
        data_end = data_start + size
        if data_end > total:
            raise PackageError(
                f"truncated ar member '{name}': declares {size} bytes but only {total - data_start} are present"
            )
        members.append(ArMember(name=name, data=view[data_start:data_end]))
        pos = data_end + (size & 1)  # members are aligned to even offsets
    return members
