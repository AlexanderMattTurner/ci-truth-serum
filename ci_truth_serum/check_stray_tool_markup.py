#!/usr/bin/env python3
"""Flag stray agent tool-call markup accidentally committed into a file.

The check flags a line that is ENTIRELY one tool-call tag. That is an
``invoke``, ``parameter`` or ``function_calls`` tag, a closing ``content`` tag,
or an ``antml:`` form of one. Fenced code blocks are skipped. Opt out with an
``allow-stray-markup: <reason>`` comment on the line above.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_source_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_prose_path, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

_OPEN_CLOSE_NAME = r"(?:antml:)?(?:invoke|parameter|function_calls)"
# An opening `content` tag is an HTML element, so only the closing tag counts.
_STRAY_RE = re.compile(
    rf"</{_OPEN_CLOSE_NAME}>"  # closing invoke/parameter/function_calls
    rf"|<{_OPEN_CLOSE_NAME}(?:\s[^<>]*)?>"  # opening, with optional attributes
    rf"|</(?:antml:)?content>"  # bare closing content tag only
)

_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_ALLOW = "allow-stray-markup"


def violations(text: str, path: str) -> list[int]:
    """1-based line numbers that are entirely a stray tool-call tag."""
    lines = source_lines(text, path)
    said = marker_comments(text, path, prose=is_prose_path(path))
    hits: list[int] = []
    in_fence = False
    for lineno, raw in enumerate(lines, 1):
        if _FENCE_RE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence or not _STRAY_RE.fullmatch(raw.strip()):
            continue
        if annotated_near(lines, lineno, _ALLOW, comments=said):
            continue
        hits.append(lineno)
    return hits


def main(argv: list[str]) -> int:
    return run_source_checks(
        argv,
        violations,
        "stray agent tool-call markup committed into the file — delete the leaked "
        "tag, fence it if documenting the syntax, or annotate the line above with "
        "`allow-stray-markup: <reason>`.",
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
