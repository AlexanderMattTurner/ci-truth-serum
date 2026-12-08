#!/usr/bin/env python3
"""Report a local composite action or reusable workflow that no `uses:` reaches.

A definition whose last caller went away stays on disk, and no run reads it. The
next author still edits or copies it. Two kinds of definition count:

  * a composite action at `.github/actions/<name>/action.y(a)ml`;
  * a workflow whose ONLY trigger is `workflow_call`.

The check reads the parsed `uses:` of each job, each job step, and each step in
an action's `runs.steps`. It walks that graph from every file that runs on its
own: a workflow with another trigger, and any other tracked `action.y(a)ml`. A
definition that the walk does not reach is a finding, so two dead actions that
call each other both report.

An `owner/repo/<path>@ref` value counts as a reference to `<path>`. A
`${{ … }}` value reaches nothing. A file that PyYAML cannot parse is a finding,
and then the run reports no unreferenced definition.

A caller in another repository is invisible here. Name it in a
`# unreferenced-ok: <reason>` YAML comment on the definition's key line (an
action's `name:`, a workflow's `workflow_call:` or `on:`), or in the comment
block above it. That definition then becomes a root of the walk. The check
ignores the passed file list.
"""

import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_fastyaml import SafeLoader  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LineLoader as _LineLoader,
    annotation_window,
    is_placeholder_reason,
    is_test_path,
    workflow_files,
    workflow_triggers,
    yaml_comment_view,
)

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

OPT_OUT = "unreferenced-ok"
# Reads the marker's reason, so a placeholder can fail. As in
# `_cts_linecheck.annotation_re`, a longer slug does not match.
_OPT_OUT = re.compile(rf"#(?:[^\r\n]*[^\w\r\n-])?{OPT_OUT}\s*:\s*(?P<reason>[^\r\n]*)$")

# The YAML key LineLoader adds to every mapping. Never a job id or a trigger name.
LINE_KEY = "__line__"
# The trigger that makes a workflow callable, and nothing else.
CALL_TRIGGER = "workflow_call"

ACTION = "composite action"
REUSABLE = "reusable workflow"

# The two basenames GitHub accepts for a composite action.
ACTION_FILES = frozenset({"action.yaml", "action.yml"})


def _drop_line_key(mapping: object) -> dict:
    """MAPPING without the line tag LineLoader adds, or {} when it is not one."""
    if not isinstance(mapping, dict):
        return {}
    return {k: v for k, v in mapping.items() if k != LINE_KEY}


def _steps(container: object) -> list[dict]:
    """The step mappings of a job or of an action's `runs:` block."""
    steps = container.get("steps") if isinstance(container, dict) else None
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


def uses_values(doc: object) -> list[str]:
    """Every `uses:` value DOC writes: on a job, a job step, or an action step."""
    if not isinstance(doc, dict):
        return []
    values: list[object] = []
    for job in _drop_line_key(doc.get("jobs")).values():
        if not isinstance(job, dict):
            continue
        values.append(job.get("uses"))
        values += [step.get("uses") for step in _steps(job)]
    values += [step.get("uses") for step in _steps(doc.get("runs"))]
    return [value for value in values if isinstance(value, str)]


def referenced_path(uses: str) -> str | None:
    """The repo-relative path USES names, or None when it names none."""
    text = uses.strip()
    if "${{" in text:
        return None
    if text.startswith("./"):
        return text.removeprefix("./").rstrip("/")
    reference, separator, _ref = text.partition("@")
    parts = reference.split("/")
    # `owner/repo` and `owner/action@ref` name no path inside a repository.
    if not separator or len(parts) <= 2:
        return None
    return "/".join(parts[2:]).rstrip("/")


def calls_only(doc: object) -> bool:
    """True when DOC's ONLY trigger is `workflow_call`, in any `on:` shape."""
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        return triggers == CALL_TRIGGER
    if isinstance(triggers, list):
        return [str(item) for item in triggers] == [CALL_TRIGGER]
    if isinstance(triggers, dict):
        return set(_drop_line_key(triggers)) == {CALL_TRIGGER}
    return False


def key_lines(text: str, *names: str) -> list[int]:
    """The 1-based line of each key along the path NAMES, outermost first, from
    the composed node tree. A path that stops early returns the lines it reached.
    """
    try:
        node = yaml.compose(text, Loader=SafeLoader)
    except yaml.YAMLError:
        return []
    lines: list[int] = []
    for name in names:
        if not isinstance(node, yaml.MappingNode):
            return lines
        pair = next(
            (
                (key, value)
                for key, value in node.value
                if isinstance(key, yaml.ScalarNode) and key.value == name
            ),
            None,
        )
        if pair is None:
            return lines
        lines.append(pair[0].start_mark.line + 1)
        node = pair[1]
    return lines


class Definition(NamedTuple):
    """One definition a `uses:` may reach. IDENTITY is the path a reference
    must name, and ANCHORS are the opt-out's key lines."""

    path: Path
    identity: str
    anchors: list[int]
    kind: str


def definition(
    path: Path, doc: object, text: str, root: Path, actions_dir: Path
) -> Definition | None:
    """What PATH defines, or None. A file under ACTIONS_DIR is an action, by
    location and not by basename.
    """
    if path.is_relative_to(actions_dir):
        return Definition(
            path,
            path.parent.relative_to(root).as_posix(),
            key_lines(text, "name"),
            ACTION,
        )
    if not calls_only(doc):
        return None
    return Definition(
        path,
        path.relative_to(root).as_posix(),
        key_lines(text, "on", CALL_TRIGGER),
        REUSABLE,
    )


def marker_window(lines: list[str], anchors: list[int]) -> list[int]:
    """The 1-based lines a definition's opt-out may sit on, by
    `annotation_window` around each anchor. With no anchor, line 1 is used.
    """
    return sorted(
        {n for anchor in anchors or [1] for n in annotation_window(lines, anchor)}
    )


def suppression(
    lines: list[str], comments: list[str], anchors: list[int]
) -> tuple[str | None, str | None]:
    """(reason, error) for the `# unreferenced-ok:` marker on this definition.
    LINES decide the window, and the marker is read from COMMENTS. A
    placeholder reason yields an error.
    """
    details = []
    for number in marker_window(lines, anchors):
        match = _OPT_OUT.search(comments[number - 1])
        if not match:
            continue
        reason = match.group("reason").strip().lstrip("#").strip()
        if not is_placeholder_reason(reason):
            return reason, None
        details.append(f"states only {reason!r}" if reason else "carries no reason")
    if not details:
        return None, None
    return None, (
        f"`# {OPT_OUT}` {details[0]}. A suppression must name the caller outside "
        "this repository, or say when a caller will arrive — otherwise the "
        f"definition is dead and the marker only hides it (`# {OPT_OUT}: <reason>`)."
    )


def message(found: Definition) -> str:
    """Why this definition is a finding, and the three ways to answer it."""
    unreachable = (
        f"this file declares `{CALL_TRIGGER}` as its only trigger. A caller is "
        "the only thing that can start it. No job this repository runs calls "
        f"`./{found.identity}`."
        if found.kind == REUSABLE
        else f"no workflow or action this repository runs uses this {found.kind} "
        f"with `uses: ./{found.identity}`."
    )
    return (
        f"{unreachable} A caller that nothing runs itself does not count. An "
        "unreferenced definition rots: its "
        "assumptions drift from the live code. It also tells the next author "
        "that a code path exists. Delete it, wire the caller that wants it, or "
        f"suppress with `# {OPT_OUT}: <reason>` naming the caller in another "
        "repository."
    )


class UnreferencedViolation(NamedTuple):
    """One reported line. LINE is 0 when no line applies."""

    path: Path
    line: int
    message: str


def reference_files(root: Path, actions_dir: Path) -> list[Path]:
    """Every tracked `action.y(a)ml` under ROOT and outside ACTIONS_DIR, except
    a test path or a path that is not a file now. The basename must match
    exactly, so `deploy-action.yaml` does not count.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "*action.yaml", "*action.yml"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    found: list[Path] = []
    for rel in tracked:
        if not rel or Path(rel).name not in ACTION_FILES or is_test_path(rel):
            continue
        path = root / rel
        if not path.is_relative_to(actions_dir) and path.is_file():
            found.append(path)
    return sorted(found)


def _parse_all(
    paths: list[Path],
) -> tuple[dict[Path, tuple[object, str]], list[UnreferencedViolation]]:
    """(each path's document and text, the paths the parser refused)."""
    parsed: dict[Path, tuple[object, str]] = {}
    broken: list[UnreferencedViolation] = []
    for path in paths:
        if path in parsed:
            continue
        text = path.read_text(encoding="utf-8")
        try:
            parsed[path] = (yaml.load(text, Loader=_LineLoader), text)
        except yaml.YAMLError as err:
            first_line = str(err).partition("\n")[0]
            broken.append(
                UnreferencedViolation(
                    path,
                    0,
                    f"could not parse as YAML ({first_line}); this file's "
                    "`uses:` values cannot be read, so every definition they "
                    "reach would read as unreferenced. This run therefore "
                    "reports no unreferenced definition at all — fix the syntax "
                    "(or run actionlint) and re-check.",
                )
            )
    return parsed, broken


def _reach(reached: set[str], edges: dict[str, frozenset[str]]) -> set[str]:
    """A new set: REACHED grown along EDGES until it stops growing."""
    reached = set(reached)
    queue = list(reached)
    while queue:
        for target in edges.get(queue.pop(), frozenset()):
            if target not in reached:
                reached.add(target)
                queue.append(target)
    return reached


def check_repo(workflows_dir: Path, actions_dir: Path) -> list[UnreferencedViolation]:
    """Every unreachable definition under WORKFLOWS_DIR and ACTIONS_DIR."""
    root = workflows_dir.parent.parent
    scanned = workflow_files(workflows_dir, actions_dir)
    parsed, broken = _parse_all(scanned + reference_files(root, actions_dir))

    # An unreadable file leaves the graph incomplete. Report only the parse
    # failures, so the run is still red.
    if broken:
        return broken

    edges: dict[str, frozenset[str]] = {}
    reached: set[str] = set()
    pending: list[tuple[Definition, str | None]] = []
    for path, (doc, text) in sorted(parsed.items()):
        outgoing = frozenset(
            target
            for uses in uses_values(doc)
            if (target := referenced_path(uses)) is not None
        )
        entry = definition(path, doc, text, root, actions_dir)
        if entry is None:
            # Nothing has to call this file, so what it uses is live.
            reached |= outgoing
            continue
        edges[entry.identity] = outgoing
        reason, error = suppression(
            text.splitlines(), yaml_comment_view(text), entry.anchors
        )
        if reason:
            reached.add(entry.identity)
            continue
        pending.append((entry, error))

    reached = _reach(reached, edges)
    return [
        UnreferencedViolation(
            entry.path,
            entry.anchors[-1] if entry.anchors else 0,
            f"{entry.kind} `{entry.identity}`: {error}" if error else message(entry),
        )
        for entry, error in pending
        if entry.identity not in reached
    ]


def main() -> int:
    total = 0
    for path, line, text in check_repo(WORKFLOWS_DIR, ACTIONS_DIR):
        rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
        loc = f"file={rel},line={line}" if line else f"file={rel}"
        print(f"::error {loc}::{text}")
        total += 1
    if total:
        print(f"\nERROR: {total} unreferenced local definition(s) found.")
        print(
            "A definition no `uses:` reaches never runs, and it still reads as a "
            "live code path to the next author."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
