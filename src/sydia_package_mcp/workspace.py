"""Workspace confinement.

Every filesystem operation performed by this package goes through a
:class:`Workspace`.  Paths supplied by callers are joined to the workspace
root, resolved with :func:`os.path.realpath` (so symlinks are followed) and
must still be inside the root.  Nothing outside the root is ever read or
written.
"""

from __future__ import annotations

import os

from .errors import WorkspaceError

ENV_WORKSPACE = "SYDIA_PACKAGE_WORKSPACE"
MAX_PATH_ARG = 4096


def has_control_chars(value: str) -> bool:
    """Return True if *value* contains a C0 control character or DEL."""

    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def check_identifier_text(value: str, label: str) -> None:
    """Reject empty, over-long, non-Unicode or control-character text."""

    if not isinstance(value, str):
        raise WorkspaceError(f"{label} must be a string")
    if value == "":
        raise WorkspaceError(f"{label} must not be empty")
    if len(value) > MAX_PATH_ARG:
        raise WorkspaceError(f"{label} is too long ({len(value)} characters; maximum is {MAX_PATH_ARG})")
    if has_control_chars(value):
        raise WorkspaceError(f"{label} must not contain control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise WorkspaceError(f"{label} contains invalid Unicode") from None


class Workspace:
    """A confined directory tree.

    The root comes from *root* when given, otherwise from the
    ``SYDIA_PACKAGE_WORKSPACE`` environment variable, otherwise from the
    current working directory at construction time.  The root is always
    stored as an absolute, symlink-resolved real path.
    """

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        if root is None:
            env = os.environ.get(ENV_WORKSPACE)
            root = env if env not in (None, "") else os.getcwd()
        try:
            root_text = os.fspath(root)
        except TypeError:
            raise WorkspaceError("workspace root must be a path") from None
        if not isinstance(root_text, str) or root_text == "" or "\x00" in root_text:
            raise WorkspaceError("workspace root must be a non-empty path without NUL bytes")
        real = os.path.realpath(os.path.abspath(root_text))
        if not os.path.exists(real):
            raise WorkspaceError(f"workspace root does not exist: {real}")
        if not os.path.isdir(real):
            raise WorkspaceError(f"workspace root is not a directory: {real}")
        self._root = real

    @property
    def root(self) -> str:
        return self._root

    def contains(self, real_path: str) -> bool:
        """True if *real_path* equals or is inside the workspace root."""

        try:
            return os.path.commonpath([self._root, real_path]) == self._root
        except ValueError:
            # Different drives on Windows, or a mixture of absolute/relative.
            return False

    def resolve(self, path: str, *, label: str = "path", allow_root: bool = True) -> str:
        """Resolve a caller-supplied path and confine it to the workspace.

        Relative paths are joined to the workspace root; absolute paths are
        used as-is.  Symlinks are resolved before the containment check, so a
        path that points outside the workspace (directly or through a
        symlink) is rejected with :class:`WorkspaceError`.
        """

        check_identifier_text(path, label)
        candidate = path if os.path.isabs(path) else os.path.join(self._root, path)
        real = os.path.realpath(os.path.abspath(candidate))
        if not self.contains(real):
            raise WorkspaceError(f"{label} '{path}' resolves outside the workspace root")
        if not allow_root and real == self._root:
            raise WorkspaceError(f"{label} must not be the workspace root itself")
        return real

    def relative(self, real_path: str) -> str:
        """Return *real_path* relative to the root (POSIX separators).

        Returns ``"."`` for the root itself and the absolute path when the
        target is outside the workspace.
        """

        rel = os.path.relpath(real_path, self._root)
        if rel == os.curdir:
            return "."
        if rel == os.pardir or rel.startswith(os.pardir + os.sep):
            return real_path
        return rel.replace(os.sep, "/")


def ensure_workspace(workspace: Workspace | str | os.PathLike[str]) -> Workspace:
    """Coerce a path-like or :class:`Workspace` into a :class:`Workspace`."""

    if isinstance(workspace, Workspace):
        return workspace
    return Workspace(workspace)
