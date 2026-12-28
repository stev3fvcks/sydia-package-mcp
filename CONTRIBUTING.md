# Contributing to sydia-package-mcp

Thanks for helping improve `sydia-package-mcp`. This project is deliberately
small and dependency-free; contributions should keep it that way.

## Ground rules

- **Python 3.11+ standard library only.** No third-party runtime or test
  dependencies. If you think you need one, open an issue first.
- **No shell, no subprocesses.** Production code under `src/` must not start
  external processes or execute maintainer scripts. (Tests spawn the server
  as a subprocess to exercise stdio, which is fine.)
- **Everything stays inside the workspace.** New file operations must go
  through `Workspace.resolve` / `ensure_workspace`, and payload walks must
  keep `followlinks=False`.
- **Deterministic output.** Any change to `build_package` must keep builds
  byte-identical across runs and output paths. Update
  [docs/DEB-FORMAT.md](docs/DEB-FORMAT.md) when the format changes.
- **Errors are values, not crashes.** User-triggerable problems raise
  `PackageError` (or subclasses) in the library; the tool layer converts them
  into `isError: true` results. The protocol loop must never crash on bad
  input.

## Getting started

```sh
git clone https://github.com/stev3fvcks/sydia-package-mcp
cd sydia-package-mcp

# run the full test suite (no pip, no pytest)
PYTHONPATH=src python3 -m unittest discover -s tests -v

# byte-compile everything
python3 -m compileall -q src tests

# smoke build the example
TMP="$(mktemp -d)"; cp -R examples/hello-tweak "$TMP/"
SYDIA_PACKAGE_WORKSPACE="$TMP" PYTHONPATH=src python3 -c \
  'from sydia_package_mcp import Workspace, build_package; print(build_package(Workspace(), "hello-tweak")["sha256"])'
```

To run the server manually:

```sh
SYDIA_PACKAGE_WORKSPACE=/path/to/workspace PYTHONPATH=src python3 -m sydia_package_mcp
```

stdout is protocol-only, so type JSON lines (or pipe them in); logs appear on
stderr.

## Project layout

```
src/sydia_package_mcp/
  __init__.py      public library exports
  __main__.py      CLI entry point (console script + python -m)
  workspace.py     workspace confinement
  errors.py        PackageError hierarchy
  control.py       deb822 parser, validator, serializer
  ar.py            ar archive reader/writer
  builder.py       deterministic .deb builder
  inspector.py     bounded .deb inspector
  creator.py       create_package scaffolding
  listing.py       list_packages
  tools.py         JSON Schemas, hand-written validators, tool dispatch
  protocol.py      newline-delimited JSON-RPC 2.0 / MCP stdio server
tests/
  helpers.py       independent ar reader/writer and tar helpers (no production imports)
  test_*.py        unittest suites
examples/hello-tweak/  buildable example package project
docs/DEB-FORMAT.md     byte-level format reference
```

## Making changes

1. **Open an issue or draft PR first** for anything beyond a small fix, so
   the design can be agreed on.
2. **Add tests.** Every behaviour change needs a unittest in `tests/`. The
   `tests/helpers.py` ar reader/writer is intentionally independent of
   `src/sydia_package_mcp/ar.py`; use it when verifying emitted bytes rather
   than calling the production reader.
3. **Keep schemas and validators in sync.** When you add or change a tool
   argument, update the JSON Schema in `tools.py`, the hand-written validator
   next to it, the README tool reference, and the protocol tests.
4. **Respect the limits.** If you introduce a new size/count cap, make it a
   constant (preferably overridable through a `*Limits` dataclass for
   library callers) and test the error path with a small limit.
5. **No new identifiers using the word "cydia".** The project is
   `sydia-package-mcp` / `sydia_package_mcp`; "Cydia-style" is fine in prose
   when describing compatibility.
6. Run the full suite and `compileall` before pushing. CI runs Python 3.11,
   3.12 and 3.13 on Ubuntu, with the test suite, byte-compilation and a smoke
   build.

## Style

- Follow the formatting of the surrounding code (4-space indentation, type
  hints, `from __future__ import annotations`, dataclasses for small value
  types).
- Prefer clear, actionable error messages; never include raw control
  characters or huge user input in them.
- Keep comments about *why*, not *what*, and keep docstrings accurate.
- Lines are kept reasonably short; there is no enforced formatter, so do not
  reformat unrelated code in the same change.

## Commit messages

Short imperative subject (for example `Add xz support to inspect_deb`),
optionally followed by a body explaining the motivation and testing done.
Group related changes into one commit.

## License

By contributing you agree that your contributions are licensed under
GPL-3.0-or-later (see [LICENSE](LICENSE)).
