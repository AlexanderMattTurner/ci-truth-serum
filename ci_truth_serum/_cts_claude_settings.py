"""Read Claude Code settings files and report each finding on its line.

The stdlib JSON decoder discards positions. `decode` keeps the start offset of
each object and string value, and returns the values `json.loads` returns.
`run` drives both settings checks.
"""

import argparse
import json
import sys
from collections.abc import Callable
from json.decoder import JSONObject, scanstring
from json.scanner import py_make_scanner
from pathlib import Path
from typing import Any

# The project settings files, per https://code.claude.com/docs/en/hooks.
DEFAULT_SETTINGS = (".claude/settings.json", ".claude/settings.local.json")


class LocatedDict(dict):
    """A decoded JSON object, plus the offset of its opening brace."""

    offset: int


class LocatedStr(str):
    """A decoded JSON string value, plus the offset of its opening quote."""

    offset: int


class _LocatingDecoder(json.JSONDecoder):
    """`json.JSONDecoder` on the pure-Python scanner, which the C one is not.

    The C scanner ignores a Python `parse_object`. Object keys stay plain strings.
    """

    def __init__(self) -> None:
        super().__init__()
        self.parse_object = self._parse_object
        self.parse_string = self._parse_string
        self.scan_once = py_make_scanner(self)

    @staticmethod
    def _parse_object(s_and_end: tuple[str, int], *args: Any) -> tuple[Any, int]:
        obj, end = JSONObject(s_and_end, *args)
        located = LocatedDict(obj)
        located.offset = s_and_end[1] - 1
        return located, end

    def _parse_string(self, text: str, end: int, strict: bool) -> tuple[Any, int]:
        value, after = scanstring(text, end, strict)
        located = LocatedStr(value)
        located.offset = end - 1
        return located, after


def decode(text: str) -> Any:
    """Decode TEXT as JSON; objects and string values carry their offsets."""
    return _LocatingDecoder().decode(text)


def line_of(text: str, offset: int) -> int:
    """The 1-based line of TEXT that holds character OFFSET."""
    return text.count("\n", 0, offset) + 1


# One finding: the 1-based line and its message.
Finding = tuple[int, str]


def settings_paths(files: list[str]) -> list[Path]:
    """FILES as paths, or else the default settings files that exist.

    An empty result prints a notice, so a scan of no file differs from a pass.
    """
    if files:
        return [Path(f) for f in files]
    found = [Path(f) for f in DEFAULT_SETTINGS if Path(f).is_file()]
    if not found:
        print(
            f"note: no Claude Code settings file ({', '.join(DEFAULT_SETTINGS)}) "
            "in this directory — this check scanned nothing.",
            file=sys.stderr,
        )
    return found


def run(
    argv: list[str],
    description: str,
    findings: Callable[[dict, str], list[Finding]],
    summary: str,
) -> None:
    """Run FINDINGS(doc, text) over each settings file in ARGV; exit 1 on a finding.

    A top level that is not a JSON object raises.
    """
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "files",
        nargs="*",
        help=f"settings files to check (default: {' and '.join(DEFAULT_SETTINGS)})",
    )
    args = parser.parse_args(argv)
    total = 0
    for path in settings_paths(args.files):
        text = path.read_text(encoding="utf-8")
        doc = decode(text)
        if not isinstance(doc, dict):
            raise ValueError(f"{path}: the top level is not a JSON object")
        for line, message in findings(doc, text):
            print(f"::error file={path},line={line}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} violation(s) found.\n{summary}")
        raise SystemExit(1)
