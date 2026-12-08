#!/usr/bin/env python3
"""Fail when a doc or comment cites a GitHub Actions workflow file that is gone.

When workflows merge, prose often names the old file by its basename. The check
flags a `*.ya?ml` citation that names no tracked file under
`.github/workflows/`, when all of these hold:

  1. It is in a code comment, or in a non-fenced line of Markdown or rst.
  2. No tracked file anywhere has that basename.
  3. It is a `.github/workflows/` path, or a basename in a file under
     `.github/`, or a basename on a line with CI words ("workflow", "job", …).
  4. It is not another slashed path, a URL, or a reserved non-workflow name
     (`pnpm-lock.yaml`, `compose.yml`, `action.yaml`).

A repo with no tracked workflow is skipped. So are each CHANGELOG.md and each
`changelog.d/` fragment, as they are a record. Opt out with
`# allow-workflow-ref: <reason>` (or `<!-- allow-workflow-ref: <reason> -->`)
on the line or the line above, for a name in another repository.
"""

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    comment_lines,
    text_comments,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_prose_path, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root. Tests override this.
REPO_ROOT = Path.cwd()
WORKFLOWS_PREFIX = ".github/workflows/"

# A file reference ending in .yaml/.yml, with any leading path kept.
_REF_RE = re.compile(
    r"(?<![\w.-])(?P<path>(?:[\w.-]+/)*(?P<base>[\w][\w.-]*\.ya?ml))\b"
)
# A reference inside an http(s) URL names another host's file.
_URL_RE = re.compile(r"https?://\S+")
# Words that show a line is about CI, for a bare basename outside `.github/`.
_CONTEXT_RE = re.compile(
    r"\b(?:workflow|workflows|job|jobs|CI|Actions|dispatch|dispatches|dispatched"
    r"|runner|runners|cron|scheduled|reusable|pipeline|rerun|reruns|re-run"
    r"|required|check|checks|gate|gates|reporter|reporters|autofix|release)\b"
)
_DOT_GITHUB = re.compile(r"(?:^|/)\.github/")
# Basenames that a tool reserves for a file that is not a workflow.
_NON_WORKFLOW_BASENAMES = frozenset(
    {
        "action.yaml",
        "action.yml",
        "compose.yaml",
        "compose.yml",
        "dependabot.yaml",
        "dependabot.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
    }
)
# The changelog surfaces whose text is an audit record, skipped whole.
_CHANGELOG_RE = re.compile(r"(?:^|/)(?:CHANGELOG\.md|changelog\.d/)")
_ALLOW = "allow-workflow-ref"

MESSAGE = (
    "cites a workflow that does not exist under .github/workflows/ — the file "
    "was renamed, consolidated, or deleted; name the workflow that runs it now "
    "(suppress a reference to another repo's workflow with "
    "`allow-workflow-ref: <reason>`)."
)


def workflow_basenames() -> set[str]:
    """Basenames of the git-tracked files under `.github/workflows/`."""
    return {Path(p).name for p in _tracked(WORKFLOWS_PREFIX)}


def tracked_basenames() -> set[str]:
    """Basenames of every git-tracked file."""
    return {Path(p).name for p in _tracked()}


def _tracked(*pathspec: str) -> list[str]:
    """Tracked paths in the repo being linted, optionally under PATHSPEC."""
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--", *pathspec],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [p for p in proc.stdout.split("\0") if p]


def _dangling(
    line: str, workflows: set[str], tracked: set[str], in_dot_github: bool
) -> str | None:
    """The first reference in LINE naming a workflow absent from WORKFLOWS, or
    None. See the module docstring for the four narrowing gates."""
    url_spans = [m.span() for m in _URL_RE.finditer(line)]
    for match in _REF_RE.finditer(line):
        base, path = match.group("base"), match.group("path")
        if base in workflows or base in _NON_WORKFLOW_BASENAMES:
            continue
        if any(start <= match.start() < end for start, end in url_spans):
            continue
        if path.endswith(WORKFLOWS_PREFIX + base):
            return path
        # Ignore any other slashed path. A bare basename needs a CI setting.
        workflowish = in_dot_github or bool(_CONTEXT_RE.search(line))
        if "/" in path or base in tracked or not workflowish:
            continue
        return base
    return None


def violations(
    text: str,
    prose: bool,
    workflows: set[str],
    tracked: set[str],
    in_dot_github: bool,
    comments: dict[int, str] | None = None,
    path: str = "",
) -> list[tuple[int, str]]:
    """(1-based line, cited name) for every un-suppressed dangling workflow
    reference. PROSE mode reads every non-fenced line, and code mode reads
    COMMENTS (1-based line -> body), for the finding and for the opt-out.
    IN_DOT_GITHUB says the file lives under `.github/`.
    """
    lines = source_lines(text, path)
    if comments is None:
        comments = text_comments(text)
    # LINES shapes the opt-out window, and SAID is what each line says.
    said = dict(enumerate(lines, 1)) if prose else comments
    hits: list[tuple[int, str]] = []
    in_fence = False
    for lineno, raw in enumerate(lines, 1):
        if prose and raw.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        target = raw if prose else comments.get(lineno)
        if target is None or (prose and in_fence):
            continue
        cited = _dangling(target, workflows, tracked, in_dot_github)
        if cited is None:
            continue
        if annotated_near(lines, lineno, _ALLOW, comments=said):
            continue
        hits.append((lineno, cited))
    return hits


def main(argv: list[str]) -> int:
    workflows = workflow_basenames()
    if not workflows:
        # With no tracked workflow, the repo is out of scope.
        return 0
    tracked = tracked_basenames()
    status = 0
    for path in argv:
        if _CHANGELOG_RE.search(path.replace("\\", "/")):
            continue
        text = read_text_or_none(path)
        if text is None:
            continue
        prose = is_prose_path(path)
        in_dot_github = bool(_DOT_GITHUB.search(path.replace("\\", "/")))
        for lineno, cited in violations(
            text,
            prose,
            workflows,
            tracked,
            in_dot_github,
            comment_lines(text, path),
            path,
        ):
            print(f"{path}:{lineno}: `{cited}` — {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
