"""Deb822 control file parsing, validation and serialization.

A control file is a single deb822 stanza: ``Field: value`` lines, optionally
followed by continuation lines that start with a space or tab.  This module
is deliberately strict:

* field names must match ``^[A-Za-z0-9][A-Za-z0-9-]*$`` and be unique
  (case-insensitively);
* NUL, CR and other control characters (other than newline and tab) are
  rejected;
* only ``Description`` may span multiple lines.  Continuation lines under any
  other field are treated as a header-injection attempt and rejected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Maximum size of a control file (or raw control text) in bytes.
MAX_CONTROL_BYTES = 256 * 1024

SYNOPSIS_WARN_LEN = 120

FIELD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
#: [epoch:]upstream[-revision].  Upstream starts with an ASCII alphanumeric
#: character and may use ``[A-Za-z0-9.+~:-]``, but must not *end* with ``-``
#: or ``:`` (that would be an empty revision or an empty upstream after the
#: epoch).  A revision is ``-`` followed by ``[A-Za-z0-9.+~]+``.
VERSION_RE = re.compile(r"^(?:[0-9]+:)?[A-Za-z0-9](?:[A-Za-z0-9.+~:-]*[A-Za-z0-9.+~])?(?:-[A-Za-z0-9.+~]+)?$")
ARCHITECTURE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
URL_RE = re.compile(r"^https?://\S+$")
EMAIL_RE = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")
UNSIGNED_INT_RE = re.compile(r"^[0-9]+$")

MAX_PACKAGE_NAME_LEN = 128

#: Architectures that modern jailbreak repositories actually install.
ALLOWED_ARCHITECTURES = ("iphoneos-arm64", "iphoneos-arm", "all")

REQUIRED_FIELDS = ("package", "version", "architecture", "description")
URL_FIELDS = ("depiction", "homepage", "icon")

#: Maintainer scripts copied from ``scripts/`` into the control archive.
MAINTAINER_SCRIPTS = ("preinst", "postinst", "prerm", "postrm")


@dataclass
class ControlField:
    """One control field.

    ``lines[0]`` is the value on the ``Field:`` line itself.  Every further
    entry is one continuation line with its leading whitespace removed; an
    empty description paragraph is represented by the single character
    ``"."`` (the deb822 blank-line marker).
    """

    name: str
    lines: list[str]

    @property
    def key(self) -> str:
        return self.name.lower()

    @property
    def value(self) -> str:
        """The field value: first line, plus ``\\n``-joined continuation lines."""

        return "\n".join(self.lines)


@dataclass
class ParsedControl:
    fields: list[ControlField] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _fmt_codepoints(codepoints: list[int]) -> str:
    return ", ".join(f"U+{cp:04X}" for cp in codepoints)


def parse_control(text: str) -> ParsedControl:
    """Parse control *text* into fields plus structural errors.

    Parsing never raises for malformed text; problems are collected in
    ``ParsedControl.errors``.  Field values are trimmed, continuation lines
    are folded into ``lines``.
    """

    if not isinstance(text, str):
        raise TypeError("control text must be a string")

    result = ParsedControl()

    bad = sorted({ord(ch) for ch in text if (ord(ch) < 0x20 and ch not in "\n\t") or ord(ch) == 0x7F})
    if bad:
        result.errors.append(
            "Control text contains disallowed control character(s): "
            f"{_fmt_codepoints(bad)} (only newline and tab are allowed)"
        )
        return result

    lines = text.split("\n")
    # A single trailing newline is normal; additional blank lines around the
    # stanza are tolerated, blank lines inside it are not.
    while lines and lines[-1].strip(" \t") == "":
        lines.pop()
    while lines and lines[0].strip(" \t") == "":
        lines.pop(0)
    if not lines:
        result.errors.append("Control text is empty: a control stanza with at least Package, Version, Architecture and Description is required")
        return result

    current: ControlField | None = None
    seen: dict[str, int] = {}

    for index, line in enumerate(lines, start=1):
        if line == "" or line.strip(" \t") == "":
            result.errors.append(f"Line {index}: unexpected blank line (only a single stanza is allowed)")
            current = None
            continue

        if line[0] in " \t":
            if current is None:
                result.errors.append(f"Line {index}: continuation line without a preceding field")
                continue
            current.lines.append(line.lstrip(" \t"))
            continue

        colon = line.find(":")
        if colon < 0:
            result.errors.append(f"Line {index}: expected 'Field: value' (missing ':')")
            current = None
            continue

        name = line[:colon]
        if not FIELD_NAME_RE.match(name):
            shown = name if len(name) <= 40 else name[:40] + "..."
            result.errors.append(
                f"Line {index}: invalid field name {shown!r} (must match [A-Za-z0-9][A-Za-z0-9-]*)"
            )
            current = None
            continue

        value = line[colon + 1 :].strip(" \t")
        if value == "":
            result.errors.append(f"Line {index}: field '{name}' has an empty value")
            current = None
            continue

        key = name.lower()
        if key in seen:
            result.errors.append(f"Line {index}: duplicate field '{name}' (first defined on line {seen[key]})")
            current = None
            continue

        current = ControlField(name=name, lines=[value])
        seen[key] = index
        result.fields.append(current)

    return result


def fields_to_dict(fields: list[ControlField]) -> dict[str, str]:
    """Map lower-cased field names to their values (insertion order kept)."""

    return {f.key: f.value for f in fields}


def validate_fields(fields: list[ControlField]) -> tuple[list[str], list[str]]:
    """Semantic validation of parsed *fields*; returns ``(errors, warnings)``."""

    errors: list[str] = []
    warnings: list[str] = []

    by_name: dict[str, ControlField] = {}
    for f in fields:
        by_name.setdefault(f.key, f)

    # Continuation lines are only meaningful (and only allowed) for Description.
    for f in fields:
        if f.key != "description" and len(f.lines) > 1:
            errors.append(
                f"Field '{f.name}' must be a single line; continuation lines are only allowed for Description "
                "(possible header injection)"
            )

    for required, canonical in zip(REQUIRED_FIELDS, ("Package", "Version", "Architecture", "Description")):
        if required not in by_name:
            errors.append(f"Missing required field: {canonical}")

    package = by_name.get("package")
    if package is not None:
        value = package.lines[0]
        if len(value) > MAX_PACKAGE_NAME_LEN:
            errors.append(f"Package name is too long ({len(value)} characters; maximum is {MAX_PACKAGE_NAME_LEN})")
        if not PACKAGE_RE.match(value):
            errors.append(
                f"Package '{value}' is invalid: it must match [a-z0-9][a-z0-9+.-]+ (lowercase letters, digits and + . -, at least two characters)"
            )

    version = by_name.get("version")
    if version is not None:
        value = version.lines[0]
        if not VERSION_RE.match(value):
            errors.append(
                f"Version '{value}' is invalid: expected [epoch:]upstream[-revision] such as '1.0', '1:2.3.4-5' or '1.0~beta+git'"
            )

    architecture = by_name.get("architecture")
    if architecture is not None:
        value = architecture.lines[0]
        if not ARCHITECTURE_RE.match(value):
            errors.append(
                f"Architecture '{value}' is invalid: it must match [a-z0-9][a-z0-9-]* (lowercase letters and digits, starting with a letter or digit)"
            )
        elif value not in ALLOWED_ARCHITECTURES:
            warnings.append(
                f"Architecture '{value}' is not a typical jailbreak architecture (expected one of: {', '.join(ALLOWED_ARCHITECTURES)})"
            )

    description = by_name.get("description")
    if description is not None:
        synopsis = description.lines[0]
        if synopsis == "":
            errors.append("Description synopsis (first line) must not be empty")
        elif len(synopsis) > SYNOPSIS_WARN_LEN:
            warnings.append(
                f"Description synopsis is {len(synopsis)} characters long (recommended maximum is {SYNOPSIS_WARN_LEN})"
            )

    maintainer = by_name.get("maintainer")
    if maintainer is None:
        warnings.append("Missing recommended field: Maintainer (use 'Name <email@example.com>')")
    elif not EMAIL_RE.search(maintainer.lines[0]):
        warnings.append("Maintainer should include an email address in angle brackets, e.g. 'Name <you@example.com>'")

    for key in URL_FIELDS:
        f = by_name.get(key)
        if f is None:
            continue
        value = f.lines[0]
        if not URL_RE.match(value):
            warnings.append(f"{f.name} should be an http:// or https:// URL (got '{value}')")

    installed_size = by_name.get("installed-size")
    if installed_size is not None:
        value = installed_size.lines[0]
        if not UNSIGNED_INT_RE.match(value):
            errors.append(f"Installed-Size must be a non-negative integer (got '{value}')")

    return errors, warnings


def analyze_control(text: str) -> tuple[ParsedControl, list[str], list[str]]:
    """Parse and validate *text*; returns ``(parsed, errors, warnings)``."""

    parsed = parse_control(text)
    errors, warnings = validate_fields(parsed.fields)
    return parsed, parsed.errors + errors, warnings


def validate_control(text: str) -> dict:
    """Validate raw control *text*.

    Returns ``{"valid", "errors", "warnings", "fields"}``.  ``fields`` maps
    lower-cased field names to their values (single-line fields: the line;
    multi-line Description: lines joined with ``\\n``, blank lines as ``.``).
    """

    parsed, errors, warnings = analyze_control(text)
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "fields": fields_to_dict(parsed.fields),
    }


def normalize_fields(fields: list[ControlField], installed_size_kib: int) -> list[ControlField]:
    """Return *fields* with any ``Installed-Size`` dropped and the computed value appended."""

    kept = [ControlField(name=f.name, lines=list(f.lines)) for f in fields if f.key != "installed-size"]
    kept.append(ControlField(name="Installed-Size", lines=[str(int(installed_size_kib))]))
    return kept


def serialize_fields(fields: list[ControlField]) -> str:
    """Serialize *fields* to deb822 text ending with a trailing newline.

    Output uses ``Field: value`` lines with a single space, continuation
    lines prefixed with exactly one space, and blank description lines
    written as ``" ."``.
    """

    out: list[str] = []
    for f in fields:
        if not f.lines:
            raise ValueError(f"field {f.name!r} has no value lines")
        out.append(f"{f.name}: {f.lines[0]}")
        for line in f.lines[1:]:
            out.append(" ." if line == "." else " " + line)
    return "\n".join(out) + "\n"
