"""Deterministic Debian ``.deb`` builder (standard library only, no subprocesses).

A package project directory looks like::

    <project>/
      control          # deb822 stanza (required)
      layout/          # payload tree, installed relative to / on the device
      scripts/         # optional preinst, postinst, prerm, postrm

The builder never executes maintainer scripts and never shells out.  Output
bytes depend only on the project contents, the fixed metadata below and the
optional ``SOURCE_DATE_EPOCH`` environment variable:

* tar entries are sorted by path, prefixed ``./`` and carry uid/gid 0,
  uname/gname ``root``, mtime ``SOURCE_DATE_EPOCH`` (default 0) and
  normalized modes (dirs 0755, files 0644 or 0755 when executable,
  symlinks 0777, maintainer scripts 0755);
* both tarballs are gzip-compressed with mtime 0 and no embedded filename;
* ``Installed-Size`` is recomputed from the payload and appended last.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import stat
import tarfile
import tempfile
from dataclasses import dataclass

from .ar import encode_ar
from .control import (
    MAINTAINER_SCRIPTS,
    analyze_control,
    fields_to_dict,
    normalize_fields,
    serialize_fields,
)
from .errors import PackageError, ValidationError
from .workspace import Workspace, ensure_workspace

MAX_PAYLOAD_ENTRIES = 100_000
MAX_PAYLOAD_BYTES = 1024**3  # 1 GiB of regular-file payload bytes
MAX_CONTROL_BYTES = 256 * 1024
MAX_SCRIPT_BYTES = 1024 * 1024
MAX_SCRIPT_TOTAL_BYTES = 4 * 1024 * 1024

GZIP_COMPRESSLEVEL = 9
SOURCE_DATE_EPOCH_ENV = "SOURCE_DATE_EPOCH"

_EPOCH_RE = re.compile(r"^[0-9]+$")


@dataclass(frozen=True)
class BuildLimits:
    """Caps enforced while walking a payload and reading scripts.

    The defaults are generous for real packages; tests override them to
    exercise the limit errors cheaply.
    """

    max_entries: int = MAX_PAYLOAD_ENTRIES
    max_payload_bytes: int = MAX_PAYLOAD_BYTES
    max_control_bytes: int = MAX_CONTROL_BYTES
    max_script_bytes: int = MAX_SCRIPT_BYTES
    max_script_total_bytes: int = MAX_SCRIPT_TOTAL_BYTES


@dataclass(frozen=True)
class _Entry:
    kind: str  # "dir" | "file" | "symlink"
    rel: str  # POSIX path relative to layout/ ("" for the payload root)
    mode: int = 0
    size: int = 0
    target: str = ""


def source_date_epoch() -> int:
    """Return the reproducible-build timestamp: ``SOURCE_DATE_EPOCH`` or 0."""

    raw = os.environ.get(SOURCE_DATE_EPOCH_ENV)
    if raw is None or raw.strip() == "":
        return 0
    text = raw.strip()
    if not _EPOCH_RE.match(text):
        raise PackageError(f"{SOURCE_DATE_EPOCH_ENV} must be a non-negative integer number of seconds (got {raw!r})")
    return int(text, 10)


def _tarinfo(name: str, kind: bytes, mode: int, size: int, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.size = size
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    return info


def _tar_gz(fill) -> bytes:
    """Create a deterministic ``.tar.gz``: gzip mtime 0, no filename, PAX tar."""

    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="", compresslevel=GZIP_COMPRESSLEVEL) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT, encoding="utf-8") as tar:
            fill(tar)
    return buf.getvalue()


def _read_control_file(ws: Workspace, package_dir: str, limits: BuildLimits) -> str:
    candidate = os.path.join(package_dir, "control")
    if not os.path.lexists(candidate):
        raise PackageError("package directory has no 'control' file")
    real = ws.resolve(candidate, label="control file")
    if not os.path.isfile(real):
        raise PackageError("'control' in the package directory is not a regular file")
    try:
        with open(real, "rb") as fh:
            data = fh.read(limits.max_control_bytes + 1)
    except OSError as exc:
        raise PackageError(f"cannot read control file: {exc.strerror or exc}") from None
    if len(data) > limits.max_control_bytes:
        raise PackageError(f"control file is too large (limit {limits.max_control_bytes} bytes)")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"control file is not valid UTF-8: {exc}") from None


def _check_payload_rel(rel: str) -> None:
    try:
        rel.encode("utf-8")
    except UnicodeEncodeError:
        raise PackageError(f"payload path is not valid UTF-8: {rel!r}") from None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rel):
        raise PackageError(f"payload path contains control characters: {rel!r}")


def _read_symlink(full: str, rel: str) -> str:
    try:
        target = os.readlink(full)
    except OSError as exc:
        raise PackageError(f"cannot read symlink '{rel}': {exc.strerror or exc}") from None
    if not target:
        raise PackageError(f"symlink '{rel}' has an empty target")
    if "\x00" in target or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        raise PackageError(f"symlink '{rel}' target contains control characters")
    if target.startswith("/") or os.path.isabs(target):
        raise PackageError(
            f"symlink '{rel}' has an absolute target ({target!r}); only relative symlinks without '..' are allowed"
        )
    if ".." in target.split("/"):
        raise PackageError(f"symlink '{rel}' target {target!r} must not contain '..'")
    try:
        target.encode("utf-8")
    except UnicodeEncodeError:
        raise PackageError(f"symlink '{rel}' target is not valid UTF-8") from None
    return target


def _collect_payload(
    ws: Workspace, package_dir: str, limits: BuildLimits
) -> tuple[list[_Entry], list[str], int, str]:
    """Walk ``layout/`` without following symlinks and collect tar entries."""

    layout = os.path.join(package_dir, "layout")
    if not os.path.lexists(layout):
        raise PackageError("package directory has no 'layout/' directory (create an empty one for an empty payload)")
    layout_real = ws.resolve(layout, label="layout directory")
    if not os.path.isdir(layout_real):
        raise PackageError("'layout' in the package directory is not a directory")

    dirs: set[str] = {""}
    files: dict[str, tuple[int, int]] = {}  # rel -> (mode, size)
    links: dict[str, str] = {}
    entry_count = 0
    total_bytes = 0

    def onerror(exc: OSError) -> None:
        raise PackageError(f"cannot read payload directory: {exc.strerror or exc} (at {exc.filename or layout_real})")

    for dirpath, dirnames, filenames in os.walk(layout_real, topdown=True, onerror=onerror, followlinks=False):
        rel_dir_os = os.path.relpath(dirpath, layout_real)
        rel_dir = "" if rel_dir_os == os.curdir else rel_dir_os.replace(os.sep, "/")
        dirnames.sort()
        filenames.sort()

        descend: list[str] = []
        for name in dirnames:
            full = os.path.join(dirpath, name)
            rel = f"{rel_dir}/{name}" if rel_dir else name
            _check_payload_rel(rel)
            entry_count += 1
            if entry_count > limits.max_entries:
                raise PackageError(f"payload has too many entries (limit {limits.max_entries})")
            if os.path.islink(full):
                # A symlink to a directory: archived as a symlink, never followed.
                links[rel] = _read_symlink(full, rel)
            else:
                dirs.add(rel)
                descend.append(name)
        dirnames[:] = descend  # belt and braces: os.walk(followlinks=False) already refuses to descend

        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = f"{rel_dir}/{name}" if rel_dir else name
            _check_payload_rel(rel)
            entry_count += 1
            if entry_count > limits.max_entries:
                raise PackageError(f"payload has too many entries (limit {limits.max_entries})")
            if os.path.islink(full):
                links[rel] = _read_symlink(full, rel)
                continue
            try:
                st = os.lstat(full)
            except OSError as exc:
                raise PackageError(f"cannot stat payload entry '{rel}': {exc.strerror or exc}") from None
            if not stat.S_ISREG(st.st_mode):
                raise PackageError(
                    f"unsupported file type in payload: '{rel}' (only directories, regular files and symlinks are allowed)"
                )
            if st.st_size > limits.max_payload_bytes - total_bytes:
                raise PackageError(
                    f"payload is too large: regular-file bytes exceed the {limits.max_payload_bytes}-byte limit "
                    f"(at '{rel}')"
                )
            total_bytes += st.st_size
            mode = 0o755 if (st.st_mode & 0o111) else 0o644
            files[rel] = (mode, st.st_size)

    # Every parent directory of a file or symlink is an explicit directory entry.
    all_leaf_paths = list(files) + list(links)
    for rel in all_leaf_paths:
        parts = rel.split("/")[:-1]
        prefix = ""
        for part in parts:
            prefix = f"{prefix}/{part}" if prefix else part
            dirs.add(prefix)

    entries: list[_Entry] = []
    for rel in sorted(dirs):
        entries.append(_Entry(kind="dir", rel=rel))
    for rel, (mode, size) in files.items():
        entries.append(_Entry(kind="file", rel=rel, mode=mode, size=size))
    for rel, target in links.items():
        entries.append(_Entry(kind="symlink", rel=rel, target=target))
    # Sorted by path; the parent directory always sorts before its children.
    entries.sort(key=lambda e: e.rel)

    payload_files = sorted(all_leaf_paths)
    return entries, payload_files, total_bytes, layout_real


def _build_data_tar_gz(entries: list[_Entry], layout_real: str, mtime: int) -> bytes:
    def fill(tar: tarfile.TarFile) -> None:
        for entry in entries:
            if entry.kind == "dir":
                name = "./" if entry.rel == "" else "./" + entry.rel + "/"
                tar.addfile(_tarinfo(name, tarfile.DIRTYPE, 0o755, 0, mtime))
            elif entry.kind == "symlink":
                info = _tarinfo("./" + entry.rel, tarfile.SYMTYPE, 0o777, 0, mtime)
                info.linkname = entry.target
                tar.addfile(info)
            else:
                full = os.path.join(layout_real, *entry.rel.split("/"))
                info = _tarinfo("./" + entry.rel, tarfile.REGTYPE, entry.mode, entry.size, mtime)
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                try:
                    fd = os.open(full, flags)
                except OSError as exc:
                    raise PackageError(f"cannot open payload file '{entry.rel}': {exc.strerror or exc}") from None
                with os.fdopen(fd, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    if not stat.S_ISREG(st.st_mode):
                        raise PackageError(f"payload file '{entry.rel}' is not a regular file")
                    try:
                        tar.addfile(info, fh)
                    except OSError as exc:
                        raise PackageError(f"failed to read payload file '{entry.rel}': {exc.strerror or exc}") from None

    return _tar_gz(fill)


def _build_control_tar_gz(
    ws: Workspace, package_dir: str, control_bytes: bytes, mtime: int, limits: BuildLimits
) -> bytes:
    items: list[tuple[str, bytes, int]] = [("./control", control_bytes, 0o644)]
    scripts_dir = os.path.join(package_dir, "scripts")
    if os.path.lexists(scripts_dir):
        scripts_real = ws.resolve(scripts_dir, label="scripts directory")
        if not os.path.isdir(scripts_real):
            raise PackageError("'scripts' in the package directory is not a directory")
        total_script_bytes = 0
        for script in sorted(MAINTAINER_SCRIPTS):
            candidate = os.path.join(scripts_real, script)
            if not os.path.lexists(candidate):
                continue
            real = ws.resolve(candidate, label=f"maintainer script 'scripts/{script}'")
            if not os.path.isfile(real):
                raise PackageError(f"maintainer script 'scripts/{script}' is not a regular file")
            try:
                with open(real, "rb") as fh:
                    data = fh.read(limits.max_script_bytes + 1)
            except OSError as exc:
                raise PackageError(f"cannot read maintainer script 'scripts/{script}': {exc.strerror or exc}") from None
            if len(data) > limits.max_script_bytes:
                raise PackageError(
                    f"maintainer script 'scripts/{script}' is too large (limit {limits.max_script_bytes} bytes)"
                )
            total_script_bytes += len(data)
            if total_script_bytes > limits.max_script_total_bytes:
                raise PackageError(
                    f"maintainer scripts are too large in total (limit {limits.max_script_total_bytes} bytes)"
                )
            items.append((f"./{script}", data, 0o755))
    # Only the allowlisted maintainer scripts are copied; anything else in
    # scripts/ is ignored.  Entries are sorted: ./control, ./postinst, ...
    items.sort(key=lambda item: item[0])

    def fill(tar: tarfile.TarFile) -> None:
        for name, data, mode in items:
            tar.addfile(_tarinfo(name, tarfile.REGTYPE, mode, len(data), mtime), io.BytesIO(data))

    return _tar_gz(fill)


def _write_atomic(out_real: str, data: bytes) -> None:
    out_dir = os.path.dirname(out_real)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        raise PackageError(f"cannot create output directory: {exc.strerror or exc}") from None
    if os.path.isdir(out_real):
        raise PackageError("output path is a directory; it must be a file path")
    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".sydia-tmp-", suffix=".deb", dir=out_dir)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_real)
        tmp_path = ""
    except OSError as exc:
        raise PackageError(f"cannot write output file: {exc.strerror or exc}") from None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def build_package(
    workspace: Workspace | str | os.PathLike[str],
    directory: str,
    output: str | None = None,
    *,
    limits: BuildLimits | None = None,
) -> dict:
    """Build a deterministic ``.deb`` from the package project at *directory*.

    *directory* and *output* are confined to *workspace*.  When *output* is
    omitted the package is written to
    ``<workspace>/dist/<Package>_<Version>_<Architecture>.deb``.

    Returns build metadata: ``path`` (workspace-relative), ``size``,
    ``sha256``, ``sha1``, ``md5``, ``installed_size`` (KiB), ``control``
    (normalized fields, lower-cased keys), ``files`` (payload files and
    symlinks relative to ``layout/``) and ``warnings``.
    """

    ws = ensure_workspace(workspace)
    lim = limits or BuildLimits()
    mtime = source_date_epoch()

    package_dir = ws.resolve(directory, label="directory")
    if not os.path.isdir(package_dir):
        raise PackageError(f"package directory '{directory}' does not exist or is not a directory")

    control_text = _read_control_file(ws, package_dir, lim)
    parsed, errors, warnings = analyze_control(control_text)
    if errors:
        detail = "; ".join(errors[:8])
        if len(errors) > 8:
            detail += f"; ... ({len(errors) - 8} more)"
        raise ValidationError(f"control file is invalid: {detail}", errors)
    fields = fields_to_dict(parsed.fields)

    entries, payload_files, payload_bytes, layout_real = _collect_payload(ws, package_dir, lim)
    installed_kib = (payload_bytes + 1023) // 1024 if payload_bytes > 0 else 0

    normalized = normalize_fields(parsed.fields, installed_kib)
    normalized_bytes = serialize_fields(normalized).encode("utf-8")

    control_tar = _build_control_tar_gz(ws, package_dir, normalized_bytes, mtime, lim)
    data_tar = _build_data_tar_gz(entries, layout_real, mtime)
    deb = encode_ar(
        [
            ("debian-binary", b"2.0\n"),
            ("control.tar.gz", control_tar),
            ("data.tar.gz", data_tar),
        ]
    )

    if output is None:
        filename = f"{fields['package']}_{fields['version']}_{fields['architecture']}.deb"
        out_real = ws.resolve("dist/" + filename, label="output", allow_root=False)
    else:
        if output.endswith("/") or (os.sep != "/" and output.endswith(os.sep)):
            raise PackageError(f"output '{output}' must be a file path, not a directory")
        out_real = ws.resolve(output, label="output", allow_root=False)
        if os.path.isdir(out_real):
            raise PackageError(f"output '{output}' is a directory; it must be a file path")

    _write_atomic(out_real, deb)

    return {
        "path": ws.relative(out_real),
        "size": len(deb),
        "sha256": hashlib.sha256(deb).hexdigest(),
        "sha1": hashlib.sha1(deb).hexdigest(),
        "md5": hashlib.md5(deb).hexdigest(),
        "installed_size": installed_kib,
        "control": fields_to_dict(normalized),
        "files": sorted(payload_files),
        "warnings": warnings,
    }
