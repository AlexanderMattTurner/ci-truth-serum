#!/usr/bin/env python3
"""RFC observability reporter: the CI failure rate of each required check, by job name.

Maintainers need to know WHICH checks fail most often, and so cost the most re-runs.
This reporter samples recent completed workflow-run jobs on `main` (the last 5000 runs,
or $CI_FAILURE_RATES_MAX_RUNS). It writes a Markdown table of each job NAME's failure
rate, sorted by failure count, to the run's job summary.

Many workflows run for each push, so 5000 runs span only about 100 pushes. The per-run
job fetches run concurrently. Two rate limits bound the sweep:
  - the PRIMARY hourly budget: GITHUB_TOKEN gets about 1000 calls an hour, so the
    workflow lowers its window, and a full sweep needs a PAT;
  - the SECONDARY abuse limit on bursty concurrency, so the pool is small and backs off.

Counting rule:
  - the denominator ("runs") counts only the COUNTED conclusions, which are verdicts;
  - the numerator ("failures") counts the FAILED subset;
  - `cancelled` and `skipped` count in neither. A cancelled job is almost always a newer
    push that superseded it, and a skipped job is a decide-gate no-op.

`build_report` is PURE: it turns job records into Markdown, so tests need no network.
`main()` fetches, and fails loud on a missing token only when it fetches.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

# A `url -> parsed-JSON` fetcher; injected so tests drive fetch logic without I/O.
Getter = Callable[[str], dict]

# Conclusions that count toward the denominator (the job produced a verdict).
COUNTED = frozenset(
    {"success", "failure", "timed_out", "action_required", "startup_failure"}
)
# Conclusions that count as a failure (subset of COUNTED).
FAILED = frozenset({"failure", "timed_out", "action_required", "startup_failure"})

API_ROOT = "https://api.github.com"
# GitHub caps `per_page` at 100 for the runs and the jobs endpoints. So a wider window
# pages the listing and makes one jobs call per run, on a small thread pool.
PER_PAGE = 100
# GitHub's secondary (abuse) rate limit penalizes bursty CONCURRENT requests from one user,
# well before the primary hourly budget runs out. A tiny pool plus backoff on its 403s
# (_get_json_retry) finishes a long sweep without a multi-minute penalty.
JOB_FETCH_WORKERS = 2
# Longest a single call will wait out a Retry-After / rate-reset before giving up.
MAX_BACKOFF_SECONDS = 120
# The runs listing is ALSO capped at 1000 results per query, whatever total_count says.
# _run_ids slides a `created:<=` upper bound to sample deeper history, and dedupes by id.
API_MAX_PAGE = 10
LISTING_CAP = API_MAX_PAGE * PER_PAGE


def build_report(
    records: list[dict],
    *,
    repo: str = "",
    window_desc: str = "",
) -> str:
    """Aggregate job records into a Markdown failure-rate report (pure)."""
    runs: Counter = Counter()
    failures: Counter = Counter()
    for rec in records:
        conclusion = rec.get("conclusion")
        if conclusion not in COUNTED:
            continue
        name = rec.get("name", "")
        runs[name] += 1
        # allow-conclusion-subset: these records are JOBS, not runs. A job never carries
        # `startup_failure`, and `action_required` is a wait for a human, not a verdict.
        if conclusion in FAILED:
            failures[name] += 1

    parts = ["# CI failure-rate report (RFC)"]
    context = window_desc
    if repo:
        context = f"{context} — `{repo}`" if context else f"`{repo}`"
    if context:
        parts.append(f"_{context}_")

    if not runs:
        parts.append("No counted job runs in the sampled window.")
        return "\n\n".join(parts) + "\n"

    # Sort by failure count desc, then failure rate desc, then name asc — a total,
    # deterministic order so the output is stable and exact-equality testable.
    def rate(name: str) -> float:
        return failures[name] / runs[name]

    order = sorted(runs, key=lambda n: (-failures[n], -rate(n), n))

    table = [
        "| Check | Runs | Failures | Failure rate |",
        "| :-- | --: | --: | --: |",
    ]
    for name in order:
        pct = 100.0 * failures[name] / runs[name]
        table.append(f"| {name} | {runs[name]} | {failures[name]} | {pct:.1f}% |")
    parts.append("\n".join(table))
    return "\n\n".join(parts) + "\n"


def _get_json(url: str, token: str) -> dict:
    """GET a GitHub REST endpoint and parse the JSON body (proxy-aware urllib)."""
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "claude-automation-template-ci-failure-rates",
        },
    )
    with urllib.request.urlopen(request) as response:  # noqa: S310 (fixed api host)
        return json.loads(response.read().decode("utf-8"))


def _rate_limit_wait(err: urllib.error.HTTPError) -> float | None:
    """Seconds to wait out a 403/429 rate limit, or None.

    A SECONDARY limit carries a ``Retry-After`` header. A PRIMARY limit shows
    ``X-RateLimit-Remaining: 0`` and an ``X-RateLimit-Reset`` epoch. A wait past
    MAX_BACKOFF_SECONDS gives None, and the caller fails loud."""
    if err.code not in (403, 429):
        return None
    retry_after = err.headers.get("Retry-After")
    if retry_after and retry_after.isdigit():
        wait = float(retry_after)
        return wait if wait <= MAX_BACKOFF_SECONDS else None
    if err.headers.get("X-RateLimit-Remaining") == "0":
        reset = err.headers.get("X-RateLimit-Reset")
        if reset and reset.isdigit():
            wait = int(reset) - time.time()
            return wait if 0 < wait <= MAX_BACKOFF_SECONDS else None
    return None


def _get_json_retry(url: str, token: str, *, attempts: int = 6) -> dict:
    """`_get_json` that backs off on transient (5xx, network) and rate-limit faults.

    A 5000-run sweep makes thousands of calls, so one blip must not sink the report.
    A rate limit waits for its Retry-After or a near reset, or else for plain exponential
    backoff, because a secondary limit often gives neither. Exhausted retries raise loud."""
    delay = 2.0
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            return _get_json(url, token)
        except urllib.error.HTTPError as err:
            wait = _rate_limit_wait(err)
            if err.code in (403, 429):
                if last:
                    reset = err.headers.get("X-RateLimit-Reset", "?")
                    raise SystemExit(
                        f"GitHub API rate limit unresolved after {attempts} tries "
                        f"(X-RateLimit-Reset={reset}). Lower CI_FAILURE_RATES_MAX_RUNS "
                        "or supply a higher-limit token."
                    ) from err
                time.sleep(wait if wait is not None else delay)
            elif err.code < 500 or last:
                raise
            else:
                time.sleep(delay)
        except urllib.error.URLError:
            if last:
                raise
            time.sleep(delay)
        delay *= 2
    raise SystemExit(f"unreachable: exhausted retries for {url}")  # pragma: no cover


def _run_ids(repo: str, get: Getter, *, max_runs: int) -> list[int]:
    """Up to MAX_RUNS most-recent completed-main run ids, past the 1000-run cap.

    Each window pages up to 1000 runs, then re-queries `created:<=<oldest-seen>` and
    dedupes the boundary run by id. A short window is the end of history. A window with
    no new id also stops, so same-timestamp runs cannot loop."""
    ids: list[int] = []
    seen: set[int] = set()
    before: str | None = None
    while len(ids) < max_runs:
        start = len(ids)
        oldest: str | None = None
        fetched = 0
        for page in range(1, API_MAX_PAGE + 1):
            url = (
                f"{API_ROOT}/repos/{repo}/actions/runs"
                f"?branch=main&status=completed&per_page={PER_PAGE}&page={page}"
            )
            if before is not None:
                url += f"&created={quote(f'<={before}', safe='')}"
            runs = get(url).get("workflow_runs", [])
            fetched += len(runs)
            for run in runs:
                if run["id"] not in seen:
                    seen.add(run["id"])
                    ids.append(run["id"])
                oldest = run["created_at"]
            if len(runs) < PER_PAGE or len(ids) >= max_runs:
                break
        # End of history (window under the cap), or no forward progress → done.
        if oldest is None or fetched < LISTING_CAP or len(ids) == start:
            break
        before = oldest
    return ids[:max_runs]


def fetch_job_records(
    repo: str, token: str, *, max_runs: int, get_json: Getter | None = None
) -> list[dict]:
    """Fetch job {name, conclusion} records from up to MAX_RUNS recent main runs.

    Pages the run listing, then fetches each run's jobs concurrently. GET_JSON is
    injectable (a ``url -> dict`` callable) so tests drive pagination and
    aggregation with a fake map and never touch the network.
    """
    fetch: Getter
    if get_json is not None:
        fetch = get_json
    else:
        if not token:
            raise SystemExit("GH_TOKEN is required to fetch CI data")

        def _default_fetch(url: str) -> dict:
            return _get_json_retry(url, token)

        fetch = _default_fetch

    ids = _run_ids(repo, fetch, max_runs=max_runs)

    def jobs_for(run_id: int) -> list[dict]:
        # The jobs endpoint caps per_page at 100, and a run here has 130+ jobs. So page until
        # total_count, or a short page. A getter with no total_count stops after one page.
        base = f"{API_ROOT}/repos/{repo}/actions/runs/{run_id}/jobs?per_page={PER_PAGE}"
        collected: list[dict] = []
        page = 1
        while True:
            body = fetch(f"{base}&page={page}")
            batch = body.get("jobs", [])
            collected.extend(batch)
            total = body.get("total_count", len(collected))
            if not batch or len(batch) < PER_PAGE or len(collected) >= total:
                break
            page += 1
        return [
            {"name": job.get("name", ""), "conclusion": job.get("conclusion")}
            for job in collected
        ]

    records: list[dict] = []
    with ThreadPoolExecutor(max_workers=JOB_FETCH_WORKERS) as pool:
        for run_records in pool.map(jobs_for, ids):
            records.extend(run_records)
    return records


def main() -> None:
    repo = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        raise SystemExit("repo slug required (argv[1] or $GITHUB_REPOSITORY)")
    max_runs = int(os.environ.get("CI_FAILURE_RATES_MAX_RUNS", "5000"))
    token = os.environ.get("GH_TOKEN", "")

    records = fetch_job_records(repo, token, max_runs=max_runs)
    window_desc = (
        f"last {len(records)} job runs sampled from up to {max_runs} main runs"
    )
    print(build_report(records, repo=repo, window_desc=window_desc))


if __name__ == "__main__":
    main()
