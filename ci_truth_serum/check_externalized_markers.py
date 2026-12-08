#!/usr/bin/env python3
"""Catch workflow-introspecting guards that go blind when logic moves into scripts.

A CI guard often scans the inline `run:` text of a job for a marker command. For
example, a job that runs `git commit --amend` or `git rebase` must check out with
`fetch-depth: 0`. When the command moves into `.github/scripts/<name>.sh` or a local
composite action, the inline text no longer holds it. An inline-only guard then
passes with no evidence.

This lint scans the inline `run:` text of each job and every script or composite
that the job references. It flags a job when a marker is only in that external
code. Fix the guard, keep the marker inline, or put
`# allow-externalized-marker: <reason>` on the step or in the script.

The check follows one hop past a composite, and not into a nested composite. Add
a marker with `--marker '<cmd>'`, which you can repeat. The check reads every
workflow and composite action, and ignores the file list from pre-commit.
"""

import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_yaml_source  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import LINE_KEY, LineLoader as _LineLoader, report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_script_view  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

# The opt-out sits on the invoking `run:` step or inside the referenced script.
OPT_OUT = "allow-externalized-marker"
_OPTOUT_RE = annotation_re(OPT_OUT)

# The default markers: git commands that rewrite history.
DEFAULT_MARKERS = (
    "git commit --amend",
    "git rebase",
    "git filter-branch",
    "git push --force",
    "git push -f",
    "git push --force-with-lease",
)

# A path to a script under .github/scripts, at any place in the run body.
_SCRIPT_REF = re.compile(r"(?:\./)?(?P<path>\.github/scripts/[\w./-]+?\.(?:sh|bash))\b")

# A reader over repo-relative paths — returns file text, or "" when unreadable.
Reader = Callable[[str], str]


def _marker_regex(marker: str) -> re.Pattern[str]:
    """Compile MARKER into a matcher that ignores extra whitespace.

    The match must end at a token boundary, so `--force` does not match `--force-with-lease`."""
    body = r"\s+".join(re.escape(tok) for tok in marker.split())
    return re.compile(rf"(?<![\w-]){body}(?![\w-])")


def markers_present(text: str, markers: list[tuple[str, re.Pattern[str]]]) -> set[str]:
    """The subset of MARKERS whose command appears in TEXT."""
    return {name for name, pat in markers if pat.search(text)}


def referenced_scripts(text: str) -> list[str]:
    """Every `.github/scripts/*.sh|bash` path in TEXT, once each, without a leading `./`."""
    seen: dict[str, None] = {}
    for match in _SCRIPT_REF.finditer(text):
        seen.setdefault(match.group("path"), None)
    return list(seen)


def _composite_dir(uses: object) -> str | None:
    """The repo-relative directory of a local composite action, or None."""
    text = str(uses).strip()
    if not text.startswith("./"):
        return None
    return text[2:].rstrip("/")


def _read_action(dir_rel: str, reader: Reader) -> list[tuple[str, str]]:
    """The (label, text) sources of a local composite: its manifest and its scripts.

    Each source stays separate, so a marker never matches across two sources."""
    for name in ("action.yml", "action.yaml"):
        rel = f"{dir_rel}/{name}"
        content = reader(rel)
        if not content:
            continue
        return [(rel, content)] + [(s, reader(s)) for s in referenced_scripts(content)]
    return []


def _step_external(run: str, uses: object, reader: Reader) -> list[tuple[str, str]]:
    """The external (label, text) sources that one step references."""
    sources = [(rel, reader(rel)) for rel in referenced_scripts(run)]
    composite = _composite_dir(uses)
    if composite is not None:
        sources += _read_action(composite, reader)
    return sources


def _source_opted_out(label: str, text: str) -> bool:
    """True when the opt-out marks the source at LABEL.

    In a composite manifest, the marker must sit in a YAML comment or a `run:`
    value. A `#` inside a quoted `name:` value opts nothing out.
    """
    if is_yaml_source(label):
        return any(_OPTOUT_RE.search(line) for line in yaml_script_view(text))
    return bool(_OPTOUT_RE.search(text))


class Step(NamedTuple):
    """One workflow step: its source line, inline `run:` text, and `uses:` value."""

    line: "int | None"
    run: str
    uses: object


def _iter_steps(steps: object) -> list[Step]:
    """Every (line, run text, uses value) in STEPS. LINE is None without line tags."""
    if not isinstance(steps, list):
        return []
    out = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        run = step.get("run") if isinstance(step.get("run"), str) else ""
        out.append(Step(step.get(LINE_KEY), run, step.get("uses")))
    return out


def _analyze_unit(
    unit_id: str,
    line: int | None,
    steps: object,
    markers: list[tuple[str, re.Pattern[str]]],
    reader: Reader,
) -> list[tuple[int | None, str]]:
    """Flag a unit of steps for every marker that is only in its external code."""
    parsed = _iter_steps(steps)
    inline_markers = markers_present(
        "\n".join(run for _line, run, _uses in parsed), markers
    )
    found: list[tuple[int | None, str]] = []
    for step_line, run, uses in parsed:
        sources = _step_external(run, uses, reader)
        if _OPTOUT_RE.search(run) or any(
            _source_opted_out(label, text) for label, text in sources
        ):
            continue
        blind: set[str] = set()
        blind_labels: list[str] = []
        for label, text in sources:
            hit = markers_present(text, markers) - inline_markers
            if hit:
                blind |= hit
                blind_labels.append(label)
        if not blind:
            continue
        found.append(
            (
                step_line if step_line is not None else line,
                f"{unit_id}: policy marker(s) {sorted(blind)} appear only in "
                f"externalized code ({', '.join(blind_labels)}), not in any inline "
                "run: — an inline-only workflow guard is BLIND to this job and "
                "passes vacuously. Resolve script/composite indirection in the "
                f"guard, keep the marker inline, or annotate with `# {OPT_OUT}: "
                "<reason>`.",
            )
        )
    return found


def analyze(
    doc: object,
    reader: Reader,
    markers: list[tuple[str, re.Pattern[str]]],
) -> list[tuple[int | None, str]]:
    """Every blind-spot violation as (line, message), with READER for file text."""
    if not isinstance(doc, dict):
        return []
    found: list[tuple[int | None, str]] = []
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            found += _analyze_unit(
                f"job {job_id}", job.get(LINE_KEY), job.get("steps"), markers, reader
            )
    runs = doc.get("runs")
    if isinstance(runs, dict):
        found += _analyze_unit(
            "composite action", runs.get(LINE_KEY), runs.get("steps"), markers, reader
        )
    return found


def _repo_reader(rel: str) -> str:
    """The text of a repo-relative file under REPO_ROOT, or "" when it cannot be read.

    A missing script or action has nothing to scan, so the check goes on.
    """
    return read_text_or_none(REPO_ROOT / rel) or ""


def check_file(
    path: Path, markers: list[tuple[str, re.Pattern[str]]] | None = None
) -> list[tuple[int | None, str]]:
    """(line, message) for every violation in PATH.

    A file that PyYAML cannot load is itself a violation, with line ``None``."""
    if markers is None:
        markers = [(m, _marker_regex(m)) for m in DEFAULT_MARKERS]
    try:
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify externalized-"
                "marker reachability — fix the syntax (or run actionlint) and re-check.",
            )
        ]
    return analyze(doc, _repo_reader, markers)


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def _parse_markers(argv: list[str]) -> list[str]:
    """Extra `--marker '<cmd>'` values (repeatable) to add to the defaults."""
    extra: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--marker":
            if i + 1 >= len(argv):
                print("error: --marker requires an argument", file=sys.stderr)
                sys.exit(2)
            extra.append(argv[i + 1])
            i += 2
        else:
            i += 1
    return extra


def main() -> int:
    markers = [
        (m, _marker_regex(m)) for m in (*DEFAULT_MARKERS, *_parse_markers(sys.argv[1:]))
    ]
    return report_workflow_findings(
        workflow_files(),
        REPO_ROOT,
        lambda path: check_file(path, markers),
        summary="externalized-marker blind spot(s) found",
        footer="A policy marker was reachable only through script/composite "
        "indirection, so an inline-only workflow guard would miss it.",
    )


if __name__ == "__main__":
    sys.exit(main())
