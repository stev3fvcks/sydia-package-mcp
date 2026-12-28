"""Safe ``.deb`` inspection (ar + tar + gzip/xz, standard library only).

The inspector parses untrusted archives, so every step is bounded:

* the archive itself is capped (default 2 GiB on disk and in memory);
* every ar member has a size cap and strict name validation (no ``..``, no
  path separators except one optional trailing ``/``);
* the control archive is decompressed with a 64 MiB cap; ``control.tar.zst``
  is rejected with a clear error because zstd is not in the standard library;
* the data archive is only *listed*; its decompressed stream and entry count
  are capped.  ``data.tar.zst`` / ``data.tar.bz2`` are not decompressed at
  all (``files`` is ``[]`` and ``files_listed`` is ``false``).

Nothing is extracted to disk and no external process is ever started.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import lzma
import os
import tarfile
import zlib
from dataclasses import dataclass

from .ar import read_ar
from .control import MAINTAINER_SCRIPTS, fields_to_dict, parse_control
from .errors import PackageError
from .workspace import Workspace, ensure_workspace

MAX_ARCHIVE_BYTES = 2 * 1024**3  # 2 GiB
MAX_MEMBER_BYTES = MAX_ARCHIVE_BYTES
MAX_CONTROL_TAR_BYTES = 64 * 1024**2  # 64 MiB decompressed
MAX_CONTROL_FILE_BYTES = 4 * 1024**2  # 4 MiB control file inside the tar
MAX_CONTROL_ENTRIES = 10_000
MAX_DATA_STREAM_BYTES = 2 * 1024**3  # decompressed tar stream read while listing
MAX_DATA_ENTRIES = 100_000

CONTROL_ARCHIVES = ("control.tar.gz", "control.tar.xz", "control.tar")
LISTED_DATA_ARCHIVES = ("data.tar.gz", "data.tar.xz", "data.tar")
UNLISTED_DATA_ARCHIVES = ("data.tar.zst", "data.tar.bz2")


@dataclass(frozen=True)
class InspectLimits:
    """Caps applied while inspecting an archive (overridable for tests)."""

    max_archive_bytes: int = MAX_ARCHIVE_BYTES
    max_member_bytes: int = MAX_MEMBER_BYTES
    max_control_tar_bytes: int = MAX_CONTROL_TAR_BYTES
    max_control_file_bytes: int = MAX_CONTROL_FILE_BYTES
    max_control_entries: int = MAX_CONTROL_ENTRIES
    max_data_stream_bytes: int = MAX_DATA_STREAM_BYTES
    max_data_entries: int = MAX_DATA_ENTRIES


class _LimitedReader:
    """File-like wrapper that fails once more than *limit* bytes are read."""

    def __init__(self, inner, limit: int, label: str) -> None:
        self._inner = inner
        self._limit = limit
        self._label = label
        self._count = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 64 * 1024
        chunk = self._inner.read(size)
        if chunk:
            self._count += len(chunk)
            if self._count > self._limit:
                raise PackageError(f"{self._label} expands beyond the {self._limit}-byte decompression limit")
        return chunk


def _decompress_bounded(data: bytes, name: str, limit: int) -> bytes:
    """Decompress a ``.tar.gz`` / ``.tar.xz`` / ``.tar`` member with an output cap."""

    if name.endswith(".gz"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as fh:
                out = fh.read(limit + 1)
        except (OSError, EOFError, zlib.error) as exc:
            raise PackageError(f"cannot decompress '{name}': {exc}") from None
    elif name.endswith(".xz"):
        try:
            with lzma.LZMAFile(io.BytesIO(data), mode="rb") as fh:
                out = fh.read(limit + 1)
        except (lzma.LZMAError, EOFError, OSError) as exc:
            raise PackageError(f"cannot decompress '{name}': {exc}") from None
    elif name.endswith(".tar"):
        out = data
    else:
        raise PackageError(f"unsupported archive compression: '{name}'")
    if len(out) > limit:
        raise PackageError(f"'{name}' expands beyond the {limit}-byte decompression limit")
    return out


def _normalize_tar_name(name: str) -> str:
    """Strip leading ``./`` (repeatedly) so ``./control`` and ``control`` match."""

    while name.startswith("./"):
        name = name[2:]
    return name


def _read_control_tar(tar_bytes: bytes, limits: InspectLimits) -> tuple[str, list[str]]:
    control_data: bytes | None = None
    scripts: set[str] = set()
    count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:", encoding="utf-8", errors="surrogateescape") as tar:
            for member in tar:
                count += 1
                if count > limits.max_control_entries:
                    raise PackageError(f"control archive has too many entries (limit {limits.max_control_entries})")
                name = _normalize_tar_name(member.name)
                if name == "control":
                    if not member.isreg():
                        raise PackageError("control archive entry './control' is not a regular file")
                    if member.size > limits.max_control_file_bytes:
                        raise PackageError(
                            f"control file in package is too large ({member.size} bytes; limit {limits.max_control_file_bytes})"
                        )
                    handle = tar.extractfile(member)
                    if handle is None:
                        raise PackageError("cannot read './control' from the control archive")
                    data = handle.read(limits.max_control_file_bytes + 1)
                    if len(data) > limits.max_control_file_bytes:
                        raise PackageError(
                            f"control file in package is too large (limit {limits.max_control_file_bytes} bytes)"
                        )
                    control_data = data
                elif name in MAINTAINER_SCRIPTS and member.isreg():
                    scripts.add(name)
    except PackageError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise PackageError(f"invalid control tar archive: {exc}") from None
    if control_data is None:
        raise PackageError("control archive does not contain a 'control' file")
    try:
        control_text = control_data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackageError(f"control file in package is not valid UTF-8: {exc}") from None
    # Canonical maintainer-script order: preinst, postinst, prerm, postrm.
    return control_text, [name for name in MAINTAINER_SCRIPTS if name in scripts]


def _list_data_files(name: str, data: bytes, limits: InspectLimits) -> list[str]:
    stream = None
    try:
        if name.endswith(".gz"):
            stream = gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb")
        elif name.endswith(".xz"):
            stream = lzma.LZMAFile(io.BytesIO(data), mode="rb")
        else:
            stream = io.BytesIO(data)
        limited = _LimitedReader(stream, limits.max_data_stream_bytes, f"data archive '{name}'")
        names: list[str] = []
        with tarfile.open(fileobj=limited, mode="r|", encoding="utf-8", errors="surrogateescape") as tar:
            for member in tar:
                names.append(member.name)
                if len(names) > limits.max_data_entries:
                    raise PackageError(f"data archive has more than {limits.max_data_entries} entries")
        return names
    except PackageError:
        raise
    except (tarfile.TarError, OSError, EOFError, lzma.LZMAError, zlib.error) as exc:
        raise PackageError(f"invalid data archive '{name}': {exc}") from None
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def inspect_deb(
    workspace: Workspace | str | os.PathLike[str],
    path: str,
    *,
    limits: InspectLimits | None = None,
) -> dict:
    """Inspect the ``.deb`` at *path* (confined to *workspace*).

    Returns ``control`` / ``fields`` (lower-cased field names mapped to
    values), ``members`` (ar member names in archive order), ``scripts``
    (maintainer scripts found in the control archive, sorted), ``files``
    (data archive entry names, or ``[]`` when the data compression is not
    supported for listing), ``files_listed``, ``size``, ``sha256`` and
    ``warnings``.
    """

    ws = ensure_workspace(workspace)
    lim = limits or InspectLimits()

    real = ws.resolve(path, label="path")
    if not os.path.isfile(real):
        raise PackageError(f"'{path}' does not exist or is not a regular file")
    try:
        size = os.stat(real).st_size
    except OSError as exc:
        raise PackageError(f"cannot stat '{path}': {exc.strerror or exc}") from None
    if size > lim.max_archive_bytes:
        raise PackageError(f"archive is too large ({size} bytes; limit {lim.max_archive_bytes} bytes)")
    try:
        with open(real, "rb") as fh:
            data = fh.read(lim.max_archive_bytes + 1)
    except OSError as exc:
        raise PackageError(f"cannot read '{path}': {exc.strerror or exc}") from None
    if len(data) > lim.max_archive_bytes:
        raise PackageError(f"archive is too large (limit {lim.max_archive_bytes} bytes)")

    members = read_ar(data, max_members=64, max_member_size=lim.max_member_bytes)
    by_name: dict[str, bytes] = {}
    for member in members:
        by_name.setdefault(member.name, member.data)

    if "debian-binary" not in by_name:
        raise PackageError("not a Debian package: missing 'debian-binary' member")
    debian_binary = by_name["debian-binary"]
    if not debian_binary.startswith(b"2.0"):
        shown = debian_binary[:16]
        raise PackageError(f"unsupported Debian binary package format {shown!r}; expected it to start with '2.0'")

    control_name = next((n for n in CONTROL_ARCHIVES if n in by_name), None)
    if control_name is None:
        if "control.tar.zst" in by_name:
            raise PackageError(
                "control archive 'control.tar.zst' uses zstd compression, which is not supported; "
                "recompress the control archive with gzip (control.tar.gz) or xz (control.tar.xz)"
            )
        raise PackageError(
            "invalid Debian package: missing control archive (expected control.tar.gz, control.tar.xz or control.tar)"
        )

    control_tar_bytes = _decompress_bounded(by_name[control_name], control_name, lim.max_control_tar_bytes)
    control_text, scripts = _read_control_tar(control_tar_bytes, lim)
    parsed = parse_control(control_text)
    if parsed.errors:
        detail = "; ".join(parsed.errors[:4])
        if len(parsed.errors) > 4:
            detail += f"; ... ({len(parsed.errors) - 4} more)"
        raise PackageError(f"control file in package is malformed: {detail}")
    fields = fields_to_dict(parsed.fields)

    warnings: list[str] = []
    files: list[str] = []
    files_listed = False
    unlisted = next((n for n in UNLISTED_DATA_ARCHIVES if n in by_name), None)
    data_name = next((n for n in LISTED_DATA_ARCHIVES if n in by_name), None)
    if data_name is not None:
        files = _list_data_files(data_name, by_name[data_name], lim)
        files_listed = True
    elif unlisted is not None:
        warnings.append(f"data archive '{unlisted}' is not decompressed by this tool; 'files' is empty")
    else:
        other = next((m.name for m in members if m.name.startswith("data.tar")), None)
        if other is not None:
            raise PackageError(f"unsupported data archive compression: '{other}' (supported: {', '.join(LISTED_DATA_ARCHIVES)})")
        raise PackageError(f"invalid Debian package: missing data archive (expected one of {', '.join(LISTED_DATA_ARCHIVES)})")

    return {
        "control": dict(fields),
        "fields": dict(fields),
        "members": [m.name for m in members],
        "scripts": scripts,
        "files": files,
        "files_listed": files_listed,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "warnings": warnings,
    }
