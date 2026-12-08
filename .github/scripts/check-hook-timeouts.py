#!/usr/bin/env python3
"""Require an explicit ``timeout`` on every PreToolUse hook command in settings.

If the harness kills a PreToolUse hook at the default timeout, the exit is
non-blocking, so the tool call proceeds UNGUARDED (fail OPEN). The lint lists
each ``hooks.PreToolUse[].hooks[]`` entry of any ``type`` with no numeric
``timeout``. Only PreToolUse gates the tool call.

Usage: ``check-hook-timeouts.py [settings.json ...]``. With no argv it checks
``.claude/settings.json``.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _repo_root import find_repo_root  # noqa: E402

DEFAULT_FILES = (".claude/settings.json",)


def missing_timeouts(settings: dict) -> list[str]:
    """Return a ``PreToolUse[i].hooks[j] (command=...)`` locator per entry with no ``timeout``."""
    violations: list[str] = []
    groups = settings.get("hooks", {}).get("PreToolUse", [])
    if not isinstance(groups, list):
        return violations
    for i, group in enumerate(groups):
        entries = group.get("hooks", []) if isinstance(group, dict) else []
        for j, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            timeout = entry.get("timeout")
            # A bool is an int subclass, but it is not a valid timeout.
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
                label = entry.get("command", entry.get("prompt", "<no command>"))
                snippet = str(label)[:60]
                violations.append(f"PreToolUse[{i}].hooks[{j}] (command={snippet!r})")
    return violations


def check_file(path: Path) -> list[str]:
    settings = json.loads(path.read_text(encoding="utf-8"))
    return missing_timeouts(settings)


def main(argv: list[str]) -> None:
    paths = [Path(a) for a in argv]
    if not paths:
        root = find_repo_root(Path(__file__).resolve().parent)
        paths = [root / f for f in DEFAULT_FILES]
    status = 0
    for path in paths:
        for loc in check_file(path):
            print(
                f"{path}: {loc} has no explicit numeric 'timeout' — a reaped "
                "PreToolUse hook is non-blocking, so the gate fails OPEN.",
                file=sys.stderr,
            )
            status = 1
    sys.exit(status)


if __name__ == "__main__":
    main(sys.argv[1:])
