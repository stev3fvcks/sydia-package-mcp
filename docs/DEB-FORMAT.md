# The .deb format produced and accepted by sydia-package-mcp

This document describes the exact bytes `build_package` emits, why they are
deterministic, and what `inspect_deb` accepts. It is the reference for anyone
reimplementing the builder or checking a package by hand.

## 1. Overall layout

A `.deb` is a Unix `ar` archive:

```
+--------------------------------------------------------------+
| !<arch>\n                        (8-byte global header)       |
+--------------------------------------------------------------+
| debian-binary     member header + "2.0\n" + "\n" pad          |
+--------------------------------------------------------------+
| control.tar.gz    member header + gzip(PAX tar) + pad?       |
+--------------------------------------------------------------+
| data.tar.gz       member header + gzip(PAX tar) + pad?       |
+--------------------------------------------------------------+
```

Members are always written in this order: `debian-binary`, `control.tar.gz`,
`data.tar.gz`. (Debian only requires `debian-binary` first; keeping the
control archive before the data archive matches `dpkg-deb`.)

## 2. ar member headers

Every member header is exactly **60 bytes**, ASCII, left-justified and
space-padded:

| Offset | Size | Field | Value written by `build_package` |
| --- | --- | --- | --- |
| 0 | 16 | file identifier | member name (`debian-binary`, `control.tar.gz`, `data.tar.gz`), left-justified, space-padded, **no trailing slash** |
| 16 | 12 | modification time | `0` |
| 28 | 6 | owner id | `0` |
| 34 | 6 | group id | `0` |
| 40 | 8 | file mode | `100644` |
| 48 | 10 | file size | decimal byte length of the member data, left-justified |
| 58 | 2 | end-of-header magic | `` `\n `` (0x60 0x0A) |

All three names are at most 15 characters, so they fit the 16-byte field
without an extension table. The three members are 13, 14 and 11 bytes long
respectively; nothing here relies on GNU or BSD long-name extensions.

If a member's data length is **odd**, a single `b"\n"` byte follows the data
so the next header starts at an even offset. The padding byte is *not* counted
in the size field. For example, `debian-binary` has 4 bytes of data and needs
no padding.

## 3. `debian-binary`

Exactly five bytes:

```
32 2e 30 0a          "2.0\n"
```

## 4. Tarballs

Both tarballs are written with Python's `tarfile` in **PAX format**
(`tarfile.PAX_FORMAT`, UTF-8). PAX is what modern `dpkg-deb` produces; it
carries long paths, long link targets and non-ASCII names without GNU
extensions. For ordinary short ASCII paths no extended (`././@PaxHeader`)
records are emitted at all.

Common rules for every entry in both tarballs:

- **Name**: prefixed `./`. Directories end with `/` in the archive
  (`./`, `./Library/`, `./Library/Application Support/`, ...).
- **Order**: sorted by path. The payload root `./` is first; a parent
  directory always sorts before its children.
- **mtime**: `int(SOURCE_DATE_EPOCH)` when that environment variable is set
  (a non-negative decimal integer; anything else is an error), otherwise `0`.
- **Ownership**: `uid = 0`, `gid = 0`, `uname = "root"`, `gname = "root"`.
- **Permutations**: only the type, mode, size, mtime, names and contents are
  written; no atime/ctime, no user or group databases, no device numbers.

### 4.1 `data.tar.gz`

Built from `layout/`:

| Payload entry | Tar type | Mode | Size | Link target |
| --- | --- | --- | --- | --- |
| directory (and every parent of a file or symlink) | `DIRTYPE` (`5`) | `0755` | 0 | — |
| regular file with no execute bit | `REGTYPE` (`0`) | `0644` | file length | — |
| regular file with any execute bit (`0o111`) | `REGTYPE` (`0`) | `0755` | file length | — |
| symbolic link | `SYMTYPE` (`2`) | `0777` | 0 | `readlink()` result, unchanged |

The payload root itself is always present as `./` (mode `0755`). An empty
`layout/` therefore yields a tar with exactly one entry.

The walk:

- uses `os.walk(..., followlinks=False)` and also removes symlinked
  directories from the descent list, so a symlink to a directory is **never**
  followed;
- sorts directory and file names at every level, then sorts the final entry
  list by relative path;
- treats a symlink as an archive entry whether it points to a file, a
  directory, or nothing at all (dangling links are allowed);
- rejects symlinks whose target is absolute or contains a `..` component;
- rejects FIFOs, sockets, block/character devices and non-UTF-8 names;
- never stores the original mode bits, owner, group, mtime or xattrs.

### 4.2 `control.tar.gz`

| Entry | Source | Mode | Notes |
| --- | --- | --- | --- |
| `./control` | normalized `control` text (UTF-8) | `0644` | always present |
| `./preinst`, `./postinst`, `./prerm`, `./postrm` | `scripts/<name>` when it exists | `0755` | allowlist only; other files in `scripts/` are ignored |

Entries are sorted by name, which gives `./control`, `./postinst`,
`./postrm`, `./preinst`, `./prerm` when all scripts exist. Scripts keep their
bytes exactly (including CRLF or a missing shebang); their source mode is
irrelevant. Scripts are **never executed** by the builder.

### 4.3 Control normalization

Starting from the original field order:

1. every existing `Installed-Size` field is dropped (any casing);
2. `Installed-Size: <KiB>` is appended as the last field;
3. every other field keeps its original name casing, order, and value;
4. `Description` is serialized as `Description: <synopsis>` followed by one
   line per continuation line, each prefixed with a **single** space; blank
   lines (` .`) stay ` .`;
5. the text ends with exactly one trailing `\n`.

Example:

```
Package: com.example.hello
Version: 1.0.0
Architecture: iphoneos-arm64
Maintainer: Jane <jane@example.com>
Description: Hello synopsis
 First continuation line.
 .
 Second paragraph.
Installed-Size: 3
```

Because `Installed-Size` is recomputed, a stale value in a project's
`control` file never leaks into a package.

## 5. `Installed-Size`

`Installed-Size` is the payload size in KiB:

```
installed_size_kib = ceil(sum(size of every regular file in layout/) / 1024)   # 0 for an empty payload
```

- Only **regular-file bytes** count. Directories, symlinks, tar headers,
  gzip and ar overhead, and maintainer scripts do not.
- `ceil` is implemented as `(bytes + 1023) // 1024`, so `0 -> 0`,
  `1 -> 1`, `1024 -> 1`, `1025 -> 2`, `2049 -> 3`.
- The same number appears in `build_package`'s `installed_size` (integer)
  and `control["installed-size"]` (decimal string) and is what
  `inspect_deb` reports as `fields["installed-size"]`.

## 6. gzip determinism

Both tarballs are compressed with:

```python
gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="", compresslevel=9)
```

and `tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT, encoding="utf-8")`.

Consequences:

- the gzip header MTIME field is `0` (bytes 4–7 are `00 00 00 00`);
- no original filename (FNAME flag 0x08 is clear) and no comment are stored;
- the deflate stream, XFL and OS bytes are a pure function of the tar bytes
  and the Python version;
- tar end-of-archive blocks and record padding are fixed by `tarfile`.

Nothing in the pipeline reads the clock, PID, hostname, environment (other
than `SOURCE_DATE_EPOCH`), filesystem iteration order, file timestamps or
permissions beyond the execute bit. Rebuilding the same project always yields
the same SHA-256.

## 7. Determinism checklist

| Source of variation | Handling |
| --- | --- |
| File/directory order | sorted at every level and again by full path |
| File mtimes | ignored; fixed to `SOURCE_DATE_EPOCH` or 0 |
| File modes | normalized (`0755`/`0644`/`0777`); only the execute bit is read |
| Ownership | fixed `0:0`, `root:root` |
| gzip timestamp / filename | `mtime=0`, `filename=""` |
| ar timestamps / uid / gid | `0` / `0` / `0` |
| `Installed-Size` drift | recomputed from the payload |
| Output path | does not affect bytes (temp file + `os.replace`, no path recorded) |
| Locale / timezone | not consulted |
| Clock / randomness | not consulted |

`SOURCE_DATE_EPOCH=1700000000` produces a different hash from the default
build (every tar entry mtime becomes `1700000000`), but is itself
reproducible.

Cross-platform note: Python's `tarfile` and `gzip` are pure Python and
produce identical output for identical names and bytes. However, macOS
filesystems may report decomposed Unicode names where Linux reports composed
ones, so a project containing non-ASCII filenames can differ between the two
platforms. ASCII names are byte-identical everywhere.

## 8. What `inspect_deb` accepts

The inspector is intentionally more permissive than the builder, so it can
read typical `dpkg-deb` output as well as our own packages:

- **ar**: global magic `!<arch>\n`; 60-byte headers with `` `\n `` magic; a
  single trailing `/` on a member name is accepted and stripped
  (`control.tar.xz/` → `control.tar.xz`); names containing `..`, `/`, `\`,
  control characters, or empty names are rejected; the size field must be
  decimal digits; negative or non-numeric sizes are rejected; at most 64
  members; each member is capped at 2 GiB; archives larger than 2 GiB are
  rejected before reading.
- **debian-binary** must exist and start with `2.0`. Older formats (`1.0`),
  `3.0`, empty data and the like are rejected.
- **control archive**: the first of `control.tar.gz`, `control.tar.xz`,
  `control.tar` present. `control.tar.zst` produces a dedicated error
  explaining that zstd is unsupported. Decompression is capped at 64 MiB
  decompressed; gzip and xz are handled by the standard library. The
  `control` entry (`control` or `./control`) must be a regular file of at
  most 4 MiB and valid UTF-8; the archive may hold at most 10,000 entries.
  Regular files named `preinst`, `postinst`, `prerm`, `postrm` are reported
  as scripts; symlinks and directories with those names are not.
- **data archive**: `data.tar.gz`, `data.tar.xz` or `data.tar` are streamed
  in memory to list entry names (at most 100,000 entries, at most 2 GiB
  decompressed). `data.tar.zst` and `data.tar.bz2` are recognised but not
  decompressed: the result has `"files": []`, `"files_listed": false` and a
  warning. Other `data.tar.*` compressions and a missing data archive are
  errors. Nothing is extracted.

`inspect_deb` reports `control` and `fields` as the same lower-cased mapping
of parsed fields, `members` in archive order, and `size`/`sha256` of the whole
`.deb` file.

## 9. Compatibility notes

- Packages produced with `data.tar.gz` + `control.tar.gz` are accepted by
  `dpkg-deb`, Cydia, Sileo, Zebra and installer tooling on `iphoneos-arm64`,
  `iphoneos-arm` and `all`.
- `dpkg-deb` on modern Debian defaults to zstd for new packages; if you
  re-inspect such a package here, control and scripts are available but the
  payload listing is skipped unless the data archive is uncompressed, gzip or
  xz.
- No conffiles, md5sums, triggers or signature members are generated; the
  archive holds exactly `debian-binary`, `control.tar.gz` and `data.tar.gz`.
