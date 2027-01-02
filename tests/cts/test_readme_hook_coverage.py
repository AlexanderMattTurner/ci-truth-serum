"""Every exported hook must have a README row, and every row a real hook.

Without its row, no consumer learns that a hook exists. A row for a hook that the
manifest does not export sends a consumer to add an `- id:` that fails at
`pre-commit install-hooks`.
"""

import re

import pytest
import yaml

from tests._helpers import REPO_ROOT

_README_ROW = re.compile(r"^\|\s*`(?P<hook>check-[\w-]+)`", re.MULTILINE)
# Each runs other checks, so the README documents it in prose, not as a row.
AGGREGATES = frozenset({"check-tier1", "check-tier2", "check-extras", "check-select"})


def _exported_hooks() -> set[str]:
    manifest = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
    )
    return {hook["id"] for hook in manifest} - AGGREGATES


def _documented_hooks() -> set[str]:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    return set(_README_ROW.findall(readme))


@pytest.mark.drift_guard(
    "the README is prose a human reads to choose hooks; it cannot enumerate "
    "the manifest at render time, so the two lists are compared here instead"
)
def test_every_exported_hook_has_a_readme_row() -> None:
    exported, documented = _exported_hooks(), _documented_hooks()
    # Non-vacuity: a changed table format could leave either side empty.
    assert len(exported) > 20, f"only {len(exported)} exported hooks — parse broke?"
    assert len(documented) > 20, f"only {len(documented)} README rows — parse broke?"
    assert exported - documented == set(), (
        f"these hooks ship in .pre-commit-hooks.yaml with no README table row: "
        f"{sorted(exported - documented)} — a consumer reading the README cannot "
        "learn they exist. Add a row to the table for the hook's tier."
    )


def test_every_readme_row_names_an_exported_hook() -> None:
    exported, documented = _exported_hooks(), _documented_hooks()
    assert documented - exported == set(), (
        f"these README rows name hooks .pre-commit-hooks.yaml does not export: "
        f"{sorted(documented - exported)} — a consumer copying the id gets a "
        "`pre-commit install-hooks` failure. Drop the row, or restore the hook."
    )


def test_the_row_matcher_reads_a_real_table_row() -> None:
    """Non-vacuity: the matcher accepts a row, and rejects an id in prose or YAML."""
    assert _README_ROW.findall("| `check-job-timeout` | Catches a job … |") == [
        "check-job-timeout"
    ]
    assert _README_ROW.findall("      # - id: check-job-timeout  # a comment") == []
    assert _README_ROW.findall("Run `check-job-timeout` on every job.") == []
