"""Tests for ci_truth_serum/check_workflow_pipefail.py, which bans an exit-code-masking
pipe in a GitHub Actions step whose shell lacks pipefail.

In such a step `cmd | tee log` exits with tee's status, so a failing `cmd` is green.
Each test redirects the module's directory constants, so this repo's own workflows
never reach a case.
"""

import subprocess
import sys
from pathlib import Path

import yaml

from tests._helpers import HOOKS_DIR, load_hook

SRC = HOOKS_DIR / "check_workflow_pipefail.py"
cwp = load_hook("check_workflow_pipefail.py", "check_workflow_pipefail")


def test_repo_root_is_the_current_working_directory():
    # pre-commit runs the lint from the consumer repo's root, so discovery hangs off
    # cwd. The other cases override these constants and would hide a wrong default.
    assert cwp.REPO_ROOT == Path.cwd()
    assert cwp.WORKFLOWS_DIR == Path.cwd() / ".github" / "workflows"
    assert cwp.ACTIONS_DIR == Path.cwd() / ".github" / "actions"


def _analyze(text: str) -> list[str]:
    # analyze() returns (line, message); the detection tests assert on messages.
    return [msg for _line, msg in cwp.analyze(yaml.safe_load(text))]


def _write(dirpath: Path, name: str, body: str) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / name
    path.write_text(body, encoding="utf-8")
    return path


# ── _is_posix_shell ──────────────────────────────────────────────────────
def test_is_posix_shell_default_is_bash():
    assert cwp._is_posix_shell(None) is True


def test_is_posix_shell_empty_string_is_default_bash():
    assert cwp._is_posix_shell("   ") is True


def test_is_posix_shell_accepts_known_shells():
    assert cwp._is_posix_shell("bash") is True
    assert cwp._is_posix_shell("sh -e {0}") is True
    assert cwp._is_posix_shell("/usr/bin/zsh {0}") is True


def test_is_posix_shell_rejects_non_shells():
    assert cwp._is_posix_shell("python") is False
    assert cwp._is_posix_shell("pwsh -Command") is False
    assert cwp._is_posix_shell("node {0}") is False


# ── _shell_has_pipefail ──────────────────────────────────────────────────
def test_shell_has_pipefail_default_and_bare_bash():
    assert cwp._shell_has_pipefail(None) is True
    assert cwp._shell_has_pipefail("bash") is True


def test_shell_has_pipefail_explicit_flag():
    assert cwp._shell_has_pipefail("bash -eo pipefail {0}") is True


def test_shell_has_pipefail_false_for_plain_sh_and_custom_bash():
    assert cwp._shell_has_pipefail("sh") is False
    assert cwp._shell_has_pipefail("bash -e {0}") is False


def test_shell_has_pipefail_string_below_bash_is_not_pipefail():
    # "aaa" sorts below "bash", so this kills the Eq->LtE mutant on the comparison.
    assert cwp._shell_has_pipefail("aaa") is False


# ── _pipelines (AST-based pipe detection) ────────────────────────────────
def test_pipelines_detects_real_pipe_only():
    assert cwp._pipelines("cat x | tee y\nfoo || bar\nbaz\n") == ["cat x | tee y"]


def test_pipelines_ignores_clobber_redirect_and_logical_or():
    assert cwp._pipelines("echo hi >| file") == []
    assert cwp._pipelines("foo || bar") == []


def test_pipelines_detects_fd_glued_and_pipe_amp():
    # `2>&1| tee` (FD redirect glued to the pipe) and `|&` are real masking pipes.
    assert cwp._pipelines("cmd 2>&1| tee y") == ["cmd 2>&1| tee y"]
    assert cwp._pipelines("cmd |& tee y") == ["cmd |& tee y"]


def test_pipelines_ignores_pipe_in_string_comment_and_heredoc():
    # A `|` in a string, a comment or a heredoc body is data, not a pipeline.
    assert cwp._pipelines('echo "a | b"') == []
    assert cwp._pipelines("echo a  # b | c") == []
    assert cwp._pipelines("cat <<EOF\na | b\nEOF\n") == []
    assert cwp._pipelines("cat <<'EOF'\na | b\nEOF\n") == []


def test_pipelines_keeps_intro_pipe_and_drops_body_pipe():
    # A pipe on the heredoc INTRO line applies to the command. The body's `|` is data.
    assert cwp._pipelines("cat <<EOF | tee\nbody | x\nEOF\nreal | tee\n") == [
        "cat <<EOF | tee",
        "real | tee",
    ]


def test_pipelines_reports_source_order():
    # `_check_script` quotes the FIRST pipe, so the order matters.
    assert cwp._pipelines("alpha | tee a\nbeta | tee b") == [
        "alpha | tee a",
        "beta | tee b",
    ]


# ── _sets_pipefail (AST-based `set -o pipefail` detection) ────────────────
def test_sets_pipefail_true_only_for_a_real_set_command():
    assert cwp._sets_pipefail("set -o pipefail\na | b") is True
    assert cwp._sets_pipefail("set -euo pipefail\na | b") is True  # flag bundle


def test_sets_pipefail_false_for_disable_comment_and_heredoc_body():
    # `set +o pipefail` DISABLES it. A comment and a heredoc body are not commands.
    assert cwp._sets_pipefail("set +o pipefail\na | b") is False
    assert cwp._sets_pipefail("# set -o pipefail\na | b") is False
    assert cwp._sets_pipefail("cat <<EOF\nset -o pipefail\nEOF") is False


# ── _allow_optout (AST-based comment detection) ──────────────────────────
def test_allow_optout_true_only_for_a_real_shell_comment():
    assert cwp._allow_optout("cat x | tee y  # allow-no-pipefail: intended") is True
    # In a string / heredoc body the marker is data, not a comment — must not opt out.
    assert cwp._allow_optout('echo "allow-no-pipefail"\ncat x | tee y') is False
    assert (
        cwp._allow_optout("cat <<EOF\nallow-no-pipefail\nEOF\ncat x | tee y") is False
    )


# ── shell quoting that hides a real pipe from a character scan ────────────
def test_blindspot_escaped_quote_pipe_is_now_flagged():
    # The escaped `\"` does not close the string, so `| tee y` is a real pipe.
    assert cwp._check_script(r'echo "a\"" | tee y', "sh", "loc") != []


def test_blindspot_ansi_c_string_pipe_is_now_flagged():
    # `$'\''` is one ANSI-C literal quote, so the pipe after it is real.
    assert cwp._check_script("foo $'\\'' | tee y", "sh", "loc") != []


def test_blindspot_nested_substitution_pipe_text_is_exact():
    # The report quotes the command verbatim, nested `"` included.
    out = cwp._check_script('echo "$(cat "$f")" | tee y', "sh", "loc")
    assert len(out) == 1 and '$(cat "$f")' in out[0]


def test_blindspot_backtick_substitution_pipe_text_is_exact():
    out = cwp._check_script('x=`echo "a"` | tee y', "sh", "loc")
    assert len(out) == 1 and '`echo "a"`' in out[0]


# ── _check_script ────────────────────────────────────────────────────────
def test_check_script_skips_non_string_and_non_shell():
    assert cwp._check_script(None, None, "loc") == []
    assert cwp._check_script("a | b", "python", "loc") == []


def test_check_script_safe_when_pipefail_present():
    assert cwp._check_script("a | b", "bash", "loc") == []  # shell has pipefail
    assert cwp._check_script("set -o pipefail\na | b", "sh", "loc") == []  # command
    assert cwp._check_script("set -euo pipefail\na | b", "sh", "loc") == []  # bundle
    assert (
        cwp._check_script("a | b  # allow-no-pipefail: bounded input", "sh", "loc")
        == []
    )


def test_check_script_comment_mention_of_pipefail_does_not_whitelist():
    # A bare "pipefail" word in a comment is NOT `set -o pipefail`.
    out = cwp._check_script("# no pipefail wanted here\ncat x | tee y", "sh", "loc")
    assert len(out) == 1 and "cat x | tee y" in out[0]


def test_check_script_set_plus_o_pipefail_does_not_whitelist():
    out = cwp._check_script("set +o pipefail\ncat x | tee y", "sh", "loc")
    assert len(out) == 1


def test_check_script_pipefail_inside_heredoc_does_not_whitelist():
    # `set -o pipefail` in a heredoc BODY is data, not a command.
    script = "cat <<EOF\nset -o pipefail\nEOF\nreal | tee y"
    out = cwp._check_script(script, "sh", "loc")
    assert len(out) == 1 and "real | tee y" in out[0]


def test_check_script_no_false_positive_on_multiline_quote_or_heredoc():
    assert cwp._check_script('echo "a | b\nc"', "sh", "loc") == []
    assert cwp._check_script("cat <<EOF\ndata | more\nEOF", "sh", "loc") == []


def test_check_script_no_false_positive_on_pipe_inside_quoted_heredoc():
    # A `|` inside a quoted-delimiter heredoc body is data, not a pipe.
    assert cwp._check_script("cat <<'EOF'\ndata | more\nEOF", "sh", "loc") == []
    assert cwp._check_script('cat <<"EOF"\ndata | more\nEOF', "sh", "loc") == []


def test_check_script_flags_real_pipe_outside_quoted_heredoc():
    # Non-vacuity for the test above: a real pipe AFTER the heredoc still fires.
    out = cwp._check_script("cat <<'EOF'\na | b\nEOF\nreal | tee y", "sh", "loc")
    assert len(out) == 1 and "real | tee y" in out[0]


def test_allow_optout_only_counts_a_real_comment():
    # A marker in a string or a heredoc body must not disable the check.
    assert cwp._allow_optout("cat x | tee y  # allow-no-pipefail: intended") is True
    assert cwp._allow_optout('echo "allow-no-pipefail"\ncat x | tee y') is False
    assert (
        cwp._allow_optout("cat <<EOF\nallow-no-pipefail\nEOF\ncat x | tee y") is False
    )


def test_check_script_string_borne_optout_does_not_whitelist():
    # The quoted `allow-no-pipefail` is data, so the pipe below it still fires.
    out = cwp._check_script('echo "allow-no-pipefail"\ncat x | tee y', "sh", "loc")
    assert len(out) == 1 and "cat x | tee y" in out[0]


def test_check_script_comment_optout_whitelists():
    # Non-vacuity: the SAME marker in a real trailing comment does opt out.
    assert (
        cwp._check_script("cat x | tee y  # allow-no-pipefail: ok", "sh", "loc") == []
    )


def test_check_script_safe_when_no_pipe():
    assert cwp._check_script("echo hi\nfoo || bar", "sh", "loc") == []


def test_check_script_flags_unguarded_pipe():
    out = cwp._check_script("cat x | tee y", "sh", "job j (run)")
    assert len(out) == 1
    assert "job j (run): pipes (`cat x | tee y`)" in out[0]
    assert "set -o pipefail" in out[0]


def test_check_script_reports_the_first_pipe_line():
    # The message must quote the FIRST pipe, not the last.
    out = cwp._check_script("alpha | tee a\nbeta | tee b", "sh", "loc")
    assert len(out) == 1
    assert "`alpha | tee a`" in out[0]
    assert "beta" not in out[0]


# ── _iter_steps ──────────────────────────────────────────────────────────
def test_iter_steps_non_list_is_empty():
    assert cwp._iter_steps(None, {}, {}) == []


def test_iter_steps_skips_non_dict_and_pure_uses_steps():
    steps = ["not-a-dict", {"uses": "actions/checkout@v4"}]
    assert cwp._iter_steps(steps, {}, {}) == []


def test_iter_steps_skips_non_dict_step_and_keeps_scanning():
    # A stray scalar must not hide the real run step that follows it.
    # Hand-built dicts carry no `__line__`, so the step line is None.
    steps = ["not-a-dict", {"run": "a | b", "shell": "sh"}]
    assert cwp._iter_steps(steps, {}, {}) == [(None, "a | b", "sh", "run")]


def test_iter_steps_extracts_runcmd_as_pipefail_less():
    steps = [{"with": {"runCmd": "bash x | tee y"}}]
    assert cwp._iter_steps(steps, {}, {}) == [(None, "bash x | tee y", "sh", "runCmd")]


def test_iter_steps_run_uses_step_shell_over_default():
    workflow = {"defaults": {"run": {"shell": "bash"}}}
    steps = [{"run": "a | b", "shell": "sh"}]
    assert cwp._iter_steps(steps, workflow, {}) == [(None, "a | b", "sh", "run")]


def test_iter_steps_run_falls_back_to_default_shell():
    workflow = {"defaults": {"run": {"shell": "sh"}}}
    steps = [{"run": "a | b"}]
    assert cwp._iter_steps(steps, workflow, {}) == [(None, "a | b", "sh", "run")]


# ── analyze ──────────────────────────────────────────────────────────────
def test_analyze_non_dict_doc():
    assert cwp.analyze("just a string") == []
    assert cwp.analyze(None) == []


def test_analyze_flags_runcmd_tee_without_pipefail():
    doc = "jobs:\n  j:\n    steps:\n      - with:\n          runCmd: bash s.sh | tee log\n"
    out = _analyze(doc)
    assert len(out) == 1 and "runCmd" in out[0]


def test_analyze_clean_when_runcmd_sets_pipefail():
    doc = (
        "jobs:\n  j:\n    steps:\n      - with:\n"
        "          runCmd: 'set -o pipefail; bash s.sh | tee log'\n"
    )
    assert _analyze(doc) == []


def test_analyze_default_run_pipe_is_safe():
    # No explicit shell → GitHub's default bash has pipefail → not flagged.
    assert _analyze("jobs:\n  j:\n    steps:\n      - run: cat x | grep y\n") == []


def test_analyze_skips_non_dict_jobs_and_missing_jobs():
    assert cwp.analyze({"jobs": {"j": "not-a-dict"}}) == []
    assert cwp.analyze({"name": "x"}) == []


def test_analyze_non_dict_job_does_not_abort_remaining_jobs():
    # A malformed first job must not hide a real violation in a later job.
    doc = {
        "jobs": {
            "j1": "not-a-dict",
            "j2": {"steps": [{"run": "cat x | tee y", "shell": "sh"}]},
        }
    }
    out = [msg for _line, msg in cwp.analyze(doc)]
    assert len(out) == 1 and "job j2 (run)" in out[0]


def test_analyze_flags_composite_action_sh_pipe():
    doc = (
        "name: a\nruns:\n  using: composite\n  steps:\n"
        "    - run: cat x | tee y\n      shell: sh\n"
    )
    out = _analyze(doc)
    assert len(out) == 1 and "composite action (run)" in out[0]


# ── check_file ───────────────────────────────────────────────────────────
def test_check_file_reads_and_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(cwp, "REPO_ROOT", tmp_path)
    path = _write(
        tmp_path / ".github" / "workflows",
        "bad.yaml",
        "jobs:\n  j:\n    steps:\n      - run: cat x | tee y\n        shell: sh\n",
    )
    out = cwp.check_file(path)
    assert len(out) == 1
    line, message = out[0]
    assert line == 4  # the `- run: cat x | tee y` step line
    assert "job j (run)" in message


def test_check_file_reports_unparseable_yaml(tmp_path):
    # Input that does not parse must not read as "no violations".
    path = _write(tmp_path, "broken.yaml", "key: [unterminated\n")
    out = cwp.check_file(path)
    assert len(out) == 1
    line, message = out[0]
    assert line is None
    assert "could not parse as YAML" in message


# ── workflow_files ───────────────────────────────────────────────────────
def test_workflow_files_includes_actions_dir(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    _write(wf, "a.yaml", "on:\n  push:\n")
    actions = tmp_path / ".github" / "actions" / "x"
    _write(actions, "action.yml", "name: x\n")
    monkeypatch.setattr(cwp, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(cwp, "ACTIONS_DIR", tmp_path / ".github" / "actions")
    assert {p.name for p in cwp.workflow_files()} == {"a.yaml", "action.yml"}


def test_workflow_files_skips_absent_actions_dir(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    _write(wf, "a.yaml", "on:\n  push:\n")
    monkeypatch.setattr(cwp, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(cwp, "ACTIONS_DIR", tmp_path / "nonexistent")
    assert [p.name for p in cwp.workflow_files()] == ["a.yaml"]


# ── main ─────────────────────────────────────────────────────────────────
def _point_at(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cwp, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cwp, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(cwp, "ACTIONS_DIR", tmp_path / "nonexistent")
    return wf


def test_main_returns_zero_when_clean(tmp_path, monkeypatch, capsys):
    wf = _point_at(tmp_path, monkeypatch)
    _write(wf, "ok.yaml", "jobs:\n  j:\n    steps:\n      - run: cat x | grep y\n")
    assert cwp.main() == 0
    assert "ERROR" not in capsys.readouterr().out


def test_main_reports_and_fails_on_violation(tmp_path, monkeypatch, capsys):
    wf = _point_at(tmp_path, monkeypatch)
    _write(
        wf,
        "bad.yaml",
        "jobs:\n  j:\n    steps:\n      - with:\n          runCmd: x | tee y\n",
    )
    assert cwp.main() == 1
    out = capsys.readouterr().out
    assert "::error file=.github/workflows/bad.yaml,line=4::" in out
    assert "1 pipefail violation(s) found" in out


def test_run_as_main_exits_nonzero_on_violation(tmp_path):
    # The `__main__` guard must fire `sys.exit(main())`. REPO_ROOT is cwd, so the real
    # script runs with cwd set to a tree that holds one violating workflow.
    _write(
        tmp_path / ".github" / "workflows",
        "bad.yaml",
        "jobs:\n  j:\n    steps:\n      - with:\n          runCmd: x | tee y\n",
    )
    result = subprocess.run(
        [sys.executable, str(SRC)], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "1 pipefail violation(s) found" in result.stdout
