#!/usr/bin/env python3
"""Find the workflow runs that failed before any job started.

A workflow file that GitHub cannot load never starts a job. The run is `completed`
with zero jobs, so it reports to nobody. A `workflow_run` notifier has no job to
name, and an `if: always()` reporter never runs. A required check stays "Expected —
Waiting". A static lint cannot see it either, because PyYAML accepts YAML that the
Actions loader refuses. So this tool reads run HISTORY, and it is in no tier::

    startup-failure-scan --repo owner/name
    startup-failure-scan --repo owner/name --window-days 14 --format markdown

Run it from a weekly health job. It reads the whole window for every workflow. The
Actions API stops at 1000 items per listing, and the report names each workflow
that passed that limit. The report names the REF of each run, because a workflow
file loads per ref.

The listing asks for `status=completed` and classifies the conclusion here. A run
that failed to load has `conclusion: startup_failure`, which a `status=failure`
filter never returns. `cancelled` and `skipped` runs are not failures here, because
both hold zero jobs in normal operation.
"""

import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

API_ROOT = "https://api.github.com"
# The GitHub REST maximum for `per_page`.
PAGE_SIZE = 100
# Where the Actions listings stop paginating. The report names each workflow that
# the scan could not finish.
MAX_ITEMS = 1000

# The run conclusions that mean "this run failed". `cancelled` and `skipped` hold
# zero jobs in normal operation, so they are not here.
FAILING_CONCLUSIONS = frozenset(
    {"failure", "startup_failure", "timed_out", "action_required", "stale"}
)

# A run that the loader refused. It holds zero jobs, so it needs no jobs listing.
STARTUP_FAILURE = "startup_failure"

# A workflow whose file is gone. Nobody can repair it, so the scan skips it.
DELETED_STATE = "deleted_workflow_file"


def github_request(url: str, token: str) -> dict:
    """One authenticated GitHub REST GET; returns the parsed JSON body.

    Errors propagate, because an empty table after a 403 reads as a healthy repo.
    """
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    with urllib.request.urlopen(req) as resp:  # noqa: S310 (fixed api.github.com host)
        return json.loads(resp.read().decode())


def _api_url(path: str, **params: object) -> str:
    """An api.github.com URL with PARAMS encoded onto PATH."""
    query = urllib.parse.urlencode({key: str(val) for key, val in params.items()})
    return f"{API_ROOT}/{path}?{query}"


def paginate(
    path: str, key: str, token: str, **params: object
) -> tuple[list[dict], int]:
    """Every item under KEY in the listing at PATH, and the listing's own total.

    The read covers the whole listing, so the report covers the whole window. The
    item count and the total differ only past MAX_ITEMS, which the caller checks.
    """
    items: list[dict] = []
    total = 0
    page = 1
    while len(items) < MAX_ITEMS:
        payload = github_request(
            _api_url(path, per_page=PAGE_SIZE, page=page, **params), token
        )
        total = payload["total_count"]
        batch = payload[key]
        items.extend(batch)
        # The count stop saves a request when the listing fills its last page.
        # Each page reads the count again, so a new run moves the target.
        if len(batch) < PAGE_SIZE or len(items) >= total:
            break
        page += 1
    return items, total


def list_workflows(repo: str, token: str) -> list[dict]:
    """Every workflow the repo has, minus the ones whose file was deleted."""
    workflows, _ = paginate(f"repos/{repo}/actions/workflows", "workflows", token)
    return [w for w in workflows if w.get("state") != DELETED_STATE]


def list_completed_runs(
    repo: str, workflow_id: int, since_iso: str, token: str
) -> tuple[list[dict], int]:
    """Every completed run of one workflow since SINCE_ISO, and how many the
    window held."""
    return paginate(
        f"repos/{repo}/actions/workflows/{workflow_id}/runs",
        "workflow_runs",
        token,
        status="completed",
        created=f">={since_iso}",
    )


def job_count(repo: str, run_id: int, token: str) -> int:
    """How many jobs a run holds, read from the jobs listing's own total."""
    url = _api_url(f"repos/{repo}/actions/runs/{run_id}/jobs", per_page=1)
    return github_request(url, token)["total_count"]


def is_failed(run: dict) -> bool:
    """True when RUN finished in a conclusion that means it failed."""
    return run["conclusion"] in FAILING_CONCLUSIONS


def started_no_job(repo: str, run: dict, token: str) -> bool:
    """True when RUN holds no jobs at all.

    A `startup_failure` needs no API call. Any other failing conclusion needs one,
    because a `failure` with no jobs is the same invisible shape.
    """
    if run["conclusion"] == STARTUP_FAILURE:
        return True
    return job_count(repo, run["id"], token) == 0


def jobless_failures(repo: str, runs: list[dict], token: str) -> list[dict]:
    """The runs among RUNS that failed and started no job."""
    return [r for r in runs if is_failed(r) and started_no_job(repo, r, token)]


def run_ref(run: dict) -> str:
    """Where RUN ran, as a branch name or as a short commit SHA.

    A fork's branch is written `owner/fork:branch`, as GitHub writes it, because
    the bare name would point at the scanned repository. A tag run has a null
    `head_branch`, and a deleted fork has a null `head_repository`. Both get the SHA.
    """
    branch = run["head_branch"]
    head_repo = run["head_repository"]
    if not branch or not head_repo:
        return run["head_sha"][:7]
    if head_repo["full_name"] != run["repository"]["full_name"]:
        return f"{head_repo['full_name']}:{branch}"
    return branch


@dataclass(frozen=True)
class StartupFailure:
    """One workflow's jobless failed runs, and whether the scan read them all."""

    name: str
    path: str
    runs: list[dict]
    scanned: int
    total: int

    @property
    def truncated(self) -> bool:
        """True when this workflow ran past the API's pagination ceiling, so the
        scan could not read the whole window for it."""
        return self.total > self.scanned

    @property
    def newest_run(self) -> dict:
        """The most recent jobless failed run. A StartupFailure is built only from
        a non-empty run list, so there is always one."""
        return max(self.runs, key=lambda run: run["created_at"])

    @property
    def newest(self) -> str:
        """When the most recent jobless failure started."""
        return self.newest_run["created_at"]

    @property
    def refs(self) -> list[str]:
        """The distinct refs these runs used, sorted.

        A workflow file loads per ref. Without this the reader opens the file on
        the default branch. It loads there, so the reader learns nothing.
        """
        return sorted({run_ref(run) for run in self.runs})


def scan(repo: str, since_iso: str, token: str) -> list[StartupFailure]:
    """Every workflow in REPO with at least one jobless failed run since SINCE_ISO."""
    findings = []
    for workflow in list_workflows(repo, token):
        runs, total = list_completed_runs(repo, workflow["id"], since_iso, token)
        jobless = jobless_failures(repo, runs, token)
        if jobless:
            findings.append(
                StartupFailure(
                    name=workflow["name"] or workflow["path"],
                    path=workflow["path"],
                    runs=jobless,
                    scanned=len(runs),
                    total=total,
                )
            )
    return findings


def _truncation_lines(findings: list[StartupFailure]) -> list[str]:
    """The note that says a count is a floor, or nothing when every run was read."""
    truncated = [f for f in findings if f.truncated]
    if not truncated:
        return []
    return [
        "",
        f"Counts are a floor. These workflows ran past the API limit of "
        f"{MAX_ITEMS} runs, so the scan could not read their whole window:",
        *(f"  {f.path}: read {f.scanned} of {f.total}" for f in truncated),
    ]


# The two characters that a Markdown table cell reads as syntax.
_CELL_SYNTAX = re.compile(r"[\\|]")
_BACKTICK_RUN = re.compile(r"`+")


def _cell(text: str) -> str:
    """TEXT as the contents of one Markdown table cell.

    A raw `|` adds a column, and a branch or a workflow `name:` can hold one. One
    pass escapes `|` and `\\`. With only `|` escaped, `\\|` becomes `\\\\|`, which
    GFM reads as a backslash and then a live column separator.
    """
    return _CELL_SYNTAX.sub(lambda match: "\\" + match.group(), text)


def _code_cell(text: str) -> str:
    """TEXT as a code span inside one Markdown table cell.

    A branch can hold a backtick, so the fence is one backtick longer than the
    longest run inside. GFM strips a `\\|` before it reads the span, so only `|`
    is escaped. A backslash is literal in a code span.
    """
    body = text.replace("|", "\\|")
    longest = max((len(run) for run in _BACKTICK_RUN.findall(body)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if not body or body.startswith("`") or body.endswith("`") else ""
    return f"{fence}{pad}{body}{pad}{fence}"


def render(findings: list[StartupFailure], window_days: int, markdown: bool) -> str:
    """The report a human reads, as plain text or as a Markdown block."""
    heading = "### Workflows that failed to start"
    if not findings:
        clean = (
            f"No workflow failed before it started a job, in the last "
            f"{window_days} days."
        )
        return f"{heading}\n\n{clean}" if markdown else clean

    if markdown:
        lines = [
            heading,
            "",
            f"These runs completed with a failure and held zero jobs, in the last "
            f"{window_days} days. A run with no jobs reports to nobody: a "
            "`workflow_run` notifier has no job to name, and an `always()` "
            "reporter never runs. Open each file on the ref named beside it. "
            "Check that the file loads there.",
            "",
            "| Workflow | File | Ref | Jobless failed runs | Newest |",
            "| --- | --- | --- | --- | --- |",
            *(
                f"| {_cell(f.name)} | {_code_cell(f.path)} | "
                f"{', '.join(_code_cell(ref) for ref in f.refs)} | "
                f"{len(f.runs)} | [{f.newest}]({f.newest_run['html_url']}) |"
                for f in findings
            ),
        ]
    else:
        lines = [
            f"{len(findings)} workflow(s) failed before starting a job in the last "
            f"{window_days} days:",
            *(
                f"  {f.path} on {', '.join(f.refs)}: {len(f.runs)} jobless failed "
                f"run(s), newest {f.newest} {f.newest_run['html_url']}"
                for f in findings
            ),
        ]
    return "\n".join(lines + _truncation_lines(findings))


def window_start(days: int, now: float) -> str:
    """The ISO-8601 UTC timestamp DAYS before NOW, a Unix time, to the second."""
    start = datetime.datetime.fromtimestamp(
        now - days * 86400, tz=datetime.timezone.utc
    )
    return start.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find the workflow runs that failed before any job started."
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY"),
        help="owner/name; defaults to $GITHUB_REPOSITORY",
    )
    parser.add_argument(
        "--window-days", type=int, default=7, help="how far back to look (default 7)"
    )
    parser.add_argument(
        "--format",
        choices=("text", "markdown"),
        default="text",
        help="markdown emits a table for a tracking issue body",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="print the report and exit 0 even when the scan finds something",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.repo:
        raise SystemExit("--repo is required, or set GITHUB_REPOSITORY")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("a token is required in GH_TOKEN or GITHUB_TOKEN")
    if args.window_days < 1:
        raise SystemExit(f"--window-days must be at least 1, got {args.window_days}")

    findings = scan(args.repo, window_start(args.window_days, time.time()), token)
    print(render(findings, args.window_days, args.format == "markdown"))
    return 0 if args.report_only or not findings else 1


if __name__ == "__main__":
    sys.exit(main())
