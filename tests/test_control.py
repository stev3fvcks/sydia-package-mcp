"""Tests for deb822 control parsing, validation and serialization."""

from __future__ import annotations

import unittest

from sydia_package_mcp.control import (
    ControlField,
    analyze_control,
    normalize_fields,
    parse_control,
    serialize_fields,
    validate_control,
)

BASE = (
    "Package: com.example.app\n"
    "Version: 1.2.3\n"
    "Architecture: iphoneos-arm64\n"
    "Maintainer: Jane Doe <jane@example.com>\n"
    "Description: A short synopsis\n"
)

COMPLETE = (
    "Package: com.example.complete\n"
    "Name: Complete Tweak\n"
    "Version: 1:2.3.4-5\n"
    "Architecture: iphoneos-arm64\n"
    "Maintainer: Jane Doe <jane@example.com>\n"
    "Author: Jane Doe <jane@example.com>\n"
    "Section: Tweaks\n"
    "Depiction: https://example.com/depiction/complete\n"
    "Homepage: https://example.com/complete\n"
    "Icon: https://example.com/icon.png\n"
    "Description: Complete package\n"
    " Long description line one.\n"
    " .\n"
    " Second paragraph.\n"
)


def with_fields(*lines: str, base: str = BASE, drop: tuple[str, ...] = ()) -> str:
    """Replace/append ``Name: value`` lines on BASE, optionally dropping fields."""

    out: list[str] = []
    replaced: set[str] = set()
    overrides = {}
    for line in lines:
        name = line.split(":", 1)[0]
        overrides[name.lower()] = line
    for raw in base.splitlines():
        key = raw.split(":", 1)[0].lower()
        if key in drop:
            continue
        if key in overrides:
            out.append(overrides[key])
            replaced.add(key)
        else:
            out.append(raw)
    for key, line in overrides.items():
        if key not in replaced and key not in drop:
            out.append(line)
    return "\n".join(out) + "\n"


class ValidateControlTests(unittest.TestCase):
    def test_valid_minimal(self):
        result = validate_control(
            "Package: com.example.minimal\nVersion: 0.1\nArchitecture: all\nDescription: Minimal package\n"
        )
        self.assertTrue(result["valid"])
        self.assertEqual(result["errors"], [])
        # Maintainer is recommended, so its absence is only a warning.
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("Maintainer", result["warnings"][0])
        self.assertEqual(
            result["fields"],
            {
                "package": "com.example.minimal",
                "version": "0.1",
                "architecture": "all",
                "description": "Minimal package",
            },
        )

    def test_valid_complete_has_no_warnings(self):
        result = validate_control(COMPLETE)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["fields"]["version"], "1:2.3.4-5")
        self.assertEqual(result["fields"]["description"], "Complete package\nLong description line one.\n.\nSecond paragraph.")

    def test_fields_are_lowercased(self):
        result = validate_control(COMPLETE)
        self.assertIn("depiction", result["fields"])
        self.assertIn("homepage", result["fields"])
        self.assertIn("icon", result["fields"])
        self.assertNotIn("Depiction", result["fields"])

    def test_each_required_field_missing(self):
        for field, label in (
            ("package", "Package"),
            ("version", "Version"),
            ("architecture", "Architecture"),
            ("description", "Description"),
        ):
            with self.subTest(field=field):
                text = with_fields(base=BASE, drop=(field,))
                result = validate_control(text)
                self.assertFalse(result["valid"])
                self.assertTrue(any(label in e and "Missing required field" in e for e in result["errors"]), result["errors"])

    def test_empty_control_is_invalid(self):
        for text in ("", "\n", "   \n\t\n"):
            with self.subTest(text=repr(text)):
                result = validate_control(text)
                self.assertFalse(result["valid"])
                self.assertTrue(result["errors"])

    def test_bad_package_names(self):
        for bad in ("A", "1", "a", "-abc", ".abc", "has space", "abc_def", "UPPER", "abc/def", "a" * 129):
            with self.subTest(package=bad):
                result = validate_control(with_fields(f"Package: {bad}"))
                self.assertFalse(result["valid"])
                self.assertTrue(any("Package" in e for e in result["errors"]), result["errors"])

    def test_good_package_names(self):
        for good in ("ab", "com.example.tweak", "x+y.z-1", "a" * 128, "0ad"):
            with self.subTest(package=good):
                result = validate_control(with_fields(f"Package: {good}"))
                self.assertTrue(result["valid"], result["errors"])

    def test_valid_versions(self):
        for good in ("1.0", "0.1", "1:2.3.4-5", "1.0~beta1+git", "2.0.0-1+b1", "999:9.9-9", "1.0-0ubuntu1", "7"):
            with self.subTest(version=good):
                result = validate_control(with_fields(f"Version: {good}"))
                self.assertTrue(result["valid"], result["errors"])

    def test_invalid_versions(self):
        for bad in ("-1.0", "1.0-", ":1.0", "1.0 beta", "1.0_1", "1:", "1:abc def", "!!", "1.0=1", "1.0-()", ":"):
            with self.subTest(version=bad):
                result = validate_control(with_fields(f"Version: {bad}"))
                self.assertFalse(result["valid"], bad)
                self.assertTrue(any("Version" in e for e in result["errors"]), result["errors"])

    def test_architecture_warning_and_errors(self):
        result = validate_control(with_fields("Architecture: amd64"))
        self.assertTrue(result["valid"], result["errors"])
        self.assertTrue(any("amd64" in w and "architecture" in w.lower() for w in result["warnings"]), result["warnings"])

        for good in ("iphoneos-arm64", "iphoneos-arm", "all"):
            res = validate_control(with_fields(f"Architecture: {good}"))
            self.assertTrue(res["valid"])
            self.assertFalse(any("architecture" in w.lower() for w in res["warnings"]), res["warnings"])

        for bad in ("IPHONEOS-ARM64", "arm 64", "arm64_v8", "-arm", "iphoneos arm64"):
            with self.subTest(arch=bad):
                res = validate_control(with_fields(f"Architecture: {bad}"))
                self.assertFalse(res["valid"])
                self.assertTrue(any("Architecture" in e for e in res["errors"]), res["errors"])

    def test_duplicate_fields_rejected(self):
        text = BASE + "Package: com.example.other\n"
        result = validate_control(text)
        self.assertFalse(result["valid"])
        self.assertTrue(any("duplicate field 'Package'" in e for e in result["errors"]), result["errors"])
        # Case-insensitive duplicate detection.
        text2 = BASE + "package: com.example.other\n"
        result2 = validate_control(text2)
        self.assertFalse(result2["valid"])
        self.assertTrue(any("duplicate" in e.lower() for e in result2["errors"]), result2["errors"])

    def test_header_injection_via_continuation_line_rejected(self):
        for field in ("Maintainer", "Homepage", "Depiction", "Icon", "Version", "Unknown-Field"):
            with self.subTest(field=field):
                # Build the folded field manually: first line then a continuation.
                lines = BASE.splitlines()
                idx = next((i for i, l in enumerate(lines) if l.lower().startswith(field.lower() + ":")), None)
                if idx is None:
                    lines.append(f"{field}: safe-value")
                    idx = len(lines) - 1
                else:
                    lines[idx] = f"{field}: safe-value"
                lines.insert(idx + 1, " Evil: injected")
                result = validate_control("\n".join(lines) + "\n")
                self.assertFalse(result["valid"], field)
                self.assertTrue(
                    any(field in e and "single line" in e for e in result["errors"]),
                    result["errors"],
                )

    def test_multiline_maintainer_rejected(self):
        text = BASE.replace(
            "Maintainer: Jane Doe <jane@example.com>\n",
            "Maintainer: Jane Doe <jane@example.com>\nExtra: injected\n",
        )
        # A non-indented line is a new (unknown) field, which is allowed deb822;
        # the injection that matters is a *continuation* inside Maintainer.
        self.assertTrue(validate_control(text)["valid"], validate_control(text)["errors"])

        folded = BASE.replace(
            "Maintainer: Jane Doe <jane@example.com>\n",
            "Maintainer: Jane Doe <jane@example.com>\n Bcc: attacker@example.com\n",
        )
        result = validate_control(folded)
        self.assertFalse(result["valid"])
        self.assertTrue(any("Maintainer" in e and "single line" in e for e in result["errors"]), result["errors"])

    def test_unknown_fields_are_allowed(self):
        result = validate_control(BASE + "X-Custom-Field: whatever\nSileo-Depiction: https://example.com\n")
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["fields"]["x-custom-field"], "whatever")
        self.assertEqual(result["fields"]["sileo-depiction"], "https://example.com")

    def test_description_folding_and_blank_lines(self):
        text = (
            "Package: com.example.app\n"
            "Version: 1.0\n"
            "Architecture: all\n"
            "Description: Short synopsis\n"
            " First line\n"
            " .\n"
            " Second paragraph with  two  spaces\n"
            "\tTab-indented continuation\n"
        )
        parsed = parse_control(text)
        self.assertEqual(parsed.errors, [])
        description = next(f for f in parsed.fields if f.key == "description")
        self.assertEqual(description.lines, ["Short synopsis", "First line", ".", "Second paragraph with  two  spaces", "Tab-indented continuation"])
        result = validate_control(text)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(
            result["fields"]["description"],
            "Short synopsis\nFirst line\n.\nSecond paragraph with  two  spaces\nTab-indented continuation",
        )

    def test_description_serialization_roundtrip(self):
        parsed = parse_control(COMPLETE)
        serialized = serialize_fields(parsed.fields)
        self.assertIn("\n .\n", serialized)
        self.assertIn("\n Long description line one.\n", serialized)
        self.assertTrue(serialized.endswith("\n"))
        reparsed = parse_control(serialized)
        self.assertEqual(reparsed.errors, [])
        self.assertEqual([(f.name, f.lines) for f in reparsed.fields], [(f.name, f.lines) for f in parsed.fields])
        self.assertEqual(serialize_fields(reparsed.fields), serialized)

    def test_description_synopsis_warnings_and_errors(self):
        long_synopsis = "x" * 121
        result = validate_control(with_fields(f"Description: {long_synopsis}"))
        self.assertTrue(result["valid"], result["errors"])
        self.assertTrue(any("synopsis" in w and "121" in w for w in result["warnings"]), result["warnings"])

        # Exactly 120 characters is fine (no warning).
        ok = validate_control(with_fields("Description: " + "x" * 120))
        self.assertFalse(any("synopsis" in w for w in ok["warnings"]), ok["warnings"])

        # Empty value on the Description line is an error.
        empty = validate_control(BASE.split("Description:")[0] + "Description:\n Continuation without synopsis\n")
        self.assertFalse(empty["valid"])
        self.assertTrue(any("Description" in e for e in empty["errors"]), empty["errors"])

    def test_maintainer_warnings(self):
        missing = validate_control(with_fields(base=BASE, drop=("maintainer",)))
        self.assertTrue(missing["valid"])
        self.assertTrue(any("Maintainer" in w and "Missing" in w for w in missing["warnings"]), missing["warnings"])

        no_email = validate_control(with_fields("Maintainer: Just A Name"))
        self.assertTrue(no_email["valid"])
        self.assertTrue(any("email" in w for w in no_email["warnings"]), no_email["warnings"])

        with_email = validate_control(with_fields("Maintainer: Jane <jane@example.com>"))
        self.assertFalse(any("Maintainer" in w for w in with_email["warnings"]), with_email["warnings"])

        bad_email = validate_control(with_fields("Maintainer: Jane <not-an-email>"))
        self.assertTrue(any("email" in w for w in bad_email["warnings"]), bad_email["warnings"])

    def test_url_field_warnings(self):
        for field in ("Depiction", "Homepage", "Icon"):
            for value in ("ftp://example.com/x", "example.com/x", "javascript:alert(1)", "https://", "http://exa mple.com"):
                with self.subTest(field=field, value=value):
                    result = validate_control(with_fields(f"{field}: {value}"))
                    self.assertTrue(result["valid"], result["errors"])
                    self.assertTrue(
                        any(field in w and "http://" in w for w in result["warnings"]),
                        result["warnings"],
                    )
            for value in ("http://example.com/x", "https://example.com/x"):
                with self.subTest(field=field, value=value):
                    result = validate_control(with_fields(f"{field}: {value}"))
                    self.assertFalse(any(field in w for w in result["warnings"]), result["warnings"])

    def test_installed_size_validation(self):
        for good in ("0", "123", "1024"):
            result = validate_control(with_fields(f"Installed-Size: {good}"))
            self.assertTrue(result["valid"], result["errors"])
            self.assertEqual(result["fields"]["installed-size"], good)
        for bad in ("-5", "abc", "1.5", "1 2", "+3", "١٢"):
            with self.subTest(value=bad):
                result = validate_control(with_fields(f"Installed-Size: {bad}"))
                self.assertFalse(result["valid"], bad)
                self.assertTrue(any("Installed-Size" in e for e in result["errors"]), result["errors"])

    def test_invalid_field_names_and_garbage_lines(self):
        for text in (
            BASE + "Bad Name: x\n",
            BASE + "-Bad: x\n",
            BASE + "Bad_Name: x\n",
            BASE + "this line has no colon\n",
            " Leading continuation first\n" + BASE,
            BASE + "NoColonAfter\n",
        ):
            with self.subTest(text=text[-40:]):
                result = validate_control(text)
                self.assertFalse(result["valid"], text)
                self.assertTrue(result["errors"])

    def test_blank_line_inside_stanza_rejected(self):
        result = validate_control("Package: com.example.app\n\nVersion: 1.0\nArchitecture: all\nDescription: x\n")
        self.assertFalse(result["valid"])
        self.assertTrue(any("blank line" in e for e in result["errors"]), result["errors"])

    def test_control_characters_rejected(self):
        cases = {
            "nul": "Package: com.example.app\x00\nVersion: 1.0\nArchitecture: all\nDescription: x\n",
            "cr": "Package: com.example.app\r\nVersion: 1.0\r\nArchitecture: all\r\nDescription: x\r\n",
            "bel": BASE + "Homepage: https://example.com/\x07\n",
            "crlf_in_description": BASE + " more\r\n",
            "del": BASE + "\x7f",
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                result = validate_control(text)
                self.assertFalse(result["valid"])
                self.assertTrue(result["errors"])
                self.assertTrue(any("control character" in e for e in result["errors"]), result["errors"])
                # Raw control characters must never be echoed back in messages.
                for err in result["errors"]:
                    self.assertNotIn("\x00", err)
                    self.assertNotIn("\x07", err)
                    self.assertNotIn("\r", err)

    def test_field_with_empty_value_rejected(self):
        result = validate_control(BASE + "Homepage:\n")
        self.assertFalse(result["valid"])
        self.assertTrue(any("Homepage" in e and "empty" in e for e in result["errors"]), result["errors"])

    def test_long_values_are_not_echoed_in_errors(self):
        huge = "x" * 5000
        result = validate_control(with_fields(f"Package: {huge}"))
        self.assertFalse(result["valid"])
        for err in result["errors"]:
            self.assertLess(len(err), 400)
            self.assertNotIn(huge, err)

    def test_normalize_fields_drops_and_appends_installed_size(self):
        parsed = parse_control(BASE + "Installed-Size: 999\nHomepage: https://example.com\n")
        normalized = normalize_fields(parsed.fields, 3)
        keys = [f.key for f in normalized]
        self.assertEqual(keys[-1], "installed-size")
        self.assertEqual(keys.count("installed-size"), 1)
        self.assertEqual(keys[:5], ["package", "version", "architecture", "maintainer", "description"])
        self.assertEqual(keys[5], "homepage")  # original order preserved
        self.assertEqual(normalized[-1].lines, ["3"])
        text = serialize_fields(normalized)
        self.assertTrue(text.endswith("Installed-Size: 3\n"))

    def test_analyze_control_returns_warnings(self):
        parsed, errors, warnings = analyze_control(BASE)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual([f.key for f in parsed.fields], ["package", "version", "architecture", "maintainer", "description"])

    def test_serialize_direct_fields(self):
        text = serialize_fields([ControlField("Description", ["Syn", ".", "Next"]), ControlField("Installed-Size", ["0"])])
        self.assertEqual(text, "Description: Syn\n .\n Next\nInstalled-Size: 0\n")


if __name__ == "__main__":
    unittest.main()
