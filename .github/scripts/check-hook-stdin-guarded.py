#!/usr/bin/env python3
"""Require a ``readStdinJson()`` call in a hook's ``isMain`` block to sit inside a ``try``.

The call rejects on bad stdin, and the non-zero exit is non-blocking, so the
tool call proceeds UNGUARDED (fail OPEN). ``runJudgeCli`` owns a try, so a call
through it passes. A bare reference such as ``main(readStdinJson, …)`` is not a call.

LIMITATION: a token scan tracks braces and ``try``, so one in a string or
comment can skew the depth. Only the FIRST isMain block is read.

Usage: ``check-hook-stdin-guarded.py <hook.mjs> ...``
"""

import re
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from _linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    run_line_checks,
)

_IS_MAIN = re.compile(r"isMain\s*\(\s*import\.meta\.url\s*\)")
# A CALL: the identifier then `(`. _DEF excludes the definition line.
_CALL = re.compile(r"\breadStdinJson\s*\(")
_DEF = re.compile(r"\bfunction\s+readStdinJson\b")
_TOKENS = re.compile(r"\btry\b|\{|\}")


def violations(text: str) -> list[int]:
    """1-based line numbers of unguarded ``readStdinJson()`` calls in the isMain block."""
    lines = text.split("\n")
    main_idx = next((i for i, line in enumerate(lines) if _IS_MAIN.search(line)), None)
    if main_idx is None:
        return []

    hits: list[int] = []
    depth = 0
    # Brace depths of the open `try` bodies.
    try_depths: list[int] = []
    pending_try = False
    for i in range(main_idx, len(lines)):
        line = lines[i]
        # Use the try state at the start of the line; no call shares a `try {` line.
        if (
            _CALL.search(line)
            and not _DEF.search(line)
            and "import" not in line
            and not try_depths
        ):
            hits.append(i + 1)
        for tok in _TOKENS.findall(line):
            if tok == "try":
                pending_try = True
            elif tok == "{":
                if pending_try:
                    try_depths.append(depth)
                    pending_try = False
                depth += 1
            else:  # "}"
                depth -= 1
                while try_depths and try_depths[-1] >= depth:
                    try_depths.pop()
    return hits


def main(argv: list[str]) -> int:
    return run_line_checks(
        argv,
        violations,
        "`readStdinJson()` in the isMain block is not inside a `try` — an empty or "
        "malformed stdin rejects, the hook exits non-zero (non-blocking), and the "
        "tool call proceeds UNGUARDED (fail OPEN). Wrap it in a `try` or route "
        "stdin through `runJudgeCli`.",
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
