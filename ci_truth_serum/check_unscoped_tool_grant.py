#!/usr/bin/env python3
"""Ban a file-tool rule that is not really path-scoped in a Claude Code tool grant.

- BARE TOOL NAME: a rule with no path is a whole-tool grant. It overrides the
  per-path check, so `--add-dir` confines nothing. A bare `Read` reads
  `/proc/self/environ`, and a bare `Write` can rewrite a script that a later,
  credentialed step runs.
- INERT PATH RULE: path rules key only under `Read(<path>)` (for Read, Grep and
  Glob) and `Edit(<path>)` (for Edit, Write, MultiEdit and NotebookEdit). A
  rule such as `Write(<path>)` is never consulted, and the tool call is denied.

An absolute path needs two slashes (`Edit(//tmp/x)`). These are CLI internals,
measured on Claude Code 2.1.220, so re-probe on a much newer CLI.

Opt out of the BARE class with `# allow-unscoped-read-grant: <reason>` or
`# allow-unscoped-write-grant: <reason>` on the grant line or above it. The
INERT class has no opt-out.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated_near,
    strip_yaml_comments,
    workflow_files as _workflow_files,
    yaml_marker_comments,
    source_lines,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

READ_OPT_OUT = "allow-unscoped-read-grant"
WRITE_OPT_OUT = "allow-unscoped-write-grant"

# A tool grant: the CLI flag, or an `env:` key other than `DISALLOWED_TOOLS:`.
_GRANT = re.compile(
    r"--allowed-?[Tt]ools\b|(?<![A-Za-z])ALLOWED_TOOLS\s*:|\ballowed_tools\s*:"
)

# A whole-tool grant: the bare name with no `(...)` path argument after it.
_BARE_READ = re.compile(r"(?<![\w(])(?P<tool>Read|Grep|Glob)(?![\w(])")
_BARE_WRITE = re.compile(
    r"(?<![\w(])(?P<tool>NotebookEdit|MultiEdit|Write|Edit)(?![\w(])"
)

# A path rule under a tool name the file-permission check never keys on.
_INERT_PATH_RULE = re.compile(
    r"(?<![\w(])(?P<tool>NotebookEdit|MultiEdit|Write|Grep|Glob)\("
)

# Each bare-grant half answers to its OWN slug.
_BARE_CLASSES = ((_BARE_READ, READ_OPT_OUT), (_BARE_WRITE, WRITE_OPT_OUT))

# The absolute-path trap, quoted into both messages.
_TWO_SLASHES = (
    "an absolute path needs TWO leading slashes (`Edit(//home/runner/work/x)`), "
    "since a single one anchors the pattern at the CLI's own cwd"
)


def _bare_message(tool: str, opt_out: str) -> str:
    """The diagnostic for one bare tool name, naming only ITS half's slug."""
    return (
        f"this tool grant names `{tool}` with no path argument. A rule with no "
        "path is a WHOLE-TOOL grant that the CLI applies AFTER the per-path "
        "working-directory check and that OVERRIDES its verdict, so an "
        "`--add-dir` beside it suppresses prompts instead of confining anything: "
        "a bare `Read`/`Grep`/`Glob` reads every path on the runner "
        "(`/proc/self/environ`, the artifact JWT, `$GITHUB_EVENT_PATH`), and a "
        "bare `Write`/`Edit`/`MultiEdit`/`NotebookEdit` overwrites any file — "
        "including a checked-out script a later, credentialed step executes. "
        "Scope reads as `Read(./**)` (that ONE rule governs Read, Grep and Glob) "
        "and writes as `Edit(<path>)` (that ONE rule governs Edit, Write, "
        f"MultiEdit and NotebookEdit); {_TWO_SLASHES}. Otherwise annotate "
        f"`# {opt_out}: <reason>` — the "
        "honest reason is a grant that already reaches every path another way (a "
        "bare `Bash` spells the same read or write as `cat` and `>`), which makes "
        "scoping the file tools beside it theatre; name what would close it."
    )


def _inert_message(tool: str) -> str:
    return (
        f"this tool grant scopes `{tool}(<path>)`, a rule NOTHING CONSULTS: the "
        "CLI's file-permission check keys path rules under exactly two tool names "
        "— `Read` (governing Read, Grep and Glob) and `Edit` (governing Edit, "
        "Write, MultiEdit and NotebookEdit) — so a path rule under any other name "
        "parses, is accepted, and is then never matched. It does not fail open, "
        "it fails SHUT: the grant looks scoped and the tool call is denied. "
        f"Rewrite it as `Read(<path>)` or `Edit(<path>)`; {_TWO_SLASHES}. There "
        "is deliberately NO opt-out for this class — a rule nothing consults has "
        "no reading under which it is the right thing to write."
    )


def _opted_out(
    file_lines: list[str], markers: dict[int, str], index: int, token: str
) -> bool:
    """True when the annotation TOKEN (with a reason) annotates the grant."""
    return annotated_near(file_lines, index + 1, token, comments=markers)


def findings(text: str) -> list[tuple[int, str]]:
    """Every (1-based line, message) for a bare or inert file-tool rule in a
    grant. Both classes report when both fire on one line.
    """
    file_lines = source_lines(text)
    # Scanned with YAML comments blanked, so a grant in a comment is not live.
    scan_lines = source_lines(strip_yaml_comments(text))
    marker_lines = yaml_marker_comments(text)

    out: list[tuple[int, str]] = []
    for index, scanned in enumerate(scan_lines):
        # A `#`-led line left after blanking is a shell comment in a `run:` block.
        if scanned.lstrip().startswith("#") or not _GRANT.search(scanned):
            continue
        for bare, token in _BARE_CLASSES:
            hit = bare.search(scanned)
            if hit and not _opted_out(file_lines, marker_lines, index, token):
                out.append((index + 1, _bare_message(hit.group("tool"), token)))
        inert = _INERT_PATH_RULE.search(scanned)
        if inert:
            out.append((index + 1, _inert_message(inert.group("tool"))))
    return out


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """Return (line, message) for every unscoped or inert file-tool rule in the
    file. A file that PyYAML cannot parse is a finding at line ``None``.
    """
    text = path.read_text(encoding="utf-8")
    try:
        safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify Claude "
                "Code tool-grant scoping — fix the syntax (or run actionlint) and "
                "re-check.",
            )
        ]
    return findings(text)


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    total = 0
    for path in workflow_files():
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        print(
            "A file-tool rule with no path is a whole-tool grant that overrides "
            "the working-directory check; a path rule under any name but Read or "
            "Edit is never consulted at all."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
