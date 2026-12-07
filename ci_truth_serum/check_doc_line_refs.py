#!/usr/bin/env python3
"""Fail when documentation cites a repo source file by an exact line number.

A citation such as `deploy.sh:121-146` or `(L139)` goes out of date when the
code moves, and then it points at different code. Cite a function, section or
symbol name, a Markdown anchor, or the bare file path instead. The check flags:

  - `<path>.<ext>:<N>` and `<path>.<ext>:<N>-<M>` for a source extension (.sh,
    .bash, .py, .mjs, .js, .ts, .json, .yaml, .yml), outside an http(s) URL.
  - `(L<N>)` with 2 or more digits, `(L<N>-<M>)`, `L<N>-<M>`, `~L<N>`, `~:<N>`.

A path whose first directory is in neither the repo root nor the directory of
the document is an example, such as `path/to/file.py:42`, and the check skips
it. A bare file name, an absolute path and a `..` path are still findings.

The check skips fenced code blocks, and every CHANGELOG.md as a permanent
record. To keep a necessary citation, put `<!-- allow-line-ref: <reason> -->`
on its line or on the line above. pre-commit runs the check from the repo root.
"""

import re
import sys
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position

# A source path immediately followed by :line or :line-range. The extension gate
# is what keeps ports (`localhost:8080`), timestamps (`10:00:00`) and IPs
# (`172.30.0.2`) out — none carries a source extension before the colon.
_FILE_LINE_RE = re.compile(
    r"(?P<path>[\w./-]+\.(?:sh|bash|py|mjs|js|ts|json|ya?ml)):\d+(?:-\d+)?"
)
# Prose line-cites. The parenthesized bare form requires >= 2 leading digits so an
# OSI-style `(L4)` is not mistaken for a line reference; a range (`(L2-9)`, `L2-9`)
# and the `~L`/`~:` "approximately line" prefixes are unambiguous at any width.
_PROSE_RES = (
    re.compile(r"\(L\d{2,}(?:-\d+)?\)"),
    re.compile(r"\(L\d-\d+\)"),
    re.compile(r"(?<![\w~L])L\d+-\d+"),
    re.compile(r"~L\d+(?:-\d+)?"),
    re.compile(r"~:\d+"),
)
_URL_RE = re.compile(r"https?://\S+")
# An escape-hatch comment with a non-empty reason.
_ALLOW_RE = re.compile(r"<!--\s*allow-line-ref:\s*\S.*?-->")

MESSAGE = (
    "fragile line-number citation — cite a function/section name or drop the "
    "line number (exact line numbers rot the moment code moves; suppress a "
    "genuinely-needed one with `<!-- allow-line-ref: <reason> -->`)."
)


def _first_offense(line: str, dirs: frozenset[str] | None) -> str | None:
    """The first flagged reference in LINE, or None. File+line matches inside a
    URL, or under a first directory outside DIRS, are ignored; the prose forms
    carry neither risk. DIRS None counts every path."""
    url_spans = [m.span() for m in _URL_RE.finditer(line)]
    for m in _FILE_LINE_RE.finditer(line):
        parts = PurePosixPath(m.group("path")).parts
        if dirs is not None and len(parts) > 1 and parts[0] not in {"/", "..", *dirs}:
            continue
        if not any(s <= m.start() < e for s, e in url_spans):
            return m.group(0)
    for pattern in _PROSE_RES:
        m = pattern.search(line)
        if m:
            return m.group(0)
    return None


def violations(text: str, dirs: frozenset[str] | None = None) -> list[tuple[int, str]]:
    """(1-based line, matched text) for every un-suppressed line-number citation
    outside a fenced code block. DIRS names the top-level directories a cited
    path may start with."""
    lines = text.splitlines()
    hits: list[tuple[int, str]] = []
    in_fence = False
    for lineno, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _first_offense(line, dirs)
        if match is None:
            continue
        # Suppressed by an allow-line-ref on this line or the one above it.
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
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # A name lookup, not a stat: a cited path can be longer than a file name may be.
        bases = (Path.cwd(), Path(path).parent)
        dirs = frozenset(d.name for b in bases for d in b.iterdir() if d.is_dir())
        for lineno, match in violations(text, dirs):
            print(f"{path}:{lineno}: `{match}` — {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
