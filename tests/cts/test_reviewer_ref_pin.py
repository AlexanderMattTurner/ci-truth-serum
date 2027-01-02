"""Each caller of agent-review pins one commit, and must name that commit twice.

The `uses:` line pins the workflow, and `reviewer-ref:` names the commit that the
workflow clones and runs beside the caller's secrets. A mismatch runs code that the
caller never pinned. GitHub gives an input no way to read the `uses:` sha.

Both callers pin the SAME commit, because the gate reads the review that the reviewer
at that commit posted.
"""

import re

import pytest
import yaml

from tests._helpers import REPO_ROOT

_WORKFLOWS = REPO_ROOT / ".github" / "workflows"
_CALLERS = (("claude-review.yaml", "review"), ("review-findings-gate.yaml", "evaluate"))
_USES_SHA = re.compile(r"@(?P<sha>[0-9a-f]{40})\b")


def _call(workflow: str, job: str) -> dict:
    document = yaml.safe_load((_WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return document["jobs"][job]


def _pinned_sha(workflow: str, job: str) -> str:
    call = _call(workflow, job)
    match = _USES_SHA.search(call["uses"])
    assert match, f"{workflow}'s {job} job no longer pins a commit sha: {call['uses']}"
    return match["sha"]


@pytest.mark.drift_guard(
    "GitHub exposes the calling `uses:` sha to no expression a `with:` input "
    "can read, and its own `github.job_workflow_sha` fallback is empty on a "
    "cross-repository call, so the caller must write the sha twice"
)
@pytest.mark.parametrize(("workflow", "job"), _CALLERS)
def test_reviewer_ref_names_the_pinned_commit(workflow: str, job: str) -> None:
    assert _call(workflow, job)["with"]["reviewer-ref"] == _pinned_sha(workflow, job)


@pytest.mark.drift_guard(
    "a reusable workflow's `uses:` must be a literal, so the gate caller cannot "
    "read the reviewer's pin out of claude-review.yaml"
)
def test_the_gate_pins_the_reviewer_commit() -> None:
    assert _pinned_sha("review-findings-gate.yaml", "evaluate") == _pinned_sha(
        "claude-review.yaml", "review"
    )
