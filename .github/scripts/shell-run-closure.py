#!/usr/bin/env python3
"""Print every in-repo file the given shell entry points can reach.

A decide-gated workflow states its inputs as a `paths-regex`, a second spelling of the
facts that the scripts already state. When the two disagree, the work job skips and
report-job-result counts the skip as a pass. This module is the one definition of "what a
shell entry point depends on". Its Python twin is pytest-import-closure.py.

It reads MENTIONS, not commands. A lifecycle script EXECUTES its dependencies
(`.hooks/pre-commit`) as often as it `source`s them, so a source-only closure comes back
empty. Both forms write the path in the file. So this collects every token that names a
tracked file, and recurses into the shell ones.

That over-approximates on purpose. A path that the script names but never runs costs one
job run. A path built from variables is invisible here, so the caller keeps a
`paths-regex` beside this input, as a UNION. Every doubt adds a path.

Stdlib only, because the decide job runs on a bare runner. It never executes, imports or
sources what it reads.

Usage: shell-run-closure.py <entry-point>...
"""

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# A path-like run of characters. Quotes, `$` and whitespace end it, so an expanded token
# (`"$dir/tool.sh"`) yields at most its literal tail, never a wrong file. The leading dot
# reaches the dot-directories (`.hooks/`, `.claude/hooks/`) where hook dependencies live.
TOKEN = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*")

# Extensions read as shell. A shebang check covers extensionless entry points
# (.hooks/pre-commit).
SHELL_SUFFIXES = (".sh", ".bash")


def tracked_files() -> set[str]:
    """Every path git tracks, as repo-relative strings.

    The git index decides, so a build artifact with a script's name cannot enter a closure.
    """
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return {entry for entry in listing.split("\0") if entry}


def is_shell(rel: str) -> bool:
    """True when `rel` should be scanned for further paths."""
    if rel.endswith(SHELL_SUFFIXES):
        return True
    return (REPO_ROOT / rel).read_bytes()[:2] == b"#!"


def candidates(token: str):
    """`token` and each of its path suffixes, longest first.

    A script names most dependencies through a root variable
    (`"$git_root/.github/scripts/check-symlinks.sh"`), so the literal is a SUFFIX.
    The caller drops a suffix that names no tracked file.
    """
    trimmed = token.rstrip("./-").removeprefix("./")
    yield trimmed
    for index, char in enumerate(trimmed):
        if char == "/":
            yield trimmed[index + 1 :]


def mentioned_paths(rel: str, tracked: set[str]) -> set[str]:
    """The tracked files named anywhere in `rel`'s text."""
    text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
    found = set()
    for match in TOKEN.finditer(text):
        for candidate in candidates(match.group(0)):
            if candidate in tracked and candidate != rel:
                found.add(candidate)
    return found


def closure(entries: list[str]) -> list[str]:
    """Every tracked file reachable from `entries`, entries included."""
    tracked = tracked_files()
    for entry in entries:
        if entry not in tracked:
            raise SystemExit(f"shell-run-closure: {entry} is not tracked in this repo")
    seen: set[str] = set()
    queue = list(entries)
    while queue:
        rel = queue.pop()
        if rel in seen:
            continue
        seen.add(rel)
        if not is_shell(rel):
            continue
        queue.extend(mentioned_paths(rel, tracked) - seen)
    return sorted(seen)


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("usage: shell-run-closure.py <entry-point>...")
    print("\n".join(closure(sys.argv[1:])))


if __name__ == "__main__":
    main()
