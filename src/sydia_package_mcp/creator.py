"""Scaffolding for new package projects (the ``create_package`` tool)."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from .control import validate_control as validate_control_text
from .errors import PackageError, ValidationError
from .workspace import Workspace, check_identifier_text, ensure_workspace, has_control_chars

MAX_CREATE_FILES = 5_000
#: Per-file text limit for ``create_package``.  Kept below the 8 MiB JSON-RPC
#: line bound so an oversized file is reported as a tool error rather than
#: being cut off by the transport first.
MAX_CREATE_FILE_BYTES = 4 * 1024 * 1024
MAX_CREATE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_PAYLOAD_PATH_LEN = 1024


@dataclass(frozen=True)
class CreateLimits:
    """Caps applied to ``files`` passed to ``create_package``."""

    max_files: int = MAX_CREATE_FILES
    max_file_bytes: int = MAX_CREATE_FILE_BYTES
    max_total_bytes: int = MAX_CREATE_TOTAL_BYTES


def validate_payload_path(path: str) -> str:
    """Validate a path that will be created inside ``layout/``.

    The path must be relative (no leading ``/``), must not contain ``..``,
    ``.`` or empty components, backslashes, control characters or invalid
    Unicode.  Returns the path unchanged so callers can use it as a
    normalized POSIX relative path.
    """

    check_identifier_text(path, "payload path")
    if len(path) > MAX_PAYLOAD_PATH_LEN:
        raise PackageError(f"payload path is too long ({len(path)} characters; maximum is {MAX_PAYLOAD_PATH_LEN})")
    if path.startswith("/"):
        raise PackageError(f"payload path '{path}' must be relative (no leading '/')")
    if path.endswith("/"):
        raise PackageError(f"payload path '{path}' must name a file, not a directory (no trailing '/')")
    if has_control_chars(path):
        raise PackageError(f"payload path '{path}' must not contain control characters")
    if "\\" in path:
        raise PackageError(f"payload path '{path}' must use forward slashes ('/'), not backslashes")
    parts = path.split("/")
    for part in parts:
        if part == "":
            raise PackageError(f"payload path '{path}' must not contain empty components ('//')")
        if part == ".":
            raise PackageError(f"payload path '{path}' must not contain '.' components")
        if part == "..":
            raise PackageError(f"payload path '{path}' must not contain '..' components")
    return path


def _readme_text(fields: dict[str, str], directory_rel: str) -> str:
    package = fields.get("package", "package")
    version = fields.get("version", "0")
    architecture = fields.get("architecture", "iphoneos-arm64")
    python_dir = directory_rel.replace("\\", "/")
    return (
        f"# {package} {version}\n"
        "\n"
        f"Debian package project created by sydia-package-mcp for a jailbreak (Cydia-style) repository.\n"
        "\n"
        f"- **Package:** `{package}`\n"
        f"- **Version:** `{version}`\n"
        f"- **Architecture:** `{architecture}`\n"
        "\n"
        "## Layout\n"
        "\n"
        "- `control` - package metadata (deb822 single stanza). `Installed-Size` is recomputed at build time.\n"
        "- `layout/` - payload tree; files are installed relative to `/` on the device.\n"
        "- `scripts/` - optional maintainer scripts: `preinst`, `postinst`, `prerm`, `postrm`.\n"
        "  Only those four names are copied into the package; nothing in `scripts/` is ever executed by the builder.\n"
        "\n"
        "## Build\n"
        "\n"
        'Call the `build_package` tool on the `sydia-package-mcp` server with `{"directory": "'
        f'{python_dir}"}}`, or use the Python API from the workspace root:\n'
        "\n"
        "```python\n"
        "from sydia_package_mcp import build_package\n"
        "\n"
        f'result = build_package(".", "{python_dir}")\n'
        'print(result["path"], result["sha256"])\n'
        "```\n"
        "\n"
        "The resulting `.deb` is written to `dist/` in the workspace unless `output` is given.\n"
    )


def create_package(
    workspace: Workspace | str | os.PathLike[str],
    directory: str,
    control: str,
    files: dict[str, str] | None = None,
    *,
    limits: CreateLimits | None = None,
) -> dict:
    """Create a package project at *directory* (workspace-relative).

    *directory* must not be the workspace root and must either not exist or
    be an empty directory.  The control text is validated first; any error
    aborts before a single file is written.  ``files`` maps paths inside
    ``layout/`` to UTF-8 text content.

    Returns ``directory``, ``created`` (workspace-relative paths), ``files``
    (payload paths), ``control`` (parsed fields) and ``validation`` (the
    full ``validate_control`` result).
    """

    ws = ensure_workspace(workspace)
    lim = limits or CreateLimits()

    if not isinstance(control, str):
        raise ValidationError("control must be a string")
    validation = validate_control_text(control)
    if not validation["valid"]:
        detail = "; ".join(validation["errors"][:8])
        if len(validation["errors"]) > 8:
            detail += f"; ... ({len(validation['errors']) - 8} more)"
        raise ValidationError(f"control is invalid: {detail}", validation["errors"])
    try:
        control.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(f"control contains invalid Unicode: {exc}") from None

    target = ws.resolve(directory, label="directory", allow_root=False)
    if os.path.lexists(target):
        if not os.path.isdir(target):
            raise PackageError(f"'{directory}' already exists and is not a directory")
        try:
            existing = os.listdir(target)
        except OSError as exc:
            raise PackageError(f"cannot read '{directory}': {exc.strerror or exc}") from None
        if existing:
            raise PackageError(f"'{directory}' already exists and is not empty")
        created_root = False
    else:
        created_root = True

    files = files or {}
    if len(files) > lim.max_files:
        raise PackageError(f"'files' has too many entries ({len(files)}; maximum is {lim.max_files})")
    entries: list[tuple[str, bytes]] = []
    total = 0
    for rel, content in files.items():
        validate_payload_path(rel)
        if not isinstance(content, str):
            raise PackageError(f"content of '{rel}' must be a string")
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise PackageError(f"content of '{rel}' is not valid Unicode: {exc}") from None
        if len(data) > lim.max_file_bytes:
            raise PackageError(f"content of '{rel}' is too large ({len(data)} bytes; maximum is {lim.max_file_bytes})")
        total += len(data)
        if total > lim.max_total_bytes:
            raise PackageError(f"'files' content is too large in total (maximum is {lim.max_total_bytes} bytes)")
        entries.append((rel, data))

    # A file cannot also be a parent directory of another file.
    file_set = {rel for rel, _ in entries}
    for rel, _ in entries:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if parent in file_set:
                raise PackageError(f"file '{parent}' conflicts with '{rel}': a file cannot also be a directory")

    directory_rel = ws.relative(target)
    control_text = control if control.endswith("\n") else control + "\n"
    readme_text = _readme_text(validation["fields"], directory_rel)

    written_files: list[str] = []
    made_dirs: list[str] = []

    def make_dir(path: str) -> None:
        if not os.path.isdir(path):
            os.mkdir(path)
            made_dirs.append(path)

    try:
        if created_root:
            os.makedirs(target, exist_ok=False)
        layout_root = os.path.join(target, "layout")
        make_dir(layout_root)
        make_dir(os.path.join(target, "scripts"))
        control_path = os.path.join(target, "control")
        with open(control_path, "xb") as fh:
            fh.write(control_text.encode("utf-8"))
        written_files.append(control_path)
        readme_path = os.path.join(target, "README.md")
        with open(readme_path, "xb") as fh:
            fh.write(readme_text.encode("utf-8"))
        written_files.append(readme_path)
        for rel, data in entries:
            dest = os.path.join(layout_root, *rel.split("/"))
            parent = os.path.dirname(dest)
            # Create missing parents one level at a time so they can be removed on failure.
            missing: list[str] = []
            probe = parent
            while not os.path.isdir(probe):
                missing.append(probe)
                probe = os.path.dirname(probe)
            for path in reversed(missing):
                make_dir(path)
            with open(dest, "xb") as fh:
                fh.write(data)
            written_files.append(dest)
    except OSError as exc:
        # Best-effort rollback: never leave a half-written project behind.
        if created_root:
            shutil.rmtree(target, ignore_errors=True)
        else:
            for path in reversed(written_files):
                try:
                    os.unlink(path)
                except OSError:
                    pass
            for path in reversed(made_dirs):
                try:
                    os.rmdir(path)
                except OSError:
                    pass
        raise PackageError(f"cannot create package project: {exc.strerror or exc}") from None

    created = [f"{directory_rel}/control", f"{directory_rel}/README.md", f"{directory_rel}/layout"]
    created.extend(f"{directory_rel}/layout/{rel}" for rel, _ in entries)
    created.append(f"{directory_rel}/scripts")

    return {
        "directory": directory_rel,
        "created": created,
        "files": sorted(rel for rel, _ in entries),
        "control": validation["fields"],
        "validation": validation,
    }
