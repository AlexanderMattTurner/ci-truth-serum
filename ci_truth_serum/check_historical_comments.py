#!/usr/bin/env python3
"""Ban historical narration in code comments.

A comment describes the code that is here. A phrase such as ``renamed from``,
``switched to`` or ``formerly`` narrates a change that the reader cannot see. The
check bans only phrases with no present-tense meaning, so ``no longer`` and
``previously`` stay with the reviewer. It reads only real comments, found by the
grammar of each language. A comment that must cite history opts out with
``# allow-history: <reason>`` on the same line or the line above.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    comment_lines,
    text_comments,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_source_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position

# The banned phrases, one per member, so a test can drive a case from each.
_MARKERS = (
    "formerly",
    "historically",
    "renamed from",
    "renamed to",
    "now uses",
    "now calls",
    "switched from",
    "switched to",
    "migrated from",
    "migrated to",
    "used to be",
    "we used to",
    "it used to",
    "this used to",
)
_MARKER_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(m) for m in _MARKERS) + r")\b", re.IGNORECASE
)

_ALLOW = "allow-history"


def violations(
    text: str, comments: dict[int, str] | None = None, path: str = ""
) -> list[int]:
    """1-based line numbers whose comment narrates history without an opt-out.

    COMMENTS maps a line to its comment body. PATH numbers the lines."""
    physical = source_lines(text, path)
    if comments is None:
        comments = text_comments(text)
    hits: list[int] = []
    for lineno, raw in enumerate(physical, 1):
        body = comments.get(lineno)
        if body is None or not _MARKER_RE.search(body):
            continue
        if annotated_near(physical, lineno, _ALLOW, comments=comments):
            continue
        hits.append(lineno)
    return hits


def main(argv: list[str]) -> int:
    return run_source_checks(
        argv,
        lambda text, path: violations(text, comment_lines(text, path), path),
        "historical narration in a comment — describe the current code, not how "
        "it changed, or annotate `# allow-history: <reason>`.",
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
