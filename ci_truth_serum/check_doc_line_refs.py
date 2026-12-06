#!/usr/bin/env python3
"""Fail when documentation cites a repo source file by an exact line number.

A line-number citation such as `deploy.sh:121-146` or `(L139)` goes out of date
when the code moves, and then it points at different code. Cite a function,
section or symbol name, a Markdown anchor, or the bare file path instead.

The check flags these forms:

  - `<path>.<ext>:<N>` and `<path>.<ext>:<N>-<M>`, where the extension is .sh,
    .bash, .py, .mjs, .js, .ts, .json, .yaml or .yml. A match inside an
    http(s) URL is not a finding, so `host.com:8080` passes.
  - `(L<N>)`, `(L<N>-<M>)`, `L<N>-<M>`, `~L<N>` and `~:<N>`. `(L<N>)` needs 2 or
    more digits, so an OSI layer such as `(L4)` passes.

Threat model: the check finds a citation of a file in THIS repo. A path that an
author makes up to show the format, such as `src/auth/session.ts:42` in a guide
for reviewers, cites nothing. The check skips a path when its first directory
is in neither the repo root nor the directory of the document:

  - `path/to/file.py:42` with no `path/` directory: an example, skipped.
  - `src/old_name.py:42` with a `src/` directory: a finding, also when the file
    is gone. A renamed file is the drift that this check is for.
  - `deploy.sh:121`, an absolute path, a `..` path, and every prose form: a
    finding. None has a first directory that the check can look up.

Inline code is not a sign of an example, because authors write most real
citations in backticks. The cost: a citation into a different repo, or into a
top-level directory that a change removed, is not a finding.

The check skips fenced code blocks (```), where a colon and a number is usually
a shell or configuration example. It skips every CHANGELOG.md, because a
released entry is a permanent record of what a past change touched.

To keep a necessary citation, put `<!-- allow-line-ref: <reason> -->` on its
line or on the line above. The reason is mandatory.

pre-commit runs the check from the repo root with the staged Markdown files.
"""

import re
import sys
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root, so cwd is that root;
# tests override this.
REPO_ROOT = Path.cwd()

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


def top_dirs(*bases: Path) -> frozenset[str]:
    """The names of the directories directly under each of BASES.

    A name comparison, not a stat of each cited path: a doc can hold a
    path-shaped token longer than the OS allows a file name to be, and a stat
    of it raises.
    """
    return frozenset(e.name for base in bases for e in base.iterdir() if e.is_dir())


def _cites_repo(path: str, dirs: frozenset[str] | None) -> bool:
    """Whether PATH can name a file under one of the bases DIRS was listed from.

    None means the caller knows no tree, so every path counts. A bare file
    name, an absolute path and a `..` path count too: none of them has a first
    directory that the listing can answer for.
    """
    pure = PurePosixPath(path)
    if dirs is None or len(pure.parts) < 2 or pure.is_absolute():
        return True
    return pure.parts[0] == ".." or pure.parts[0] in dirs


def _first_offense(line: str, dirs: frozenset[str] | None) -> str | None:
    """The first flagged reference in LINE, or None. A file+line match inside a
    URL, or one whose path cannot name a file in the repo, is ignored; the prose
    forms carry neither risk."""
    url_spans = [m.span() for m in _URL_RE.finditer(line)]
    for m in _FILE_LINE_RE.finditer(line):
        in_url = any(s <= m.start() < e for s, e in url_spans)
        if not in_url and _cites_repo(m.group("path"), dirs):
            return m.group(0)
    for pattern in _PROSE_RES:
        m = pattern.search(line)
        if m:
            return m.group(0)
    return None


def violations(text: str, dirs: frozenset[str] | None = None) -> list[tuple[int, str]]:
    """(1-based line, matched text) for every un-suppressed line-number citation
    outside a fenced code block. DIRS is `top_dirs()` of the repo root and the
    document's directory; a path whose first directory is not in it is an
    illustration. None counts every path as a citation."""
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
        dirs = top_dirs(REPO_ROOT, Path(path).parent)
        for lineno, match in violations(text, dirs):
            print(f"{path}:{lineno}: `{match}` — {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
