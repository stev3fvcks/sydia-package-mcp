"""Command-line entry point: ``sydia-package-mcp`` / ``python -m sydia_package_mcp``.

Runs the MCP stdio server.  stdout is reserved for JSON-RPC protocol lines;
banners, logs and errors go to stderr only.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .errors import PackageError
from .protocol import SERVER_NAME, MCPServer, serve_stdio
from .workspace import ENV_WORKSPACE, Workspace


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=SERVER_NAME,
        description=(
            "MCP stdio server for authoring, validating, building and inspecting Debian .deb packages "
            "for jailbreak/Cydia-style iOS repositories. Speaks newline-delimited JSON-RPC 2.0 on stdin/stdout."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--workspace",
        metavar="DIR",
        default=None,
        help=f"Workspace root directory (overrides ${ENV_WORKSPACE}; default: the current working directory).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        workspace = Workspace(args.workspace) if args.workspace is not None else Workspace()
    except PackageError as exc:
        print(f"{SERVER_NAME}: {exc}", file=sys.stderr)
        return 2
    server = MCPServer(workspace)
    server.log(f"v{__version__} listening on stdio (workspace: {workspace.root})")
    try:
        return serve_stdio(server, sys.stdin.buffer, sys.stdout.buffer)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
