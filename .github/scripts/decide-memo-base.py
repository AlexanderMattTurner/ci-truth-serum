#!/usr/bin/env python3
"""Print the newest commit on this branch at which a gate's work job PASSED.

The decide job diffs from this commit. An empty output means "no anchor", so a
doubt costs a re-run and never a skip.

SOUNDNESS: the anchor must be a tree that the work ran on.
  * Its work job CONCLUDED SUCCESS; a `skipped` job inherits an older green.
  * Only a COMPLETED success is listed, so the current run never anchors on itself.
  * The anchor is an ANCESTOR of the head, because a force-push rewrites history.
  * The anchor EXPIRES, because a pass also caches its registry and toolchain.

Env: GITHUB_REPOSITORY, GH_TOKEN, WORKFLOW_REF, HEAD_BRANCH, HEAD_SHA,
     MEMO_ANCHOR_JOBS (ERE over job names).
"""

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta

RUNS_PER_PAGE = 20
# A soundness property of the memo, so no input sets it.
MAX_AGE = timedelta(days=7)


def note(message: str) -> None:
    """Say why an anchor was rejected."""
    print(f"decide-memo-base: {message}", file=sys.stderr)


def gh_api(path: str) -> dict | None:
    """One `gh api` GET, or None when the call fails."""
    result = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        note(f"gh api {path} failed: {result.stderr.strip()[:200]}")
        return None
    return json.loads(result.stdout)


def git_ok(*args: str) -> bool:
    # cwd-git-ok: names the process's own working directory.
    return (
        subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=os.getcwd(),
        ).returncode
        == 0
    )


def workflow_file(workflow_ref: str) -> str | None:
    """The file name from github.workflow_ref, `<owner>/<repo>/<path>@<ref>`."""
    without_ref = workflow_ref.split("@", 1)[0]
    name = without_ref.rsplit("/", 1)[-1]
    return name or None


def verified_head(repository: str, run_id: int, anchor_jobs: re.Pattern[str]) -> bool:
    """True when a job whose name matches `anchor_jobs` passed in this run.

    A run that skipped each expensive job still succeeds through its always() reporter.
    A failed fetch reads as not verified."""
    jobs = gh_api(f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100") or {}
    for job in jobs.get("jobs", []):
        if (
            anchor_jobs.search(job.get("name", ""))
            and job.get("conclusion") == "success"
        ):
            return True
    return False


def main() -> None:
    anchor_pattern = os.environ.get("MEMO_ANCHOR_JOBS", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    branch = os.environ.get("HEAD_BRANCH", "")
    head = os.environ.get("HEAD_SHA", "")
    if not (anchor_pattern and repository and branch and head):
        note("no anchor pattern, repository, branch or head — keeping today's base")
        return
    anchor_jobs = re.compile(anchor_pattern)
    workflow = workflow_file(os.environ.get("WORKFLOW_REF", ""))
    if workflow is None:
        note("github.workflow_ref named no workflow file — keeping today's base")
        return
    runs = gh_api(
        f"repos/{repository}/actions/workflows/{workflow}/runs"
        f"?branch={branch}&status=success&per_page={RUNS_PER_PAGE}"
    )
    if runs is None:
        return
    for run in runs.get("workflow_runs", []):
        # A run at the SAME head gives an empty diff (a ready_for_review re-fire).
        # Cost: a "Re-run all jobs" there skips the work.
        candidate = run.get("head_sha", "")
        age = datetime.now(UTC) - datetime.fromisoformat(run["run_started_at"])
        if age > MAX_AGE:
            note(f"newest verified run is {age.days}d old (limit {MAX_AGE.days}d)")
            return
        if not git_ok("cat-file", "-e", f"{candidate}^{{commit}}"):
            note(f"{candidate[:12]} is not in this checkout")
            continue
        if not git_ok("merge-base", "--is-ancestor", candidate, head):
            note(f"{candidate[:12]} is not an ancestor of {head[:12]}")
            continue
        if not verified_head(repository, run["id"], anchor_jobs):
            note(f"run {run['id']} at {candidate[:12]} skipped its work job")
            continue
        print(candidate)
        return
    note("no verified run on this branch — keeping today's base")


if __name__ == "__main__":
    main()
