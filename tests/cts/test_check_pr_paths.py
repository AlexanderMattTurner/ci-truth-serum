"""Tests for ci_truth_serum/check_pr_paths.py — the pre-commit lint that bans a
workflow-level ``paths:``/``branches:`` filter on
``pull_request``/``pull_request_target`` triggers (which silently strands a
required check at "Expected — Waiting").

Drives the module's functions directly so every branch (trigger location, the
YAML-shape guards, the opt-out comment, the actions/-dir glob, and main()'s exit
code) is asserted in isolation. Workflow discovery is redirected at the module's
dir constants so the real repo's workflows never leak into a case.
"""

from pathlib import Path

from tests._helpers import load_hook

cpp = load_hook("check_pr_paths.py", "check_pr_paths")


def _write(dirpath: Path, name: str, body: str) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / name
    path.write_text(body, encoding="utf-8")
    return path


# ── locate_trigger ───────────────────────────────────────────────────────
def test_locate_trigger_reports_line_and_no_opt_out():
    text = "name: x\non:\n  pull_request:\n    paths: [a]\n"
    assert cpp.locate_trigger(text, "pull_request", cpp.OPT_OUT) == (3, False)


def test_locate_trigger_detects_opt_out_comment():
    text = f"on:\n  pull_request:  # {cpp.OPT_OUT}\n    paths: [a]\n"
    assert cpp.locate_trigger(text, "pull_request", cpp.OPT_OUT) == (2, True)


def test_locate_trigger_ignores_a_hash_inside_a_quoted_value():
    """A `#` inside a quoted scalar is CONTENT, not a comment. The workflow's
    own author writes its `branches:` list, so honouring one would let that
    author take the workflow out of required-check classification."""
    text = f'on:\n  pull_request:\n    branches: ["# {cpp.OPT_OUT}"]\n'
    assert cpp.locate_trigger(text, "pull_request", cpp.OPT_OUT) == (2, False)


def test_locate_trigger_missing_trigger_defaults_to_line_one():
    assert cpp.locate_trigger("on:\n  push:\n", "pull_request", cpp.OPT_OUT) == (
        1,
        False,
    )


# ── remediation ──────────────────────────────────────────────────────────
def test_remediation_paths_family_points_at_decide_job():
    msg = cpp.remediation("paths", "pull_request")
    assert msg.startswith("paths: under pull_request:")
    assert "decide job" in msg and cpp.OPT_OUT in msg


def test_remediation_branch_family_names_the_stacked_pr_trap():
    msg = cpp.remediation("branches", "pull_request")
    assert msg.startswith("branches: under pull_request:")
    assert "stacked PR" in msg and "drop the branch filter" in msg


# ── check_file ───────────────────────────────────────────────────────────
VIOLATION = "name: x\non:\n  pull_request:\n    paths:\n      - 'src/**'\njobs: {}\n"
PATHS_IGNORE = "name: x\non:\n  pull_request:\n    paths-ignore: [docs]\njobs: {}\n"
BRANCHES = "name: x\non:\n  pull_request:\n    branches: [main]\njobs: {}\n"
BRANCHES_IGNORE = (
    "name: x\non:\n  pull_request:\n    branches-ignore: ['wip/**']\njobs: {}\n"
)
# A required-check workflow filtered only by event types (not paths/branches)
# always fires, so it is clean.
CLEAN = "on:\n  pull_request:\n    types: [opened, synchronize]\njobs: {}\n"


def test_check_file_flags_paths_under_pull_request(tmp_path):
    path = _write(tmp_path, "wf.yaml", VIOLATION)
    found = cpp.check_file(path)
    assert found is not None
    line, message = found
    assert line == 3
    assert "paths: under pull_request:" in message and cpp.OPT_OUT in message


def test_check_file_flags_paths_ignore_under_pull_request(tmp_path):
    # paths-ignore hangs a required check identically to paths: a PR touching
    # only ignored paths skips the workflow, so the check never reports.
    found = cpp.check_file(_write(tmp_path, "wf.yaml", PATHS_IGNORE))
    assert found is not None
    line, message = found
    assert line == 3
    assert "paths-ignore: under pull_request:" in message


def test_check_file_flags_branches_under_pull_request(tmp_path):
    # A branches filter strands a stacked PR whose base isn't listed — GitHub
    # never re-fires the workflow when the base retargets on the parent's merge.
    found = cpp.check_file(_write(tmp_path, "wf.yaml", BRANCHES))
    assert found is not None
    line, message = found
    assert line == 3
    assert "branches: under pull_request:" in message
    assert "stacked PR" in message and cpp.OPT_OUT in message


def test_check_file_flags_branches_ignore_under_pull_request(tmp_path):
    found = cpp.check_file(_write(tmp_path, "wf.yaml", BRANCHES_IGNORE))
    assert found is not None
    line, message = found
    assert line == 3
    assert "branches-ignore: under pull_request:" in message


def test_check_file_passes_trigger_without_filter(tmp_path):
    assert cpp.check_file(_write(tmp_path, "wf.yaml", CLEAN)) is None


def test_check_file_respects_opt_out(tmp_path):
    body = f"on:\n  pull_request:  # {cpp.OPT_OUT}\n    paths: [x]\njobs: {{}}\n"
    assert cpp.check_file(_write(tmp_path, "wf.yaml", body)) is None


def test_check_file_respects_opt_out_for_paths_ignore(tmp_path):
    body = f"on:\n  pull_request:  # {cpp.OPT_OUT}\n    paths-ignore: [x]\njobs: {{}}\n"
    assert cpp.check_file(_write(tmp_path, "wf.yaml", body)) is None


def test_check_file_respects_opt_out_for_branches(tmp_path):
    body = f"on:\n  pull_request:  # {cpp.OPT_OUT}\n    branches: [main]\njobs: {{}}\n"
    assert cpp.check_file(_write(tmp_path, "wf.yaml", body)) is None


def test_check_file_reports_malformed_yaml(tmp_path):
    # An unparseable workflow is reported as a violation (line None), not a crash.
    found = cpp.check_file(_write(tmp_path, "wf.yaml", "on: [pull_request\njobs: {\n"))
    assert found is not None
    line, message = found
    assert line is None
    assert "could not parse as YAML" in message


def test_check_file_ignores_non_mapping_document(tmp_path):
    assert cpp.check_file(_write(tmp_path, "wf.yaml", "- a\n- b\n")) is None


def test_check_file_ignores_non_mapping_triggers(tmp_path):
    # `on: push` — the bareword `on` parses as True (YAML 1.1); value is a scalar.
    assert cpp.check_file(_write(tmp_path, "wf.yaml", "on: push\n")) is None


def test_check_file_ignores_null_trigger_config(tmp_path):
    # `pull_request:` with no mapping body → cfg is None, not a dict.
    body = "on:\n  pull_request:\n  push:\njobs: {}\n"
    assert cpp.check_file(_write(tmp_path, "wf.yaml", body)) is None


def test_check_file_flags_pull_request_target(tmp_path):
    body = "on:\n  pull_request_target:\n    paths: [x]\njobs: {}\n"
    found = cpp.check_file(_write(tmp_path, "wf.yaml", body))
    assert found is not None
    assert "pull_request_target" in found[1]


def test_check_file_flags_branches_on_pull_request_target(tmp_path):
    body = "on:\n  pull_request_target:\n    branches: [main]\njobs: {}\n"
    found = cpp.check_file(_write(tmp_path, "wf.yaml", body))
    assert found is not None
    assert "branches: under pull_request_target:" in found[1]


# ── workflow_files ───────────────────────────────────────────────────────
def test_workflow_files_collects_workflows_and_actions(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    actions = tmp_path / ".github" / "actions"
    _write(wf, "a.yaml", "on:\n  push:\n")
    _write(wf, "b.yml", "on:\n  push:\n")
    _write(actions / "setup", "action.yaml", "name: s\n")
    _write(actions / "other", "action.yml", "name: o\n")
    monkeypatch.setattr(cpp, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(cpp, "ACTIONS_DIR", actions)
    files = cpp.workflow_files()
    assert files == sorted(files)  # returns a path-sorted list
    assert sorted(p.name for p in files) == [
        "a.yaml",
        "action.yaml",
        "action.yml",
        "b.yml",
    ]


def test_workflow_files_skips_absent_actions_dir(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    _write(wf, "a.yaml", "on:\n  push:\n")
    monkeypatch.setattr(cpp, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(cpp, "ACTIONS_DIR", tmp_path / "nonexistent")
    assert [p.name for p in cpp.workflow_files()] == ["a.yaml"]


# ── main ─────────────────────────────────────────────────────────────────
def _point_at(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cpp, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cpp, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(cpp, "ACTIONS_DIR", tmp_path / "nonexistent")
    return wf


def test_main_returns_zero_when_clean(tmp_path, monkeypatch, capsys):
    wf = _point_at(tmp_path, monkeypatch)
    _write(wf, "ok.yaml", CLEAN)
    assert cpp.main() == 0
    assert "ERROR" not in capsys.readouterr().out


def test_main_reports_and_fails_on_violation(tmp_path, monkeypatch, capsys):
    wf = _point_at(tmp_path, monkeypatch)
    _write(wf, "bad.yaml", VIOLATION)
    _write(wf, "ok.yaml", CLEAN)
    assert cpp.main() == 1
    out = capsys.readouterr().out
    assert "::error file=.github/workflows/bad.yaml,line=3::" in out
    assert "1 violation(s) found" in out


def test_main_reports_paths_ignore_violation(tmp_path, monkeypatch, capsys):
    wf = _point_at(tmp_path, monkeypatch)
    _write(wf, "bad.yaml", PATHS_IGNORE)
    assert cpp.main() == 1
    out = capsys.readouterr().out
    assert "::error file=.github/workflows/bad.yaml,line=3::" in out
    assert "paths-ignore: under pull_request:" in out


def test_main_reports_branches_violation(tmp_path, monkeypatch, capsys):
    wf = _point_at(tmp_path, monkeypatch)
    _write(wf, "bad.yaml", BRANCHES)
    assert cpp.main() == 1
    out = capsys.readouterr().out
    assert "::error file=.github/workflows/bad.yaml,line=3::" in out
    assert "branches: under pull_request:" in out
