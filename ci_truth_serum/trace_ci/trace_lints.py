"""Run the content lints over the commands that CI runs, and map each finding to its source line."""

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from identify import identify

from .trace_model import TraceError, TraceFinding
from .trace_shell import shell_options

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    comment_lines,
    shell_comments,
    yaml_comments,
)
from _cts_registry import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    Check,
    DOCKERFILE,
    SHELL,
    SHELL_OR_DOCKERFILE,
    SHELL_OR_WORKFLOW_YAML,
    SHELL_PYTHON_OR_WORKFLOW_YAML,
)
import run_selection  # noqa: E402,I001  # pylint: disable=wrong-import-position
from run_selection import resolve_all  # noqa: E402,I001  # pylint: disable=wrong-import-position


ALLOW = "trace-ci-ok"
# The file classes of the content lints that read a synthetic file.
CONTENT_KINDS = frozenset(
    {
        SHELL,
        DOCKERFILE,
        SHELL_OR_DOCKERFILE,
        SHELL_OR_WORKFLOW_YAML,
        SHELL_PYTHON_OR_WORKFLOW_YAML,
    }
)


class SourceLine(NamedTuple):
    """Where a line of a synthetic file came from. ADDED marks a line that
    trace-ci wrote itself, such as the shebang."""

    path: str
    line: int
    added: bool


class BodyLine(NamedTuple):
    """A line of CI command text and its source line."""

    text: str
    path: str
    line: int


@dataclass(frozen=True)
class Synthetic:
    """A temporary file of CI commands, and the source line of each of its lines."""

    path: str
    lines: tuple[str, ...]
    sources: tuple["SourceLine", ...]


def _shell_file(
    path: str,
    shell: str,
    flags: str,
    body: list[BodyLine],
    header: tuple[str, int],
) -> Synthetic:
    interpreter, options, _, _ = shell_options(shell, flags)
    lines = [f"#!{interpreter}"]
    sources = [SourceLine(*header, True)]
    if options:
        lines.append("set " + " ".join(options))
        sources.append(SourceLine(*header, True))
    for text, source, line in body:
        lines.append(text)
        sources.append(SourceLine(source, line, False))
    return Synthetic(path, tuple(lines), tuple(sources))


LINT_LINE = re.compile(r"^(?P<path>[^:\s]+):(?P<line>\d+):\s?(?P<msg>.*)$")
ANNOTATION_LINE = re.compile(
    r"^::(?:error|warning|notice) file=(?P<path>[^,:]+),line=(?P<line>\d+)[^:]*::(?P<msg>.*)$"
)


def run_lints(synthetics: list[Synthetic], checks: list[Check]) -> list[TraceFinding]:
    """The findings of CHECKS over SYNTHETICS, at the source lines."""
    if not synthetics:
        return []
    by_path = {s.path: s for s in synthetics}
    with tempfile.TemporaryDirectory(prefix="trace-ci-") as tmp:
        work = Path(tmp)
        for s in synthetics:
            target = work / s.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("\n".join(s.lines) + "\n", encoding="utf-8")
        # Several lints read `git ls-files`, so the files are tracked in a repo.
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        selectors = [a for c in checks for a in ("--select", f"check:{c.module}")]
        env = dict(os.environ)
        # The child runs `-m ci_truth_serum.run_selection`, so it needs the
        # directory that holds the package of that module.
        package_parent = str(Path(run_selection.__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (package_parent, env.get("PYTHONPATH")) if p
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ci_truth_serum.run_selection",
                *selectors,
                *by_path,
            ],
            cwd=work,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        output = proc.stdout + proc.stderr
        prefix = f"{work}{os.sep}"
    findings: list[TraceFinding] = []
    for raw in output.splitlines():
        match = LINT_LINE.match(raw) or ANNOTATION_LINE.match(raw)
        path = match.group("path").removeprefix(prefix) if match else None
        if path in by_path:
            synthetic = by_path[path]
            row = min(int(match.group("line")), len(synthetic.sources)) - 1
            source, line, added = synthetic.sources[max(row, 0)]
            message = match.group("msg")
            if added:
                message = f"{message} (on the shell options that trace-ci added for this step)"
            findings.append(TraceFinding(source, line, "lint", message))
        elif any(p in raw for p in by_path):
            # A synthetic file is named, but not in a form this parser knows.
            # Keep the line instead of dropping a finding.
            path = next(p for p in by_path if p in raw)
            source, line, _ = next(
                (s for s in by_path[path].sources if not s.added),
                by_path[path].sources[0],
            )
            # The lint names the temporary file. Its line numbers count in the
            # command as CI expands it, not in the source file.
            message = re.sub(rf"^\S*{re.escape(path)}:\s*", "", raw).replace(
                "this file", "the command that CI expands here"
            )
            findings.append(TraceFinding(source, line, "lint", message))
    # run_selection exits 1 both for a finding and for a lint that crashed, so a
    # finding in one lint would hide the crash of another.
    if "Traceback (most recent call last):" in output:
        raise TraceError(
            f"a content lint crashed on the commands that CI runs:\n{output}"
        )
    if proc.returncode != 0 and not findings:
        raise TraceError(
            "the content lints failed, but trace-ci found no finding in their "
            f"output, so it cannot report a result:\n{output}"
        )
    return findings


def _annotated(repo: Path, finding: TraceFinding) -> bool:
    """Whether a `# trace-ci-ok: <reason>` comment accepts the finding, placed
    where ``annotation_window`` allows."""
    path = repo / finding.path
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    return annotated_near(
        text.split("\n"), finding.line, ALLOW, comments=_comments(finding.path, text)
    )


def _comments(path: str, text: str) -> dict[int, str]:
    """1-based line -> the comment text on that line of the file at PATH. A
    marker in a string is data that a command handles, so only a comment can
    accept a finding.

    In a YAML file a comment is a YAML comment or a comment in a `run:` script.
    A CI file that trace-ci reports on parsed when it was read, so
    `yaml_comments` never takes its text fallback here.
    In a makefile a recipe line goes to the shell, so the bash grammar finds
    its comment. Make has no parser here, but its rule for any other line is
    plain: an unescaped `#` starts a comment, even inside a `$(…)`."""
    if path.endswith((".yml", ".yaml")):
        return yaml_comments(text)
    if "makefile" not in identify.tags_from_filename(path):
        return comment_lines(text, path)
    comments: dict[int, str] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("\t"):
            comments[n] = shell_comments(line[1:]).get(1, "")
        elif m := re.search(r"(?<!\\)#.*", line):
            comments[n] = m.group(0)
    return comments


def _slug(text: str) -> str:
    """TEXT made safe for one part of a file name."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text)


def _content_checks(selects: list[str], ignores: list[str]) -> list[Check]:
    checks = [c for c in resolve_all(selects, ignores) if c.kind in CONTENT_KINDS]
    if not checks:
        raise TraceError(
            "the selection matches no lint that reads shell or Dockerfiles, so "
            "trace-ci would lint nothing; widen --select"
        )
    return checks


def _kept(repo: Path, findings: list[TraceFinding]) -> list[TraceFinding]:
    """FINDINGS once each, in order, without the ones that a marker accepts."""
    unique = sorted(set(findings), key=lambda f: (f.path, f.line, f.kind, f.message))
    return [f for f in unique if not _annotated(repo, f)]
