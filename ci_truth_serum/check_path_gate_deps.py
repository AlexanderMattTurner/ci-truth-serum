#!/usr/bin/env python3
"""Verify a decide-gated job's path filters cover every file the job depends on.

A gated job runs behind a `decide` job (a call to `decide-reusable.yaml`) and
`if: needs.decide.outputs.run == 'true'`. When the filter omits a file the job
depends on, a PR that changes only that file skips the job. The `always()`
reporter then goes green, so the gate fails open when the dependency changed.

The decide call takes `filters:` (dorny/paths-filter globs), `paths-regex:` (an
ERE for `grep -qE`), or `derive-paths-regex: true`. The filters of the gate's
decide jobs must cover these dependencies:

  * each LOCAL composite action that a step `uses: ./<dir>`, as the whole dir;
  * each `.github/scripts/…` path that a `run:` body names, and one more hop
    through a named `.sh`/`.bash` script;
  * each path in a `# gate-deps: <path> [<path>…]` comment in the gated job's
    block or its decide job's block. The comment must be a real YAML comment.

A dependency is covered when every git-tracked file under it matches a filter.
Opt out of one with `# path-gate-ok: <dep> <reason>` in the gated job's block.
The check ignores the passed file list. The hook is `always_run`, because a new
file under a dependency can break coverage with no workflow change.
"""

import re
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LineLoader as _LineLoader,
    _job_blocks,
    workflow_files,
    yaml_comment_view,
    yaml_script_view,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

DECIDE_WORKFLOW = "decide-reusable.yaml"
OPT_OUT = "path-gate-ok"

# `# gate-deps: <path> [<path>…]` — human-declared dependencies inside a job block.
_GATE_DEPS = re.compile(r"#\s*gate-deps:\s*(?P<paths>\S.*?)\s*$", re.MULTILINE)
# `# path-gate-ok: <dep> <reason>` — per-dependency suppression; reason mandatory.
_PATH_GATE_OK = re.compile(
    rf"#\s*{OPT_OUT}:\s*(?P<dep>\S+)[ \t]*(?P<reason>[^\n]*)", re.MULTILINE
)
# A `.github/scripts/…` path wherever it appears in a run body or shell script.
_SCRIPT_REF = re.compile(r"\.github/scripts/[A-Za-z0-9._/-]+")
# `needs.<decide-job>.outputs.run` inside a gated job's `if:`.
_GATE_REF = re.compile(r"needs\.(?P<job>[\w-]+)\.outputs\.run")


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile one dorny/paths-filter glob into an anchored full-path regex.

    This follows micromatch: `**/` matches zero or more whole segments, `*`/`?`
    stay within one segment, `[!…]` negates, and dotfiles match.
    """
    out = ["^"]
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
                out.append("(?:.*/)?")
                i += 3
            elif pattern.startswith("**", i):
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            end = pattern.find("]", i + 2)  # skip a leading ] / ! inside the class
            if end == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                body = pattern[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = end + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def filter_patterns(filters_value: object) -> list[str]:
    """Every glob string in a decide job's `filters:` spec, across all groups.

    The gate opens when ANY group matches, so coverage is the union of the
    groups. A change-type entry (`- added|modified: 'x'`) gives its patterns.
    """
    spec = safe_load(filters_value) if isinstance(filters_value, str) else None
    if not isinstance(spec, dict):
        return []
    patterns: list[str] = []
    for group in spec.values():
        for item in group if isinstance(group, list) else []:
            if isinstance(item, str):
                patterns.append(item)
            elif isinstance(item, dict):
                for value in item.values():
                    if isinstance(value, str):
                        patterns.append(value)
                    elif isinstance(value, list):
                        patterns += [v for v in value if isinstance(v, str)]
    return patterns


def _derives_paths_regex(with_: dict) -> bool:
    """True when a decide call asks the decide job to derive its paths-regex.

    The boolean `true` and the string `'true'` count. Every other value, such as
    `1` or a `${{ }}` expression, reads the committed seed.
    """
    value = with_.get("derive-paths-regex")
    return value is True or value in ("true", "True")


def is_decide_job(job: object) -> bool:
    """True for a job that calls decide-reusable.yaml with a `filters:`,
    `paths-regex:` or `derive-paths-regex:` input."""
    if not isinstance(job, dict):
        return False
    uses = str(job.get("uses", "")).partition("@")[0]
    with_ = job.get("with")
    return (
        uses.endswith(DECIDE_WORKFLOW)
        and isinstance(with_, dict)
        and (
            isinstance(with_.get("filters"), str)
            or isinstance(with_.get("paths-regex"), str)
            or _derives_paths_regex(with_)
        )
    )


def decide_matchers(
    with_: dict, *, exempt_derived: bool = True
) -> list[re.Pattern[str]]:
    """The file matchers for one decide job, as the union of its declared shapes.

    A `paths-regex:` compiles per LINE, because `grep -qE` reads a newline as
    an alternation. An empty value, or `derive-paths-regex: true`, matches every
    path. The run-time derivation cannot reach a `# gate-deps:` path, so
    `analyze` passes EXEMPT_DERIVED false for it.
    """
    if exempt_derived and _derives_paths_regex(with_):
        return [re.compile("")]
    matchers = [glob_to_regex(p) for p in filter_patterns(with_.get("filters"))]
    regex = with_.get("paths-regex")
    if isinstance(regex, str):
        lines = [line for line in regex.strip().split("\n") if line.strip()]
        matchers += [re.compile(line) for line in lines] or [re.compile("")]
    return matchers


def gate_refs(job: dict, decide_ids: set[str]) -> set[str]:
    """The decide jobs a job is gated on: named in `needs:` AND referenced as
    `needs.<id>.outputs.run` in its `if:`."""
    needs = job.get("needs")
    needed = {needs} if isinstance(needs, str) else set(needs or [])
    referenced = set(_GATE_REF.findall(str(job.get("if", ""))))
    return needed & referenced & decide_ids


def _normalize(dep: str) -> str:
    return dep.removeprefix("./").rstrip("/")


def _run_scripts(run: object) -> list[str]:
    # A sentence-ending comment leaves a trailing `.`, and no real path ends in one.
    return (
        [s.rstrip(".") for s in _SCRIPT_REF.findall(run)]
        if isinstance(run, str)
        else []
    )


def job_dependencies(job: dict, read_repo_file) -> tuple[list[str], list[str]]:
    """(dependency paths, missing local composite dirs) from a gated job's steps.

    READ_REPO_FILE(rel) returns a repo-relative file's text, or None when absent.
    """
    deps: dict[str, None] = {}
    missing: list[str] = []
    steps = job.get("steps")
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        uses = str(step.get("uses", "")).strip()
        if uses.startswith("./"):
            dep = _normalize(uses)
            # A local composite must carry an action.yml/action.yaml on disk.
            if any(read_repo_file(f"{dep}/{f}") for f in ("action.yml", "action.yaml")):
                deps.setdefault(dep)
            else:
                missing.append(dep)
        for script in _run_scripts(step.get("run")):
            deps.setdefault(script)
            if not script.endswith((".sh", ".bash")):
                continue
            content = read_repo_file(script)
            for nested in _run_scripts(content or ""):
                deps.setdefault(nested)
    return list(deps), missing


def _suppression_markers(block: str) -> str:
    """BLOCK with every byte blanked that cannot carry a `# path-gate-ok:`.

    A real YAML comment and a `run:` value survive. `name: "# path-gate-ok: x"`
    marks nothing.
    """
    return "\n".join(yaml_script_view(block))


def _declaration_markers(block: str) -> str:
    """BLOCK with every byte blanked that cannot carry a `# gate-deps:`.

    Only a real YAML comment survives. A `# gate-deps:` ADDS a path, so a line
    that a step prints (`echo "# gate-deps: src/"`) would turn a gap into a
    false green.
    """
    return "\n".join(yaml_comment_view(block))


def declared_deps(*blocks: str) -> list[str]:
    """Paths declared via `# gate-deps:` comments across the given job blocks."""
    deps: dict[str, None] = {}
    for block in blocks:
        for match in _GATE_DEPS.finditer(_declaration_markers(block)):
            for path in match.group("paths").split():
                deps.setdefault(_normalize(path))
    return list(deps)


def suppressions(block: str) -> tuple[dict[str, str], list[str]]:
    """(dep → reason, deps suppressed without a reason) from `# path-gate-ok:`
    comments in a gated job's block."""
    with_reason: dict[str, str] = {}
    reasonless: list[str] = []
    for match in _PATH_GATE_OK.finditer(_suppression_markers(block)):
        dep = _normalize(match.group("dep"))
        reason = match.group("reason").strip()
        if reason:
            with_reason[dep] = reason
        else:
            reasonless.append(dep)
    return with_reason, reasonless


def tracked_files(dep: str) -> list[str]:
    """The git-tracked files under DEP, or DEP itself when git tracks nothing
    there. The filters must still cover an untracked path that a job names."""
    proc = subprocess.run(
        ["git", "ls-files", "--", dep],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    files = [line for line in proc.stdout.splitlines() if line]
    return files or [dep]


def uncovered_files(dep: str, patterns: list[re.Pattern[str]]) -> list[str]:
    """The tracked files under DEP that NO filter glob matches."""
    return [f for f in tracked_files(dep) if not any(pat.search(f) for pat in patterns)]


def _suggestion(dep: str) -> str:
    return f"'{dep}/**'" if (REPO_ROOT / dep).is_dir() else f"'{dep}'"


def analyze(doc: object, text: str, read_repo_file) -> list[tuple[int | None, str]]:
    """Every fail-open gate violation in a parsed workflow, as (line, message)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return []
    jobs = doc["jobs"]
    decide_jobs = {jid: job for jid, job in jobs.items() if is_decide_job(job)}
    if not decide_jobs:
        return []
    blocks = _job_blocks(text)
    compiled = {jid: decide_matchers(job["with"]) for jid, job in decide_jobs.items()}
    seeds = {
        jid: decide_matchers(job["with"], exempt_derived=False)
        for jid, job in decide_jobs.items()
    }

    found: list[tuple[int | None, str]] = []
    for job_id, job in jobs.items():
        if not isinstance(job, dict) or job_id in decide_jobs:
            continue
        gates = gate_refs(job, set(decide_jobs))
        if not gates:
            continue
        line = job.get("__line__")
        # The job skips only when EVERY referenced gate is closed.
        patterns = [pat for gate in gates for pat in compiled[gate]]
        seed_patterns = [pat for gate in gates for pat in seeds[gate]]
        gate_names = "/".join(sorted(gates))
        block = blocks.get(job_id, (0, ""))[1]
        deps, missing = job_dependencies(job, read_repo_file)
        for absent in missing:
            found.append(
                (
                    line,
                    f"job {job_id}: references missing local action `./{absent}` — "
                    "the directory does not exist on disk, so the job cannot run.",
                )
            )
        decide_blocks = [blocks.get(g, (0, ""))[1] for g in gates]
        suppressed, reasonless = suppressions(block)
        for dep in reasonless:
            found.append(
                (
                    line,
                    f"job {job_id}: `# {OPT_OUT}: {dep}` has no reason — a "
                    "suppression must say why the dependency is safe to leave "
                    f"out of the gate (`# {OPT_OUT}: {dep} <reason>`).",
                )
            )
        # The run-time derivation cannot reach a declared path, so the seed must match it.
        discovered = dict.fromkeys(deps)
        checks = [(dep, patterns) for dep in discovered]
        checks += [
            (dep, seed_patterns)
            for dep in declared_deps(block, *decide_blocks)
            if dep not in discovered
        ]
        for dep, dep_patterns in checks:
            if dep in suppressed:
                continue
            unmatched = uncovered_files(dep, dep_patterns)
            if not unmatched:
                continue
            found.append(
                (
                    line,
                    f"job {job_id} (gated by {gate_names}) depends on `{dep}` but "
                    f"the decide filters do not match e.g. `{unmatched[0]}` — a PR "
                    "changing only that file skips this job and the reporter goes "
                    f"green (fail-open). Add {_suggestion(dep)} to the decide "
                    f"job's filters, or suppress with `# {OPT_OUT}: {dep} <reason>`.",
                )
            )
    return found


def _read_repo_file(rel: str) -> str | None:
    """Text of a repo-relative file under REPO_ROOT, or None when it is absent."""
    try:
        return (REPO_ROOT / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """(line, message) for every violation in PATH. A file that PyYAML cannot
    parse is a finding at line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = yaml.load(text, Loader=_LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify path-gate "
                "coverage — fix the syntax (or run actionlint) and re-check.",
            )
        ]
    return analyze(doc, text, _read_repo_file)


def main() -> int:
    total = 0
    # Workflows only: composite actions have no jobs, so no decide gates.
    for path in workflow_files(WORKFLOWS_DIR):
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} path-gate violation(s) found.")
        print(
            "A decide filter that omits a gated job's dependency fails open: a PR "
            "changing only that file skips the job and the reporter goes green."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
