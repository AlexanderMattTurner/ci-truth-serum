#!/usr/bin/env python3
"""
Ban a `#`-leading line inside a YAML FOLDED (`>`/`>-`) block scalar whose value is
an argument string.

A folded scalar has no comment syntax, so a `#` line is part of the value. When a
shell splits that value, the `#` starts a shell comment and drops each later flag:

    tool_args: >-
      --setting-sources user
      # Path-scoped, never bare
      --allowedTools "Read(./**)"

Here the tool runs with no permission rules. Move the comment above the key. The
check judges a folded block only when another line in it starts with `-`. A
literal `|` scalar keeps its newlines, so the check skips it. Opt out with
`# allow-folded-scalar-comment: <reason>` on the flagged line or the block line
above it.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

ALLOW = "allow-folded-scalar-comment"
_ALLOW_RE = annotation_re(ALLOW)

# A mapping key whose value is a folded block scalar, with an optional header comment.
_FOLDED_HEADER = re.compile(
    r"^(?P<indent>\s*)(?:-\s+)?[^\s#][^:]*:\s*>[0-9]*[-+]?\s*(?:#.*)?$"
)

# A sequence entry that is itself a folded scalar (`- >-`).
_FOLDED_ITEM = re.compile(r"^(?P<indent>\s*)-\s*>[0-9]*[-+]?\s*(?:#.*)?$")

_COMMENT_LINE = re.compile(r"^\s*#")

# A content line that starts like an option marks an argument string.
_OPTION_LINE = re.compile(r"^\s*-")

MESSAGE = (
    "this line reads as a comment but sits inside a YAML folded (`>`/`>-`) block "
    "scalar, which has no comment syntax — it is folded into the value. When that "
    "value is an argument string, shell-splitting treats the `#` as a comment and "
    "DISCARDS every argument after it, so the flags below it never reach the "
    "program. Move the comment above the key (where YAML comment syntax applies), "
    f"or annotate '# {ALLOW}: <reason>'."
)


def blocks(physical: list[str]) -> list[list[int]]:
    """The 1-based content line numbers of each folded block scalar in PHYSICAL."""
    found: list[list[int]] = []
    current: list[int] | None = None
    header_indent = 0
    for lineno, raw in enumerate(physical, 1):
        if current is not None:
            if not raw.strip():
                continue  # a blank line carries no indent, so it is no dedent
            if len(raw) - len(raw.lstrip()) > header_indent:
                current.append(lineno)
                continue
            current = None  # the block ended; fall through and re-test this line
        match = _FOLDED_HEADER.match(raw) or _FOLDED_ITEM.match(raw)
        if match:
            header_indent = len(match.group("indent"))
            current = []
            found.append(current)
    return found


def _opted_out(lineno: int, physical: list[str]) -> bool:
    """True when the flagged line or the block line above it has an opt-out."""
    return any(
        _ALLOW_RE.search(physical[n - 1]) for n in (lineno, lineno - 1) if n >= 1
    )


def violations(text: str) -> list[int]:
    """1-based comment-like lines in a folded argument string, without an opt-out."""
    physical = text.splitlines()
    hits: list[int] = []
    for block in blocks(physical):
        comments = [n for n in block if _COMMENT_LINE.match(physical[n - 1])]
        options = [n for n in block if _OPTION_LINE.match(physical[n - 1])]
        if not comments or not options:
            continue
        hits += [n for n in comments if not _opted_out(n, physical)]
    return sorted(hits)


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """(line, message) for every violation in PATH, or one for a file that will not parse."""
    text = path.read_text(encoding="utf-8")
    try:
        safe_load(text)  # a validity probe: the detector below is line-based
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify that no "
                "folded block scalar folds a comment into an argument string — fix "
                "the syntax (or run actionlint) and re-check.",
            )
        ]
    return [(lineno, MESSAGE) for lineno in violations(text)]


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    return report_workflow_findings(
        workflow_files(),
        REPO_ROOT,
        check_file,
    )


if __name__ == "__main__":
    sys.exit(main())
