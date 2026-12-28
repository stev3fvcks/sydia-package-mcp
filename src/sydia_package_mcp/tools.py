"""MCP tool definitions: JSON Schemas, hand-written validators, dispatch.

The validators are deliberately independent from the JSON Schema documents:
each tool argument is checked by hand for object shape, required keys,
unknown keys, types, enum membership (where used), string length limits and
control characters in identifiers.  Schema violations become ``isError``
tool results; JSON-RPC structural problems (unknown tool, bad ``params``)
are handled by the protocol layer.
"""

from __future__ import annotations

import copy
import json
import sys
import traceback
from dataclasses import dataclass
from typing import Any, Callable

from .builder import build_package
from .control import MAX_CONTROL_BYTES, validate_control
from .creator import (
    MAX_CREATE_FILE_BYTES,
    MAX_CREATE_FILES,
    MAX_CREATE_TOTAL_BYTES,
    create_package,
    validate_payload_path,
)
from .errors import ArgumentError, PackageError
from .inspector import inspect_deb
from .listing import list_packages
from .workspace import MAX_PATH_ARG, Workspace, has_control_chars

MAX_CONTROL_TEXT_CHARS = MAX_CONTROL_BYTES
MAX_OUTPUT_ARG_CHARS = MAX_PATH_ARG


# ---------------------------------------------------------------------------
# JSON Schemas (JSON Schema 2020-12 subset)
# ---------------------------------------------------------------------------

_CONTROL_PROPERTY = {
    "type": "string",
    "minLength": 1,
    "maxLength": MAX_CONTROL_TEXT_CHARS,
    "description": "Raw deb822 control text: a single stanza with 'Field: value' lines. Required fields: Package, Version, Architecture, Description. Only Description may use continuation lines (prefixed with a space; blank lines as ' .').",
}

VALIDATE_CONTROL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "control": {
            "type": "string",
            "maxLength": MAX_CONTROL_TEXT_CHARS,
            "description": "Raw deb822 control text to validate (empty text is reported as invalid, not as an argument error).",
        }
    },
    "required": ["control"],
    "additionalProperties": False,
}

CREATE_PACKAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "directory": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_PATH_ARG,
            "description": "Workspace-relative directory for the new package project. It must not be the workspace root, and must either not exist or be an empty directory.",
        },
        "control": _CONTROL_PROPERTY,
        "files": {
            "type": "object",
            "maxProperties": MAX_CREATE_FILES,
            "additionalProperties": {
                "type": "string",
                "maxLength": MAX_CREATE_FILE_BYTES,
                "description": "UTF-8 text content of the payload file.",
            },
            "description": "Optional map of layout-relative file paths (for example 'Library/Application Support/MyTweak/tweak.txt') to UTF-8 text content. Paths must be relative, use '/' separators, and contain no '..', '.', empty components or control characters.",
        },
    },
    "required": ["directory", "control"],
    "additionalProperties": False,
}

BUILD_PACKAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "directory": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_PATH_ARG,
            "description": "Workspace-relative package project directory containing 'control' and 'layout/' (and optionally 'scripts/').",
        },
        "output": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_OUTPUT_ARG_CHARS,
            "description": "Optional output .deb path confined to the workspace. Defaults to 'dist/<Package>_<Version>_<Architecture>.deb'.",
        },
    },
    "required": ["directory"],
    "additionalProperties": False,
}

INSPECT_DEB_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_PATH_ARG,
            "description": "Workspace-confined path to a .deb file to inspect. The archive is parsed in memory; nothing is extracted.",
        }
    },
    "required": ["path"],
    "additionalProperties": False,
}

LIST_PACKAGES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "directory": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_PATH_ARG,
            "description": "Optional workspace-confined directory to scan for .deb files (non-recursive). Defaults to '<workspace>/dist'.",
        }
    },
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Hand-written argument validators
# ---------------------------------------------------------------------------


def _require_object(arguments: Any) -> dict:
    if not isinstance(arguments, dict):
        raise ArgumentError("arguments must be a JSON object")
    return arguments


def _reject_unknown(arguments: dict, allowed: set[str]) -> None:
    extra = sorted(key for key in arguments if key not in allowed)
    if extra:
        raise ArgumentError(f"unknown argument(s): {', '.join(repr(k) for k in extra)}")


def _string(
    value: Any,
    name: str,
    *,
    min_len: int = 1,
    max_len: int = MAX_PATH_ARG,
    identifier: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ArgumentError(f"'{name}' must be a string")
    if len(value) < min_len:
        if min_len == 1:
            raise ArgumentError(f"'{name}' must not be empty")
        raise ArgumentError(f"'{name}' must be at least {min_len} characters long")
    if len(value) > max_len:
        raise ArgumentError(f"'{name}' is too long ({len(value)} characters; maximum is {max_len})")
    if identifier:
        if has_control_chars(value):
            raise ArgumentError(f"'{name}' must not contain control characters")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ArgumentError(f"'{name}' contains invalid Unicode") from None
    return value


def _required(arguments: dict, key: str) -> Any:
    if key not in arguments:
        raise ArgumentError(f"missing required argument '{key}'")
    return arguments[key]


def _validator_validate_control(arguments: Any) -> dict[str, Any]:
    args = _require_object(arguments)
    _reject_unknown(args, {"control"})
    control = _string(_required(args, "control"), "control", min_len=0, max_len=MAX_CONTROL_TEXT_CHARS)
    return {"control": control}


def _validator_create_package(arguments: Any) -> dict[str, Any]:
    args = _require_object(arguments)
    _reject_unknown(args, {"directory", "control", "files"})
    directory = _string(_required(args, "directory"), "directory", identifier=True)
    control = _string(_required(args, "control"), "control", max_len=MAX_CONTROL_TEXT_CHARS)
    try:
        control.encode("utf-8")
    except UnicodeEncodeError:
        raise ArgumentError("'control' contains invalid Unicode") from None
    files: dict[str, str] | None = None
    if "files" in args:
        raw = args["files"]
        if not isinstance(raw, dict):
            raise ArgumentError("'files' must be an object mapping relative payload paths to text content")
        if len(raw) > MAX_CREATE_FILES:
            raise ArgumentError(f"'files' has too many entries ({len(raw)}; maximum is {MAX_CREATE_FILES})")
        files = {}
        total = 0
        for rel, content in raw.items():
            try:
                validate_payload_path(rel)
            except PackageError as exc:
                raise ArgumentError(f"invalid 'files' path: {exc}") from None
            if not isinstance(content, str):
                raise ArgumentError(f"'files[{rel!r}]' must be a string")
            if len(content) > MAX_CREATE_FILE_BYTES:
                raise ArgumentError(
                    f"'files[{rel!r}]' is too large ({len(content)} characters; maximum is {MAX_CREATE_FILE_BYTES})"
                )
            try:
                encoded_len = len(content.encode("utf-8"))
            except UnicodeEncodeError:
                raise ArgumentError(f"'files[{rel!r}]' contains invalid Unicode") from None
            total += encoded_len
            if total > MAX_CREATE_TOTAL_BYTES:
                raise ArgumentError(f"'files' content is too large in total (maximum is {MAX_CREATE_TOTAL_BYTES} bytes)")
            files[rel] = content
    return {"directory": directory, "control": control, "files": files}


def _validator_build_package(arguments: Any) -> dict[str, Any]:
    args = _require_object(arguments)
    _reject_unknown(args, {"directory", "output"})
    directory = _string(_required(args, "directory"), "directory", identifier=True)
    output = None
    if "output" in args:
        output = _string(args["output"], "output", identifier=True, max_len=MAX_OUTPUT_ARG_CHARS)
    return {"directory": directory, "output": output}


def _validator_inspect_deb(arguments: Any) -> dict[str, Any]:
    args = _require_object(arguments)
    _reject_unknown(args, {"path"})
    path = _string(_required(args, "path"), "path", identifier=True)
    return {"path": path}


def _validator_list_packages(arguments: Any) -> dict[str, Any]:
    args = _require_object(arguments)
    _reject_unknown(args, {"directory"})
    directory = None
    if "directory" in args:
        directory = _string(args["directory"], "directory", identifier=True)
    return {"directory": directory}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    validator: Callable[[Any], dict[str, Any]]
    handler: Callable[[Workspace, dict[str, Any]], dict[str, Any]]


def _handle_validate_control(ws: Workspace, kwargs: dict[str, Any]) -> dict[str, Any]:
    return validate_control(kwargs["control"])


def _handle_create_package(ws: Workspace, kwargs: dict[str, Any]) -> dict[str, Any]:
    return create_package(ws, kwargs["directory"], kwargs["control"], kwargs.get("files"))


def _handle_build_package(ws: Workspace, kwargs: dict[str, Any]) -> dict[str, Any]:
    return build_package(ws, kwargs["directory"], kwargs.get("output"))


def _handle_inspect_deb(ws: Workspace, kwargs: dict[str, Any]) -> dict[str, Any]:
    return inspect_deb(ws, kwargs["path"])


def _handle_list_packages(ws: Workspace, kwargs: dict[str, Any]) -> dict[str, Any]:
    return list_packages(ws, kwargs.get("directory"))


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="validate_control",
        description=(
            "Validate raw deb822 control text for a jailbreak/Cydia-style Debian package. "
            "Returns {valid, errors, warnings, fields}. Required fields: Package, Version, Architecture, Description; "
            "Maintainer is recommended. Multi-line values are only allowed for Description."
        ),
        input_schema=VALIDATE_CONTROL_SCHEMA,
        validator=_validator_validate_control,
        handler=_handle_validate_control,
    ),
    ToolSpec(
        name="create_package",
        description=(
            "Create a new package project inside the workspace: validates and writes 'control', creates 'layout/' "
            "(with optional UTF-8 text payload files), an empty 'scripts/' placeholder and a short README.md. "
            "The target directory must not exist or must be an empty directory."
        ),
        input_schema=CREATE_PACKAGE_SCHEMA,
        validator=_validator_create_package,
        handler=_handle_create_package,
    ),
    ToolSpec(
        name="build_package",
        description=(
            "Deterministically build a .deb from a package project directory (control + layout/ + optional scripts/). "
            "Writes atomically to 'dist/<Package>_<Version>_<Architecture>.deb' or the given workspace-confined output "
            "path. Recomputes Installed-Size; normalizes modes, ownership and mtimes; never runs maintainer scripts. "
            "Returns path, size, sha256, sha1, md5, installed_size, control fields, files and warnings."
        ),
        input_schema=BUILD_PACKAGE_SCHEMA,
        validator=_validator_build_package,
        handler=_handle_build_package,
    ),
    ToolSpec(
        name="inspect_deb",
        description=(
            "Inspect a .deb in the workspace (our own builds or typical dpkg-deb output). Parses ar, control.tar.gz / "
            ".xz / uncompressed and lists data.tar.gz / .xz / uncompressed entries. Returns control fields, ar members, "
            "maintainer scripts, listed payload entries (files_listed=false for zstd/bzip2 data archives), size and sha256."
        ),
        input_schema=INSPECT_DEB_SCHEMA,
        validator=_validator_inspect_deb,
        handler=_handle_inspect_deb,
    ),
    ToolSpec(
        name="list_packages",
        description=(
            "List built .deb files directly inside '<workspace>/dist' (or a given workspace-confined directory), "
            "sorted by name, with workspace-relative path, size and sha256."
        ),
        input_schema=LIST_PACKAGES_SCHEMA,
        validator=_validator_list_packages,
        handler=_handle_list_packages,
    ),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


def list_tools() -> list[dict[str, Any]]:
    """Return the ``tools/list`` payload entries (fresh copies of the schemas)."""

    return [
        {
            "name": spec.name,
            "description": spec.description,
            "inputSchema": copy.deepcopy(spec.input_schema),
        }
        for spec in TOOL_SPECS
    ]


def has_tool(name: str) -> bool:
    return name in TOOLS_BY_NAME


def _tool_success(result: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise TypeError("tool handler must return a dict")
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=True, separators=(",", ":"))}],
        "structuredContent": result,
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def call_tool(workspace: Workspace, name: str, arguments: Any) -> dict[str, Any]:
    """Validate *arguments* and run tool *name*; never raises.

    Returns the MCP ``tools/call`` result: a success object with ``content``
    and ``structuredContent``, or an error object with ``isError: true``.
    """

    spec = TOOLS_BY_NAME[name]
    try:
        kwargs = spec.validator(arguments)
    except ArgumentError as exc:
        return _tool_error(f"Invalid arguments for {name}: {exc}")
    try:
        result = spec.handler(workspace, kwargs)
    except PackageError as exc:
        return _tool_error(str(exc))
    except OSError as exc:
        return _tool_error(f"I/O error: {exc.strerror or exc}")
    except Exception as exc:  # defensive: a bug must not take the server down
        traceback.print_exc(file=sys.stderr)
        return _tool_error(f"Internal error ({type(exc).__name__}): {exc}")
    return _tool_success(result)
