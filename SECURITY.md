# Security Policy

`sydia-package-mcp` parses and generates package archives, often on behalf of
an AI agent that is reacting to untrusted input. Security is therefore a
design constraint, not an afterthought.

## Reporting a vulnerability

Please **do not** open a public issue for security problems.

- Use GitHub's private vulnerability reporting: go to the
  [Security tab](https://github.com/stev3fvcks/sydia-package-mcp/security) of
  the repository and choose **Report a vulnerability**.
- Include the version (or commit), a minimal reproducer, the affected
  tool/function, and the impact you believe it has.
- You can expect an acknowledgement within a few days. Please allow time for
  a fix and release before public disclosure.

## Supported versions

| Version | Supported |
| --- | --- |
| 0.1.x | Yes (current) |

## Security model

### Trust boundaries

- **Trusted:** the operator who configures the workspace root and the MCP
  client; the Python interpreter and standard library.
- **Untrusted:** the contents of package projects (`control`, `layout/`,
  `scripts/`), the bytes of any `.deb` passed to `inspect_deb`, and all MCP
  tool arguments (which may be influenced by prompt-injected content).

### Controls

1. **Workspace confinement.** Every directory/output/path argument is joined
   to the workspace root, normalized with `os.path.realpath` (symlinks
   resolved) and checked with `os.path.commonpath([root, target]) == root`.
   Paths that are or resolve outside the root are rejected, including
   sibling-prefix paths and symlinks. `create_package` refuses the root itself
   and non-empty directories. Path arguments with NUL or other control
   characters are rejected.
2. **No shell, no subprocesses.** The library never calls `subprocess`,
   `os.system`, `os.popen` or similar. Maintainer scripts in `scripts/` are
   copied byte-for-byte into the control archive (mode `0755`) and are never
   executed. `inspect_deb` never extracts files to disk.
3. **No symlink following during payload walks.** `os.walk(followlinks=False)`
   plus explicit removal of symlinked directories from the descent list.
   Symlinks are archived only when their target is relative and contains no
   `..` component; absolute targets and `..` targets are errors.
4. **Strict control parsing.** Duplicate fields, invalid field names, NUL/CR
   and other control characters, blank lines inside the stanza, and
   continuation lines under any field other than `Description` (header
   injection) are rejected. Error messages never echo raw control characters
   or huge values.
5. **Bounded archive parsing.** `inspect_deb` checks magic numbers, the
   60-byte header magic, decimal size fields, member names, and truncation
   before slicing any data. Defaults: archive and member at most 2 GiB, at
   most 64 ar members, control tar at most 64 MiB decompressed, control file
   at most 4 MiB, at most 10,000 control entries, data archives never
   extracted, data listing capped at 100,000 entries and 2 GiB decompressed.
   Decompression bombs hit the byte cap and fail with a clear error.
6. **Bounded writing.** Payload walks cap entries (100,000) and regular-file
   bytes (1 GiB); control files (256 KiB) and maintainer scripts (1 MiB each,
   4 MiB total) are capped; `create_package` caps files (5,000), per-file
   size (4 MiB) and total size (64 MiB). Output is written atomically (temp
   file in the destination directory + `os.replace`), and a failed
   `create_package` rolls back what it created.
7. **Protocol robustness.** The stdio loop never crashes on malformed input:
   invalid UTF-8, invalid JSON, deeply nested JSON, oversized lines (over
   8 MiB, drained without buffering), unknown methods/notifications and
   unexpected exceptions are converted into JSON-RPC errors. stdout carries
   protocol lines only; logs go to stderr.
8. **Zero dependencies.** Nothing outside the Python standard library is
   imported or executed at runtime, which removes the supply-chain surface
   of a dependency tree.

### Limits and known limitations

- `inspect_deb` reads the whole archive into memory (default cap 2 GiB). For
  very large packages, or memory-constrained hosts, pass a smaller
  `InspectLimits(max_archive_bytes=...)` from the library API.
- A gzip/xz archive can still consume CPU up to the decompressed-byte caps
  before the cap is reached; the caps bound memory and output, not CPU time.
- `control.tar.zst` is rejected with a clear error because zstd is not in the
  standard library. `data.tar.zst`/`data.tar.bz2` are never decompressed.
- The builder is not hardened against a local attacker who concurrently
  modifies files inside the workspace during a build (TOCTOU); the workspace
  is assumed to be controlled by the operator. File reads use `O_NOFOLLOW`
  where applicable and write paths use exclusive-create or atomic replace.
- Files written by `create_package` use the process umask; the builder
  archives normalized modes regardless of source permissions.
- Denial of service by flooding the server with requests or huge valid
  payloads within the documented limits is not mitigated beyond those limits;
  run the server with the same trust you would give any local build tool.
- No cryptographic signature is produced or verified for `.deb` files; the
  SHA-256 reported by the tools identifies the bytes only.

## Hardening checklist for deployments

- Point `SYDIA_PACKAGE_WORKSPACE` at a dedicated directory containing only
  package projects and build outputs.
- Run the server as an unprivileged user.
- Keep Python 3.11+ patched; standard-library `tarfile`, `gzip` and `lzma`
  fixes are part of your security surface.
- Treat `create_package`, `build_package` and `inspect_deb` results as you
  would any local file writes/reads when deciding which MCP tools to
  auto-approve.
