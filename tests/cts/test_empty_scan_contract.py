"""A check that scanned no file must not look like a real pass, which also exits 0.

These contracts run every member of the tier registry. ``test_cts_linecheck.py`` holds
the unit tests of ``_cts_linecheck.py``.
"""

import os
import subprocess
import sys
from pathlib import Path

from tests._helpers import REPO_ROOT, load_hook

run_tier = load_hook("run_tier.py", "run_tier")


def _members(*, workflow: bool) -> list[str]:
    return sorted(
        {
            module
            for members in run_tier.TIERS.values()
            for module, kind in members
            if (kind == run_tier.WORKFLOW) is workflow
        }
    )


def test_every_content_check_refuses_a_run_with_no_files() -> None:
    """No content check may report a clean pass over an empty file list.

    The list comes from the tier registry, so it covers a check added later."""
    content = _members(workflow=False)
    assert len(content) > 20, "registry lookup found almost nothing — check the kinds"
    statuses = {
        module: subprocess.run(
            [sys.executable, "-m", f"ci_truth_serum.{module}"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        ).returncode
        for module in content
    }
    assert statuses == dict.fromkeys(content, 2)


def test_every_workflow_check_says_so_over_a_tree_with_no_workflows(
    tmp_path: Path,
) -> None:
    """No workflow check may report a silent clean pass over a tree it never scanned.

    A repository with no workflow violates nothing, so exit 0 is right. Only the
    notice tells the two cases apart."""
    workflow_checks = _members(workflow=True)
    assert len(workflow_checks) > 15, "registry lookup found almost nothing"
    silent = []
    for module in workflow_checks:
        done = subprocess.run(
            [sys.executable, "-m", f"ci_truth_serum.{module}"],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        if "scanned nothing" not in done.stderr:
            silent.append((module, done.returncode, done.stderr[:200]))
    assert silent == []
