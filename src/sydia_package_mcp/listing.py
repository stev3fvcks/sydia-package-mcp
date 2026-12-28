"""Listing built ``.deb`` files (the ``list_packages`` tool)."""

from __future__ import annotations

import hashlib
import os
import stat

from .errors import PackageError
from .workspace import Workspace, ensure_workspace

MAX_LISTED_PACKAGES = 1_000
_HASH_CHUNK = 1024 * 1024


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def list_packages(
    workspace: Workspace | str | os.PathLike[str],
    directory: str | None = None,
) -> dict:
    """List ``.deb`` files directly inside *directory* (default ``dist/``).

    Only regular files (symlinks are skipped) are reported, sorted by name.
    The default ``dist/`` directory not existing yet is not an error: the
    result is simply empty.  An explicitly requested directory must exist.

    Returns ``{"directory", "packages": [{"name", "path", "size", "sha256"}], "count"}``.
    """

    ws = ensure_workspace(workspace)
    if directory is None:
        target = ws.resolve("dist", label="directory")
        explicit = False
    else:
        target = ws.resolve(directory, label="directory")
        explicit = True

    if not os.path.exists(target):
        if explicit:
            raise PackageError(f"directory '{directory}' does not exist")
        return {"directory": "dist", "packages": [], "count": 0}
    if not os.path.isdir(target):
        raise PackageError(f"'{directory if explicit else 'dist'}' is not a directory")

    try:
        names = sorted(os.listdir(target))
    except OSError as exc:
        raise PackageError(f"cannot read directory: {exc.strerror or exc}") from None

    packages: list[dict] = []
    for name in names:
        if not name.endswith(".deb"):
            continue
        full = os.path.join(target, name)
        try:
            st = os.lstat(full)
        except OSError as exc:
            raise PackageError(f"cannot stat '{name}': {exc.strerror or exc}") from None
        if not stat.S_ISREG(st.st_mode):
            continue  # skip directories and symlinks named *.deb
        if len(packages) >= MAX_LISTED_PACKAGES:
            raise PackageError(f"too many .deb files in the directory (limit {MAX_LISTED_PACKAGES})")
        try:
            sha256 = _sha256_file(full)
        except OSError as exc:
            raise PackageError(f"cannot read '{name}': {exc.strerror or exc}") from None
        packages.append(
            {
                "name": name,
                "path": ws.relative(full),
                "size": st.st_size,
                "sha256": sha256,
            }
        )

    return {"directory": ws.relative(target), "packages": packages, "count": len(packages)}
