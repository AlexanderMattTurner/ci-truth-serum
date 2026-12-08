"""Example tests for `_cts_required_checks`, which finds required checks and their reporters."""

import textwrap
from pathlib import Path

import pytest

from tests._helpers import load_hook

required = load_hook("_cts_required_checks.py", "cts_required_checks")


def _wf(body: str) -> str:
    return textwrap.dedent(body)


# ── has_decide_gate / has_always_reporter ────────────────────────────────
# The required-check-shape probes shared by check_always_reporter and
# check_concurrency; unit-tested here where they live.


@pytest.mark.parametrize(
    "jobs, expected",
    [
        ({"decide": {"uses": "./.github/workflows/decide-reusable.yaml"}}, True),
        ({"work": {"if": "needs.decide.outputs.run == 'true'"}}, True),
        ({"build": {"runs-on": "ubuntu-latest"}}, False),
        ({"odd": "scalar"}, False),  # non-dict job config is skipped
        ({}, False),
    ],
)
def test_has_decide_gate(jobs: dict, expected: bool) -> None:
    assert required.has_decide_gate(jobs) is expected


@pytest.mark.parametrize(
    "jobs, expected",
    [
        ({"reporter": {"if": "always()", "runs-on": "ubuntu-latest"}}, True),
        # The ${{ }} wrapper is evaluated identically by GitHub — a reporter.
        ({"reporter": {"if": "${{ always() }}"}}, True),
        ({"work": {"if": "needs.decide.outputs.run == 'true'"}}, False),
        # A compound condition does not always run, so it is no reporter — even
        # when wrapped. This stays excluded by design.
        ({"job": {"if": "always() && some.condition"}}, False),
        ({"job": {"if": "${{ always() && some.condition }}"}}, False),
        ({"odd": "scalar"}, False),  # non-dict job config is skipped
        ({}, False),
    ],
)
def test_has_always_reporter(jobs: dict, expected: bool) -> None:
    assert required.has_always_reporter(jobs) is expected


@pytest.mark.parametrize(
    "if_value, expected",
    [
        ("always()", True),
        ("${{ always() }}", True),
        ("${{always()}}", True),  # no inner spacing
        ("${{   always()   }}", True),  # extra inner spacing
        ("  always()  ", True),  # surrounding whitespace
        ("always() && needs.x.result == 'success'", False),  # compound: not a reporter
        ("${{ always() && needs.x.result == 'success' }}", False),  # wrapped compound
        ("success()", False),
        ("", False),
    ],
)
def test_is_always_reporter(if_value: str, expected: bool) -> None:
    assert required.is_always_reporter(if_value) is expected


@pytest.mark.parametrize(
    "if_value, expected",
    [
        ("always() && needs.decide.result != 'success'", True),
        ("${{ always() && needs.decide.result != 'success' }}", True),
        (
            "always() && (needs.a.result != 'success' || needs.b.result != 'success')",
            True,
        ),
        # Unparenthesized disjuncts are still fail-closed: `&&` binds tighter
        # than `||`, and always() is constant true, so the job runs exactly
        # when some gate did not succeed.
        (
            "always() && needs.a.result != 'success' || needs.b.result != 'success'",
            True,
        ),
        ("always()", False),  # a bare reporter runs on every conclusion
        (
            "always() && needs.decide.outputs.run == 'true'",
            False,
        ),  # gate output, not result
        (
            "always() && needs.decide.result == 'success'",
            False,
        ),  # runs on success: fail-open
        ("success() && needs.decide.result != 'success'", False),  # wrong prefix
        (
            "needs.decide.result != 'success'",
            False,
        ),  # no always(): a failed gate skips it
        (
            "always() && needs.a.result != 'success' && extra",
            False,
        ),  # trailing conjunct
        ("", False),
    ],
)
def test_is_fail_closed_twin(if_value: str, expected: bool) -> None:
    assert required.is_fail_closed_twin(if_value) is expected


@pytest.mark.parametrize(
    "jobs, expected",
    [
        ({"twin": {"if": "always() && needs.decide.result != 'success'"}}, True),
        ({"report": {"if": "always()"}}, False),
        ({"odd": "scalar"}, False),  # non-dict job config is skipped
        ({}, False),
    ],
)
def test_has_fail_closed_twin(jobs: dict, expected: bool) -> None:
    assert required.has_fail_closed_twin(jobs) is expected


# ── twin gate-name awareness ─────────────────────────────────────────────
# The `if:` shape says WHEN a twin runs and nothing about WHICH gates it covers.
# These are the fail-opens that shape alone accepts.


@pytest.mark.parametrize(
    "jobs, expected",
    [
        ({"decide": {"uses": "./.github/workflows/decide-reusable.yaml"}}, {"decide"}),
        # A gate under another name is still a gate — its own job name.
        (
            {"decide-docs": {"uses": "./.github/workflows/decide-reusable.yaml"}},
            {"decide-docs"},
        ),
        # The expression names the gate `decide` even with no job by that name,
        # which is what makes a twin pointed at a missing job visible.
        ({"work": {"if": "needs.decide.outputs.run == 'true'"}}, {"decide"}),
        ({"build": {"runs-on": "ubuntu-latest"}}, set()),
        ({"odd": "scalar"}, set()),
    ],
)
def test_decide_gate_names(jobs: dict, expected: set) -> None:
    assert required.decide_gate_names(jobs) == expected


@pytest.mark.parametrize(
    "cfg, expected",
    [
        ({"needs": "decide"}, ["decide"]),  # GitHub accepts the scalar form
        ({"needs": ["decide", "lint"]}, ["decide", "lint"]),
        ({}, []),
        ({"needs": None}, []),
    ],
)
def test_job_needs(cfg: dict, expected: list) -> None:
    assert required.job_needs(cfg) == expected


def test_gated_work_jobs_excludes_the_gates_themselves() -> None:
    jobs = {
        "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
        "work": {"if": "needs.decide.outputs.run == 'true'"},
        "twin": {"if": "always() && needs.decide.result != 'success'"},
        "always-runs": {"runs-on": "ubuntu-latest"},
    }
    assert required.gated_work_jobs(jobs, {"decide"}) == ["work"]


@pytest.mark.parametrize(
    "if_value, expected",
    [
        ("always() && needs.decide.result != 'success'", ["decide"]),
        (
            "always() && (needs.a.result != 'success' || needs.b.result != 'success')",
            ["a", "b"],
        ),
        ("always()", None),  # not twin-shaped at all
        ("", None),
    ],
)
def test_twin_gate_refs(if_value: str, expected: list | None) -> None:
    assert required.twin_gate_refs(if_value) == expected


@pytest.mark.parametrize(
    "if_value, gate_names, expected",
    [
        ("always() && needs.decide.result != 'success'", {"decide"}, True),
        # One gate of two: `docs` can fail with the twin skipped.
        ("always() && needs.decide.result != 'success'", {"decide", "docs"}, False),
        # A job that is no gate: reds every healthy run, skips every broken one.
        ("always() && needs.work.result != 'success'", {"decide"}, False),
        # gate_names=None keeps the shape-only question a classifier asks.
        ("always() && needs.work.result != 'success'", None, True),
    ],
)
def test_is_fail_closed_twin_against_gate_names(
    if_value: str, gate_names: set | None, expected: bool
) -> None:
    assert required.is_fail_closed_twin(if_value, gate_names) is expected


def test_has_fail_closed_twin_requires_the_gate_in_needs() -> None:
    # `needs.decide.result` reads as empty in a job that does not depend on
    # `decide`, so the disjunct never fires and the twin never runs.
    twin = {"if": "always() && needs.decide.result != 'success'"}
    assert required.has_fail_closed_twin({"twin": twin}, {"decide"}) is False
    assert required.has_fail_closed_twin(
        {"twin": {**twin, "needs": "decide"}}, {"decide"}
    )


@pytest.mark.parametrize(
    "jobs, expected",
    [
        (
            {
                "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
                "report": {"if": "always()"},
            },
            required.ALWAYS_REPORTER_SHAPE,
        ),
        (
            {
                "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
                "twin": {
                    "if": "always() && needs.decide.result != 'success'",
                    "needs": ["decide"],
                    "steps": [{"run": "exit 1"}],
                },
            },
            required.TWIN_SHAPE,
        ),
        # A twin that protects nothing is no shape: it exits 0 on the run that
        # needs it red, so reading it as one would have every caller defend a
        # required check this workflow does not have.
        (
            {
                "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
                "twin": {
                    "if": "always() && needs.decide.result != 'success'",
                    "needs": ["decide"],
                    "steps": [{"run": "echo broken"}],
                },
            },
            None,
        ),
        # The same, for a twin that names the gate but does not `needs:` it.
        (
            {
                "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
                "twin": {
                    "if": "always() && needs.decide.result != 'success'",
                    "steps": [{"run": "exit 1"}],
                },
            },
            None,
        ),
        ({"decide": {"uses": "./.github/workflows/decide-reusable.yaml"}}, None),
        ({"report": {"if": "always()"}}, None),  # no gate → nothing to fail closed on
    ],
)
def test_required_check_shape(jobs: dict, expected: str | None) -> None:
    assert required.required_check_shape(jobs, {}) == expected


@pytest.mark.parametrize(
    "cfg, expected",
    [
        ({"steps": [{"run": "exit 1"}]}, "exit 1"),
        # The LAST run step is the one that decides the job's conclusion.
        ({"steps": [{"run": "echo a"}, {"run": "exit 1"}]}, "exit 1"),
        # A `uses:` step after it runs only if that step succeeded.
        ({"steps": [{"run": "exit 1"}, {"uses": "actions/checkout@v4"}]}, "exit 1"),
        ({"steps": []}, None),
        ({}, None),
    ],
)
def test_last_run_step(cfg: dict, expected: str | None) -> None:
    step = required.last_run_step(cfg)
    assert (None if step is None else step["run"]) == expected


@pytest.mark.parametrize(
    "shell, expected",
    [
        ("bash", True),
        ("bash --noprofile --norc -eo pipefail {0}", True),
        ("bash -e {0}", True),
        # `-c` makes bash run the command string that follows and leaves the
        # step's own script as `$0`, so the script never executes.
        ("bash -c true {0}", False),
        ("bash -ec true {0}", False),
        # A long option is not the short `-c`, whatever letters it spells.
        ("bash --rcfile {0}", True),
    ],
)
def test_template_runs_the_script(shell: str, expected: bool) -> None:
    assert required.template_runs_the_script(shell) is expected


@pytest.mark.parametrize(
    "step, expected",
    [
        ({"run": "exit 1"}, True),
        ({"run": "exit 1", "if": "always()"}, True),
        ({"run": "exit 1", "if": "${{ always() }}"}, True),
        ({"run": "exit 1", "if": "true"}, True),
        # Each of these can skip the step, and a skipped step fails nothing.
        ({"run": "exit 1", "if": "success()"}, False),
        ({"run": "exit 1", "if": "!cancelled()"}, False),
        ({"run": "exit 1", "if": "github.event_name == 'push'"}, False),
    ],
)
def test_step_always_runs(step: dict, expected: bool) -> None:
    assert required.step_always_runs(step) is expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, False),
        (False, False),
        ("false", False),
        ("False", False),
        (True, True),
        # No offline check can resolve an expression, so it is refused rather
        # than accepted on a guess about what it evaluates to.
        ("${{ github.event_name == 'push' }}", True),
    ],
)
def test_continues_on_error(value: object, expected: bool) -> None:
    assert required.continues_on_error(value) is expected


@pytest.mark.parametrize(
    "script, expected",
    [
        ("exit 1", True),
        ('echo "the gate failed"\nexit 1', True),
        ("false", True),
        ("( exit 1 )", True),
        # `&&` short-circuits to the left status on failure, so both paths fail.
        ("echo a && exit 1", True),
        # A script that redefines the command this analysis reads as an
        # unconditional failure is no longer read that way.
        ("false() { return 0; }\nfalse && echo reached", False),
        ("exit() { return 0; }\nexit 1", False),
        # A definition one level down still takes effect at call time, which is
        # why the scan is not scoped to the top-level statements.
        ("f() { false() { return 0; }; }\nfalse", False),
        # A `( … )` subshell forks, so its definition cannot reach the `exit 1`
        # that follows it.
        ("( exit() { return 0; }; true )\nexit 1", True),
        # Inside that same subshell the definition DOES reach, so the subshell
        # is not read as an unconditional failure.
        ("( exit() { return 0; }; exit 1 )", False),
        # A left operand that ALWAYS fails decides the list on its own: the right
        # one never runs, and the status is the left one's.
        ("false && echo unreachable", True),
        ("exit 1 && true", True),
        # `||` runs the right side ONLY when the left failed — `echo` succeeds,
        # so this whole script exits 0. A regex cannot separate it from the line
        # above; the grammar can.
        ("echo a || exit 1", False),
        ("false || exit 1", True),
        ('echo "the gate failed"', False),
        ("exit 0", False),
        ("exit", False),  # bare exit re-raises the previous status
        ("exit 256", False),  # wraps to 0
        ('echo "exit 1"', False),  # a string a command prints, not a command
        # A `${{ … }}` span is GitHub syntax, not bash. tree-sitter drops nodes
        # for the REST of the input once it hits one, so an un-neutralized
        # expression on line 1 used to hide this `exit 1` on line 2.
        ('echo "${{ github.sha }} gate failed"\nexit 1', True),
        ("exit ${{ env.CODE }}", False),  # a computed status is no fixed failure
        ("", False),
    ],
)
def test_script_ends_in_failure(script: str, expected: bool) -> None:
    assert required.script_ends_in_failure(script) is expected


def test_classification_text_empty_block_is_empty() -> None:
    assert required._classification_text("") == ""


def test_classification_text_only_key_line_when_no_children() -> None:
    """The key line is eligible, and it carries no comment, so it reads blank.
    What comes back is the COMMENTS on the eligible lines, not the lines."""
    assert required._classification_text("  solo:").strip() == ""


def test_classification_text_keeps_a_comment_and_its_column() -> None:
    block = "  gate:  # required-check: true\n    uses: ./x.yaml\n"
    assert required._classification_text(block) == (
        "         # required-check: true\n                  "
    )


def test_classification_text_blanks_a_marker_inside_a_quoted_value() -> None:
    """A `#` inside a scalar is content an author controls. Reading the raw line
    let `name: "# required-check: true"` classify the job."""
    block = '  gate:\n    name: "# required-check: true"\n'
    assert required._classification_text(block).strip() == ""


def test_classification_text_ignores_a_marker_in_a_run_body() -> None:
    """A `run: |` body is a block scalar, so every `#` in it is content."""
    block = (
        "  gate:\n    steps:\n      - run: |\n          echo '# required-check: true'\n"
    )
    assert required._classification_text(block).strip() == ""


# ── matrix_combinations / expand_name ────────────────────────────────────────


def test_matrix_axes_cartesian_product() -> None:
    assert required.matrix_combinations({"a": [1, 2], "b": ["x", "y"]}) == [
        {"a": 1, "b": "x"},
        {"a": 1, "b": "y"},
        {"a": 2, "b": "x"},
        {"a": 2, "b": "y"},
    ]


def test_matrix_empty_is_single_empty_combo() -> None:
    assert required.matrix_combinations({}) == [{}]


def test_matrix_exclude_removes_combo() -> None:
    assert required.matrix_combinations({"a": [1, 2], "exclude": [{"a": 1}]}) == [
        {"a": 2}
    ]


def test_matrix_include_only_is_each_entry() -> None:
    assert required.matrix_combinations(
        {"include": [{"arch": "amd64"}, {"arch": "arm64"}]}
    ) == [{"arch": "amd64"}, {"arch": "arm64"}]


def test_matrix_include_only_empty_is_single_empty_combo() -> None:
    # A matrix with an empty `include:` and no axes schedules one bare job.
    assert required.matrix_combinations({"include": []}) == [{}]


def test_matrix_include_extends_matching_axis_combo() -> None:
    combos = required.matrix_combinations(
        {"a": [1, 2], "include": [{"a": 1, "extra": "z"}]}
    )
    assert {"a": 1, "extra": "z"} in combos
    assert {"a": 2} in combos


def test_matrix_include_appends_when_no_axis_match() -> None:
    combos = required.matrix_combinations({"a": [1], "include": [{"a": 9, "b": "q"}]})
    assert {"a": 1} in combos and {"a": 9, "b": "q"} in combos


def test_matrix_multi_axis_exclude_then_include_extends_every_match() -> None:
    # exclude drops one product row; the include's axis key (`a: 2`) matches the
    # two surviving `a==2` rows and extends BOTH (the extendable-loop), never
    # appending a duplicate — pins the exact GitHub-scheduled set.
    assert required.matrix_combinations(
        {
            "a": [1, 2],
            "b": ["x", "y"],
            "exclude": [{"a": 1, "b": "y"}],
            "include": [{"a": 2, "extra": "z"}],
        }
    ) == [
        {"a": 1, "b": "x"},
        {"a": 2, "b": "x", "extra": "z"},
        {"a": 2, "b": "y", "extra": "z"},
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        (True, "true"),
        (False, "false"),
        (1.0, "1"),
        (-0.0, "0"),
        (3.5, "3.5"),
        (1e100, "1e+100"),
        (7, "7"),
        (10**400, "1" + "0" * 400),
        ("x", "x"),
        ([1], None),
        ({"a": 1}, None),
    ],
)
def test_github_string(value: object, expected: str | None) -> None:
    assert required.github_string(value) == expected


@pytest.mark.parametrize(
    ("left", "right", "equal"),
    [
        (True, 1, False),
        (False, 0, False),
        (True, True, True),
        (1, 1.0, True),
        ("1", 1, False),
        ([True], [1], False),
        ([1, 2], [1, 2], True),
        ([1], [1, 2], False),
        ({"a": True}, {"a": 1}, False),
        ({"a": [1]}, {"a": [1.0]}, True),
        ({"a": 1}, {"b": 1}, False),
        ([], {}, False),
    ],
)
def test_matrix_value_equal_keeps_booleans_apart_from_numbers(
    left: object, right: object, equal: bool
) -> None:
    assert required.matrix_value_equal(left, right) is equal
    assert required.matrix_value_equal(right, left) is equal


def test_matrix_include_number_does_not_extend_a_boolean_combo() -> None:
    # Python's `True == 1` would extend the `flag: true` combo and overwrite
    # its value with 1. GitHub keeps them apart and appends a new combo.
    assert required.matrix_combinations(
        {"flag": [True, False], "include": [{"flag": 1, "x": "y"}]}
    ) == [{"flag": True}, {"flag": False}, {"flag": 1, "x": "y"}]


def test_matrix_include_integer_extends_an_equal_float_combo() -> None:
    assert required.matrix_combinations(
        {"v": [1.0, 2.0], "include": [{"v": 1, "x": "y"}]}
    ) == [
        {"v": 1, "x": "y"},
        {"v": 2.0},
    ]


def test_matrix_value_equal_survives_a_self_referencing_anchor() -> None:
    loop: list = []
    loop.append(loop)
    assert required.matrix_value_equal(loop, loop) is True


def test_matrix_exclude_number_does_not_drop_a_boolean_combo() -> None:
    assert required.matrix_combinations(
        {"flag": [True, 1], "exclude": [{"flag": 1}]}
    ) == [{"flag": True}]


def test_expand_name_without_refs_is_identity() -> None:
    assert required.expand_name("Static check", {}) == ["Static check"]


def test_expand_name_expands_each_matrix_value_sorted_unique() -> None:
    name = "Build (${{ matrix.arch }})"
    matrix = {"include": [{"arch": "amd64"}, {"arch": "arm64"}]}
    assert required.expand_name(name, matrix) == ["Build (amd64)", "Build (arm64)"]


def test_expand_name_skips_combos_missing_the_referenced_key() -> None:
    name = "X (${{ matrix.arch }})"
    matrix = {"include": [{"other": "v"}, {"arch": "amd64"}]}
    assert required.expand_name(name, matrix) == ["X (amd64)"]


def test_expand_name_two_refs_one_axis() -> None:
    name = "Build ${{ matrix.image }} (${{ matrix.arch }})"
    matrix = {"arch": ["amd64", "arm64"], "image": ["ccr", "monitor"]}
    assert required.expand_name(name, matrix) == [
        "Build ccr (amd64)",
        "Build ccr (arm64)",
        "Build monitor (amd64)",
        "Build monitor (arm64)",
    ]


def test_expand_name_ref_is_a_strict_subset_of_the_matrix_axes() -> None:
    # The name references only `arch`, but the matrix also varies `os`. The combo
    # filter must accept any combo whose keys are a SUPERSET of the refs (refs <=
    # keys), then dedup once `os` is substituted away -- yielding one context per
    # distinct arch. Pins the `refs <= keys` subset test against the `refs == keys`
    # mutant, which would demand an exact key match and drop every combo (the combo
    # always carries the extra `os` key), collapsing the result to [].
    name = "Build (${{ matrix.arch }})"
    matrix = {"arch": ["amd64", "arm64"], "os": ["linux", "mac"]}
    assert required.expand_name(name, matrix) == ["Build (amd64)", "Build (arm64)"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([True, False], ["Test (false)", "Test (true)"]),
        ([1, 0], ["Test (0)", "Test (1)"]),
        (["True"], ["Test (True)"]),
        ([True, 1], ["Test (1)", "Test (true)"]),
        ([None], ["Test ()"]),
        ([1.0, 3.5], ["Test (1)", "Test (3.5)"]),
    ],
)
def test_expand_name_renders_values_as_github_does(
    values: list, expected: list[str]
) -> None:
    # GitHub writes a YAML boolean as `true`, a null as an empty string, and
    # 1.0 as `1`; Python's str() writes `True`, `None`, and `1.0`.
    # The int and str cases pin that only a real bool is rewritten, and the
    # mixed axis pins that `True` and `1` stay two distinct names.
    name = "Test (${{ matrix.flag }})"
    assert required.expand_name(name, {"flag": values}) == expected


# ── required_check_contexts ──────────────────────────────────────────────────


def test_required_check_contexts_non_dict_doc() -> None:
    assert required.required_check_contexts("- just\n- a list\n") == []


def test_required_check_contexts_jobs_not_a_mapping() -> None:
    assert required.required_check_contexts("jobs: not-a-map\n") == []


def test_required_check_contexts_reads_marker_from_any_job_not_just_reporters() -> None:
    # A cheap always-run linter (no `if: always()`) still produces a required
    # check — the marker is read from EVERY job, the apply-side semantics.
    text = _wf(
        """\
        jobs:
          lint:
            name: Cheap gate
            runs-on: ubuntu-latest  # required-check: true
        """
    )
    assert required.required_check_contexts(text) == ["Cheap gate"]


def test_required_check_contexts_marker_buried_in_step_does_not_count() -> None:
    text = _wf(
        """\
        jobs:
          deep:
            name: Deep
            steps:
              - run: "echo required-check: true"
        """
    )
    assert required.required_check_contexts(text) == []


def test_required_check_contexts_skips_non_dict_job_and_unmarked_job() -> None:
    text = _wf(
        """\
        jobs:
          scalar: 3
          unmarked:
            name: Advisory
          required:
            name: Gated (${{ matrix.arch }})  # required-check: true
            strategy:
              matrix:
                include:
                  - arch: amd64
        """
    )
    assert required.required_check_contexts(text) == ["Gated (amd64)"]


def test_required_check_contexts_falls_back_to_job_key_when_name_absent() -> None:
    text = _wf(
        """\
        jobs:
          bare:  # required-check: true
            runs-on: ubuntu-latest
        """
    )
    assert required.required_check_contexts(text) == ["bare"]


@pytest.mark.parametrize(
    ("config", "names"),
    [
        ("queue_rules:\n  - queue_conditions: [check-success=ci]\n", {"ci"}),
        (
            "queue_rules:\n  - merge_conditions:\n"
            "      - or: [check-success-or-neutral == a, {and: ['check-success: b']}]\n"
            "      - check-success=@github-actions/c\n",
            {"a", "b", "c"},
        ),
        (
            "queue_rules:\n  - queue_conditions: [check-failure=x, base=main, -draft]\n",
            set(),
        ),
        ("queue_rules: oops\n", set()),
        ("[unclosed\n", set()),
        (None, set()),
    ],
)
def test_mergify_check_names(tmp_path: Path, config: str | None, names: set[str]):
    if config is not None:
        (tmp_path / ".mergify.yml").write_text(config, encoding="utf-8")
    assert required.mergify_check_names(tmp_path) == names


@pytest.mark.parametrize(
    ("jobs", "names", "gating"),
    [
        ({"lint": {"name": "Lint"}}, {"Lint"}, ["lint"]),
        ({"lint": {"name": "Lint"}}, {"Other"}, []),
        (
            {"ci": {"name": "CI", "uses": "org/r/.github/workflows/c.yml@v1"}},
            {"CI / test"},
            ["ci"],
        ),
        (
            {"test": {"strategy": {"matrix": {"os": ["a", "b"]}}}},
            {"test (a)"},
            ["test"],
        ),
    ],
)
def test_gating_jobs_mergify_names(jobs: dict, names: set[str], gating: list[str]):
    assert required.gating_jobs({}, jobs, names) == gating
