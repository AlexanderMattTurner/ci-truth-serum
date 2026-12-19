#!/usr/bin/env python3
"""Keep the human-readable `# vX.Y.Z` comment on SHA-pinned `uses:` lines honest.

A SHA pin is unreadable without its version comment, so reviewers trust the
comment. A bump that misses one line leaves one SHA marked `# v6.0.2` there and
`# v7.0.0` elsewhere. The check works offline, so it judges the comments for
consistency and not against the SHA's real tag. It flags:

  (a) a SHA-pinned `uses:` with no version comment, or one not shaped
      `# v1`, `# v1.2` or `# v1.2.3`;
  (b) each occurrence of one `owner/repo@sha` that carries two different
      comments anywhere under `.github/`;
  (c) a comment that names a major or minor tag, such as `# v3` or `# v3.1`.
      Upstream moves that tag to each release, so the comment goes false.
Text after the version is fine.

Opt out with `# pin-comment-ok` on the line. The check ignores the passed file
list and reads every workflow and composite action.
"""

import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_comment_view  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

OPT_OUT = "pin-comment-ok"

# A `uses:` line pinning to a 40-hex SHA, with whatever trails it. Anchored
# after optional block-sequence `- ` so a commented-out `# uses:` never matches.
_USES_SHA = re.compile(
    r"^\s*-?\s*uses:\s*(?P<ref>[\w.-]+/[\w./-]+)@(?P<sha>[0-9a-f]{40})\b(?P<rest>.*)$"
)
# Parses `# v1` to `# v1.2.3`; `check_files` refuses fewer than three parts.
_VERSION_COMMENT = re.compile(r"#\s*(?P<version>v\d+(?:\.\d+){0,2})(?:\s|$|#)")
_ANY_COMMENT = re.compile(r"#\s*(?P<text>.*)$")


class PinComment(NamedTuple):
    """One SHA-pinned `uses:` line: where it sits, what it pins, its version
    comment (or None), and whether it opted out of this check."""

    line: int
    pin: str
    version: "str | None"
    opted_out: bool


class Violation(NamedTuple):
    """One reported line: the file, the line number, and the message."""

    path: str
    line: int
    message: str


class PinCommentRecord(NamedTuple):
    """A `PinComment` with its source file, for the cross-file comparison."""

    path: str
    line: int
    pin: str
    version: "str | None"
    opted_out: bool


def pin_records(text: str) -> list[PinComment]:
    """(1-based line, `owner/repo@sha`, version, opted_out) for every SHA-pinned
    `uses:` line in TEXT. The version is the `vX[.Y[.Z]]` token, or None."""
    records: list[PinComment] = []
    # A `#` glued onto the SHA (`@<sha>#v4`) is part of the value, not a comment.
    # The comment view keeps every column, so the raw line's offset applies.
    comments = yaml_comment_view(text)
    for lineno, line in enumerate(text.splitlines(), 1):
        m = _USES_SHA.match(line)
        if not m:
            continue
        rest = comments[lineno - 1][m.start("rest") :]
        version = _VERSION_COMMENT.search(rest)
        records.append(
            PinComment(
                lineno,
                f"{m.group('ref')}@{m.group('sha')}",
                version.group("version") if version else None,
                annotated(rest, OPT_OUT, require_reason=False),
            )
        )
    return records


def check_files(
    texts: list[tuple[str, str]],
) -> list[Violation]:
    """(path, line, message) for every pin-comment violation across TEXTS, a
    list of (path, content) pairs."""
    all_records: list[PinCommentRecord] = []
    for path, text in texts:
        all_records += [
            PinCommentRecord(path, line, pin, version, opted)
            for line, pin, version, opted in pin_records(text)
        ]

    # Which comment strings does each pin carry, over non-opted-out lines?
    comments_by_pin: dict[str, set[str]] = defaultdict(set)
    for _path, _line, pin, version, opted in all_records:
        if not opted and version is not None:
            comments_by_pin[pin].add(version)

    found: list[Violation] = []
    for path, line, pin, version, opted in all_records:
        if opted:
            continue
        action = pin.split("@")[0]
        if version is None:
            found.append(
                Violation(
                    path,
                    line,
                    f"SHA-pinned `{action}` has no wellformed version "
                    "comment — the SHA is unreadable without one. Append "
                    "`# v<major>.<minor>.<patch>` (or `# pin-comment-ok`).",
                )
            )
            continue
        if version.count(".") < 2:
            found.append(
                Violation(
                    path,
                    line,
                    f"SHA-pinned `{action}` carries `# {version}`, a tag "
                    "that moves to each new release, so the comment goes false "
                    "while the SHA stays the same. Write the exact release the SHA "
                    "is tagged with, `# v<major>.<minor>.<patch>` (or `# pin-comment-ok`).",
                )
            )
        versions = comments_by_pin[pin]
        if len(versions) > 1:
            found.append(
                Violation(
                    path,
                    line,
                    f"`{pin}` carries conflicting version comments across the repo: "
                    f"{sorted(versions)} — at most one can be true. Unify them "
                    "(same SHA = same version).",
                )
            )
    return found


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    texts = [
        (str(path.relative_to(REPO_ROOT)), path.read_text(encoding="utf-8"))
        for path in workflow_files()
    ]
    violations = check_files(texts)
    for path, line, message in violations:
        print(f"::error file={path},line={line}::{message}")
    if violations:
        print(f"\nERROR: {len(violations)} pin-comment violation(s) found.")
        print(
            "The `# vX.Y.Z` comment is the only human-readable part of a SHA pin; "
            "a missing, moving or contradictory one leaves reviewers guessing."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
