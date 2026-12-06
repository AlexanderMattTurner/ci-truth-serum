#!/usr/bin/env python3
"""Keep the human-readable `# vX.Y` comment on SHA-pinned `uses:` lines honest.

A SHA pin (`uses: actions/checkout@9c091bb…`) is unreadable without its version
comment — the comment IS the documentation reviewers trust. But nothing checks
it: a bump that edits twelve lines and misses the thirteenth leaves the same
SHA annotated `# v6` on one line and `# v7.0.0` on the others (a real
incident), and the next reader has no idea which is true.

The check runs offline, so it does not ask which tag a SHA really has. It makes
that question easy to answer at review, because it keeps the comments
consistent. It applies these rules:

  (a) a SHA-pinned `uses:` with no version comment at all is flagged;
  (b) the same `owner/repo@sha` carrying two different comment strings
      anywhere under `.github/` is flagged at every occurrence;
  (c) a comment not matching `# v<digits>[.<digits>[.<digits>]]` (trailing
      text after the version is fine) is flagged.

`--fix` asks `git ls-remote --tags` for the tags of each pin. It writes the most
specific release tag at the SHA (`v7.0.1`, not `v7`) over a version comment that
is missing, in conflict, or false, and keeps the text after it. A pin with no
release tag at its SHA stays as it is, and the run reports it. The run fails
when it changes a file, so pre-commit stops the commit until you stage the fix.

Opt out with `# pin-comment-ok` on the line (in addition to, or instead of, a
version comment). Globs every workflow like the other workflow lints; the
passed file list is ignored.
"""

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import yaml_comment_text  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_action_tags import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    VERSION_COMMENT,
    Edit,
    PinFix,
    LsRemote,
    TagIndex,
    apply_edits,
    finish_fix,
    git_ls_remote_tags,
    most_specific,
    read_texts,
    version_comment_edit,
)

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


class _CommentSite(NamedTuple):
    """A `PinComment` and the offset in its text where the text after the SHA
    starts, which is where `--fix` edits the version comment."""

    record: PinComment
    rest: int


def _pin_sites(text: str, comments: str) -> list[_CommentSite]:
    """Every SHA-pinned `uses:` line in TEXT. COMMENTS is `yaml_comment_text(TEXT)`."""
    sites: list[_CommentSite] = []
    offset = 0
    for lineno, line in enumerate(text.splitlines(keepends=True), 1):
        start, offset = offset, offset + len(line)
        body = line.splitlines()[0]
        m = _USES_SHA.match(body)
        if not m:
            continue
        # The raw line finds the pin; its COMMENT says what trails it. A `#` glued
        # straight onto the SHA (`@<sha>#v4`) is part of the `uses:` value, so YAML
        # calls it no comment — and neither a version claim nor an opt-out may be
        # read out of it. The view keeps every column, so the same offset applies.
        rest = comments[start + m.start("rest") : start + len(body)]
        version = VERSION_COMMENT.search(rest)
        record = PinComment(
            lineno,
            f"{m.group('ref')}@{m.group('sha')}",
            version.group("version") if version else None,
            annotated(rest, OPT_OUT, require_reason=False),
        )
        sites.append(_CommentSite(record, start + m.start("rest")))
    return sites


def pin_records(text: str) -> list[PinComment]:
    """(1-based line, `owner/repo@sha`, version-comment-or-None, opted_out) for
    every SHA-pinned `uses:` line in TEXT. The version comment is the bare
    `vX[.Y[.Z]]` token; None when the trailing text carries no wellformed one
    (including when there is no comment at all)."""
    return [site.record for site in _pin_sites(text, yaml_comment_text(text))]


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


class _Rewrite(NamedTuple):
    """One planned rewrite: its line, the edit, the tag it writes, and the
    message that reports it."""

    line: int
    edit: Edit
    tag: str
    message: str


def _settle(text: str, plan: list[_Rewrite]) -> tuple[str, list[_Rewrite]]:
    """TEXT with each rewrite in PLAN that the check can read back, and the
    rewrites it cannot read back.

    The check reads no comment inside a multi-line string, or in a file that
    does not parse. A rewrite there changes nothing that the check sees, so the
    next run adds the same comment again.
    """
    blind: list[_Rewrite] = []
    while True:
        new = apply_edits(text, [rewrite.edit for rewrite in plan])
        seen = {
            site.record.line: site.record.version
            for site in _pin_sites(new, yaml_comment_text(new))
        }
        lost = [rewrite for rewrite in plan if seen.get(rewrite.line) != rewrite.tag]
        if not lost:
            return new, blind
        blind += lost
        plan = [rewrite for rewrite in plan if rewrite not in lost]


def fix_files(texts: list[tuple[str, str]], ls_remote: LsRemote) -> PinFix:
    """TEXTS with each version comment that is missing, in conflict, or false set
    to the most specific release tag at its SHA. LS_REMOTE gives the tags.

    A comment that names a tag at its SHA, and is in no conflict, stays. A pin
    that needs a new comment but has no release tag at its SHA stays as it is,
    and the result reports it as not fixed. So does a pin where the check
    cannot read the new comment back (see `_settle`).
    """
    flagged = {(path, line) for path, line, _message in check_files(texts)}
    comments = {path: yaml_comment_text(text) for path, text in texts}
    live = [
        (path, site)
        for path, text in texts
        for site in _pin_sites(text, comments[path])
        if not site.record.opted_out
    ]
    index = TagIndex((site.record.pin.split("@")[0] for _p, site in live), ls_remote)
    sources = dict(texts)
    plans: dict[str, list[_Rewrite]] = defaultdict(list)
    unfixed: list[str] = []
    for path, site in live:
        line, pin, version, _opted = site.record
        action, sha = pin.split("@")
        tags = index.tags_at(action, sha)
        if (path, line) not in flagged and version in tags:
            continue
        tag = most_specific(tags)
        if tag is None:
            unfixed.append(
                f"{path}:{line}: cannot fix `{pin}`: no release tag points at this "
                f"SHA (tags there: {tags or 'none'}). Pin a tagged release."
            )
            continue
        if tag == version:
            continue
        edit = version_comment_edit(sources[path], comments[path], site.rest, tag)
        old = f"# {version}" if version else "no version comment"
        message = f"{path}:{line}: rewrote `{old}` -> `# {tag}`"
        plans[path].append(_Rewrite(line, edit, tag, message))
    fixed: list[tuple[str, str]] = []
    rewrites: list[str] = []
    for path, text in texts:
        new, blind = _settle(text, plans[path])
        fixed.append((path, new))
        rewrites += [r.message for r in plans[path] if r not in blind]
        unfixed += [
            f"{path}:{r.line}: cannot fix: the check reads no comment on this "
            "line (a multi-line string, or a file that does not parse as YAML)."
            for r in blind
        ]
    return PinFix(fixed, rewrites, unfixed)


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main(
    argv: list[str] | None = None, ls_remote: LsRemote = git_ls_remote_tags
) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fix",
        action="store_true",
        help="set each missing, conflicting or false version comment to the "
        "release tag that `git ls-remote --tags` reports for its SHA",
    )
    parser.add_argument(
        "paths", nargs="*", help="ignored: the check reads every workflow file"
    )
    args = parser.parse_args(argv)
    texts = read_texts(REPO_ROOT, workflow_files())
    fix_failed = False
    if args.fix:
        result = fix_files(texts, ls_remote)
        fix_failed = finish_fix(REPO_ROOT, texts, result)
        texts = result.texts
    violations = check_files(texts)
    for path, line, message in violations:
        print(f"::error file={path},line={line}::{message}")
    if violations:
        print(f"\nERROR: {len(violations)} pin-comment violation(s) found.")
        print(
            "The `# vX.Y` comment is the only human-readable part of a SHA pin; "
            "a missing or contradictory one leaves reviewers guessing."
        )
    if violations or fix_failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
