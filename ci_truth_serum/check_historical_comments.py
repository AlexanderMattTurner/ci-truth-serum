#!/usr/bin/env python3
"""Ban historical narration in code comments.

A comment must describe the code that is here, not how it got here. Phrases like
``renamed from``, ``switched to``, ``now uses``, ``used to be``, ``formerly``, and
``historically`` narrate the change rather than the current behaviour: the reader
can't see the old code, so the note is unverifiable and rots into a lie the moment
the surrounding code moves. Write the present-tense reason the code is the way it
is, or no comment.

Scope is deliberately NARROW — only tokens with no present-tense meaning. The
obvious historical words (``no longer``, ``previously``, ``used to``, ``this
commit``) are EXCLUDED on purpose: in most codebases they are overwhelmingly
present-tense state, not history — "the app container is no longer running", "the
image for this commit", "the value is used to authenticate", "the previously
cached digest". Gating on them would flag legitimate comments wholesale, so they
are left to review. This check guards the unambiguous class so it can't reappear.

Only true COMMENTS are scanned, located by the language's own grammar (see
``_cts_comments``): docstrings, string literals and template literals are NOT
comments, so test provenance strings and user-facing copy are spared, and a
``/* … */`` block in a JS suite IS scanned even though no line of it starts with
a delimiter.

A comment that genuinely must reference history (rare — e.g. a data-migration
reader explaining the on-disk shape it still parses) opts out with a same-line or
immediately-preceding-line ``# allow-history: <reason>``.

Invoked by pre-commit with the staged shell/python/javascript files as arguments.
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

# The banned phrases, one per member so the test can drive a case from each (a
# dropped member is otherwise invisible to line coverage). Every entry is
# historical narration with no present-tense reading, which is what keeps the
# false-positive rate at zero.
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
    """1-based line numbers whose comment narrates history without an
    ``# allow-history:`` annotation.

    COMMENTS maps 1-based line -> comment body, from ``comment_lines`` — omitting
    it applies the text delimiter scan to the whole file, which only the caller's
    path can improve on. PATH numbers the lines as its language does
    (``source_lines``), which is how ``comment_lines`` numbered COMMENTS."""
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
