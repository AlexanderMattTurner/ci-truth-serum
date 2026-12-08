"""Shared read and report loop for the line-oriented lints in this directory.

Each lint passes argv paths and a detector. This module reads each file, skips
an unreadable one, prints ``<path>:<lineno>: <message>`` to stderr per hit, and
returns 1 if any hit fired.

The scripts run from this directory, so it is on ``sys.path``. The tests add it.
"""

import sys
from collections.abc import Callable


def run_line_checks(
    argv: list[str],
    find_violations: Callable[[str], list[int]],
    message: str,
) -> int:
    """Run FIND_VIOLATIONS over each readable path in ARGV; return 1 on a hit.

    FIND_VIOLATIONS(text) returns 1-based line numbers.
    """
    status = 0
    for path in argv:
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            continue
        for lineno in find_violations(text):
            print(f"{path}:{lineno}: {message}", file=sys.stderr)
            status = 1
    return status
