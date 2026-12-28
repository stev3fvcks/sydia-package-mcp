"""sydia-package-mcp: author, validate, build and inspect Debian ``.deb`` packages.

A Model Context Protocol (MCP) stdio server and reusable Python library for
jailbreak/Cydia-style iOS repositories (``iphoneos-arm64``, ``iphoneos-arm``,
``all``).  Standard library only, no subprocesses, all filesystem access
confined to a workspace root.

Library usage::

    from sydia_package_mcp import Workspace, build_package, inspect_deb

    ws = Workspace("/path/to/workspace")
    meta = build_package(ws, "my-package")
    info = inspect_deb(ws, meta["path"])
"""

from __future__ import annotations

__version__ = "0.1.0"

from .builder import BuildLimits, build_package
from .control import (
    ControlField,
    ParsedControl,
    normalize_fields,
    parse_control,
    serialize_fields,
    validate_control,
)
from .creator import CreateLimits, create_package, validate_payload_path
from .errors import ArgumentError, PackageError, ValidationError, WorkspaceError
from .inspector import InspectLimits, inspect_deb
from .listing import list_packages
from .workspace import ENV_WORKSPACE, Workspace

__all__ = [
    "__version__",
    "ArgumentError",
    "BuildLimits",
    "ControlField",
    "CreateLimits",
    "ENV_WORKSPACE",
    "InspectLimits",
    "PackageError",
    "ParsedControl",
    "ValidationError",
    "Workspace",
    "WorkspaceError",
    "build_package",
    "create_package",
    "inspect_deb",
    "list_packages",
    "normalize_fields",
    "parse_control",
    "serialize_fields",
    "validate_control",
    "validate_payload_path",
]
