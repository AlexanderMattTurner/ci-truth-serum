"""Find the repository a check runs in, and read the files it scans."""

import subprocess
from pathlib import Path


def git_toplevel() -> Path:
    """The root of the git work tree, from `git rev-parse --show-toplevel`.

    Git gives the right root from any working directory. A count of parent
    directories gives the wrong one when a caller runs from elsewhere.
    """
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return Path(out)


def read_text_or_none(path: str | Path) -> str | None:
    """PATH's UTF-8 text, or None when the file cannot be read.

    The index can still list a path after a rename, and a binary file can have a
    name that looks like a script. A check skips both.
    """
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
