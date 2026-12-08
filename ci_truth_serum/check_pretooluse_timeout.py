#!/usr/bin/env python3
"""Require an explicit positive numeric `timeout` on every Claude Code PreToolUse hook entry.

Claude Code cancels a hook at its timeout, and a timed-out `command`, `http` or
`mcp_tool` hook does not block the tool call (https://code.claude.com/docs/en/hooks,
"Timeouts"). So a gate that runs too long fails OPEN, at a default nobody chose.
The check skips an `async: true` entry, which has no enforced timeout. JSON has
no comments, so there is no opt-out.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_claude_settings import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    Finding,
    line_of,
    run,
)

EVENT = "PreToolUse"

_SUMMARY = (
    "A PreToolUse hook that reaches its timeout does not block the tool call, so "
    "give each one an explicit timeout sized to its slowest honest run."
)


def _label(entry: dict) -> str:
    """The text that names ENTRY in a message: its command, prompt or URL."""
    for key in ("command", "prompt", "url", "tool"):
        if key in entry:
            return f"{key}={str(entry[key])[:60]!r}"
    return "no command"


def _has_timeout(entry: dict) -> bool:
    """True when ENTRY states a POSITIVE numeric `timeout`. A boolean is not one."""
    timeout = entry.get("timeout")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return False
    return timeout > 0


def findings(doc: dict, text: str) -> list[Finding]:
    """Every PreToolUse hook entry in settings DOC with no positive numeric `timeout`.

    DOC comes from `_cts_claude_settings.decode(TEXT)`. Indices count skipped
    elements too, so a locator matches the file.
    """
    hooks = doc.get("hooks")
    groups = hooks.get(EVENT) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return []
    out: list[Finding] = []
    for i, group in enumerate(groups):
        entries = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(entries, list):
            continue
        for j, entry in enumerate(entries):
            if not isinstance(entry, dict) or entry.get("async") is True:
                continue
            if _has_timeout(entry):
                continue
            message = (
                f"hooks.{EVENT}[{i}].hooks[{j}] ({_label(entry)}) has no positive "
                'numeric "timeout". A PreToolUse hook that reaches its timeout does not '
                "block the tool call, so the gate fails open at a bound nobody "
                'chose. Add "timeout": <seconds>, sized to the slowest honest run '
                "of the hook."
            )
            out.append((line_of(text, entry.offset), message))
    return out


def main(argv: list[str]) -> None:
    run(argv, __doc__, findings, _SUMMARY)


if __name__ == "__main__":
    main(sys.argv[1:])
