#!/usr/bin/env python3
"""Keep the human-readable `# vX.Y` comment on SHA-pinned `uses:` lines honest.

A SHA pin (`uses: actions/checkout@9c091bb…`) is unreadable without its version
comment — the comment IS the documentation reviewers trust. But nothing checks
it: a bump that edits twelve lines and misses the thirteenth leaves the same
SHA annotated `# v6` on one line and `# v7.0.0` on the others (a real
incident), and the next reader has no idea which is true.

Offline rules (no registry/network resolution — detection stays offline like
the rest of the pack; whether the comment matches the SHA's REAL tag is a
review-time question this lint makes answerable by making the comments
consistent):

  (a) a SHA-pinned `uses:` with no version comment at all is flagged;
  (b) the same `owner/repo@sha` carrying two different comment strings
      anywhere under `.github/` is flagged at every occurrence;
  (c) a comment not matching `# v<digits>[.<digits>[.<digits>]]` (trailing
      text after the version is fine) is flagged.

`--fix` asks `git ls-remote --tags` only about the pins the check flags. It sets
every line of such a pin to the most specific release tag at its SHA (`v7.0.1`,
not `v7`), and keeps the text after the version. A pin with no release tag at
its SHA stays as it is, and the run fails.

Opt out with `# pin-comment-ok` on the line (in addition to, or instead of, a
version comment). Globs every workflow like the other workflow lints; the
passed file list is ignored.
"""

import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import yaml_comment_text, yaml_comment_view  # noqa: E402,I001  # pylint: disable=wrong-import-position
import _cts_action_tags as pin_fix  # noqa: E402,I001  # pylint: disable=wrong-import-position

# The workflow lints anchor discovery at the repo being scanned. pre-commit runs
# the hook from the consumer repo root, so cwd is that root; tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

OPT_OUT = "pin-comment-ok"

# A `uses:` line pinning to a 40-hex SHA, with whatever trails it. Anchored
# after optional block-sequence `- ` so a commented-out `# uses:` never matches.
_USES_SHA = re.compile(
    r"^\s*-?\s*uses:\s*(?P<ref>[\w.-]+/[\w./-]+)@(?P<sha>[0-9a-f]{40})\b(?P<rest>.*)$"
)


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
    """A `PinComment` with its source file attached, so consistency can be
    compared across every file at once."""

    path: str
    line: int
    pin: str
    version: "str | None"
    opted_out: bool


def pin_records(text: str) -> list[PinComment]:
    """(1-based line, `owner/repo@sha`, version-comment-or-None, opted_out) for
    every SHA-pinned `uses:` line in TEXT. The version comment is the bare
    `vX[.Y[.Z]]` token; None when the trailing text carries no wellformed one
    (including when there is no comment at all)."""
    records: list[PinComment] = []
    # The raw line finds the pin; its COMMENT says what trails it. A `#` glued
    # straight onto the SHA (`@<sha>#v4`) is part of the `uses:` value, so YAML
    # calls it no comment — and neither a version claim nor an opt-out may be
    # read out of it. The view keeps every column, so the same offset applies.
    comments = yaml_comment_view(text)
    for lineno, line in enumerate(text.splitlines(), 1):
        m = _USES_SHA.match(line)
        if not m:
            continue
        rest = comments[lineno - 1][m.start("rest") :]
        version = pin_fix.VERSION_COMMENT.search(rest)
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
    """(path, line, message) for every pin-comment violation across TEXTS
    ((path, content) pairs) — the cross-file consistency rule needs the whole
    set at once."""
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
        if version is None:
            found.append(
                Violation(
                    path,
                    line,
                    f"SHA-pinned `{pin.split('@')[0]}` has no wellformed version "
                    "comment — the SHA is unreadable without one. Append "
                    "`# v<major>[.<minor>[.<patch>]]` (or `# pin-comment-ok`).",
                )
            )
            continue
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


def _settle(text: str, plan: list) -> tuple[str, list]:
    """TEXT with each (line, tag, edit, message) in PLAN that the check reads back
    (a rewrite it cannot read would come back on every run), and those rewrites.
    If a rewrite changes what the check reads on another line, all of them stop."""
    before = {record.line: record for record in pin_records(text)}
    while True:
        new = pin_fix.apply_edits(text, [edit for _line, _tag, edit, _m in plan])
        seen = {record.line: record for record in pin_records(new)}
        planned = {line for line, _tag, _edit, _m in plan}
        moved = any(seen[n] != r for n, r in before.items() if n not in planned)
        blind = [r for r in plan if moved or seen[r[0]].version != r[1]]
        if not blind:
            return new, plan
        plan = [r for r in plan if r not in blind]


def fix_files(
    texts: list[tuple[str, str]], ls_remote: pin_fix.LsRemote
) -> pin_fix.PinFix:
    """TEXTS with every live line of each pin that `check_files` flags set to the
    most specific release tag at its SHA. Only flagged pins reach LS_REMOTE."""
    flagged_lines = {(path, line) for path, line, _message in check_files(texts)}
    records = [(path, text, r) for path, text in texts for r in pin_records(text)]
    flagged = {r.pin for path, _text, r in records if (path, r.line) in flagged_lines}
    live = [(p, t, r) for p, t, r in records if r.pin in flagged and not r.opted_out]
    index = pin_fix.TagIndex({r.pin.split("@")[0] for _p, _t, r in live}, ls_remote)
    plans: dict[str, list] = defaultdict(list)
    unfixed: list[str] = []
    for path, text, (line, pin, version, _opted) in live:
        tags = index.tags_at(*pin.split("@"))
        tag = pin_fix.most_specific(tags)
        if tag is None:
            unfixed.append(
                f"{path}:{line}: cannot fix `{pin}`: no release tag points at this "
                f"SHA (tags there: {tags or 'none'}). Pin a tagged release."
            )
        elif tag != version:
            start = sum(map(len, text.splitlines(keepends=True)[: line - 1]))
            at = text.index(pin, start) + len(pin)
            edit = pin_fix.version_comment_edit(text, yaml_comment_text(text), at, tag)
            old = f"# {version}" if version else "no version comment"
            message = f"{path}:{line}: rewrote `{old}` -> `# {tag}`"
            plans[path].append((line, tag, edit, message))
    fixed: list[tuple[str, str]] = []
    rewrites: list[str] = []
    for path, text in texts:
        new, done = _settle(text, plans[path])
        fixed.append((path, new))
        rewrites += [message for _line, _tag, _edit, message in done]
        unfixed += [
            f"{path}:{line}: cannot fix: the check reads no comment on this line "
            "(a multi-line string, or a file that does not parse as YAML)."
            for line, _tag, _edit, _message in plans[path]
            if line not in {r[0] for r in done}
        ]
    return pin_fix.PinFix(fixed, rewrites, unfixed)


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main(
    argv: list[str] | None = None,
    ls_remote: pin_fix.LsRemote = pin_fix.git_ls_remote_tags,
) -> None:
    summary = (
        "\nERROR: {n} pin-comment violation(s) found.\nThe `# vX.Y` comment is "
        "the only human-readable part of a SHA pin; a missing or contradictory "
        "one leaves reviewers guessing."
    )
    check = pin_fix.PinCheck(check_files, fix_files, summary)
    pin_fix.run_pin_check(check, REPO_ROOT, workflow_files(), argv, ls_remote)


if __name__ == "__main__":
    sys.exit(main())
