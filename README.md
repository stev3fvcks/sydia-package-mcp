# sydia-package-mcp

*Making the jailbreak community ready for AI and modern open-source software development.*

`sydia-package-mcp` is a **Model Context Protocol (MCP) stdio server** and reusable **Python library** for authoring, validating, building and inspecting Debian `.deb` packages for modern jailbreak / Cydia-style iOS repositories (architectures `iphoneos-arm64`, `iphoneos-arm` and `all`).

It is part of the [Sydia](https://github.com/stev3fvcks/Sydia) umbrella project, alongside:

- [sydia-package-template](https://github.com/stev3fvcks/sydia-package-template) — the package project layout this tool builds (shared format: `control`, `layout/`, `scripts/`)
- [sydia-server](https://github.com/stev3fvcks/sydia-server) — the repository server that publishes the built packages
- [sydia-package-mcp](https://github.com/stev3fvcks/sydia-package-mcp) — this repository

---

> **Official repository:** packages built with this tool are served from
> <https://repo.sydia.dev/> at the host root, GPG-signed, with its repository
> website at the same URL. The archive keyring is
> <https://repo.sydia.dev/sydia-archive-keyring.gpg>; add the source with
> `deb [signed-by=/etc/apt/keyrings/sydia.gpg] https://repo.sydia.dev/ stable main`.
> Publish there with [sydia-server-mcp](https://github.com/stev3fvcks/sydia-server-mcp).
> Site: <https://sydia.dev>.


## Why this exists

Jailbreak repositories are Debian repositories: a package is a `.deb` (an `ar` archive holding `debian-binary`, `control.tar.*` and `data.tar.*`). Authoring one by hand means getting deb822 syntax, tar ownership/modes, gzip headers and ar padding exactly right, and it usually means running `dpkg-deb` from a shell.

`sydia-package-mcp` gives an AI agent (or any MCP client) five focused tools — and gives scripts the same functions as a plain Python library — with the following properties:

- **Zero third-party dependencies.** Python 3.11+ standard library only (`ar`, `tarfile`, `gzip`, `lzma`, `hashlib`, `json`). Clone it and run it; there is nothing to `pip install` at runtime.
- **Never invokes a shell or external process.** No `dpkg-deb`, no `subprocess`, no `os.system`. The `.deb` is written byte by byte in Python, so it works on macOS, Linux and Windows, and behaves identically everywhere.
- **Everything is confined to a workspace root.** Every path argument is resolved with `os.path.realpath` and must stay inside the workspace; `..`, absolute paths leaving the root, and symlinks pointing outside are rejected. Symlinked directories are never followed while walking payloads.
- **Untrusted input is treated as hostile.** Maintainer scripts are copied into the archive but never executed. Control text is parsed strictly (no header injection via folded `Maintainer`, no control characters, no duplicate fields). Inspecting a `.deb` bounds every header, member size and decompressed byte count, and extracts nothing to disk.
- **Deterministic builds.** Same project + same `SOURCE_DATE_EPOCH` (default `0`) = identical bytes, on every run and every output path.

## Requirements

- Python **3.11 or newer** (tested on 3.12 and 3.14)
- No runtime dependencies
- No `dpkg-deb` or other system tools

## Install

### From a checkout (no packaging step needed)

```sh
git clone https://github.com/stev3fvcks/sydia-package-mcp
cd sydia-package-mcp

# run the server directly from the source tree
PYTHONPATH=src python3 -m sydia_package_mcp

# run the test suite (no pip, no pytest)
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### As a package (console script)

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install .
sydia-package-mcp --version   # sydia-package-mcp 0.1.0
```

`pyproject.toml` is PEP 621 with `dependencies = []` and the console script `sydia-package-mcp = "sydia_package_mcp.__main__:main"`.

## Configure an MCP client

The server speaks **newline-delimited JSON-RPC 2.0 on stdin/stdout** (one JSON object per line, *not* `Content-Length` framing). Logs go to stderr only. Set `SYDIA_PACKAGE_WORKSPACE` to the directory the server is allowed to touch; it defaults to the process's current working directory at startup.

### opencode (`opencode.json`)

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "sydia-package": {
      "type": "local",
      "command": ["sydia-package-mcp"],
      "enabled": true,
      "environment": {
        "SYDIA_PACKAGE_WORKSPACE": "/absolute/path/to/workspace"
      }
    }
  }
}
```

Running from a checkout instead of an installed console script:

```json
{
  "mcp": {
    "sydia-package": {
      "type": "local",
      "command": ["python3", "-m", "sydia_package_mcp"],
      "enabled": true,
      "environment": {
        "PYTHONPATH": "/absolute/path/to/sydia-package-mcp/src",
        "SYDIA_PACKAGE_WORKSPACE": "/absolute/path/to/workspace"
      }
    }
  }
}
```

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "sydia-package": {
      "command": "sydia-package-mcp",
      "args": [],
      "env": {
        "SYDIA_PACKAGE_WORKSPACE": "/absolute/path/to/workspace"
      }
    }
  }
}
```

From a checkout: `"command": "python3"`, `"args": ["-m", "sydia_package_mcp"]`, and `"PYTHONPATH": "/absolute/path/to/sydia-package-mcp/src"` in `env`.

### Any other MCP client

Spawn the process with stdin/stdout pipes and send:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"my-client","version":"1.0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
```

## Workspace

| Setting | Behaviour |
| --- | --- |
| `SYDIA_PACKAGE_WORKSPACE` | Workspace root. If unset or empty, the current working directory at startup is used. Resolved to an absolute real path. |
| `SOURCE_DATE_EPOCH` | Optional non-negative integer (seconds). Sets the mtime of every tar entry. Default `0`. Invalid values make `build_package` fail with a clear error. |
| `--workspace DIR` | Optional CLI flag that overrides the environment variable. |

Confinement rules, applied to every directory/output/path argument:

1. Relative paths are joined to the workspace root; absolute paths are used as given.
2. The result is normalized with `os.path.realpath`, so **symlinks are resolved before the check**.
3. It must equal the root or be inside it (`os.path.commonpath([root, target]) == root`). Sibling-prefix tricks (`/ws` vs `/ws-evil`), `..`, and symlinks pointing outside are rejected with `path '…' resolves outside the workspace root`.
4. `create_package` additionally refuses the workspace root itself and refuses to touch a non-empty directory.
5. While walking `layout/`, symlinked directories are never followed (`os.walk(followlinks=False)`). They are archived as symlink entries only if the link target is relative and contains no `..` component.
6. Control characters in path arguments are rejected; `inspect_deb` extracts nothing to disk, and no code path starts a subprocess.

## Package project layout

The format is shared with [sydia-package-template](https://github.com/stev3fvcks/sydia-package-template):

```
my-package/
├── control                  # required: deb822 single stanza
├── layout/                  # required: payload tree, installed relative to / on the device
│   └── Library/
│       └── Application Support/
│           └── MyTweak/
│               └── tweak.txt
├── scripts/                 # optional: preinst, postinst, prerm, postrm (allowlist only)
│   └── postinst
└── README.md                # ignored by the builder
```

- **`control`** — deb822 fields. Required: `Package`, `Version`, `Architecture`, `Description` (non-empty synopsis). Recommended: `Maintainer` (warned if missing or without `<email>`), `Name`, `Author`, `Section`, `Depiction`, `Homepage`, `Icon` (URL fields should start with `http://` or `https://`). Unknown fields such as `X-Custom` are kept and preserved in order.
- **`layout/`** — every real directory, regular file and symlink becomes the data archive. Modes are normalized: directories `0755`, files `0644` (or `0755` when the source file has any execute bit), symlinks `0777` with the link target preserved. Symlinks must be relative and must not contain `..`.
- **`scripts/`** — only the four allowlisted names `preinst`, `postinst`, `prerm`, `postrm` are copied (into the control archive, mode `0755`, regardless of source mode). Anything else in `scripts/` is **ignored**. The builder never executes them.
- Everything else in the project directory (`README.md`, editor files, ...) is ignored.

A ready-to-build example lives in [`examples/hello-tweak/`](examples/hello-tweak/). `Installed-Size` is always recomputed at build time (any existing value is dropped and replaced with the real payload size in KiB, rounded up; `0` for an empty payload).

## MCP protocol surface

- Transport: one JSON object per line on stdin/stdout. Lines are capped at **8 MiB**; longer lines are drained and answered with a `-32700` parse error. Blank lines are ignored. EOF exits with status `0`.
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`, `resources/list`, `resources/read`; notification `notifications/initialized` (no reply; unknown notifications are ignored).
- `initialize` echoes `protocolVersion` when it is one of `2025-06-18`, `2025-03-26`, `2024-11-05`; anything else falls back to `2024-11-05`.

```json
{
  "protocolVersion": "2025-06-18",
  "capabilities": {
    "tools": { "listChanged": false },
    "resources": { "subscribe": false, "listChanged": false }
  },
  "serverInfo": { "name": "sydia-package-mcp", "version": "0.1.0" }
}
```

- Errors:

| Situation | Response |
| --- | --- |
| Invalid JSON / invalid UTF-8 / line over 8 MiB | JSON-RPC error `-32700`, `id: null` |
| Invalid request (not an object, wrong `jsonrpc`, missing/non-string `method`, invalid `id` type) | JSON-RPC error `-32600`, `id: null` |
| Unknown request method | JSON-RPC error `-32601`, request `id` echoed |
| Bad `tools/call` params (missing `name`, non-object `arguments`) or unknown tool | JSON-RPC error `-32602`, request `id` echoed |
| Unknown resource URI on `resources/read` | JSON-RPC error `-32002` |
| Tool failure: schema-invalid arguments, validation errors, I/O errors, workspace escapes | Normal result `{"content":[{"type":"text","text":"<clear error>"}],"isError":true}` (no `structuredContent`) |
| Tool success | `{"content":[{"type":"text","text":"<JSON of structuredContent>"}],"structuredContent":{...}}` |

### Resources

| URI | Content |
| --- | --- |
| `sydia-package://templates/control` | An annotated, valid example `control` file (`text/plain`). It passes `validate_control` with no warnings, so resource-aware clients can drop it straight into a package. |

## Tools

All tool arguments are validated by hand-written validators that mirror the published JSON Schemas (types, required keys, `additionalProperties: false`, string length limits, control characters in identifiers).

### 1. `validate_control`

Validate raw deb822 control text. An invalid control file is a *successful* call with `valid: false`; schema-invalid arguments (missing `control`, wrong type, extra keys) are `isError: true`.

Input:

```json
{
  "control": "Package: com.example.hello\nVersion: 1.0.0\nArchitecture: iphoneos-arm64\nMaintainer: Jane <jane@example.com>\nDescription: Hello\n Long description.\n .\n Second paragraph.\n"
}
```

Result (`structuredContent`):

```json
{
  "valid": true,
  "errors": [],
  "warnings": [],
  "fields": {
    "package": "com.example.hello",
    "version": "1.0.0",
    "architecture": "iphoneos-arm64",
    "maintainer": "Jane <jane@example.com>",
    "description": "Hello\nLong description.\n.\nSecond paragraph."
  }
}
```

Rules:

- `Package`: `^[a-z0-9][a-z0-9+.-]+$`, at most 128 characters.
- `Version`: `[epoch:]upstream[-revision]`; optional numeric `Epoch:`; upstream starts with an ASCII alphanumeric and uses `[A-Za-z0-9.+~:-]` (it may not end in `-` or `:`); an optional `-revision` uses `[A-Za-z0-9.+~]+`. No whitespace.
- `Architecture`: `^[a-z0-9][a-z0-9-]*$` (error otherwise); a valid but unusual architecture such as `amd64` is only a warning.
- `Description`: the first line is the synopsis (non-empty; warned above 120 characters). Continuation lines start with a space or tab; `" ."` is a blank line. `fields["description"]` joins the logical lines with `\n` and keeps blank lines as `.`.
- Only `Description` may have continuation lines. A folded `Maintainer` (or any other field, known or unknown) is rejected as a possible header injection. NUL, CR and other control characters are rejected.
- `Maintainer`, `Section`, `Name`, `Author`, `Depiction`, `Homepage`, `Icon`, unknown fields: allowed. Missing `Maintainer` or one without `<email>` warns; `Depiction`/`Homepage`/`Icon` not starting with `http://` or `https://` warns.
- `Installed-Size`, if present, must be a non-negative integer (`[0-9]+`). The builder ignores it and recomputes the value.
- Field names must match `^[A-Za-z0-9][A-Za-z0-9-]*$`; duplicates (case-insensitive) are errors; blank lines inside the stanza are errors.

### 2. `create_package`

Create a new package project inside the workspace. `directory` must not be the workspace root and must either not exist or be an empty directory. The control text is validated first and every `files` path is checked before anything is written, so a failed call leaves no partial project behind.

Input:

```json
{
  "directory": "hello-tweak",
  "control": "Package: com.example.hello\nVersion: 1.0.0\nArchitecture: iphoneos-arm64\nMaintainer: Jane <jane@example.com>\nDescription: Hello\n",
  "files": {
    "Library/Application Support/HelloTweak/hello.txt": "Hello from Sydia\n"
  }
}
```

`files` is optional. Keys are `layout/`-relative file paths: relative, `/` separators, no `..`, `.`, empty components, trailing `/`, backslashes or control characters. Values are UTF-8 text (max 4 MiB per file in the tool schema, 5000 files, 64 MiB total at the library level). A path may not be both a file and the parent directory of another file.

Result:

```json
{
  "directory": "hello-tweak",
  "created": [
    "hello-tweak/control",
    "hello-tweak/README.md",
    "hello-tweak/layout",
    "hello-tweak/layout/Library/Application Support/HelloTweak/hello.txt",
    "hello-tweak/scripts"
  ],
  "files": ["Library/Application Support/HelloTweak/hello.txt"],
  "control": { "package": "com.example.hello", "version": "1.0.0", "architecture": "iphoneos-arm64", "maintainer": "Jane <jane@example.com>", "description": "Hello" },
  "validation": { "valid": true, "errors": [], "warnings": [], "fields": { "…": "…" } }
}
```

Also written: an empty `scripts/` directory (placeholder) and a short `README.md` with build instructions.

### 3. `build_package`

Build a deterministic `.deb` from a project directory. `output` is optional; by default the package is written to `dist/<Package>_<Version>_<Architecture>.deb` (an `Epoch:` colon stays in the filename, e.g. `…_1:2.0-1_iphoneos-arm64.deb`). Parent directories of `output` are created, and the file is written atomically (temp file in the destination directory + `os.replace`).

Input:

```json
{ "directory": "hello-tweak", "output": "dist/hello.deb" }
```

Result:

```json
{
  "path": "dist/com.example.hello_1.0.0_iphoneos-arm64.deb",
  "size": 652,
  "sha256": "…",
  "sha1": "…",
  "md5": "…",
  "installed_size": 1,
  "control": {
    "package": "com.example.hello",
    "version": "1.0.0",
    "architecture": "iphoneos-arm64",
    "maintainer": "Jane <jane@example.com>",
    "description": "Hello",
    "installed-size": "1"
  },
  "files": ["Library/Application Support/HelloTweak/hello.txt"],
  "warnings": []
}
```

- `path` is relative to the workspace; `files` lists payload files and symlinks relative to `layout/` (directories are implied).
- `control` is the normalized control (lower-cased field names, in order, with the recomputed `installed-size` last).
- `warnings` carries the `validate_control` warnings seen while building (for example a missing `Maintainer`).
- Limits: 100,000 payload entries, 1 GiB of regular-file payload bytes, 256 KiB control, 1 MiB per maintainer script (4 MiB total). Exceeding any of them is a clear error, not a truncated package.

Build rules (details in [docs/DEB-FORMAT.md](docs/DEB-FORMAT.md)):

1. Validate `control`; fail on any error.
2. Walk `layout/` without following symlinks; reject special file types (FIFOs, sockets, devices), non-UTF-8 names, control characters in names, and symlinks that are absolute or contain `..`.
3. Data tar: entries prefixed `./`, sorted by path, with a root `./` directory entry and explicit parent directories; uid/gid `0`, uname/gname `root`; mtime `SOURCE_DATE_EPOCH` or `0`; dirs `0755`, files `0644`/`0755`, symlinks `0777`.
4. Control tar: `./control` (mode `0644`) containing the normalized control (original fields in order, any `Installed-Size` dropped, `Installed-Size: <KiB>` appended; `ceil(payload_bytes / 1024)`, `0` when empty), plus `./preinst`, `./postinst`, `./prerm`, `./postrm` when present (mode `0755`), sorted by name.
5. Both tars use PAX format (long and non-ASCII names work) and gzip with `mtime=0` and no embedded filename.
6. `debian-binary` is `2.0\n`; the ar archive holds `debian-binary`, `control.tar.gz`, `data.tar.gz` in that order, with 60-byte headers and a `\n` pad byte after odd-sized members.

### 4. `inspect_deb`

Inspect a `.deb` already in the workspace — our own builds or typical `dpkg-deb` output (`control.tar.xz`, trailing `/` on ar member names, entries with or without `./`).

Input:

```json
{ "path": "dist/com.example.hello_1.0.0_iphoneos-arm64.deb" }
```

Result:

```json
{
  "control": { "package": "com.example.hello", "version": "1.0.0", "architecture": "iphoneos-arm64", "maintainer": "Jane <jane@example.com>", "description": "Hello", "installed-size": "1" },
  "fields": { "package": "com.example.hello", "version": "1.0.0", "architecture": "iphoneos-arm64", "maintainer": "Jane <jane@example.com>", "description": "Hello", "installed-size": "1" },
  "members": ["debian-binary", "control.tar.gz", "data.tar.gz"],
  "scripts": [],
  "files": [".", "./Library", "./Library/Application Support", "./Library/Application Support/HelloTweak", "./Library/Application Support/HelloTweak/hello.txt"],
  "files_listed": true,
  "size": 652,
  "sha256": "…",
  "warnings": []
}
```

- `control` and `fields` are the same mapping (lower-cased field name → value, insertion order preserved).
- `members` lists the ar members in archive order (a single trailing `/` is accepted and stripped).
- `scripts` lists regular-file maintainer scripts found in the control archive, in canonical order `preinst`, `postinst`, `prerm`, `postrm`.
- `files` lists data archive entry names as stored (root `.`, directories without trailing slash, then files); entries are not extracted. `files_listed` is `true` for `data.tar.gz`, `data.tar.xz` and uncompressed `data.tar`.
- `data.tar.zst` and `data.tar.bz2` are not decompressed: `files` is `[]`, `files_listed` is `false`, and `warnings` says why. `control.tar.zst` is **not supported** (the standard library has no zstd) and produces a clear error suggesting gzip or xz.
- Errors (all `isError: true`): not an ar archive, truncated header/member, bad header magic, unsafe member name (`..`, `/`), invalid size field, member over 2 GiB, archive over 2 GiB, too many members, missing `debian-binary`, format not starting with `2.0`, missing control archive, missing data archive, unknown data compression, corrupt gzip/xz/tar, control archive expanding beyond 64 MiB, control file over 4 MiB, more than 10,000 control entries, data archive expanding beyond 2 GiB or listing more than 100,000 entries, malformed or non-UTF-8 control text.

### 5. `list_packages`

List `.deb` files directly inside `<workspace>/dist` (or a given directory), sorted by name. Missing default `dist/` is simply an empty list; an explicitly requested missing directory is an error. Non-`.deb` entries, directories and symlinks are skipped.

Input: `{}` or `{ "directory": "dist" }`

Result:

```json
{
  "directory": "dist",
  "packages": [
    {
      "name": "com.example.hello_1.0.0_iphoneos-arm64.deb",
      "path": "dist/com.example.hello_1.0.0_iphoneos-arm64.deb",
      "size": 652,
      "sha256": "…"
    }
  ],
  "count": 1
}
```

## Library usage

The MCP server is a thin layer over the same functions:

```python
from sydia_package_mcp import Workspace, validate_control, create_package, build_package, inspect_deb, list_packages

ws = Workspace("/srv/sydia-workspace")          # or Workspace() to use $SYDIA_PACKAGE_WORKSPACE / cwd
print(validate_control(open("control", encoding="utf-8").read()))

created = create_package(ws, "hello-tweak", control_text, {"Library/Hello/hello.txt": "hello\n"})
meta = build_package(ws, "hello-tweak")          # optional output="dist/custom.deb"
info = inspect_deb(ws, meta["path"])
print(meta["sha256"], info["fields"]["installed-size"], list_packages(ws)["count"])
```

Exceptions (`PackageError`, `WorkspaceError`, `ValidationError`) are raised for failures; `tools/call` converts them into `isError` results. `BuildLimits`, `CreateLimits` and `InspectLimits` let embedders tighten (or raise) the caps.

## .deb format notes

See [docs/DEB-FORMAT.md](docs/DEB-FORMAT.md) for the byte-level layout. In short:

- `ar` global header `!<arch>\n`; members `debian-binary`, `control.tar.gz`, `data.tar.gz`; 60-byte headers with no trailing slash; `mtime`/`uid`/`gid` `"0"`, mode `"100644"`; `\n` padding after odd-sized members.
- Tars are PAX, sorted, `./`-prefixed, uid/gid `0`, uname/gname `root`, with explicit parent directories and a root `./` directory entry.
- gzip streams have `mtime=0` and no filename.
- `Installed-Size` is `ceil(sum(regular file bytes) / 1024)`, `0` when empty — directories and symlinks do not count.

## Caveats

- **zstd** is not in the Python standard library: `control.tar.zst` is rejected with a clear message, and `data.tar.zst`/`data.tar.bz2` packages are still parsed for control/scripts but their file list is not available (`files_listed: false`). Our builder emits gzip archives, which every dpkg/Cydia-style client understands.
- `inspect_deb` reads the archive into memory. The default cap is 2 GiB; lower `InspectLimits.max_archive_bytes` if that is too much for your environment.
- A version with an epoch keeps its `:` in the default filename (per the naming scheme `<Package>_<Version>_<Architecture>.deb`); that is fine on POSIX platforms but `:` is not a valid filename character on Windows. Pass an explicit `output` there.
- Filenames are archived exactly as the OS reports them. macOS may normalize Unicode filenames (NFD vs NFC), so a project copied between macOS and Linux can produce different bytes for non-ASCII names even though the build is deterministic on each platform.
- The tool-level `create_package` limit of 4 MiB per file exists so an oversized file is reported as a tool error before the 8 MiB JSON-RPC line bound cuts the request off.
- Protocol negotiation is intentionally simple: any requested version other than the three listed above is answered with `2024-11-05`.
- This is a 0.1.x tool: the API and schema may still change. See [CHANGELOG.md](CHANGELOG.md).

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m compileall -q src tests
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). CI runs the same commands on Ubuntu with Python 3.12 plus a smoke build of `examples/hello-tweak`.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
