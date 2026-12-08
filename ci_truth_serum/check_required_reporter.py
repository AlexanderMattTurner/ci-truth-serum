#!/usr/bin/env python3
"""Force every always() reporter on a gated workflow to declare whether it is a
required status check.

Branch protection and the workflow drift apart, so a new green reporter can gate
nothing. The sync reads these markers to build the required set. The check
enforces five rules:

1. On a pull_request(_target) workflow, each `if: always()` reporter and each
   fail-closed twin carries a marker on its key line or in its body. The marker
   is `# required-check: true` or `# required-check: false  # <reason>`. With a
   twin only, each gated WORK job needs it too. Opt out with
   `# not-required-check` on the trigger line.
2. A `uses:` job never carries `true`. GitHub names its check run
   `<caller job> / <called job>`, so the required context never reports.
3. A marked matrix job that can skip needs an `if: always()` sibling with the
   same `name:` and matrix. Its contexts would otherwise stay "Expected" forever.
   Opt out with `# matrix-context-ok: <reason>` on the job's key or child line.
4. A marked `name:` holds no `${{ }}` but `${{ matrix.* }}`, and no matrix value
   is an expression. The sync registers such text verbatim, and no run reports it.
5. A marked `name:` references no matrix key that the matrix never defines.

Rules 2 to 5 apply on every trigger, with no opt-out but the one in rule 3.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated,
    _classification_text,
    _job_blocks,
    _marked_jobs,
    declared_events,
    decide_gate_names,
    gated_work_jobs,
    has_fail_closed_twin,
    is_always_reporter,
    is_fail_closed_twin,
    expand_name,
    job_needs,
    matrix_value_equal,
    unwrap_expression,
    MATRIX_REF,
    workflow_files as _workflow_files,
    yaml_comment_view,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position
from check_required_event_closure import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ExpressionError,
    _Parser,
    event_env,
    truth_of,
)

OPT_OUT = "not-required-check"
MARKER = "required-check"
ALLOW = "matrix-context-ok"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
PR_TRIGGERS = ("pull_request", "pull_request_target")

# `# required-check: true|false` in a job block. A `false` carries `# <reason>` in `rest`.
_CLASSIFY = re.compile(rf"#\s*{MARKER}\s*:\s*(true|false)\b(?P<rest>.*)")
# A non-empty trailing comment justifying an advisory classification.
_REASON = re.compile(r"#\s*\S")


def _locate_trigger(text: str, trigger: str) -> tuple[int, bool]:
    """Return (1-based line number, opted-out) for the first occurrence of trigger."""
    pairs = zip(text.splitlines(), yaml_comment_view(text))
    for num, (line, said) in enumerate(pairs, 1):
        if re.match(rf"^\s*{trigger}\s*:", line):
            # SAID is that line's comment, so a `#` in a quoted scalar opts nobody out.
            return num, annotated(said, OPT_OUT, require_reason=False)
    return 1, False


def _trigger_names(triggers: object) -> set[str]:
    """The trigger names an `on:` value declares, as a scalar, a list or a mapping."""
    if isinstance(triggers, str):
        return {triggers}
    if isinstance(triggers, list):
        return {t for t in triggers if isinstance(t, str)}
    if isinstance(triggers, dict):
        return {k for k in triggers if isinstance(k, str)}
    return set()


def _reporter_names(jobs: dict) -> list[str]:
    """Names of the always() reporters and the fail-closed twins."""
    return [
        name
        for name, cfg in jobs.items()
        if isinstance(cfg, dict)
        and (
            is_always_reporter(cfg.get("if", ""))
            or is_fail_closed_twin(cfg.get("if", ""))
        )
    ]


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """Return (line, message) for every violation of the five rules. A file that
    PyYAML cannot parse is a finding at line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify "
                "required-check reporter classification — fix the syntax (or run "
                "actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict):
        return []

    jobs = doc.get("jobs", {})
    if not isinstance(jobs, dict):
        return []

    blocks = _job_blocks(text)
    violations: list[tuple[int, str]] = []

    marked = _marked_jobs(blocks, jobs)

    # Rule 3.
    events = declared_events(doc)
    for name, template in _unreportable_matrix_jobs(jobs, marked, blocks, events):
        line, _block = blocks.get(name, (1, ""))
        violations.append((line, _skippable_matrix_job(str(name), template)))

    # The sync reads the marker from every job on any trigger, so rules 2-5 ignore
    # the trigger and the not-required-check opt-out.
    for name in marked:
        cfg = jobs[name]
        line, _block = blocks.get(name, (1, ""))
        if "uses" in cfg:
            # Rule 2 owns a uses: job, whose name: never reaches its check run.
            violations.append((line, _uses_job_required(name)))
            continue

        # Rule 4. The template probe catches a non-matrix `${{ }}`, and the
        # expanded probe catches a matrix VALUE that is an expression.
        template = _name_template(str(name), cfg)
        stuck = [c for c in expand_name(template, _job_matrix(cfg)) if "${{" in c]
        if stuck or "${{" in MATRIX_REF.sub("", template):
            offending = stuck[0] if stuck else template
            violations.append((line, _unexpandable_name(str(name), offending)))

        # Rule 5: an undefined axis expands to ZERO contexts.
        missing = _missing_axes(cfg, template)
        if missing:
            violations.append((line, _no_axis_for_ref(str(name), template, missing)))

    # PyYAML parses the bareword key `on:` as the boolean True (YAML 1.1).
    triggers = doc.get("on", doc.get(True))
    names = _trigger_names(triggers)

    pr_line: int | None = None
    opted_out = False
    for trigger in PR_TRIGGERS:
        if trigger in names:
            line, out = _locate_trigger(text, trigger)
            if pr_line is None:
                pr_line = line
            if out:
                opted_out = True
    if pr_line is None or opted_out:
        return violations

    for name in _reporter_names(jobs):
        line, block = blocks.get(name, (pr_line, ""))
        defect = _classification_defect(block)
        if defect == "unclassified":
            violations.append((line, _unclassified(name)))
        elif defect == "no-reason":
            violations.append((line, _no_reason(name)))

    # A healthy run skips the twin, so the WORK jobs report. Only a marked
    # always() reporter aggregates them, so an advisory cleanup job exempts nothing.
    gate_names = decide_gate_names(jobs)
    aggregate = [
        name
        for name, cfg in jobs.items()
        if name in marked
        and isinstance(cfg, dict)
        and is_always_reporter(cfg.get("if", ""))
    ]
    if gate_names and not aggregate and has_fail_closed_twin(jobs):
        for name in gated_work_jobs(jobs, gate_names):
            line, block = blocks.get(name, (pr_line, ""))
            defect = _classification_defect(block)
            if defect == "unclassified":
                violations.append((line, _unclassified_work(name)))
            elif defect == "no-reason":
                violations.append((line, _no_reason(name)))
    return violations


def _name_template(name: str, cfg: dict) -> str:
    """The job's `name:`, or its key when it declares none, before matrix
    substitution. `required_check_contexts` uses the same fallback."""
    return str(cfg.get("name", name))


def _never_closes(condition: str, events: frozenset[str]) -> bool:
    """True when CONDITION is provably true on every event the workflow declares.

    It uses `check_required_event_closure`'s three-valued evaluator. Anything
    that evaluator cannot prove, such as a `github.repository` guard, can skip.
    """
    if not events:
        return False
    try:
        tree = _Parser(condition).parse()
    except ExpressionError:
        # An expression this parser does not recognize proves nothing.
        return False
    return all(truth_of(tree, event_env(event)) is True for event in events)


def _skippable_jobs(jobs: dict, events: frozenset[str]) -> set[str]:
    """Every job GitHub can leave unrun on a run of this workflow.

    A job skips when its own `if:` closes, or when a job it `needs:` skipped.
    `if: always()` closes both ways. A FAILED dependency is not counted, because
    that run is red. A fixpoint survives a `needs:` cycle.
    """
    configs = {str(name): cfg for name, cfg in jobs.items() if isinstance(cfg, dict)}
    always = {
        name for name, cfg in configs.items() if is_always_reporter(cfg.get("if", ""))
    }
    # YAML reads a bare `if: true` as the boolean, which stringifies as "True".
    conditions = {
        name: unwrap_expression(cfg.get("if", "")) for name, cfg in configs.items()
    }
    skippable = {
        name
        for name, condition in conditions.items()
        if name not in always
        and condition.lower() not in ("", "true")
        and not _never_closes(condition, events)
    }
    growing = True
    while growing:
        inherited = {
            name
            for name, cfg in configs.items()
            if name not in always and any(dep in skippable for dep in job_needs(cfg))
        }
        growing = not inherited <= skippable
        skippable |= inherited
    return skippable


def _job_matrix(cfg: dict) -> dict:
    """A job's `strategy.matrix`, or an empty one when it declares none."""
    strategy = cfg.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    return matrix if isinstance(matrix, dict) else {}


def _covering_sibling(jobs: dict, cfg: dict, template: str) -> bool:
    """True when another job posts TEMPLATE's contexts on every run.

    The sibling runs on `if: always()`, has the same `name:` template, and has an
    equal matrix or expands to every name of CFG's. A `uses:` job never qualifies.
    """
    wanted = set(expand_name(template, _job_matrix(cfg)))
    for name, sibling in jobs.items():
        if not isinstance(sibling, dict) or "uses" in sibling:
            continue
        if not is_always_reporter(sibling.get("if", "")):
            continue
        if _name_template(str(name), sibling) != template:
            continue
        matrix = _job_matrix(sibling)
        if matrix_value_equal(matrix, _job_matrix(cfg)):
            return True
        if wanted and wanted <= set(expand_name(template, matrix)):
            return True
    return False


def _unreportable_matrix_jobs(
    jobs: dict, marked: list[str], blocks: dict, events: frozenset[str]
) -> list[tuple[str, str]]:
    """(job key, name template) for every required matrix job that can skip and
    has no always() reporter posting its contexts."""
    skippable = _skippable_jobs(jobs, events)
    found = []
    for name in marked:
        cfg = jobs[name]
        template = _name_template(str(name), cfg)
        if not MATRIX_REF.search(template) or str(name) not in skippable:
            continue
        if _allowed(blocks.get(name, (0, ""))[1]) or _covering_sibling(
            jobs, cfg, template
        ):
            continue
        found.append((name, template))
    return found


def _allowed(block: str) -> bool:
    """True when the job's key line or a direct-child line carries
    `# matrix-context-ok: <reason>`."""
    return any(
        annotated(line, ALLOW) for line in _classification_text(block).split("\n")
    )


def _classification_defect(block: str) -> str | None:
    """'unclassified', 'no-reason', or None for a job block's marker comment."""
    match = _CLASSIFY.search(_classification_text(block))
    if match is None:
        return "unclassified"
    if match.group(1) == "false" and not _REASON.search(match.group("rest")):
        return "no-reason"
    return None


def _unclassified(name: str) -> str:
    return (
        f"reporter job '{name}' (always() reporter or fail-closed twin) is "
        "unclassified — a green reporter that "
        "nothing ties to branch protection silently escapes the required-check "
        f"set. Add '# {MARKER}: true' if it must be a required status check, or "
        f"'# {MARKER}: false  # <reason>' if it is deliberately advisory. Opt the "
        f"whole workflow out with '# {OPT_OUT}' on its pull_request: trigger."
    )


def _unclassified_work(name: str) -> str:
    return (
        f"gated work job '{name}' is unclassified, and this workflow fails closed "
        "through a twin rather than an always() reporter. The twin is SKIPPED on "
        "every healthy run, so the check run branch protection reads there is this "
        f"job's own. Add '# {MARKER}: true' if it must be a required status check, "
        f"or '# {MARKER}: false  # <reason>' if it is deliberately advisory."
    )


def _no_reason(name: str) -> str:
    return (
        f"job '{name}' is marked '# {MARKER}: false' but gives "
        "no reason — append '# <reason>' explaining why it is deliberately not a "
        "required check."
    )


def _uses_job_required(name: str) -> str:
    return (
        f"job '{name}' calls a reusable workflow (`uses:`) and is marked "
        f"'# {MARKER}: true' — GitHub reports that job's check run as "
        "'<caller job name> / <called job name>', never the job's own name:, so "
        "the ruleset would require a context nothing reports and every PR would "
        "hang. Move the marker to a thin caller-local reporter job that `needs:` "
        f"'{name}' instead."
    )


def _missing_axes(cfg: dict, template: str) -> set[str]:
    """The matrix keys TEMPLATE references that CFG's matrix can never bind.

    An axis of any value shape and an `include` key are defined. A dynamic
    `include:` or a whole-matrix expression can bind any key.
    """
    refs = set(MATRIX_REF.findall(template))
    if not refs:
        return set()
    strategy = cfg.get("strategy")
    raw = strategy.get("matrix") if isinstance(strategy, dict) else None
    if isinstance(raw, dict):
        include = raw.get("include") or []
        if not isinstance(include, list):
            return set()
        defined = {k for k in raw if k not in ("include", "exclude")}
        for inc in include:
            if isinstance(inc, dict):
                defined |= set(inc)
        return refs - defined
    return refs if raw is None else set()


def _unexpandable_name(name: str, offending: str) -> str:
    return (
        f"job '{name}' is marked '# {MARKER}: true' but registers the check "
        f"context '{offending}', which still holds a "
        "${{ }} expression. sync-required-checks substitutes only "
        "${{ matrix.* }}, with the matrix values as written in the workflow, "
        "so every other expression stays in the registered text. GitHub "
        "evaluates every expression before it posts a check run, so no run — "
        "green or skipped — ever reports that context, and the branch blocks "
        "with nothing red to read. Use a static name and static matrix values "
        "(matrix references are fine), or move the marker to a static-named "
        f"always() reporter that needs: '{name}'."
    )


def _no_axis_for_ref(name: str, template: str, missing: set[str]) -> str:
    keys = ", ".join(sorted(missing))
    return (
        f"job '{name}' is marked '# {MARKER}: true' but its name '{template}' "
        f"references matrix key(s) [{keys}] that the job's strategy.matrix "
        "never defines. The sync can expand no context from that name, so it "
        "requires NOTHING for this job — the marker silently stops gating "
        "merges instead of blocking them. Fix the reference or add the axis; "
        "a dynamic axis (a "
        "${{ fromJSON(...) }} value) counts as defined."
    )


def _skippable_matrix_job(name: str, template: str) -> str:
    return (
        f"job '{name}' is marked '# {MARKER}: true' and its name '{template}' "
        "carries a ${{ matrix.* }} reference, but the job can skip — through its "
        "own if:, or through a job it needs:. The ruleset requires one context "
        "per matrix combination. A skipped job posts none of them, so each "
        "context stays 'Expected — Waiting for status to be reported' and the "
        "branch blocks with nothing red to read. Make the job unconditional and "
        "gate its steps instead. Or add a sibling job with 'if: always()', the "
        f"same name '{template}' and the same matrix, which posts those contexts "
        f"on every run. If the condition never closes on the protected branch, "
        f"add '# {ALLOW}: <reason>' to the job instead."
    )


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    total = 0
    for path in workflow_files():
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        print(
            "An unclassified always() reporter silently escapes the "
            "required-status-check set."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
