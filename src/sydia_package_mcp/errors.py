"""Exception types shared by the sydia-package-mcp library.

Every error that a user can trigger (bad control text, unsafe path, corrupt
archive, limit exceeded, ...) is a :class:`PackageError`.  The MCP tool layer
turns those into ``isError: true`` tool results instead of crashing.
"""

from __future__ import annotations


class PackageError(Exception):
    """Base class for all expected, user-facing failures."""


class WorkspaceError(PackageError):
    """A path escaped the workspace root or was otherwise unsafe."""


class ValidationError(PackageError):
    """Control file text failed validation."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = list(errors or [])


class ArgumentError(PackageError):
    """A tool argument did not match the tool's JSON Schema."""
