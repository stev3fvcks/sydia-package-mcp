# Changelog

All notable changes to `sydia-package-mcp` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-29

Initial release.

### Added

- MCP stdio server (`sydia-package-mcp`, `python3 -m sydia_package_mcp`)
  speaking newline-delimited JSON-RPC 2.0 with an 8 MiB line limit.
  - `initialize` (protocol versions `2025-06-18`, `2025-03-26`,
    `2024-11-05`, falling back to `2024-11-05`), `ping`, `tools/list`,
    `tools/call`, `notifications/initialized`, and the
    `sydia-package://templates/control` resource (`resources/list`,
    `resources/read`).
  - JSON-RPC errors: `-32700` parse error (`id: null`), `-32600` invalid
    request (`id: null`), `-32601` unknown method, `-32602` invalid params /
    unknown tool, `-32002` unknown resource. Tool failures are returned as
    `isError: true` results.
- Tools, each with a JSON Schema and hand-written argument validators:
  - `validate_control` — strict deb822 parsing and validation with errors,
    warnings and lower-cased fields.
  - `create_package` — scaffold a package project (`control`, `layout/`,
    `scripts/`, `README.md`) with rollback on failure.
  - `build_package` — deterministic `.deb` builder producing
    `ar(debian-binary, control.tar.gz, data.tar.gz)` with normalized
    ownership/modes, fixed mtimes (`SOURCE_DATE_EPOCH` or `0`), gzip
    `mtime=0`, and recomputed `Installed-Size`.
  - `inspect_deb` — bounded inspection of our own and `dpkg-deb`-style
    packages (gzip, xz and uncompressed tars; trailing `/` ar names accepted;
    zstd control archives rejected clearly; zstd/bzip2 data archives listed as
    not listed).
  - `list_packages` — list built `.deb` files with size and SHA-256.
- Workspace confinement via `SYDIA_PACKAGE_WORKSPACE` (default: startup
  working directory) with `os.path.realpath` containment checks and no
  symlink following while walking payloads.
- Reusable Python library: `Workspace`, `validate_control`, `create_package`,
  `build_package`, `inspect_deb`, `list_packages`, `parse_control`,
  `serialize_fields`, `normalize_fields`, and `BuildLimits` / `CreateLimits`
  / `InspectLimits`.
- Zero third-party dependencies; Python 3.11+ standard library only;
  cross-platform, no `dpkg-deb` and no subprocesses.
- Documentation: README with client configuration, `docs/DEB-FORMAT.md`,
  `SECURITY.md`, `CONTRIBUTING.md`, GPL-3.0-or-later license.
- Example package project in `examples/hello-tweak/`.
- GitHub Actions CI (Python 3.11–3.13): unit tests, `compileall`, smoke
  build and MCP stdio smoke test.

[0.1.0]: https://github.com/stev3fvcks/sydia-package-mcp/releases/tag/v0.1.0
