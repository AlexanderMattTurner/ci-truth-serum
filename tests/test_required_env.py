"""Every script under .github/scripts that guards a required env var must exit non-zero,
with a clear message, when the var is unset."""

import re
import subprocess
from pathlib import Path

import pytest

from tests._helpers import REPO_ROOT

SCRIPTS = REPO_ROOT / ".github" / "scripts"

# `: "${VAR:?message}"` guard lines.
_GUARD_RE = re.compile(r'^\s*:?\s*"\$\{(?P<var>[A-Za-z_][A-Za-z0-9_]*):\?')


def _guard_vars(script: Path) -> list[str]:
    """Every guarded env var, in file order."""
    out: list[str] = []
    for line in script.read_text(encoding="utf-8").splitlines():
        m = _GUARD_RE.match(line)
        if m:
            out.append(m.group("var"))
    return out


# Read from the live tree, so a new guarded script is covered with no edit here.
CASES = sorted(
    (script.name, guards)
    for script in SCRIPTS.glob("*.sh")
    if (guards := _guard_vars(script))
)


def test_guarded_scripts_discovered() -> None:
    assert CASES, "no `${VAR:?…}`-guarded scripts found under .github/scripts"


@pytest.mark.parametrize("script, required_vars", CASES, ids=[c[0] for c in CASES])
def test_script_exits_when_required_var_missing(
    script: str, required_vars: list[str]
) -> None:
    # Run from the repo root, so a script that sources a helper before its guard
    # (release-prep.sh) still reaches the guard.
    env = {"PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        ["bash", str(SCRIPTS / script)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, (
        f"{script} should exit non-zero with no env vars set, got 0"
    )
    # Bash prints "VAR: msg" for the guard. Only the first guard fires, so any one is enough.
    err = result.stderr
    assert any(f"{var}: " in err for var in required_vars), (
        f"{script} stderr should cite a guard `VAR: ` for one of {required_vars}: {err}"
    )
