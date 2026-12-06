"""Tests for ci_truth_serum/_cts_linecheck.py — the machinery shared by the line-oriented
pre-commit lints (the read-each-path loop, the skip-on-unreadable, the
``<path>:<lineno>: <message>`` print loop and exit code) and the workflow-file
discovery glob shared by the YAML lints.

The per-script test modules keep only their own detection cases plus one thin
``main()`` wiring assertion; the generic loop behaviour asserted here is not
duplicated across them.
"""

import re
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from tests._helpers import HOOKS_DIR, load_hook

lc = load_hook("_cts_linecheck.py", "_cts_linecheck")


def _wf(body: str) -> str:
    return textwrap.dedent(body)


# ── run_line_checks ──────────────────────────────────────────────────────
def _even_lines(text: str) -> list[int]:
    """Toy detector: flag every line whose number is even (exercises the loop
    without coupling the loop test to any real lint's rules)."""
    return [n for n, _ in enumerate(text.splitlines(), 1) if n % 2 == 0]


def test_run_line_checks_prints_each_hit_and_returns_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f = tmp_path / "f.txt"
    f.write_text("a\nb\nc\nd\n", encoding="utf-8")  # lines 2 and 4 flagged
    status = lc.run_line_checks([str(f)], _even_lines, "bad thing")
    assert status == 1
    err = capsys.readouterr().err
    assert f"{f}:2: bad thing" in err
    assert f"{f}:4: bad thing" in err
    assert f"{f}:1:" not in err


def test_run_line_checks_returns_zero_when_no_hits(tmp_path: Path) -> None:
    f = tmp_path / "f.txt"
    f.write_text("only one line\n", encoding="utf-8")  # no even line -> no hit
    assert lc.run_line_checks([str(f)], _even_lines, "msg") == 0


def test_run_line_checks_skips_unreadable_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A missing path raises OSError inside the loop and is skipped, not crashed on;
    # a real hit in another path still fires and sets the exit code.
    bad = tmp_path / "hit.txt"
    bad.write_text("x\ny\n", encoding="utf-8")  # line 2 flagged
    missing = tmp_path / "nope.txt"  # never created -> OSError -> skipped
    status = lc.run_line_checks([str(missing), str(bad)], _even_lines, "msg")
    assert status == 1
    assert f"{bad}:2: msg" in capsys.readouterr().err


def test_run_line_checks_skips_undecodable_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Non-UTF-8 bytes raise UnicodeDecodeError, which the loop swallows (the file
    # contributes nothing); the scan must not crash.
    f = tmp_path / "binary.txt"
    f.write_bytes(b"\xff\xfe\x00\x01")
    assert lc.run_line_checks([str(f)], _even_lines, "msg") == 0
    assert capsys.readouterr().err == ""


# ── run_file_cli ─────────────────────────────────────────────────────────
def test_run_file_cli_refuses_an_empty_file_list(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc.sys, "argv", ["/x/ci_truth_serum/check_thing.py"])
    called = []
    assert lc.run_file_cli(lambda argv: called.append(argv) or 0) == 2
    assert called == []  # the check never ran, so it cannot have reported a pass
    err = capsys.readouterr().err
    assert "check_thing: no files to scan" in err
    assert "git ls-files -z | xargs -0 python -m ci_truth_serum.check_thing" in err


def test_run_file_cli_passes_the_files_through_and_returns_the_check_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lc.sys, "argv", ["check_thing.py", "a.sh", "b.sh"])
    seen: list[list[str]] = []
    assert lc.run_file_cli(lambda argv: seen.append(argv) or 1) == 1
    assert seen == [["a.sh", "b.sh"]]


# ── workflow_files ───────────────────────────────────────────────────────
def _write(dirpath: Path, name: str, body: str) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / name
    path.write_text(body, encoding="utf-8")
    return path


def test_workflow_files_collects_workflows_and_actions(tmp_path: Path) -> None:
    wf = tmp_path / "workflows"
    actions = tmp_path / "actions"
    _write(wf, "a.yaml", "on: push\n")
    _write(wf, "b.yml", "on: push\n")
    _write(actions / "setup", "action.yaml", "name: s\n")
    _write(actions / "other", "action.yml", "name: o\n")
    files = lc.workflow_files(wf, actions)
    assert files == sorted(files)  # path-sorted
    assert sorted(p.name for p in files) == [
        "a.yaml",
        "action.yaml",
        "action.yml",
        "b.yml",
    ]


def test_workflow_files_skips_absent_actions_dir(tmp_path: Path) -> None:
    wf = tmp_path / "workflows"
    _write(wf, "a.yaml", "on: push\n")
    assert [p.name for p in lc.workflow_files(wf, tmp_path / "nonexistent")] == [
        "a.yaml"
    ]


def test_workflow_files_says_so_when_it_discovers_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lc.workflow_files(tmp_path / "workflows", tmp_path / "actions") == []
    err = capsys.readouterr().err
    assert "this check scanned nothing" in err


def test_workflow_files_is_silent_when_it_discovers_something(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wf = tmp_path / "workflows"
    _write(wf, "a.yaml", "on: push\n")
    assert len(lc.workflow_files(wf, tmp_path / "actions")) == 1
    assert capsys.readouterr().err == ""


# ── tracked_shell_files ──────────────────────────────────────────────────
def _git_repo(tmp_path: Path, *files: str) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name in files:
        (tmp_path / name).write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def test_tracked_shell_files_says_so_when_the_tree_has_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_git_repo(tmp_path, "notes.md"))
    assert lc.tracked_shell_files() == []
    assert "this check scanned nothing" in capsys.readouterr().err


def test_tracked_shell_files_is_silent_when_the_tree_has_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_git_repo(tmp_path, "run.sh"))
    assert lc.tracked_shell_files() == ["run.sh"]
    assert capsys.readouterr().err == ""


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
    assert lc.has_decide_gate(jobs) is expected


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
    assert lc.has_always_reporter(jobs) is expected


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
    assert lc.is_always_reporter(if_value) is expected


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
    assert lc.is_fail_closed_twin(if_value) is expected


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
    assert lc.has_fail_closed_twin(jobs) is expected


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
    assert lc.decide_gate_names(jobs) == expected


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
    assert lc.job_needs(cfg) == expected


def test_gated_work_jobs_excludes_the_gates_themselves() -> None:
    jobs = {
        "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
        "work": {"if": "needs.decide.outputs.run == 'true'"},
        "twin": {"if": "always() && needs.decide.result != 'success'"},
        "always-runs": {"runs-on": "ubuntu-latest"},
    }
    assert lc.gated_work_jobs(jobs, {"decide"}) == ["work"]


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
    assert lc.twin_gate_refs(if_value) == expected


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
    assert lc.is_fail_closed_twin(if_value, gate_names) is expected


def test_has_fail_closed_twin_requires_the_gate_in_needs() -> None:
    # `needs.decide.result` reads as empty in a job that does not depend on
    # `decide`, so the disjunct never fires and the twin never runs.
    twin = {"if": "always() && needs.decide.result != 'success'"}
    assert lc.has_fail_closed_twin({"twin": twin}, {"decide"}) is False
    assert lc.has_fail_closed_twin({"twin": {**twin, "needs": "decide"}}, {"decide"})


@pytest.mark.parametrize(
    "jobs, expected",
    [
        (
            {
                "decide": {"uses": "./.github/workflows/decide-reusable.yaml"},
                "report": {"if": "always()"},
            },
            lc.ALWAYS_REPORTER_SHAPE,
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
            lc.TWIN_SHAPE,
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
    assert lc.required_check_shape(jobs, {}) == expected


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
    step = lc.last_run_step(cfg)
    assert (None if step is None else step["run"]) == expected


@pytest.mark.parametrize(
    "cfg, step, workflow, expected",
    [
        ({}, {"run": "exit 1"}, {}, "bash"),
        ({}, {"run": "x", "shell": "python"}, {}, "python"),
        ({"defaults": {"run": {"shell": "pwsh"}}}, {"run": "x"}, {}, "pwsh"),
        # The step's own key wins over the job default.
        (
            {"defaults": {"run": {"shell": "pwsh"}}},
            {"run": "x", "shell": "sh"},
            {},
            "sh",
        ),
        # A job that sets none inherits the WORKFLOW default, which is the scope
        # a job-only read would miss.
        ({}, {"run": "x"}, {"defaults": {"run": {"shell": "python"}}}, "python"),
        (
            {"defaults": {"run": {"shell": "pwsh"}}},
            {"run": "x"},
            {"defaults": {"run": {"shell": "python"}}},
            "pwsh",
        ),
        # A custom template runs the program its leading word names, and a path
        # spells that word out — both are plain bash.
        (
            {},
            {"run": "x", "shell": "bash --noprofile --norc -eo pipefail {0}"},
            {},
            "bash",
        ),
        ({}, {"run": "x", "shell": "/usr/bin/bash {0}"}, {}, "bash"),
        # An expression in the first word hides the program, which is unknown
        # rather than bash.
        ({}, {"run": "x", "shell": "${{ matrix.shell }}"}, {}, None),
    ],
)
def test_step_shell(
    cfg: dict, step: dict, workflow: dict, expected: str | None
) -> None:
    assert lc.step_shell(cfg, step, workflow) == expected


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
    assert lc.template_runs_the_script(shell) is expected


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
    assert lc.step_always_runs(step) is expected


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
    assert lc.continues_on_error(value) is expected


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
    assert lc.script_ends_in_failure(script) is expected


# ── yaml_comment_view ────────────────────────────────────────────────────────
# What may carry an opt-out: a real YAML comment, never a string value.


def test_yaml_comment_view_keeps_only_yaml_comments() -> None:
    """Code becomes blanks rather than vanishing, so every column — and so every
    line number a finding reports — still lines up with the source."""
    text = 'name: "# x"  # real: why\nrun: echo hi\n'
    assert lc.yaml_comment_view(text) == [" " * 13 + "# real: why", " " * 12]


def test_yaml_comment_view_blanks_a_marker_inside_a_block_scalar() -> None:
    """A `run:` script is a string value, so a comment introducer in it is data."""
    text = "run: |\n  // allow-x: not a comment\n"
    assert lc.yaml_comment_view(text) == ["      ", " " * 27]


def test_yaml_comment_view_line_count_matches_the_source() -> None:
    """One view line per source line, so a caller may index it by line number."""
    text = "a: 1  # one\nb: 2\n\nc: 3  # three\n"
    assert len(lc.yaml_comment_view(text)) == len(text.splitlines())


def test_yaml_comment_view_errs_closed_on_untokenizable_text() -> None:
    """A text PyYAML cannot scan comes back from the strip unchanged, so every
    character matches and the view is blank. A suppression is lost rather than
    invented, and the finding is reported."""
    broken = "a: 'unterminated\n# my-token\n"
    assert [line.strip() for line in lc.yaml_comment_view(broken)] == ["", ""]


def test_annotated_near_reads_only_the_comments_it_is_given() -> None:
    """The window's line numbers index the COMMENTS mapping, and a line it leaves
    out says nothing. A raw line that carries a marker inside a string is that
    case: the marker is data, so it suppresses nothing."""
    lines = ['echo "write # tok: why"']
    assert lc.annotated_near(lines, 1, "tok", comments={}) is False
    # Non-vacuity: the same line, reported as a comment, suppresses.
    assert lc.annotated_near(lines, 1, "tok", comments={1: "# tok: why"}) is True


# ── yaml_script_view / yaml_run_scalars / is_yaml_source ─────────────────────
# The second view a workflow needs: a marker beside the `run:` line it is about
# sits in a shell comment, which the comment view blanks with the whole value.
# The KEY picks that value. Block STYLE was the first test and it was wrong both
# ways — the two directions are pinned below.


def test_yaml_script_view_keeps_a_block_scalar_body() -> None:
    text = '-\n  name: "# tok: fake"\n  run: |\n    echo hi  # tok: real\n'
    shown = lc.yaml_script_view(text)
    assert shown[1].strip() == "", "a quoted scalar is a value, not a marker"
    assert shown[3].strip() == "# tok: real"


def test_yaml_script_view_keeps_only_the_comments_of_a_run_script() -> None:
    """A script prints and greps marker text all day. The string a command
    prints is a value, so it is no marker; the script's own comment is one."""
    text = (
        "-\n  run: |\n"
        '    echo "annotate with # tok: <reason>"\n'
        "    make  # tok: vendored\n"
    )
    shown = [line.strip() for line in lc.yaml_script_view(text)]
    assert shown == ["", "", "", "# tok: vendored"]


def test_yaml_script_view_gives_nothing_back_from_a_non_bash_script() -> None:
    """The bash grammar cannot say where a `pwsh` script's comments are.
    Non-vacuity: the same step under bash keeps its comment."""
    step = "-\n  run: |\n    make  # tok: vendored\n"
    assert lc.yaml_script_view(step + "  shell: pwsh\n")[2].strip() == ""
    assert lc.yaml_script_view(step + "  shell: bash\n")[2].strip() == "# tok: vendored"


@pytest.mark.parametrize(
    ("uses", "expected"),
    [
        ("actions/checkout@v4", True),
        ("actions/checkout@0123456789abcdef0123456789abcdef01234567", True),
        ("actions/checkout", True),
        ("./.github/actions/checkout-cache", False),
        ("actions/checkout-cache@v1", False),
        ("my/actions/checkout@v1", False),
        (None, False),
    ],
)
def test_is_checkout_uses(uses: object, expected: bool) -> None:
    assert lc.is_checkout_uses(uses) is expected
    assert lc.is_checkout_step({"uses": uses}) is expected


def test_yaml_script_view_keeps_a_quoted_one_line_run() -> None:
    """The marker's surface is the `run:` VALUE, not the `|` that may write it.
    A style test blanked this line, losing a marker its author wrote in a real
    shell comment."""
    text = "-\n  run: 'git diff  # tok: real'\n"
    assert "# tok: real" in lc.yaml_script_view(text)[1]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("description: |\n  # tok: fake\n", id="block-prose"),
        pytest.param(
            "if: >\n  github.event_name == 'push'\n  # tok: fake\n", id="folded-if"
        ),
    ],
)
def test_yaml_script_view_blanks_a_block_scalar_that_is_not_a_script(text: str) -> None:
    """The proxy's other direction. A `description:` body is prose and an `if:`
    body is an expression. Neither reaches a shell, so a `#` in one is content
    the workflow's own author writes — and reading it as a marker suppresses a
    real finding."""
    assert [line.strip() for line in lc.yaml_script_view(text)] == [""] * len(
        text.splitlines()
    )


def test_yaml_script_view_keeps_every_column_and_line() -> None:
    """A caller indexes it by line number and slices it by column, so the view
    must be the source's own shape."""
    text = '-\n  name: "# tok: fake"\n  run: |\n    echo hi  # tok: real\n'
    assert len(lc.yaml_script_view(text)) == len(text.splitlines())
    assert [len(line) for line in lc.yaml_script_view(text)] == [
        len(line) for line in text.splitlines()
    ]


def test_yaml_script_view_reads_an_indented_block_fragment() -> None:
    """Several checks slice one job's lines out of the file and pass that. A
    fragment starts indented, and PyYAML scans it."""
    block = '  build:\n    name: "# tok: fake"\n    steps:\n      - run: |\n          # tok: real\n'
    shown = lc.yaml_script_view(block)
    assert shown[1].strip() == ""
    assert shown[4].strip() == "# tok: real"


def test_yaml_script_view_errs_closed_on_untokenizable_text() -> None:
    """No span survives, so every suppression is lost and the finding stands."""
    broken = "a: 'unterminated\n# tok: real\n"
    assert [line.strip() for line in lc.yaml_script_view(broken)] == ["", ""]


def test_yaml_run_scalars_ignore_a_defaults_run_mapping() -> None:
    """`defaults.run:` holds a MAPPING, so it has no scalar value at all — the
    key test excludes it with no special case. Non-vacuity: a real step's
    `run:` in the same file is still found."""
    text = "defaults:\n  run:\n    shell: bash\njobs:\n  a:\n    steps:\n      - run: echo hi\n"
    (scalar,) = lc.yaml_run_scalars(text)
    assert text[scalar.start : scalar.end] == "echo hi"


def test_yaml_run_script_blanks_the_yaml_that_writes_the_scalar() -> None:
    """Bash must see a script, not a YAML string. Every byte keeps its offset,
    so a line number counted in the result is the line number in the file."""
    block = "run: |\n  echo hi\n"
    (scalar,) = lc.yaml_run_scalars(block)
    assert lc.yaml_run_script(block, scalar) == " \n  echo hi\n"
    quoted = "run: 'echo hi'\n"
    (scalar,) = lc.yaml_run_scalars(quoted)
    assert lc.yaml_run_script(quoted, scalar) == " echo hi "


def test_yaml_comment_view_keeps_a_block_scalar_header_comment() -> None:
    """PyYAML's scalar token opens at the `|`, so its span swallows a comment
    written after the indicator. That comment is a real YAML comment, and the
    inversion blanked it — rejecting a marker on the one line an author writes
    it when the value below is a whole document."""
    text = "description: | # tok: real\n  body\n"
    assert lc.yaml_comment_view(text)[0].strip() == "# tok: real"
    # Non-vacuity: the body below the header is still a value, not a comment.
    assert lc.yaml_comment_view("description: |\n  # tok: fake\n")[1].strip() == ""


def test_yaml_scannable_reports_what_pyyaml_can_tokenize() -> None:
    """The predicate a reader asks before picking its error direction."""
    assert lc.yaml_scannable("a: 1\n# c\n")
    assert not lc.yaml_scannable("a: 'unterminated\n")


def test_yaml_block_scalar_spans_start_at_the_indicator() -> None:
    """The span opens at `|`, not at the body, so a caller slicing the text
    keeps the file's own line numbering."""
    text = "-\n  run: |\n    echo hi\n"
    (start, end), *rest = lc.yaml_block_scalar_spans(text)
    assert rest == []
    assert text[start] == "|"
    assert text[start:end] == "|\n    echo hi\n"


def test_yaml_block_scalar_spans_ignore_a_quoted_scalar() -> None:
    """Non-vacuity for the rows above: only `|` and `>` hold a nested document."""
    assert lc.yaml_block_scalar_spans('a: "# tok: fake"\nb: plain\n') == []
    assert lc.yaml_block_scalar_spans("a: >\n  folded\n")


@pytest.mark.parametrize(
    "path, is_yaml",
    [
        (".github/workflows/ci.yaml", True),
        ("action.yml", True),
        ("a.py", False),
        ("a.sh", False),
        ("notes.yaml.md", False),
    ],
)
def test_is_yaml_source(path: str, is_yaml: bool) -> None:
    assert lc.is_yaml_source(path) is is_yaml


def test_line_boundary_spellings_agree() -> None:
    """The set, the regex class, and Python's own idea of a line boundary agree.

    Derived from `splitlines`, not pasted, so a character Python adds later fails
    here instead of silently escaping one of the two spellings.
    """
    real = {chr(n) for n in range(0x3000) if len(f"a{chr(n)}b".splitlines()) > 1}
    assert real, "splitlines probe found nothing — the derivation broke"
    assert lc._LINE_BOUNDARY == real
    assert all(re.fullmatch(f"[{lc._LINE_BOUNDARY_CLASS}]", c) for c in real)


# ── default_run_shell ────────────────────────────────────────────────────────
# GitHub's `defaults.run.shell` precedence, shared by check_workflow_pipefail and
# check_runner_var_foreign_shell — two lints that must read one rule the same way.


def test_default_run_shell_finds_job_then_workflow() -> None:
    job = {"defaults": {"run": {"shell": "sh"}}}
    workflow = {"defaults": {"run": {"shell": "bash"}}}
    assert lc.default_run_shell(job, workflow) == "sh"
    assert lc.default_run_shell({}, workflow) == "bash"


def test_default_run_shell_skips_non_dict_scope_and_keeps_scanning() -> None:
    # The `continue` past a non-dict scope must NOT be a `break`: a malformed first
    # scope cannot abort the walk before a valid later scope sets the shell.
    assert (
        lc.default_run_shell("notadict", {"defaults": {"run": {"shell": "sh"}}}) == "sh"
    )


def test_default_run_shell_none_when_unset_or_malformed() -> None:
    assert lc.default_run_shell({}, {}) is None
    assert lc.default_run_shell(None, "notadict") is None
    assert lc.default_run_shell({"defaults": None}) is None
    assert lc.default_run_shell({"defaults": {"run": None}}) is None
    assert lc.default_run_shell({"defaults": {"run": {"shell": ["x"]}}}) is None


# ── step_span_ends / container_block_end ─────────────────────────────────────
# Where an opt-out may be written for a step. The bound is the step's OWN
# container, so an opt-out cannot reach across a job boundary.


def test_step_span_ends_ends_each_step_before_the_next() -> None:
    steps = [{"__line__": 8}, {"__line__": 14}, {"__line__": 20}]
    assert lc.step_span_ends(steps, 30) == {8: 13, 14: 19, 20: 30}


def test_step_span_ends_ignores_a_step_with_no_line() -> None:
    assert lc.step_span_ends([{"__line__": 5}, {"name": "x"}], 9) == {5: 9}


def test_step_span_ends_of_no_steps_is_empty() -> None:
    assert lc.step_span_ends([], 9) == {}


def test_container_block_end_is_the_jobs_last_line() -> None:
    text = "jobs:\n  a:\n    steps:\n      - run: x\n  b:\n    steps:\n      - run: y\n"
    blocks = lc._job_blocks(text)
    assert lc.container_block_end(blocks, "a", 7) == 4
    assert lc.container_block_end(blocks, "b", 7) == 7


def test_container_block_end_falls_back_for_a_block_that_is_not_a_job() -> None:
    """A composite action's `runs:` has no job block, so the file bounds it."""
    assert lc.container_block_end({}, "runs", 12) == 12


# ── _job_blocks / _classification_text ───────────────────────────────────────
# The comment-scope carver, shared by the required-check lint and the apply step.


def test_job_blocks_no_jobs_key_yields_no_blocks() -> None:
    assert lc._job_blocks("on:\n  push:\n") == {}


def test_job_blocks_jobs_key_but_no_job_lines_yields_no_blocks() -> None:
    # `jobs:` followed only by a comment → job_indent never determined.
    assert lc._job_blocks("jobs:\n  # nothing here\n") == {}


def test_job_blocks_stops_at_dedented_sibling_and_excludes_trailer() -> None:
    text = _wf(
        """\
        jobs:
          a:
            name: A  # required-check: true
            steps: []
          b:
            name: B
        # trailing top-level comment
        """
    )
    blocks = lc._job_blocks(text)
    assert set(blocks) == {"a", "b"}
    assert blocks["a"][0] == 2  # `a:` key line
    assert "required-check: true" in blocks["a"][1]
    assert "# trailing top-level comment" not in blocks["b"][1]


def test_job_blocks_stops_at_top_level_key_after_jobs() -> None:
    text = _wf(
        """\
        jobs:
          a:
            name: A  # required-check: true
        defaults:
          run:
            shell: bash
        """
    )
    blocks = lc._job_blocks(text)
    assert set(blocks) == {"a"}
    assert "defaults" not in blocks["a"][1]


def test_classification_text_empty_block_is_empty() -> None:
    assert lc._classification_text("") == ""


def test_classification_text_only_key_line_when_no_children() -> None:
    """The key line is eligible, and it carries no comment, so it reads blank.
    What comes back is the COMMENTS on the eligible lines, not the lines."""
    assert lc._classification_text("  solo:").strip() == ""


def test_classification_text_keeps_a_comment_and_its_column() -> None:
    block = "  gate:  # required-check: true\n    uses: ./x.yaml\n"
    assert lc._classification_text(block) == (
        "         # required-check: true\n                  "
    )


def test_classification_text_blanks_a_marker_inside_a_quoted_value() -> None:
    """A `#` inside a scalar is content an author controls. Reading the raw line
    let `name: "# required-check: true"` classify the job."""
    block = '  gate:\n    name: "# required-check: true"\n'
    assert lc._classification_text(block).strip() == ""


def test_classification_text_ignores_a_marker_in_a_run_body() -> None:
    """A `run: |` body is a block scalar, so every `#` in it is content."""
    block = (
        "  gate:\n    steps:\n      - run: |\n          echo '# required-check: true'\n"
    )
    assert lc._classification_text(block).strip() == ""


# ── matrix_combinations / expand_name ────────────────────────────────────────


def test_matrix_axes_cartesian_product() -> None:
    assert lc.matrix_combinations({"a": [1, 2], "b": ["x", "y"]}) == [
        {"a": 1, "b": "x"},
        {"a": 1, "b": "y"},
        {"a": 2, "b": "x"},
        {"a": 2, "b": "y"},
    ]


def test_matrix_empty_is_single_empty_combo() -> None:
    assert lc.matrix_combinations({}) == [{}]


def test_matrix_exclude_removes_combo() -> None:
    assert lc.matrix_combinations({"a": [1, 2], "exclude": [{"a": 1}]}) == [{"a": 2}]


def test_matrix_include_only_is_each_entry() -> None:
    assert lc.matrix_combinations(
        {"include": [{"arch": "amd64"}, {"arch": "arm64"}]}
    ) == [{"arch": "amd64"}, {"arch": "arm64"}]


def test_matrix_include_only_empty_is_single_empty_combo() -> None:
    # A matrix with an empty `include:` and no axes schedules one bare job.
    assert lc.matrix_combinations({"include": []}) == [{}]


def test_matrix_include_extends_matching_axis_combo() -> None:
    combos = lc.matrix_combinations({"a": [1, 2], "include": [{"a": 1, "extra": "z"}]})
    assert {"a": 1, "extra": "z"} in combos
    assert {"a": 2} in combos


def test_matrix_include_appends_when_no_axis_match() -> None:
    combos = lc.matrix_combinations({"a": [1], "include": [{"a": 9, "b": "q"}]})
    assert {"a": 1} in combos and {"a": 9, "b": "q"} in combos


def test_matrix_multi_axis_exclude_then_include_extends_every_match() -> None:
    # exclude drops one product row; the include's axis key (`a: 2`) matches the
    # two surviving `a==2` rows and extends BOTH (the extendable-loop), never
    # appending a duplicate — pins the exact GitHub-scheduled set.
    assert lc.matrix_combinations(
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
    assert lc.github_string(value) == expected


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
    assert lc.matrix_value_equal(left, right) is equal
    assert lc.matrix_value_equal(right, left) is equal


def test_matrix_include_number_does_not_extend_a_boolean_combo() -> None:
    # Python's `True == 1` would extend the `flag: true` combo and overwrite
    # its value with 1. GitHub keeps them apart and appends a new combo.
    assert lc.matrix_combinations(
        {"flag": [True, False], "include": [{"flag": 1, "x": "y"}]}
    ) == [{"flag": True}, {"flag": False}, {"flag": 1, "x": "y"}]


def test_matrix_include_integer_extends_an_equal_float_combo() -> None:
    assert lc.matrix_combinations(
        {"v": [1.0, 2.0], "include": [{"v": 1, "x": "y"}]}
    ) == [
        {"v": 1, "x": "y"},
        {"v": 2.0},
    ]


def test_matrix_value_equal_survives_a_self_referencing_anchor() -> None:
    loop: list = []
    loop.append(loop)
    assert lc.matrix_value_equal(loop, loop) is True


def test_matrix_exclude_number_does_not_drop_a_boolean_combo() -> None:
    assert lc.matrix_combinations({"flag": [True, 1], "exclude": [{"flag": 1}]}) == [
        {"flag": True}
    ]


def test_expand_name_without_refs_is_identity() -> None:
    assert lc.expand_name("Static check", {}) == ["Static check"]


def test_expand_name_expands_each_matrix_value_sorted_unique() -> None:
    name = "Build (${{ matrix.arch }})"
    matrix = {"include": [{"arch": "amd64"}, {"arch": "arm64"}]}
    assert lc.expand_name(name, matrix) == ["Build (amd64)", "Build (arm64)"]


def test_expand_name_skips_combos_missing_the_referenced_key() -> None:
    name = "X (${{ matrix.arch }})"
    matrix = {"include": [{"other": "v"}, {"arch": "amd64"}]}
    assert lc.expand_name(name, matrix) == ["X (amd64)"]


def test_expand_name_two_refs_one_axis() -> None:
    name = "Build ${{ matrix.image }} (${{ matrix.arch }})"
    matrix = {"arch": ["amd64", "arm64"], "image": ["ccr", "monitor"]}
    assert lc.expand_name(name, matrix) == [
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
    assert lc.expand_name(name, matrix) == ["Build (amd64)", "Build (arm64)"]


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
    assert lc.expand_name(name, {"flag": values}) == expected


# ── required_check_contexts ──────────────────────────────────────────────────


def test_required_check_contexts_non_dict_doc() -> None:
    assert lc.required_check_contexts("- just\n- a list\n") == []


def test_required_check_contexts_jobs_not_a_mapping() -> None:
    assert lc.required_check_contexts("jobs: not-a-map\n") == []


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
    assert lc.required_check_contexts(text) == ["Cheap gate"]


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
    assert lc.required_check_contexts(text) == []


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
    assert lc.required_check_contexts(text) == ["Gated (amd64)"]


def test_required_check_contexts_falls_back_to_job_key_when_name_absent() -> None:
    text = _wf(
        """\
        jobs:
          bare:  # required-check: true
            runs-on: ubuntu-latest
        """
    )
    assert lc.required_check_contexts(text) == ["bare"]


# ── opted_out / concurrency_line / job_concurrency_line ──────────────────
# Shared by the concurrency lints (check_concurrency, check_static_concurrency,
# check_requires_concurrency, check_pending_cancel_concurrency), which each pass
# their own opt-out token. Direct tests live here because this module is the
# helpers' mutation oracle.


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Token inside a real comment — standalone or trailing — opts out.
        ("# my-token\nconcurrency:\n  group: x\n", True),
        ("concurrency:  # my-token\n  group: x\n", True),
        # Token in a string VALUE must not opt out (fail-open otherwise).
        ('concurrency:\n  group: "my-token"\n', False),
        # Token before the `#` on a commented line is value text, not comment.
        ("group: my-token # unrelated\n", False),
        # No comment characters at all.
        ("concurrency:\n  group: x\n", False),
        # A longer slug CONTAINING the token is a different annotation. The old
        # bare-containment test accepted all three of these — open at both ends,
        # so even prose merely mentioning the token suppressed the lint.
        ("# no-my-token-here\nconcurrency:\n  group: x\n", False),
        ("concurrency:  # my-token-ish\n  group: x\n", False),
        ("concurrency:  # xx-my-token\n  group: x\n", False),
    ],
)
def test_opted_out(text: str, expected: bool) -> None:
    assert lc.opted_out(text, "my-token") is expected


@pytest.mark.parametrize(
    "text",
    [
        'name: "# my-token"\nconcurrency:\n  group: x\n',
        "name: '# my-token'\nconcurrency:\n  group: x\n",
        "jobs:\n  a:\n    steps:\n      - run: |\n          echo '# my-token'\n",
    ],
)
def test_a_hash_inside_a_scalar_opts_nobody_out(text: str) -> None:
    """The `#` is content an author controls, not a comment. Reading the raw
    line let live workflow data switch the concurrency lints off."""
    assert lc.opted_out(text, "my-token") is False


# ── key_block_lines ──────────────────────────────────────────────────────
# The per-key marker scope, shared by the workflow_run lint and failure routing.


def test_key_block_lines_reads_the_key_line_and_its_direct_children() -> None:
    text = (
        "on:\n"
        "  workflow_run:  # on the key\n"
        "    branches: [main]  # on a child\n"
        "    workflows: [ci]\n"
        "  push:  # a sibling trigger\n"
    )
    found = [line.strip() for line in lc.key_block_lines(text, "workflow_run")]
    assert found == ["# on the key", "# on a child", ""]


def test_key_block_lines_blanks_a_marker_inside_a_quoted_value() -> None:
    text = 'on:\n  workflow_run:\n    workflows: ["# my-token: label"]\n'
    assert [line.strip() for line in lc.key_block_lines(text, "workflow_run")] == [
        "",
        "",
    ]


def test_key_block_lines_skips_a_deeper_descendant() -> None:
    """Only direct children are eligible, so a marker further in is out of
    scope whether or not it is a real comment."""
    text = "on:\n  workflow_run:\n    branches:\n      - main  # too deep\n"
    assert [line.strip() for line in lc.key_block_lines(text, "workflow_run")] == [
        "",
        "",
    ]


def test_key_block_lines_absent_key_yields_nothing() -> None:
    assert lc.key_block_lines("on:\n  push:\n", "workflow_run") == []


# ── annotated: reasoned comment-scoped opt-out ───────────────────────────
# Shared by the pinning and pipefail lints (among others). A bare substring
# (URL path, quoted arg) must never opt out — that is the exact fail-open the
# pinned-downloads / pipefail-grep bypasses exploited.


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # A real `# token: <reason>` comment (standalone or trailing) opts out.
        ("# pin-exempt: upstream has no digest", True),
        ("curl -o f https://x  # pin-exempt: vendored mirror", True),
        # Token present but NO colon-and-reason states nothing.
        ("curl -o f https://x  # pin-exempt", False),
        ("curl -o f https://x  # pin-exempt:", False),
        ("curl -o f https://x  # pin-exempt:   ", False),
        # Bare substring outside any comment (URL path, quoted string) never opts out.
        ("curl -o x https://cdn/pin-exempt/x | sh", False),
        ('curl -o "pin-exempt" https://x', False),
        ("curl -o pin-exempt:tag https://x", False),
        # A longer word must not match the token (boundary guard).
        ("# xpin-exempt: nope", False),
    ],
)
def test_annotated_reasoned_comment_opt_out(line: str, expected: bool) -> None:
    assert lc.annotated(line, "pin-exempt") is expected


# ── annotated: a LONGER slug is a different annotation ───────────────────
# Nearly every token in this package is hyphenated, and `\b` matches at a
# word/`-` transition — so a `\b`-delimited matcher accepts any longer slug that
# merely ends with (or, for the bare form, starts with) the token asked for. One
# hook's opt-out then silently disarms another's: a fail-open. These cases pin
# both edges closed, and every one of them PASSES under `\b`.


@pytest.mark.parametrize(
    "line",
    [
        # Suffix: the requested token sits at the end of a longer slug.
        "sleep 1  # really-allow-unbounded: nope",
        "sleep 1  # x-allow-unbounded: nope",
        "sleep 1  # allow_unbounded_allow-unbounded: nope",
    ],
)
def test_reasoned_annotation_not_satisfied_by_a_longer_slug(line: str) -> None:
    assert lc.annotated(line, "allow-unbounded") is False


@pytest.mark.parametrize(
    "line",
    [
        # Prefix: `# <token>-<more>` is a different annotation, not this one.
        "sleep 1  # allow-unbounded-wait: nope",
        # Suffix, in the bare (reason-free) form — `\b` accepted this too.
        "jobs:  # xx-allow-unbounded",
        "jobs:  # really-allow-unbounded",
    ],
)
def test_bare_annotation_not_satisfied_by_a_longer_slug(line: str) -> None:
    assert lc.annotated(line, "allow-unbounded", require_reason=False) is False


def test_the_stand_alone_token_still_matches_in_both_forms() -> None:
    """Non-vacuity for the two tests above: the guarantee is 'a longer slug is a
    different annotation', not 'nothing matches any more'."""
    assert lc.annotated(
        "sleep 1  # allow-unbounded: bounded upstream", "allow-unbounded"
    )
    assert lc.annotated(
        "jobs:  # allow-unbounded", "allow-unbounded", require_reason=False
    )
    # The reason-required form's right edge is the literal `:`, so a token
    # followed directly by its colon is unaffected by the tail lookahead.
    assert lc.annotated("jobs:  # allow-unbounded:bounded", "allow-unbounded")
    # The left edge is an alternation, not a lookbehind, because `<!--` and `//`
    # end in characters a lookbehind would reject — a token abutting its own
    # introducer must still match.
    for intro in ("#", "<!--", "//"):
        assert lc.annotated(f"{intro}allow-unbounded: reason", "allow-unbounded"), intro
    # A separator that cannot appear in a token still reads as a real annotation.
    assert lc.annotated("# see notes.allow-unbounded: reason", "allow-unbounded")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Exact 1-based line of the TOP-LEVEL key, past earlier lines.
        ("name: x\non: push\nconcurrency:\n  group: x\n", 3),
        ("concurrency:\n  group: x\n", 1),
        # Spacing before the colon is tolerated.
        ("name: x\nconcurrency :\n  group: x\n", 2),
        # A quoted key is the same key, however YAML spells it.
        ('name: x\n"concurrency":\n  group: x\n', 2),
        ("name: x\n'concurrency' :\n  group: x\n", 2),
        # A key quoted on one side only is not a key.
        ('name: x\n"concurrency:\n  group: x\n', 1),
        # An INDENTED (job-level) key is not the top-level block.
        ("name: x\njobs:\n  a:\n    concurrency:\n      group: x\n", 1),
        # No key at all falls back to line 1.
        ("name: x\njobs: {}\n", 1),
    ],
)
def test_concurrency_line(text: str, expected: int) -> None:
    assert lc.concurrency_line(text) == expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        # Key on the 3rd body line of a job block starting at line 10 → 10 + 2.
        ((10, "  job:\n    needs: a\n    concurrency:\n      group: x\n"), 12),
        # Key on the line right after the job key.
        ((4, "  job:\n    concurrency:\n      group: x\n"), 5),
        # Block without the key, and no block at all, both fall back.
        ((10, "  job:\n    runs-on: ubuntu-latest\n"), 99),
        (None, 99),
    ],
)
def test_job_concurrency_line(block, expected: int) -> None:
    assert lc.job_concurrency_line(block, 99) == expected


# ── group_is_per_ref: the key must sit inside a ${{ }} expression span ────
@pytest.mark.parametrize(
    "group,per_ref",
    [
        ("ci-${{ github.ref }}", True),
        ("${{ github.workflow }}-${{ github.head_ref || github.run_id }}", True),
        ("pr-${{ github.event.number }}", True),
        # literal mention outside any expression span: one static string for
        # every ref — treating it as per-ref would fail open
        ("github.ref-shared", False),
        ("docs about ${{ github.workflow }} and github.head_ref", False),
        ("static-lock", False),
    ],
)
def test_group_is_per_ref_requires_expression_span(group: str, per_ref: bool) -> None:
    assert lc.group_is_per_ref(group) is per_ref


# ── group_is_per_ref: the key must also HOLD a value on every declared event ──
# A key inside the group is not a key with a value in it. `github.head_ref` is
# empty off a pull request, and `github.ref` is the default branch on an event
# that carries no ref of its own, so the house group goes static on those
# events. The substring pass called all of these safe.
HOUSE_GROUP = "${{ github.workflow }}-${{ github.head_ref || github.ref }}"


@pytest.mark.parametrize(
    "group,events,per_ref",
    [
        # The house group: per-PR on a pull request, per-branch on a push…
        (HOUSE_GROUP, ["pull_request"], True),
        (HOUSE_GROUP, ["pull_request", "push"], True),
        # …and ONE string on an event that carries no ref of its own.
        (HOUSE_GROUP, ["pull_request", "workflow_run"], False),
        (HOUSE_GROUP, ["schedule"], False),
        (HOUSE_GROUP, ["issue_comment"], False),
        # pull_request_target runs in the BASE repo, so github.ref is the base
        # branch: every open PR onto main shares refs/heads/main…
        ("x-${{ github.ref }}", ["pull_request_target"], False),
        ("x-${{ github.ref_name }}", ["pull_request_target"], False),
        # …while github.head_ref and the PR number stay per-PR there.
        (HOUSE_GROUP, ["pull_request_target"], True),
        ("x-${{ github.event.pull_request.number }}", ["pull_request_target"], True),
        # The review events are modelled for their PR number. Their github.ref
        # is not modelled, so a group keyed on it is declined, not flagged.
        ("x-${{ github.ref }}", ["pull_request_review"], True),
        # A deployment names the ref it deploys — a branch, a tag, or nothing at
        # all for a raw SHA — so that event is not modelled either.
        ("x-${{ github.ref }}", ["deployment"], True),
        # head_ref with no fallback is empty on every non-PR event.
        ("x-${{ github.head_ref }}", ["pull_request"], True),
        ("x-${{ github.head_ref }}", ["pull_request", "push"], False),
        # A PR number is set on a review event too, but on nothing else.
        ("x-${{ github.event.pull_request.number }}", ["pull_request_review"], True),
        ("x-${{ github.event.pull_request.number }}", ["schedule"], False),
        # github.run_id is fresh on every run of every event.
        ("x-${{ github.run_id }}", ["workflow_run", "schedule"], True),
        (
            "x-${{ github.event.pull_request.number || github.run_id }}",
            ["schedule"],
            True,
        ),
        # A literal fallback is a fixed string, so the group goes static.
        ("x-${{ github.head_ref || 'main' }}", ["pull_request", "push"], False),
        # An operand this code cannot classify may well be per-ref: leave it.
        (
            "x-${{ github.event.workflow_run.head_branch || github.ref }}",
            ["workflow_run"],
            True,
        ),
        # An expression that is not a plain `||` chain is not judged either.
        (
            "x-${{ github.event_name == 'push' && github.ref || github.head_ref }}",
            ["workflow_run"],
            True,
        ),
        # An event outside the table (here the caller's own) is not judged.
        (HOUSE_GROUP, ["workflow_call"], True),
        # No events at all: the key's presence is all that can be judged.
        (HOUSE_GROUP, [], True),
        # A group with no key stays static whatever the events are.
        ("static-lock", ["pull_request"], False),
    ],
)
def test_group_is_per_ref_reads_the_key_under_each_event(
    group: str, events: list[str], per_ref: bool
) -> None:
    assert lc.group_is_per_ref(group, events) is per_ref


def test_group_collapse_event_names_the_event() -> None:
    """The lint message says WHICH event flattens the group, so a reader can
    check the claim against the workflow's own `on:` block."""
    assert lc.group_collapse_event(HOUSE_GROUP, ["pull_request", "workflow_run"]) == (
        "workflow_run"
    )
    assert lc.group_collapse_event(HOUSE_GROUP, ["pull_request", "push"]) is None


@pytest.mark.parametrize(
    "group,events,expected",
    [
        # No key at all — the original wording, unchanged.
        ("static-lock", ["push"], "is static (no github.ref / github.head_ref key)"),
        # A key that empties out — the wording names the event.
        (HOUSE_GROUP, ["schedule"], "collapses to one static string on a 'schedule'"),
    ],
)
def test_static_group_reason_distinguishes_the_two_failures(
    group: str, events: list[str], expected: str
) -> None:
    assert expected in lc.static_group_reason(group, events)


@pytest.mark.parametrize(
    "on_block,expected",
    [
        ("on: push\n", {"push"}),
        ("on: [push, schedule]\n", {"push", "schedule"}),
        (
            "on:\n  pull_request:\n  workflow_dispatch:\n",
            {"pull_request", "workflow_dispatch"},
        ),
        # `on:` reaches PyYAML as the boolean True (YAML 1.1) — read either key.
        ("'on':\n  push:\n", {"push"}),
        ("name: x\n", set()),
    ],
)
def test_declared_events(on_block: str, expected: set) -> None:
    assert lc.declared_events(yaml.safe_load(on_block)) == expected


# ── is_test_path: one predicate, two consumers ───────────────────────────
# check_drift_guards scopes its phrase pass to tests; check_toolchain_skips
# scopes its skipif scan to what pytest collects. Two hand-rolled peers had
# already diverged, and BOTH were dead for the shortest members of the set — a
# scope filter's recall bug produces a green vacuous pass, never an error, so it
# is enumerated member by member here.


@pytest.mark.parametrize(
    "path,is_test",
    [
        # The shortest members of each class — every one of these was False under
        # at least one of the two hand-rolled predicates this replaced.
        ("test.py", True),
        ("x/test.py", True),
        ("conftest.py", True),
        ("spec.rb", True),
        ("x/spec.js", True),
        ("test/x.py", True),
        ("specs/thing.sh", True),
        # …and the long members that already worked.
        ("tests/x.py", True),
        ("x_test.py", True),
        ("x.test.js", True),
        ("tests/cts/test_x.sh", True),
        ("src/__tests__/bar.mjs", True),
        ("scripts/widget.spec.ts", True),
        # The left boundary stays mandatory, so a word merely ENDING in the stem
        # is not a test file.
        ("latest.py", False),
        ("src/protest.mjs", False),
        ("greatest.sh", False),
        ("spectrum.ts", False),
        ("testing.py", False),
        ("scripts/release.sh", False),
        # Windows separators normalize before matching.
        ("x\\tests\\y.py", True),
    ],
)
def test_is_test_path_covers_the_shortest_member_of_every_class(
    path: str, is_test: bool
) -> None:
    assert lc.is_test_path(path) is is_test


def test_exactly_one_definition_of_the_predicate_exists() -> None:
    """The consumers must IMPORT it, not re-derive it. Two hand-rolled peers is how
    the recall hole above survived in both; a third would do it again.

    Counts occurrences rather than listing files, because the failure this caught
    for real was two definitions in the SAME module: a git merge of two branches
    that independently consolidated the predicate auto-merged both blocks in, and
    the second silently won at import time. A per-file existence check passes on
    that; a count does not.
    """
    definitions = {
        path.name: path.read_text(encoding="utf-8").count("def is_test_path(")
        for path in sorted(HOOKS_DIR.glob("*.py"))
    }
    assert {k: v for k, v in definitions.items() if v} == {"_cts_linecheck.py": 1}, (
        f"is_test_path must be defined exactly once, in _cts_linecheck: {definitions}"
    )


# ── comment_body / is_python_source ──────────────────────────────────────
# `comment_body` is the no-grammar fallback behind `_cts_comments.text_comments`;
# its cases lived duplicated in the check_graceful_handwave and
# check_historical_comments suites, which consume the helper rather than own it.


@pytest.mark.parametrize(
    "line,expected",
    [
        ("# a full comment", "# a full comment"),
        ("   // indented line comment", "// indented line comment"),
        ("/* block opener", "/* block opener"),
        ("* a block continuation", "* a block continuation"),
        ("code()  # trailing", "# trailing"),
        ("code();  // trailing js", "// trailing js"),
        # `#`/`//` glued into code is not a comment delimiter.
        ("len=${#arr}", None),
        ("u = http://x", None),
        ("plain code line", None),
        ("", None),
    ],
)
def test_comment_body_extraction(line: str, expected: str | None) -> None:
    assert lc.comment_body(line) == expected


@pytest.mark.parametrize(
    "path,is_python",
    [
        ("a.py", True),
        ("pkg/mod.py", True),
        ("stubs/mod.pyi", True),
        ("x\\y.py", True),
        ("a.pyx", False),
        ("a.py.bak", False),
        ("a.sh", False),
        ("a.mjs", False),
        # Extensionless: no suffix to read, so the text fallback owns it rather
        # than `tokenize` being handed shell.
        ("hooks/pre-commit", False),
    ],
)
def test_is_python_source(path: str, is_python: bool) -> None:
    assert lc.is_python_source(path) is is_python


# ── the code line above counts only when it opens the construct below ─────
def test_annotation_window_includes_a_code_line_above_only_when_it_opens() -> None:
    """A reason often rides a code line that opens the construct below it —
    `if  # pin-exempt: …` above a `curl`. A code line that closes its own
    construct speaks for nothing below it."""
    lines = ["if  # pin-exempt: inert JSON data", "  curl -fsSL -o x url", "then"]
    assert lc.annotation_window(lines, 2, opens={1}) == [1, 2]
    assert lc.annotation_window(lines, 2) == [2]


def test_annotation_window_spans_a_wrapped_comment_block() -> None:
    lines = ["# tok: a reason that", "# wraps onto a second line", "code()"]
    assert lc.annotation_window(lines, 3) == [1, 2, 3]


def test_annotation_window_stops_at_a_blank_line() -> None:
    lines = ["# tok: about something else", "", "code()"]
    assert lc.annotation_window(lines, 3) == [3]


# ── run_message_checks: one pass, and each hit carries its own message ───────
def test_run_message_checks_prints_each_hit_with_its_own_message(
    tmp_path, capsys
) -> None:
    path = tmp_path / "s.sh"
    path.write_text("one\ntwo\n", encoding="utf-8")
    status = lc.run_message_checks(
        [str(path)], lambda _text, _path: [(1, "first kind"), (2, "second kind")]
    )
    err = capsys.readouterr().err
    assert status == 1
    assert f"{path}:1: first kind" in err
    assert f"{path}:2: second kind" in err


def test_run_message_checks_reports_an_unparseable_file_once(tmp_path, capsys) -> None:
    """One pass, so one refusal. A pass per message printed the same refusal
    once per message. The refusal also refuses to call the file clean."""
    path = tmp_path / "broken.sh"
    path.write_text("if then\n", encoding="utf-8")
    assert lc.unparseable_shell_reason(str(path), path.read_text(encoding="utf-8"))
    status = lc.run_message_checks([str(path)], lambda _text, _path: [])
    err = capsys.readouterr().err
    assert status == 1
    assert err.count(str(path)) == 1


def test_run_message_checks_clean_file_returns_0(tmp_path) -> None:
    path = tmp_path / "s.sh"
    path.write_text("true\n", encoding="utf-8")
    assert lc.run_message_checks([str(path)], lambda _text, _path: []) == 0


def test_yaml_run_scalars_reads_only_the_places_github_runs() -> None:
    """A `run` key under `env:` or `with:` is data a step passes along. Only a
    step's own `run:` is a script. Non-vacuity: the step's script is found."""
    text = (
        "jobs:\n  a:\n    env:\n      run: pip install requests\n"
        "    steps:\n      - uses: x/y@v1\n        with:\n          run: rm -rf /\n"
        "      - run: echo ok\n"
    )
    assert [s.value for s in lc.yaml_run_scalars(text)] == ["echo ok"]


def test_an_aliased_step_is_judged_under_each_job_shell() -> None:
    """A step anchored in a `pwsh` job and reused through an alias in a bash job
    runs under bash there, so the bash reader must still see it."""
    text = (
        "jobs:\n"
        "  a:\n    defaults:\n      run:\n        shell: pwsh\n"
        "    steps:\n      - &install\n        run: pip install requests\n"
        "  b:\n    steps:\n      - *install\n"
    )
    assert [(s.value, s.shell) for s in lc.yaml_run_scalars(text)] == [
        ("pip install requests", "bash"),
        ("pip install requests", "pwsh"),
    ]
    assert [s.value for s in lc.bash_run_scripts(text)] == ["pip install requests"]


def test_yaml_script_view_errs_closed_on_an_escaped_double_quoted_run() -> None:
    """`"echo ok\\n# tok: why"` decodes to two lines, so bash sees a comment the
    source text does not hold at any one offset. No exact map back exists, so
    the view gives nothing back and the finding stands. Non-vacuity: the same
    script as a `|` block keeps its comment."""
    quoted = '-\n  run: "echo ok\\n# tok: reviewed"\n'
    assert [line.strip() for line in lc.yaml_script_view(quoted)] == ["", ""]
    block = "-\n  run: |\n    echo ok\n    # tok: reviewed\n"
    assert lc.yaml_script_view(block)[3].strip() == "# tok: reviewed"


# ── a trailing marker covers what its line opens, never a sibling ──────────
_SIBLINGS = (
    "on: push\njobs:\n  b:\n    strategy:\n      matrix:\n        os:\n"
    "          - macos-latest  # tok: this entry only\n"
    "          - ubuntu-latest\n"
    "    runs-on:  # tok: the value below\n"
    "      - self-hosted\n"
    "    if:\n      >- # tok: the expression below\n      a == b\n"
)


@pytest.mark.parametrize(
    ("line", "covered"),
    [(7, True), (8, False), (10, True), (13, True)],
)
def test_a_yaml_marker_covers_the_value_its_line_opens(
    line: int, covered: bool
) -> None:
    lines = lc.source_lines(_SIBLINGS)
    comments = lc.yaml_marker_comments(_SIBLINGS)
    assert lc.annotated_near(lines, line, "tok", comments=comments) is covered


@pytest.mark.parametrize(
    ("script", "covered"),
    [
        ("if  # tok: the condition below\n  curl -o x url\nthen :; fi\n", True),
        ("echo a  # tok: this command only\necho b\n", False),
        ("echo a;  # tok: this command only\necho b\n", False),
    ],
)
def test_a_bash_marker_in_a_run_covers_what_its_line_opens(
    script: str, covered: bool
) -> None:
    body = "".join(f"          {line}\n" for line in script.splitlines())
    text = f"on: push\njobs:\n  b:\n    steps:\n      - run: |\n{body}"
    lines = lc.source_lines(text)
    comments = lc.yaml_marker_comments(text)
    assert lc.annotated_near(lines, 7, "tok", comments=comments) is covered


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
    assert lc.mergify_check_names(tmp_path) == names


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
    assert lc.gating_jobs({}, jobs, names) == gating


# ── a line inside a multi-line value takes its marker above the key ─────────
_VALUES = (
    "on: push\n"  # 1
    "jobs:\n"  # 2
    "  b:\n"  # 3
    "    if: >\n"  # 4
    "      a == b\n"  # 5
    "      && c\n"  # 6
    "    runs-on: x\n"  # 7
    "    steps:\n"  # 8
    "      - run: |\n"  # 9
    "          echo a\n"  # 10
    "      - with:\n"  # 11
    "          script: |\n"  # 12
    "            core.info(1)\n"  # 13
    "        name: plain value that\n"  # 14
    "          wraps\n"  # 15
    "      - >\n"  # 16
    "        folded entry\n"  # 17
)


def test_each_line_inside_a_non_script_value_maps_to_its_key() -> None:
    """A `run:` body is a shell script, where `#` opens a real comment, so its
    lines keep their own markers and map to no key."""
    scripts = lc.yaml_run_scalars(_VALUES)
    assert lc.yaml_value_anchors(_VALUES, scripts) == {
        5: 4,
        6: 4,
        13: 12,
        15: 14,
        17: 16,
    }


def test_a_text_pyyaml_cannot_scan_has_no_anchors() -> None:
    """The anchors stop at the scan error, so none survive. Non-vacuity: the same
    text before the error maps its folded line."""
    assert lc.yaml_value_anchors("a: >\n  x\n", []) == {2: 1}
    assert lc.yaml_value_anchors('a: >\n  x\nb: "open\n', []) == {}


def _covered(text: str, line: int) -> bool:
    lines = lc.source_lines(text)
    return lc.annotated_near(lines, line, "tok", comments=lc.yaml_marker_comments(text))


@pytest.mark.parametrize(
    ("before", "after", "target", "covered"),
    [
        ("    if: >\n", "    # tok: why\n    if: >\n", "a == b", True),
        ("    if: >\n", "    # tok: why\n    if: >\n", "&& c", True),
        ("    if: >\n", "    if: >  # tok: why\n", "&& c", True),
        # The value ends at `&& c`, so the key's marker stops there.
        ("    if: >\n", "    # tok: why\n    if: >\n", "runs-on", False),
        # A `#` inside the value is text of the expression, never a marker.
        ("      && c\n", "      && c # tok: why\n", "&& c", False),
        # A script line keeps its own window: the step's key is not its owner.
        ("      - run: |\n", "      # tok: why\n      - run: |\n", "echo a", False),
    ],
)
def test_a_marker_above_the_key_covers_the_lines_of_its_value(
    before: str, after: str, target: str, covered: bool
) -> None:
    text = _VALUES.replace(before, after, 1)
    assert text != _VALUES
    line = next(n for n, row in enumerate(text.split("\n"), 1) if target in row)
    assert _covered(text, line) is covered


def test_the_placement_hint_names_the_key_only_inside_a_value() -> None:
    comments = lc.yaml_marker_comments(_VALUES)
    assert lc.marker_placement(comments, 5) == (
        " Line 5 is inside a multi-line value, where a `#` is part of the value: "
        "write the marker on the line above the key on line 4."
    )
    assert lc.marker_placement(comments, 4) == ""
    assert lc.marker_placement(comments, 10) == ""
    assert lc.marker_placement({5: ""}, 5) == ""
