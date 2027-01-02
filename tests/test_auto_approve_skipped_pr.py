"""The stand-in approver must not redden every pull request the reviewer skips.

The Claude review IS the approval for the pull requests it reads. This script approves
the ones it skips: chore, style, `release:` and bot-authored.

GitHub refuses `addPullRequestReview` for the default Actions token, whatever its
permissions. So the workflow tries a PAT first. The script stands down loudly on that
refusal and on a self-approval. Any other fault must still fail.

The job fires once, on `opened` or `ready_for_review`, so a failed firing needs the
on-demand label. That label re-arms the EVENT only and never bypasses the skip set.
"""

import os
import subprocess
from pathlib import Path

import yaml

from tests._helpers import REPO_ROOT

SCRIPT = REPO_ROOT / ".github" / "scripts" / "auto-approve-skipped-pr.sh"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "claude-review.yaml"
JOB = "auto-approve-skipped"
REVIEW_JOB = "review"
# The labels must differ: one label that did both would send a release PR to the reviewer.
APPROVE_LABEL = "needs-auto-approve"
REVIEW_LABEL = "needs-auto-review"
# The same candidates, in the same order, as the sibling reviewer-hold approver.
TOKEN_LADDER = (
    "${{ secrets.TEMPLATE_SYNC_TOKEN_ORG || secrets.TEMPLATE_SYNC_TOKEN "
    "|| secrets.GITHUB_TOKEN }}"
)


def _run(
    tmp_path: Path,
    *,
    message: str = "",
    code: int = 0,
    reviews: str = "",
    comments: str = "",
    skip: str = "skipped",
) -> subprocess.CompletedProcess:
    """Run the approver with `gh` stubbed per subcommand.

    REVIEWS and COMMENTS are what the two reads print. MESSAGE and CODE belong to
    `gh pr review` alone, so a refusal there is observed without a failed read first."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    (bindir / "gh").write_text(
        "#!/usr/bin/env bash\n"
        "all=\"${*//$'\\n'/ }\"\n"
        'printf "%s\\n" "$all" >>"$GH_CALLS"\n'
        'case "$all" in\n'
        "*/reviews*) printf '%s' \"$STUB_REVIEWS\" ;;\n"
        "*/comments*) printf '%s' \"$STUB_COMMENTS\" ;;\n"
        "*/pulls/*) printf '%s' \"$STUB_SKIP\" ;;\n"
        '"pr review"*) printf "%s\\n" "$STUB_MESSAGE" >&2; exit "$STUB_CODE" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (bindir / "gh").chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{bindir}:{env['PATH']}",
            "GH_REPO": "owner/name",
            "PR": "176",
            "GH_CALLS": str(calls),
            "STUB_REVIEWS": reviews,
            "STUB_COMMENTS": comments,
            "STUB_SKIP": skip,
            "STUB_MESSAGE": message,
            "STUB_CODE": str(code),
        }
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)], capture_output=True, text=True, env=env, check=False
    )
    result.calls = calls.read_text(encoding="utf-8").splitlines()  # type: ignore[attr-defined]
    return result


def test_a_posted_approval_reports_it_and_exits_zero(tmp_path) -> None:
    result = _run(tmp_path, message="", code=0)
    assert result.returncode == 0, result.stderr
    assert "approved PR #176" in result.stderr


def test_the_actions_token_refusal_stands_down_loudly(tmp_path) -> None:
    result = _run(
        tmp_path,
        message="GraphQL: GitHub Actions is not permitted to approve pull requests. (addPullRequestReview)",
        code=1,
    )
    assert result.returncode == 0, result.stderr
    assert "GitHub blocks approvals from GitHub Actions" in result.stderr
    assert "TEMPLATE_SYNC_TOKEN_ORG" in result.stderr, (
        "the stand-down must name the remedy; a silent exit 0 hides the reason "
        "the skipped PRs still need a human"
    )


def test_a_self_approval_refusal_stands_down_loudly(tmp_path) -> None:
    result = _run(tmp_path, message="Can not approve your own pull request", code=1)
    assert result.returncode == 0, result.stderr
    assert "authored it" in result.stderr


def test_any_other_failure_still_goes_red(tmp_path) -> None:
    """Non-vacuity for the two stand-downs: only those two messages pass."""
    result = _run(
        tmp_path, message="HTTP 503: No server is currently available", code=1
    )
    assert result.returncode != 0
    assert "failed to post the stand-in approval" in result.stderr


def test_the_job_takes_a_pat_before_the_actions_token() -> None:
    """Without the PAT, the job would stand down on every pull request."""
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = [
        step
        for step in doc["jobs"][JOB]["steps"]
        if str(step.get("run", "")).endswith("auto-approve-skipped-pr.sh")
    ]
    assert len(steps) == 1, "no step runs the approver, so this test guards nothing"
    assert (steps[0].get("env") or {}).get("GH_TOKEN") == TOKEN_LADDER


def test_the_approval_carries_no_body(tmp_path) -> None:
    """An approval with a body would satisfy the review-findings gate with zero reads.

    reviewer-identity.bash counts any review WITH a body by the reviewer's identity, and
    the Actions-token fallback approves as that identity."""
    result = _run(tmp_path)
    approve = [c for c in result.calls if c.startswith("pr review ")]
    assert approve == ["pr review 176 --repo owner/name --approve"], result.calls


def test_an_existing_approval_is_not_posted_twice(tmp_path) -> None:
    result = _run(tmp_path, reviews="APPROVED\n")
    assert result.returncode == 0, result.stderr
    assert not [c for c in result.calls if c.startswith("pr review ")]
    assert "already carries an approval or a dismissal" in result.stderr


def test_a_dismissed_approval_is_not_reposted(tmp_path) -> None:
    """A dismissal is a decision; re-approving would overrule it silently."""
    result = _run(tmp_path, reviews="DISMISSED\n")
    assert result.returncode == 0, result.stderr
    assert not [c for c in result.calls if c.startswith("pr review ")]


def test_the_offer_posts_once(tmp_path) -> None:
    """The approval cannot carry the offer, so a comment does — exactly once."""
    first = _run(tmp_path / "a", comments="")
    assert [c for c in first.calls if c.startswith("pr comment ")], first.calls
    again = _run(tmp_path / "b", comments="1234\n")
    assert not [c for c in again.calls if c.startswith("pr comment ")], again.calls


def test_a_pull_request_the_reviewer_reads_gets_no_stand_in_approval(tmp_path) -> None:
    """The skip set decides. The job `if:` only saves a runner, so a drift there must not
    approve a pull request that nothing has read."""
    result = _run(tmp_path, skip="reviewed")
    assert result.returncode == 0, result.stderr
    assert not [c for c in result.calls if c.startswith("pr review ")]
    assert "owes PR #176 a review" in result.stderr


def _workflow() -> dict:
    """The parsed workflow. PyYAML reads the `on:` key as the boolean True."""
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _top_level_alternatives(guard: str) -> list[str]:
    """GUARD split on every `||` that sits outside a bracket.

    The job fires on any one depth-0 term ALONE."""
    terms: list[str] = []
    depth = 0
    start = 0
    index = 0
    while index < len(guard):
        char = guard[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "|" and depth == 0 and guard[index : index + 2] == "||":
            terms.append(guard[start:index])
            index += 2
            start = index
            continue
        index += 1
    terms.append(guard[start:])
    return [term.strip() for term in terms]


def test_a_label_re_arms_the_approver() -> None:
    """One failed firing must not strand the pull request forever."""
    doc = _workflow()
    guard = str(doc["jobs"][JOB]["if"])
    assert f"github.event.label.name == '{APPROVE_LABEL}'" in guard, (
        "the approver has no on-demand re-arm. A PR whose one firing failed "
        "needs a way back, and `synchronize` does not re-run this job."
    )
    assert "github.event.action == 'opened'" in guard, (
        "the label alternative replaced the ordinary firing rather than adding "
        "to it, so no PR gets an approval without a human label"
    )
    types = doc[True]["pull_request_target"]["types"]
    assert "labeled" in types, f"the label never reaches the job: types are {types}"


def test_the_label_cannot_approve_a_pull_request_the_reviewer_reads() -> None:
    """The label re-arms the EVENT. It never bypasses the skip set.

    A label in a top-level `||` would approve whatever a person labels, such as a draft
    or a `feat:` whose review is still open."""
    guard = str(_workflow()["jobs"][JOB]["if"])
    alternatives = _top_level_alternatives(guard)
    assert len(alternatives) == 1, (
        f"the guard fires on any one of {len(alternatives)} independent terms. "
        "Every gate must govern every firing, so the whole guard is one "
        f"conjunction: {alternatives}"
    )
    governed = alternatives[0]
    for gate in (
        "github.event.pull_request.draft == false",
        "github.event.pull_request.user.type == 'Bot'",
        "'release:'",
    ):
        assert gate in governed, (
            f"{gate} no longer governs the label, so a labelled pull request skips it"
        )


def test_the_two_on_demand_labels_differ() -> None:
    """One shared label would make a `release:` PR both approved and read."""
    review_guard = str(_workflow()["jobs"][REVIEW_JOB]["if"])
    assert f"github.event.label.name == '{REVIEW_LABEL}'" in review_guard, (
        "the reviewer's own label clause is gone, so the idiom this mirrors no "
        "longer exists and the assertion above pins a lone invention"
    )
    assert APPROVE_LABEL not in review_guard
