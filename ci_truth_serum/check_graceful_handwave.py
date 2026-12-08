#!/usr/bin/env python3
"""Flag "graceful" / "gracefully" in prose and code comments.

"Fails gracefully" reads as a guarantee but names no input, output or exit code.
State the behaviour instead: "on a read-only cache, pip exits 0 and skips the write".
The check reads every line of a Markdown or reStructuredText file, and only the
real comments of a code file. A `.txt` file is often data, so it is not prose.
Opt out with `allow-graceful: <what actually happens>` on the flagged line or the
line above, in any comment syntax. `--prose` reads each PATH as one document, and
one such annotation excuses all of it.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    comment_lines,
    text_comments,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_prose_path, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position

_WORD_RE = re.compile(r"\bgraceful(?:ly)?\b", re.IGNORECASE)
_ALLOW = "allow-graceful"
# One annotation anywhere excuses a whole `--prose` document.
_DOC_ALLOW = re.compile(rf"\b{_ALLOW}:\s*\S")

MESSAGE = (
    'the word "graceful"/"gracefully" reads as a hand-wave for a requirement '
    "you did not pin down — state the concrete behaviour instead (which input "
    "produces which output / exit code / fallback), or, when the behaviour is "
    "genuinely named, annotate `allow-graceful: <what actually happens>`."
)


def violations(
    text: str, prose: bool, comments: dict[int, str] | None = None, path: str = ""
) -> list[int]:
    """1-based line numbers where the word appears without an annotation.

    COMMENTS maps a line to its comment body. PROSE mode reads every line."""
    lines = source_lines(text, path)
    if comments is None:
        comments = text_comments(text)
    # In PROSE mode the whole line can carry the marker.
    surface = dict(enumerate(lines, 1)) if prose else comments
    hits: list[int] = []
    for lineno, raw in enumerate(lines, 1):
        target = raw if prose else comments.get(lineno)
        if target is None or not _WORD_RE.search(target):
            continue
        if annotated_near(lines, lineno, _ALLOW, comments=surface):
            continue
        hits.append(lineno)
    return hits


def main(argv: list[str]) -> int:
    force_prose = "--prose" in argv
    paths = [a for a in argv if a != "--prose"]
    status = 0
    for path in paths:
        text = read_text_or_none(path)
        if text is None:
            continue
        if force_prose and _DOC_ALLOW.search(text):
            continue
        prose = force_prose or is_prose_path(path)
        for lineno in violations(text, prose, comment_lines(text, path), path):
            print(f"{path}:{lineno}: {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
