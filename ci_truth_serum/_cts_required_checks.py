"""Find the required checks that a workflow declares, and decide if each one always reports."""

import itertools
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import WORKFLOW_GLOBS  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _EXPR_SPAN,
    _job_blocks,
    has_trigger,
    resolved_shell,
    unwrap_expression,
)
from _cts_yaml_views import READABLE_SHELLS, shell_program, yaml_comment_view  # noqa: E402,I001  # pylint: disable=wrong-import-position

# `# required-check: true` on a job key line or one of its direct-child lines —
# the SSOT marker both check_required_reporter (which *requires* every always()
# reporter to be classified) and the sync_required_checks apply step (which reads
# the marker from ANY job) consume from the same scoped lines.
REQUIRED_MARKER = re.compile(r"#\s*required-check\s*:\s*true\b")
# A `${{ matrix.KEY }}` reference inside a job `name:`.
MATRIX_REF = re.compile(r"\$\{\{\s*matrix\.(?P<key>[A-Za-z_][\w-]*)\s*\}\}")


def decide_gate_names(jobs: dict) -> set[str]:
    """The names of the decide gates a workflow declares.

    Two spellings name a gate. A job that calls `decide-reusable.yaml` IS one,
    under its own job name. A job conditioned on `needs.decide.outputs.*` names
    the gate `decide` in the expression itself, so that name counts even when
    the workflow declares no job by that name — a twin pointed at a gate job
    that does not exist is a fail-open this set is what makes visible.
    """
    names: set[str] = set()
    for name, job_cfg in jobs.items():
        if not isinstance(job_cfg, dict):
            continue
        if "decide-reusable.yaml" in str(job_cfg.get("uses", "")):
            names.add(str(name))
        if "needs.decide.outputs" in str(job_cfg.get("if", "")):
            names.add("decide")
    return names


def has_decide_gate(jobs: dict) -> bool:
    """True if any job uses decide-reusable.yaml or conditions on needs.decide.outputs.*"""
    return bool(decide_gate_names(jobs))


def job_needs(job_cfg: dict) -> list[str]:
    """A job's declared dependencies. GitHub accepts a scalar (`needs: decide`)
    and a list (`needs: [decide, lint]`); both read the same here."""
    needs = job_cfg.get("needs")
    if isinstance(needs, str):
        return [needs]
    if isinstance(needs, list):
        return [str(item) for item in needs]
    return []


def gated_work_jobs(jobs: dict, gate_names: Iterable[str]) -> list[str]:
    """The jobs a decide gate switches on and off — every job whose `if:` reads
    `needs.<gate>.outputs`, excluding the gates themselves."""
    gates = set(gate_names)
    tokens = {f"needs.{gate}.outputs" for gate in gates}
    return [
        str(name)
        for name, cfg in jobs.items()
        if isinstance(cfg, dict)
        and str(name) not in gates
        and any(token in str(cfg.get("if", "")) for token in tokens)
    ]


def is_always_reporter(if_value: object) -> bool:
    """True if a job `if:` value is an unconditional always() reporter.

    Accepts bare `always()` and the semantically identical `${{ always() }}`
    wrapper (any inner spacing). A compound condition such as `always() && cond`
    is intentionally rejected: it does not always run, so it is no reporter.
    """
    return unwrap_expression(if_value) == "always()"


def has_always_reporter(jobs: dict) -> bool:
    """True if any job has an always() reporter `if:` — the required-check shape."""
    return any(
        isinstance(job_cfg, dict) and is_always_reporter(job_cfg.get("if", ""))
        for job_cfg in jobs.values()
    )


# A fail-closed twin's condition tail: one `needs.<gate>.result != 'success'`
# disjunct per gate, `||`-joined, optionally in one balanced paren group.
_TWIN_DISJUNCTS = (
    r"needs\.[A-Za-z0-9_-]+\.result\s*!=\s*'success'"
    r"(?:\s*\|\|\s*needs\.[A-Za-z0-9_-]+\.result\s*!=\s*'success')*"
)
_TWIN_TAIL = re.compile(rf"(?:{_TWIN_DISJUNCTS}|\(\s*{_TWIN_DISJUNCTS}\s*\))")
# One disjunct, with the gate name it reads.
_TWIN_REF = re.compile(r"needs\.(?P<gate>[A-Za-z0-9_-]+)\.result\s*!=\s*'success'")


def twin_gate_refs(if_value: object) -> list[str] | None:
    """The gate names a twin-shaped `if:` reads, or None when it is not twin-shaped.

    Shape: `always() && needs.<gate>.result != 'success'`, with `||` between
    disjuncts when several gates share the twin.
    """
    expression = unwrap_expression(if_value)
    prefix, sep, rest = expression.partition("&&")
    if not sep or prefix.strip() != "always()":
        return None
    tail = rest.strip()
    if _TWIN_TAIL.fullmatch(tail) is None:
        return None
    return [match.group("gate") for match in _TWIN_REF.finditer(tail)]


def is_fail_closed_twin(
    if_value: object, gate_names: Iterable[str] | None = None
) -> bool:
    """True if a job `if:` runs exactly when a decide gate did not succeed.

    The zero-boot counterpart of a bare always() reporter. On a healthy run the
    job is SKIPPED, which boots no runner and still satisfies a required check;
    it runs (and must fail) only when a gate itself did not succeed — the one
    case where every gated work job skips and a merge would otherwise green
    over a broken gate.

    With GATE_NAMES the disjuncts must cover exactly that set. Shape alone is
    not enough to accept a twin: a twin naming only one of two gates leaves the
    other free to fail unreported, and a twin naming a job that is no gate reds
    every healthy run. Pass None to ask the shape question on its own, which is
    what a caller that only CLASSIFIES the job wants.
    """
    refs = twin_gate_refs(if_value)
    if refs is None:
        return False
    return gate_names is None or set(refs) == set(gate_names)


def has_fail_closed_twin(jobs: dict, gate_names: Iterable[str] | None = None) -> bool:
    """True if any job is a fail-closed twin — the other required-check shape.

    With GATE_NAMES the twin must also `needs:` every gate it names. A gate a
    job does not depend on has an empty `result` in that job's expression, so
    the disjunct never fires and the twin stays skipped when that gate breaks.
    """
    gates = None if gate_names is None else set(gate_names)
    return any(
        isinstance(job_cfg, dict)
        and is_fail_closed_twin(job_cfg.get("if", ""), gates)
        and (gates is None or gates <= set(job_needs(job_cfg)))
        for job_cfg in jobs.values()
    )


ALWAYS_REPORTER_SHAPE = "decide gate + always() reporter"
TWIN_SHAPE = "decide gate + fail-closed twin"


def required_check_shape(jobs: dict, workflow: dict) -> str | None:
    """Which required-check shape a workflow's jobs form, or None for neither.

    A gated workflow reports through a job that runs when the gate breaks. That
    job is either an always() reporter or a fail-closed twin, and every lint
    that asks "does this workflow back a required check?" must accept both — a
    lint that knows only the reporter mis-reads a twin-shaped workflow as
    ordinary and drops its protection.

    A twin counts only when it is VALID. A twin that omits a gate, names a job
    that is no gate, or exits 0 protects nothing, so reading it as a shape would
    have every caller here defend a required check the workflow does not have.
    """
    if not has_decide_gate(jobs):
        return None
    if has_always_reporter(jobs):
        return ALWAYS_REPORTER_SHAPE
    return TWIN_SHAPE if valid_twin_names(jobs, workflow) else None


def valid_twin_names(jobs: dict, workflow: dict) -> list[str]:
    """The names of the fail-closed twins that really do fail closed."""
    gate_names = decide_gate_names(jobs)
    if not gate_names:
        return []
    return [
        name
        for name, cfg in jobs.items()
        if isinstance(cfg, dict)
        and is_fail_closed_twin(cfg.get("if", ""))
        and not twin_defects(cfg, gate_names, workflow)
    ]


def twin_defects(cfg: dict, gate_names: set[str], workflow: dict) -> list[str]:
    """Why this twin-shaped job does not in fact fail closed. Empty means it does."""
    refs = set(twin_gate_refs(cfg.get("if", "")) or [])
    defects = []
    uncovered = sorted(gate_names - refs)
    if uncovered:
        defects.append(
            f"its condition reads no result for the decide gate(s) {', '.join(uncovered)}, "
            "so each of those can fail with this job skipped"
        )
    foreign = sorted(refs - gate_names)
    if foreign:
        defects.append(
            f"its condition reads {', '.join(foreign)}, which is no decide gate of this "
            "workflow — the job then reds on healthy runs and skips on broken gates"
        )
    unneeded = sorted((refs & gate_names) - set(job_needs(cfg)))
    if unneeded:
        defects.append(
            f"it does not `needs:` {', '.join(unneeded)}, so that gate's result reads as "
            "empty here and the disjunct never fires"
        )
    if continues_on_error(cfg.get("continue-on-error")):
        defects.append(
            "it declares `continue-on-error`, so every step's failure is reported as "
            "success and the job concludes green on the run that needs it red"
        )
    step = last_run_step(cfg)
    if step is None:
        defects.append(
            "it runs no `run:` step whose failure can fail the job, so it succeeds on "
            "the run that needs it red"
        )
        return defects
    template = resolved_shell(cfg, step, workflow)
    shell = shell_program(template)
    if shell is None:
        defects.append(
            "a `${{ }}` expression hides its last `run:` step's shell, so whether "
            "that step exits nonzero cannot be verified and the twin is not accepted"
        )
    elif shell not in READABLE_SHELLS:
        defects.append(
            f"its last `run:` step declares `shell: {shell}`, which this check reads "
            "as bash — whether it exits nonzero cannot be verified, so the twin is "
            "not accepted"
        )
    elif not template_runs_the_script(template):
        defects.append(
            f"its last `run:` step declares `shell: {template}`, which passes `-c` — "
            "the shell then runs that command string and leaves the step's own script "
            "as `$0`, so the script never executes and its failure never fires"
        )
    elif unreadable_run_script(str(step["run"])):
        defects.append(
            "the bash grammar cannot read its last `run:` step, so whether that step "
            "exits nonzero cannot be verified and the twin is not accepted"
        )
    elif not script_ends_in_failure(str(step["run"])):
        defects.append(
            "its last `run:` step does not end in a failing command, so the job exits 0 "
            "on the run that needs it red"
        )
    return defects


def continues_on_error(value: object) -> bool:
    """True when a `continue-on-error:` value can divorce a status from the job's.

    GitHub accepts an expression here, which no offline check can resolve, so
    anything but a literal false counts — the twin is then refused rather than
    accepted on a guess about what the expression evaluates to.
    """
    if value is None or value is False:
        return False
    return str(value).strip().lower() != "false"


def last_run_step(job_cfg: dict) -> dict | None:
    """A job's last `run:` step whose failure is GUARANTEED to fail the job.

    Two keys break that guarantee, so a step carrying either can never be what
    makes a twin red. `continue-on-error` reports the step's failure as success.
    A skippable `if:` can drop the step entirely, and a skipped step fails
    nothing — so an earlier `run:` step has to decide, or the job runs none that
    can.
    """
    steps = job_cfg.get("steps")
    if not isinstance(steps, list):
        return None
    runs = [
        step
        for step in steps
        if isinstance(step, dict)
        and isinstance(step.get("run"), str)
        and not continues_on_error(step.get("continue-on-error"))
        and step_always_runs(step)
    ]
    return runs[-1] if runs else None


# The step `if:` conditions that cannot skip the step. `always()` runs it
# whatever the earlier steps did, and `true` is the constant. Every other
# condition can skip — `success()` and `!cancelled()` included — and so can any
# expression this check cannot resolve offline.
_UNSKIPPABLE_STEP_CONDITIONS = frozenset({"always()", "true"})


def step_always_runs(step: dict) -> bool:
    """True when nothing in STEP's `if:` can skip it."""
    if "if" not in step:
        return True
    text = str(step["if"]).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return text.lower() in _UNSKIPPABLE_STEP_CONDITIONS


# The only two commands `script_ends_in_failure` reads as unconditional
# failures, so the only two a shadowing definition can take away from it.
_SHADOWABLE = frozenset({"false", "exit"})


def template_runs_the_script(shell: str) -> bool:
    """True when a custom `shell:` template hands GitHub's script to the program.

    `{0}` is the path of the script GitHub writes from the step's `run:` body. A
    template that passes `-c` runs its own command string instead and leaves
    `{0}` as `$0`, so `bash -c true {0}` starts bash, runs `true`, and never
    executes the step's `exit 1`. A value carrying no `{0}` is a keyword such as
    `bash`, and GitHub always runs the script under those.
    """
    words = shell.split()
    if "{0}" not in words:
        return True
    for word in words[: words.index("{0}")]:
        if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
            return False
    return True


def script_ends_in_failure(script: str) -> bool:
    """True when SCRIPT's last statement exits nonzero however its earlier
    commands went.

    A fail-closed twin runs only on a broken gate, so it has to FAIL there. A
    twin whose script ends in `echo` exits 0 and greens the merge over the very
    gate it exists to redden. The bash grammar answers this, never a regex:
    `cmd && exit 1` always fails, `cmd || exit 1` fails only when `cmd` does
    too, and only the parse tree tells the two apart
    (.claude/rules/shell-lint-parsing.md).

    A `${{ … }}` expression is GitHub Actions syntax, not bash, so each span is
    replaced by an inert word of the same length before the parse. tree-sitter
    recovers from a construct it cannot read by dropping nodes for the REST of
    the input, so one un-neutralized expression on line 1 hides the `exit 1` on
    line 2 and reports a compliant twin as failing open.
    """
    # Imported here, not at module scope: around fifty checks load this module
    # and most are handed no shell at all — the same deferral
    # `unparseable_shell_reason` above documents.
    from _cts_bash_ast import (  # pylint: disable=import-outside-toplevel
        command_words,
        unquote,
    )
    from _cts_bash_ast import (
        parse as bash_parse,
    )

    def defined_functions(node) -> set[str]:
        """The function names defined in NODE's OWN shell process, at any depth.

        A script that defines `false` or `exit` redefines the only two commands
        this analysis reads as unconditional failures, so neither is trusted
        where the definition reaches. A definition inside a function body or a
        `{ … }` group does reach, because neither forks. A `( … )` subshell does
        fork, so its definitions die with it — those are collected again where
        the subshell itself is judged.

        An explicit stack, never recursion: a generated `run:` body nests deeply
        enough to pass Python's recursion limit, and the callers handle only
        `PathologicalInputError`.
        """
        found: set[str] = set()
        stack = list(node.children)
        while stack:
            current = stack.pop()
            if current.type == "subshell":
                continue
            if current.type == "function_definition":
                names = [child for child in current.children if child.type == "word"]
                if names:
                    found.add(names[0].text.decode())
            stack.extend(current.children)
        return found

    def command_always_fails(command) -> bool:
        words = command_words(command)
        if not words:
            return False
        name, args = words[0], [unquote(word) for word in words[1:]]
        if name in shadowed:
            return False
        if name == "false":
            return True
        # Bare `exit` re-raises the previous command's status, so it fails only
        # when that command did. `exit 256` wraps to 0 and is no failure either.
        if name != "exit" or len(args) != 1 or not args[0].isdigit():
            return False
        return int(args[0]) % 256 != 0

    def always_fails(node) -> bool:
        if node.type == "command":
            return command_always_fails(node)
        if node.type == "list":
            operands = [child for child in node.children if child.is_named]
            if len(operands) != 2:
                return False
            left, right = operands
            if any(child.type == "&&" for child in node.children):
                # A failing left short-circuits to its own status; otherwise the
                # right one decides. So either side failing always is enough.
                return always_fails(left) or always_fails(right)
            return always_fails(left) and always_fails(right)
        if node.type == "subshell" and defined_functions(node) & _SHADOWABLE:
            # Its own definitions shadow the commands this reads as failures,
            # and they do not reach the enclosing script's `shadowed` set.
            return False
        if node.type in ("subshell", "compound_statement"):
            inner = [child for child in node.children if child.is_named]
            return bool(inner) and always_fails(inner[-1])
        return False

    root = bash_parse(_neutralized(script))
    shadowed = defined_functions(root) & _SHADOWABLE
    statements = [
        node for node in root.children if node.is_named and node.type != "comment"
    ]
    return bool(statements) and always_fails(statements[-1])


def _neutralized(script: str) -> str:
    """SCRIPT with each `${{ … }}` span replaced by an inert word of its length.

    A function replacer, never a built string: `re.sub` reads `\\1` and
    `\\g<name>` in a string replacement (the check-replacement-expansion rule).
    """
    return _EXPR_SPAN.sub(lambda match: "_" * len(match.group(0)), script)


def unreadable_run_script(script: str) -> bool:
    """True when the bash grammar cannot read this `run:` body.

    A twin whose script the grammar cannot read is refused as unverifiable, not
    reported as ending in a passing command: those are different faults with
    different fixes, and the misdiagnosis is what `unparseable_shell_reason`
    exists to prevent for a whole file.
    """
    from _cts_bash_ast import (  # pylint: disable=import-outside-toplevel
        parse as bash_parse,
    )

    return bash_parse(_neutralized(script)).has_error


def _classification_text(block: str) -> str:
    """The COMMENTS of a job block where a classification marker may live: those
    on the key line, and those on the job's direct-child lines (a trailing
    comment on a child, or a standalone comment at the child indent). Deeper
    step content is excluded, so a `# required-check:` buried in a step cannot
    pass as a classification.

    Indentation picks the eligible lines, and a line scanner reads indentation
    exactly. What those lines SAY comes from `yaml_comment_view`, so a `#`
    inside a quoted value on an eligible line is content and marks nothing —
    see that function for the fail-open this closes. Column offsets survive, so
    a matcher anchored on the end of a line still reads the end of that line.
    """
    lines = block.splitlines()
    if not lines:
        return ""
    comments = yaml_comment_view(block)
    child_indent = next(
        (len(ln) - len(ln.lstrip()) for ln in lines[1:] if ln.strip()), None
    )
    eligible = [comments[0]]
    if child_indent is not None:
        eligible += [
            comments[index]
            for index, ln in enumerate(lines)
            if index and ln.strip() and len(ln) - len(ln.lstrip()) == child_indent
        ]
    return "\n".join(eligible)


def _matrix_entries(value: object) -> list[dict]:
    """The `include:`/`exclude:` entries that bind keys readable without a run.

    A dynamic `${{ fromJSON(...) }}` is a string, and a malformed entry is not
    a mapping. Neither states a key that can be read here, so both drop out —
    the same rule the axis filter applies to a dynamic axis value. Iterating
    either would walk it one character (or one scalar) at a time.
    """
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


def github_string(value: object) -> str | None:
    """VALUE cast to a string the way GitHub casts it. A null becomes an empty
    string, a boolean `true`/`false`, and a whole number drops its `.0`. A large
    float keeps its exponent (`1e+100`), as GitHub writes large numbers in
    exponential form. An array or an object gets None, because this reader does
    not model that cast."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and "e" not in repr(value):
        return str(int(value))
    if isinstance(value, (int, float, str)):
        return str(value)
    return None


def matrix_value_equal(left: object, right: object) -> bool:
    """GitHub's equality between two matrix values. Python's `==` says
    `True == 1`, but GitHub keeps a boolean apart from a number, so a boolean
    equals only a boolean. Arrays and objects compare item by item."""
    if left is right:  # a self-referencing YAML anchor would recurse forever
        return True
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            matrix_value_equal(left[k], right[k]) for k in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(matrix_value_equal, left, right))
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def matrix_combinations(matrix: dict) -> list[dict]:
    """Expand a job's `strategy.matrix` into the list of variable combinations
    GitHub schedules — the Cartesian product of the axis lists, then `exclude`
    removed and `include` entries extended-or-appended."""
    axes = {
        k: v
        for k, v in matrix.items()
        if k not in ("include", "exclude") and isinstance(v, list)
    }
    if axes:
        names = list(axes)
        combos = [
            dict(zip(names, vals, strict=True))
            for vals in itertools.product(*axes.values())
        ]
    else:
        combos = [{}]

    for ex in _matrix_entries(matrix.get("exclude")):
        combos = [
            c
            for c in combos
            if not all(matrix_value_equal(c.get(k), v) for k, v in ex.items())
        ]

    includes = _matrix_entries(matrix.get("include"))
    if not axes:
        # No base matrix: each include entry is its own job (a bare matrix with
        # only `include` schedules exactly those entries).
        return [dict(inc) for inc in includes] if includes else combos

    for inc in includes:
        extendable = [
            c
            for c in combos
            if all(matrix_value_equal(c.get(k), v) for k, v in inc.items() if k in axes)
        ]
        if extendable:
            for c in extendable:
                c.update(inc)
        else:
            combos.append(dict(inc))
    return combos


def _render_matrix_value(value: object) -> str:
    """Render one matrix value for a check name as GitHub writes it. A name built
    with `str()` instead (`True`, `None`, `1.0`) never matches the posted check."""
    text = github_string(value)
    return str(value) if text is None else text


def expand_name(name: str, matrix: dict) -> list[str]:
    """Resolve a job's `name:` into every concrete check context it produces,
    substituting `${{ matrix.X }}` across the job's matrix."""
    refs = set(MATRIX_REF.findall(name))
    if not refs:
        return [name]

    resolved = []
    for combo in matrix_combinations(matrix):
        if not refs <= combo.keys():
            continue
        resolved.append(
            MATRIX_REF.sub(
                lambda m, c=combo: _render_matrix_value(c[m.group("key")]), name
            )
        )
    return sorted(set(resolved))


def _marked_jobs(blocks: dict[str, tuple[int, str]], jobs: dict) -> list[str]:
    """The keys of JOBS whose block carries a `# required-check: true` marker.

    PROBLEM CLASS — which jobs of this workflow declare a required status check?
    Every consumer asks it here. The marker counts only on a job's key line or a
    direct-child line (`_job_blocks` + `_classification_text`), so the same text
    inside a step body is no classification. A lint that re-scans the blocks
    itself gets a different subset of that scope rule wrong. Takes the blocks the
    caller already computed, so no consumer pays a second scan of one file.
    """
    return [
        name
        for name, cfg in jobs.items()
        if isinstance(cfg, dict)
        and REQUIRED_MARKER.search(_classification_text(blocks.get(name, (0, ""))[1]))
    ]


def required_check_contexts(text: str) -> list[str]:
    """Every required-check context declared by one workflow's source.

    Scans EVERY job (not only `always()` reporters) for a `# required-check: true`
    marker, then expands each such job's `name:` across its own `strategy.matrix`
    into concrete check contexts. This is the set a branch-protection ruleset must
    require; the reporter lint enforces the stricter obligation that reporters be
    classified, a superset of what is read here (a cheap always-run linter carries
    the marker but is no reporter).
    """
    doc = safe_load(text)
    if not isinstance(doc, dict):
        return []
    jobs = doc.get("jobs", {})
    if not isinstance(jobs, dict):
        return []

    contexts: list[str] = []
    for name in _marked_jobs(_job_blocks(text), jobs):
        contexts += _job_names(name, jobs[name])
    return contexts


# The events whose check runs a branch ruleset can wait on. A marked job in a
# workflow that fires on none of them never posts a context to a pull request.
PR_EVENTS = ("pull_request", "pull_request_target", "merge_group")
LOCAL_CALL = re.compile(r"^\./\.github/workflows/(?P<file>[^/@]+)$")


def _job_names(key: str, cfg: dict) -> list[str]:
    """Every check context one job's `name:` expands to over its matrix."""
    strategy = cfg.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    return expand_name(
        str(cfg.get("name", key)), matrix if isinstance(matrix, dict) else {}
    )


# `check-success=<name>` and its `-or-neutral`, `==` and `:` spellings.
_MERGIFY_CHECK = re.compile(
    r"^check-success(?:-or-neutral)?\s*(?:==|=|:)\s*(?:@github-actions/)?(?P<name>\S.*?)\s*$"
)


def _condition_checks(node: object) -> Iterator[str]:
    """Every check name a `check-success` leaf under NODE names, through and/or."""
    if isinstance(node, str):
        if found := _MERGIFY_CHECK.match(node.strip()):
            yield found["name"]
    elif isinstance(node, list):
        for child in node:
            yield from _condition_checks(child)
    elif isinstance(node, dict):
        for key in ("and", "or"):
            yield from _condition_checks(node.get(key))


def mergify_check_names(root: Path) -> frozenset[str]:
    """Every check name a `.mergify.yml` queue rule names in its queue or merge
    conditions. An over-approximation: any such name counts as gating, whatever
    `or:` or `base=` surrounds it. A missing or unreadable config names none."""
    try:
        config = safe_load((root / ".mergify.yml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return frozenset()
    rules = config.get("queue_rules") if isinstance(config, dict) else None
    return frozenset(
        name
        for rule in (rules if isinstance(rules, list) else [])
        if isinstance(rule, dict)
        for key in ("queue_conditions", "merge_conditions")
        for name in _condition_checks(rule.get(key))
    )


def gating_jobs(
    blocks: dict[str, tuple[int, str]], jobs: dict, names: Iterable[str] = ()
) -> list[str]:
    """The keys of JOBS that carry a `# required-check: true` marker, or whose
    check name (over its matrix) is one of NAMES, a Mergify config's gates.

    Each name also matches its `<caller>` half of `<caller> / <callee>` and its
    stem before GitHub's default ` (<matrix values>)` suffix, so a reusable
    workflow's caller and an unnamed matrix job still count as gating."""
    marked = set(_marked_jobs(blocks, jobs))
    wanted = {
        form
        for name in names
        for form in (name, name.split(" / ")[0], name.split(" (")[0])
    }
    return [
        key
        for key, cfg in jobs.items()
        if isinstance(cfg, dict)
        and (key in marked or wanted.intersection(_job_names(str(key), cfg)))
    ]


def _called_contexts(
    file: str, sources: dict[str, str], stack: tuple[str, ...]
) -> list[str]:
    """The contexts one workflow file posts when it runs, calls expanded.

    GitHub names a job that a reusable workflow runs `<caller> / <callee>`, so a
    marked callee job surfaces once per caller name, under that prefix. A job
    that calls another workflow raises when it carries the marker itself: GitHub
    posts no context under the caller's own name, so the marker would vanish.
    """
    if file not in sources:
        raise ValueError(
            f"{stack[-1]} calls ./.github/workflows/{file}, which does not exist"
        )
    if file in stack:
        raise ValueError(f"reusable-workflow cycle: {' -> '.join((*stack, file))}")
    text = sources[file]
    doc = safe_load(text)
    jobs = doc.get("jobs", {}) if isinstance(doc, dict) else {}
    if not isinstance(jobs, dict):
        return []
    marked = set(_marked_jobs(_job_blocks(text), jobs))
    contexts: list[str] = []
    for key, cfg in jobs.items():
        if not isinstance(cfg, dict):
            continue
        uses = cfg.get("uses")
        if uses is None:
            if key in marked:
                contexts += _job_names(key, cfg)
            continue
        if key in marked:
            raise ValueError(
                f"{file}: job {key!r} is marked required but calls {uses}. "
                "GitHub posts no context under the caller job's own name; mark "
                "the called jobs instead"
            )
        local = LOCAL_CALL.match(str(uses))
        if local is None:
            continue
        inner = _called_contexts(local["file"], sources, (*stack, file))
        contexts += [
            f"{outer} / {ctx}" for outer in _job_names(key, cfg) for ctx in inner
        ]
    return contexts


def tree_required_contexts(workflows_dir: Path) -> list[str]:
    """The sorted required-check contexts GitHub posts on a pull request.

    Unlike `required_check_contexts`, which reads one file, this reads the whole
    workflows directory. It starts only from workflows that fire on a
    `PR_EVENTS` event, and it expands each local reusable-workflow call into the
    `<caller> / <callee>` names GitHub posts.
    """
    sources = {
        path.name: path.read_text(encoding="utf-8")
        for glob in WORKFLOW_GLOBS
        for path in sorted(workflows_dir.glob(glob))
    }
    contexts: set[str] = set()
    for file, text in sources.items():
        if has_trigger(safe_load(text), *PR_EVENTS):
            contexts.update(_called_contexts(file, sources, ()))
    return sorted(contexts)
