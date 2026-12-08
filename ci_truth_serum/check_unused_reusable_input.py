#!/usr/bin/env python3
"""Report a reusable workflow's `workflow_call` input that no caller passes.

An input that no caller passes is dead surface, or a feature that nobody wired.
A decide gate once shipped a `paths-regex-file` input that no workflow passed.
A sibling workflow that needed it grew a 65-line copy instead.

The check reads each name under `on.workflow_call.inputs` of a workflow that a
local job calls. It looks for that name in the `with:` of a caller job's
`uses: ./<callee>`. A workflow that no local job calls is skipped, because its
callers may live in another repository.

Opt out one input with `# unused-input-ok: <reason>` on the input's key line or
a direct child line. The check ignores the passed file list.
"""

import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LineLoader as _LineLoader,
    is_placeholder_reason,
    workflow_files,
    yaml_comment_view,
)

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

OPT_OUT = "unused-input-ok"
# Reads the marker's reason, so a placeholder can fail. As in
# `_cts_linecheck.annotation_re`, a longer slug does not match.
_OPT_OUT = re.compile(rf"#(?:[^\r\n]*[^\w\r\n-])?{OPT_OUT}\s*:\s*(?P<reason>[^\r\n]*)$")

# The YAML key LineLoader adds to every mapping. Never an input name or a job id.
LINE_KEY = "__line__"


def _drop_line_key(mapping: object) -> dict:
    """MAPPING without the line tag LineLoader adds, or {} when it is not one."""
    if not isinstance(mapping, dict):
        return {}
    return {k: v for k, v in mapping.items() if k != LINE_KEY}


def call_inputs(doc: object) -> dict:
    """The `on.workflow_call.inputs` mapping of DOC, or {} when it declares none.
    PyYAML can read `on:` as the key True, so both keys are tried."""
    if not isinstance(doc, dict):
        return {}
    triggers = doc.get("on", doc.get(True))
    if not isinstance(triggers, dict):
        return {}
    call = triggers.get("workflow_call")
    if not isinstance(call, dict):
        return {}
    return _drop_line_key(call.get("inputs"))


def local_callee(job: object) -> str | None:
    """The repo-relative workflow path a job calls with `uses: ./…`, else None."""
    if not isinstance(job, dict):
        return None
    uses = str(job.get("uses", "")).strip()
    if not uses.startswith("./") or not uses.endswith((".yaml", ".yml")):
        return None
    return uses.removeprefix("./")


def calls(doc: object) -> list[tuple[str, set[str]]]:
    """Every `uses: ./…` call DOC makes, as (callee path, names passed in `with`),
    one entry per calling JOB."""
    if not isinstance(doc, dict):
        return []
    found = []
    for job in _drop_line_key(doc.get("jobs")).values():
        callee = local_callee(job)
        if callee is not None:
            found.append((callee, set(_drop_line_key(job.get("with")))))
    return found


def key_line(text: str, child_line: int) -> int | None:
    """The 1-based line of the key whose block starts at CHILD_LINE: the nearest
    line above it at a smaller indent."""
    lines = text.splitlines()
    if not 1 <= child_line <= len(lines):
        return None
    head = lines[child_line - 1]
    indent = len(head) - len(head.lstrip())
    for number in range(child_line - 1, 0, -1):
        above = lines[number - 1]
        if above.strip() and len(above) - len(above.lstrip()) < indent:
            return number
    return None


def marker_window(text: str, line: int) -> list[str]:
    """The COMMENTS a marker for the key at 1-based LINE may sit in: the key's
    line and its DIRECT children, from `yaml_comment_view`, columns kept.
    """
    lines = text.splitlines()
    if not 1 <= line <= len(lines):
        return []
    comments = yaml_comment_view(text)
    indent = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    block: list[tuple[int, str]] = []
    for offset, follow in enumerate(lines[line:], start=line):
        if not follow.strip():
            continue
        if len(follow) - len(follow.lstrip()) <= indent:
            break
        block.append((offset, follow))
    child_indent = min((len(b) - len(b.lstrip()) for _, b in block), default=None)
    return [comments[line - 1]] + [
        comments[i] for i, b in block if len(b) - len(b.lstrip()) == child_indent
    ]


def suppression(window: list[str]) -> tuple[str | None, str | None]:
    """(reason, error) for the `# unused-input-ok:` marker on WINDOW. A
    placeholder reason yields an error."""
    details = []
    for line in window:
        match = _OPT_OUT.search(line)
        if not match:
            continue
        reason = match.group("reason").strip().lstrip("#").strip()
        if not is_placeholder_reason(reason):
            return reason, None
        details.append(f"states only {reason!r}" if reason else "carries no reason")
    if not details:
        return None, None
    return None, (
        f"`# {OPT_OUT}` {details[0]}. A suppression must say who passes this "
        "input, or when a caller will — otherwise the input is dead surface "
        f"and the marker only hides it (`# {OPT_OUT}: <reason>`)."
    )


def unused(doc: object, text: str, passed: set[str]) -> list[tuple[int | None, str]]:
    """(line, message) for every input of DOC that PASSED does not name."""
    found = []
    for name, spec in call_inputs(doc).items():
        if name in passed:
            continue
        child = spec.get(LINE_KEY) if isinstance(spec, dict) else None
        line = key_line(text, child) if child else None
        reason, error = suppression(marker_window(text, line) if line else [])
        if error:
            found.append((line, f"input `{name}`: {error}"))
            continue
        if reason:
            continue
        required = isinstance(spec, dict) and spec.get("required") is True
        note = (
            " It is `required: true`, so a caller that did reach this workflow "
            "would already fail to start — nothing calls it with this input at all."
            if required
            else ""
        )
        found.append(
            (
                line,
                f"input `{name}` is declared but no job in this repository passes "
                f"it in a `with:` block.{note} An unused input reads as a "
                "supported option while nothing exercises it, and the next author "
                "who needs it writes a second implementation beside this one. "
                f"Delete it, wire the caller that wants it, or suppress with "
                f"`# {OPT_OUT}: <reason>` naming who passes it.",
            )
        )
    return found


class UnusedInputViolation(NamedTuple):
    """One reported line. LINE is 0 when no line applies."""

    path: Path
    line: int
    message: str


def check_repo(workflows_dir: Path) -> list[UnusedInputViolation]:
    """(path, line, message) for every unused input under WORKFLOWS_DIR."""
    parsed: dict[Path, tuple[object, str]] = {}
    unparseable: list[UnusedInputViolation] = []
    for path in workflow_files(workflows_dir):
        text = path.read_text(encoding="utf-8")
        try:
            parsed[path] = (yaml.load(text, Loader=_LineLoader), text)
        except yaml.YAMLError as err:
            first_line = str(err).partition("\n")[0]
            unparseable.append(
                UnusedInputViolation(
                    path,
                    0,
                    f"could not parse as YAML ({first_line}); cannot tell which "
                    "reusable inputs this file passes or declares — fix the syntax "
                    "(or run actionlint) and re-check.",
                )
            )

    # name -> the union of inputs any local job passes to it.
    passed: dict[str, set[str]] = {}
    called: set[str] = set()
    for doc, _ in parsed.values():
        for callee, names in calls(doc):
            called.add(callee)
            passed.setdefault(callee, set()).update(names)

    found = list(unparseable)
    for path, (doc, text) in parsed.items():
        if not call_inputs(doc):
            continue
        rel = str(path.relative_to(workflows_dir.parent.parent))
        # Another repository may call a callee that nothing here calls.
        if rel not in called:
            continue
        for line, message in unused(doc, text, passed.get(rel, set())):
            found.append(UnusedInputViolation(path, line or 0, message))
    return found


def main() -> int:
    total = 0
    for path, line, message in check_repo(WORKFLOWS_DIR):
        rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
        loc = f"file={rel},line={line}" if line else f"file={rel}"
        print(f"::error {loc}::{message}")
        total += 1
    if total:
        print(f"\nERROR: {total} unused reusable-workflow input(s) found.")
        print(
            "A declared input nothing passes is either dead surface or the shared "
            "answer nobody wired — and the second grows a duplicate implementation."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
