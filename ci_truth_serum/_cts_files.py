"""Find the repository a check runs in, and read the files it scans."""

import subprocess
import sys
from pathlib import Path

# The workflow file extensions, shared so all readers find the same files.
WORKFLOW_GLOBS = ("*.yaml", "*.yml")


def workflow_files(workflows_dir: Path, actions_dir: Path | None = None) -> list[Path]:
    """Every workflow file, sorted, plus each action definition under ACTIONS_DIR.

    The caller passes the dirs, so its tests can monkeypatch its own constants.
    PROBLEM CLASS — a check that discovers nothing reports a clean pass. So an
    empty result prints a notice, and a scan of no file differs from a pass.
    """
    files = [p for glob in WORKFLOW_GLOBS for p in workflows_dir.glob(glob)]
    if actions_dir is not None and actions_dir.exists():
        files += actions_dir.rglob("action.yaml")
        files += actions_dir.rglob("action.yml")
    if not files:
        where = f"{workflows_dir}" + (f" or {actions_dir}" if actions_dir else "")
        print(
            f"note: no workflow file under {where} — this check scanned nothing.",
            file=sys.stderr,
        )
    return sorted(files)


def git_toplevel() -> Path:
    """The root of the git work tree, correct from any working directory."""
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return Path(out)


def read_text_or_none(path: str | Path) -> str | None:
    """PATH's UTF-8 text, or None for a missing or binary file."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
