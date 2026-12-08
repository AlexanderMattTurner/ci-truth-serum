#!/usr/bin/env python3
"""Fail when documentation cites a repo source file by an exact line number.

A citation such as `deploy.sh:121-146` points at whatever moves onto that line.
Cite a symbol or the bare path instead. The check flags:
  - `<path>.<ext>:<N>` or `<path>.<ext>:<N>-<M>` for a source extension, outside a URL;
  - `(L<N>)` with 2 or more digits, `L<N>-<M>`, `~L<N>`, and `~:<N>`.

The check skips fenced code and every CHANGELOG.md.

Suppress a reference with `<!-- allow-line-ref: <reason> -->` on the
same line or the line above. The reason is required.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position

# A source path and then :line or :line-range. The extension keeps out ports and times.
_FILE_LINE_RE = re.compile(
    r"[\w./-]+\.(?:sh|bash|py|mjs|js|ts|json|ya?ml):\d+(?:-\d+)?"
)
# Prose line-cites. The bare `(L<N>)` form needs 2 or more digits, so an OSI-style
# `(L4)` passes. A range and a `~L`/`~:` prefix match at any width.
_PROSE_RES = (
    re.compile(r"\(L\d{2,}(?:-\d+)?\)"),
    re.compile(r"\(L\d-\d+\)"),
    re.compile(r"(?<![\w~L])L\d+-\d+"),
    re.compile(r"~L\d+(?:-\d+)?"),
    re.compile(r"~:\d+"),
)
_URL_RE = re.compile(r"https?://\S+")
# An escape hatch with a reason.
_ALLOW_RE = re.compile(r"<!--\s*allow-line-ref:\s*\S.*?-->")

MESSAGE = (
    "fragile line-number citation — cite a function/section name or drop the "
    "line number (exact line numbers rot the moment code moves; suppress a "
    "genuinely-needed one with `<!-- allow-line-ref: <reason> -->`)."
)


def _first_offense(line: str) -> str | None:
    """The first flagged reference in LINE, or None. A path match inside a URL does not count."""
    url_spans = [m.span() for m in _URL_RE.finditer(line)]
    for m in _FILE_LINE_RE.finditer(line):
        if not any(s <= m.start() < e for s, e in url_spans):
            return m.group(0)
    for pattern in _PROSE_RES:
        m = pattern.search(line)
        if m:
            return m.group(0)
    return None


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, matched text) for every unsuppressed line-number citation."""
    lines = text.splitlines()
    hits: list[tuple[int, str]] = []
    in_fence = False
    for lineno, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _first_offense(line)
        if match is None:
            continue
        # An allow-line-ref on this line or the one above it.
        above = lines[lineno - 2] if lineno >= 2 else ""
        if _ALLOW_RE.search(line) or _ALLOW_RE.search(above):
            continue
        hits.append((lineno, match))
    return hits


def main(argv: list[str]) -> int:
    status = 0
    for path in argv:
        if Path(path).name == "CHANGELOG.md":
            continue
        text = read_text_or_none(path)
        if text is None:
            continue
        for lineno, match in violations(text):
            print(f"{path}:{lineno}: `{match}` — {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
