"""Tests for ci_truth_serum/run_tier.py — the per-tier aggregate runner that lets a
consumer enable a whole tier (check-tier1/2/extras) with one id.

Two layers:
  * a **contract** test pinning the in-code TIERS registry to the live
    `.pre-commit-hooks.yaml` (every Python check sits in exactly the tier its
    name prefix declares; only `check-absolute-symlinks`, a shell hook, is
    unaggregated), so a newly added hook can't silently escape its tier; and
  * functional tests of `matches`/`selected_files`/`run_check`/`main` (file
    routing, the report naming the members that had no file to scan, exit-code
    aggregation, the usage guard), driven through a real subprocess against a
    tmp repo.
"""

import sys
import threading
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import pytest
import yaml

import ci_truth_serum.run_tier as package_rt
from tests._helpers import REPO_ROOT, load_hook, unscanned_note


def _run(argv):
    """rt.main's effective exit code: 0 on a plain return, N on `raise SystemExit(N)`."""
    try:
        rt.main(argv)
    except SystemExit as exc:
        return exc.code
    return 0


rt = load_hook("run_tier.py", "run_tier")

MANIFEST = yaml.safe_load(
    (REPO_ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
)

# Map a name-prefix (the manifest encodes the tier in `name:`) to a TIERS key.
PREFIX_TIER = {
    "honesty": "1",
    "identity": "1",
    "security": "1",
    "opinionated": "2",
    "extra": "extras",
}
# Hooks intentionally left out of every aggregate, each enabled on its own:
# `check-absolute-symlinks` (a language:script shell hook, not a Python module),
# `check-lockstep-pins` (config-driven; hard-errors without per-repo `--pair`
# args), `check-env-symmetry` (a whole-tree scan needing a per-project
# `--prefix` arg no aggregate can supply), and `check-bash32-portability`
# (judges every file it gets, so it needs the consumer's own `files:`), and
# `check-stale-opt-out` (it runs the covered checks again, so an aggregate that
# held it would run them twice).
UNAGGREGATED = {
    "check-stale-opt-out",
    "check-absolute-symlinks",
    "check-lockstep-pins",
    "check-env-symmetry",
    "check-bash32-portability",
}


def _python_member_hooks() -> list[dict]:
    """Manifest hooks that are individual Python lints (not the aggregates, not the shell hook)."""
    return [
        h
        for h in MANIFEST
        if h["entry"].startswith("python -m ci_truth_serum.")
        and not h["entry"].startswith("python -m ci_truth_serum.run_tier")
        and not h["entry"].startswith("python -m ci_truth_serum.run_selection")
    ]


# ── contract: registry ⇄ manifest ────────────────────────────────────────
def test_registry_covers_every_python_hook_in_its_declared_tier():
    registry = {(tier, mod) for tier, members in rt.TIERS.items() for mod, _ in members}
    expected = set()
    for hook in _python_member_hooks():
        if hook["id"] in UNAGGREGATED:
            continue
        prefix = hook["name"].split(":", 1)[0]
        module = hook["entry"].split()[-1].removeprefix("ci_truth_serum.")
        expected.add((PREFIX_TIER[prefix], module))
    assert registry == expected


def test_unaggregated_hooks_exist_and_appear_in_no_tier():
    # check-absolute-symlinks must exist, be a script hook, and appear in no tier;
    # check-lockstep-pins and check-env-symmetry must exist, demand their args,
    # and appear in no tier.
    symlinks = next(h for h in MANIFEST if h["id"] == "check-absolute-symlinks")
    assert symlinks["entry"].endswith(".sh") and symlinks["language"] == "script"
    lockstep = next(h for h in MANIFEST if h["id"] == "check-lockstep-pins")
    assert lockstep["entry"] == "python -m ci_truth_serum.check_lockstep_pins"
    assert lockstep["pass_filenames"] is False and lockstep["always_run"] is True
    env_symmetry = next(h for h in MANIFEST if h["id"] == "check-env-symmetry")
    assert env_symmetry["entry"].startswith(
        "python -m ci_truth_serum.check_env_symmetry"
    )
    all_modules = {mod for members in rt.TIERS.values() for mod, _ in members}
    assert "check_absolute_symlinks" not in all_modules
    assert "check_lockstep_pins" not in all_modules
    assert "check_env_symmetry" not in all_modules


def test_every_aggregate_id_has_a_tier():
    aggregate_tiers = {
        h["entry"].split()[-1]
        for h in MANIFEST
        if h["entry"].startswith("python -m ci_truth_serum.run_tier")
    }
    assert aggregate_tiers == set(rt.TIERS)


# ── matches ───────────────────────────────────────────────────────────────
def test_matches_shell(tmp_path):
    p = tmp_path / "s.sh"
    p.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    assert rt.matches(str(p), rt.SHELL) is True
    assert rt.matches(str(p), rt.PYTHON) is False


def test_matches_python(tmp_path):
    p = tmp_path / "m.py"
    p.write_text("x = 1\n", encoding="utf-8")
    assert rt.matches(str(p), rt.PYTHON) is True


def test_matches_dockerfile(tmp_path):
    p = tmp_path / "Dockerfile"
    p.write_text("FROM scratch\n", encoding="utf-8")
    assert rt.matches(str(p), rt.DOCKERFILE) is True
    assert rt.matches(str(p), rt.SHELL_OR_DOCKERFILE) is True


def test_matches_shell_or_dockerfile_accepts_shell(tmp_path):
    p = tmp_path / "x.bash"
    p.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    assert rt.matches(str(p), rt.SHELL_OR_DOCKERFILE) is True


def test_matches_shell_or_workflow_yaml(tmp_path):
    sh = tmp_path / "s.sh"
    sh.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    assert rt.matches(str(sh), rt.SHELL_OR_WORKFLOW_YAML) is True
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name in ("ci.yaml", "ci.yml"):
        p = wf / name
        p.write_text("jobs: {}\n", encoding="utf-8")
        assert rt.matches(str(p), rt.SHELL_OR_WORKFLOW_YAML) is True, name
    other_yaml = tmp_path / "data.yaml"
    other_yaml.write_text("x: 1\n", encoding="utf-8")
    assert rt.matches(str(other_yaml), rt.SHELL_OR_WORKFLOW_YAML) is False


def test_matches_markdown(tmp_path):
    p = tmp_path / "notes.md"
    p.write_text("# heading\n", encoding="utf-8")
    assert rt.matches(str(p), rt.MARKDOWN) is True
    assert rt.matches(str(p), rt.COMMENTED_CODE) is False


def test_matches_commented_code_accepts_each_language(tmp_path):
    for name, body in [
        ("s.sh", "#!/usr/bin/env bash\n"),
        ("m.py", "x = 1\n"),
        ("j.js", "let x = 1;\n"),
        ("t.ts", "let x = 1;\n"),
    ]:
        p = tmp_path / name
        p.write_text(body, encoding="utf-8")
        assert rt.matches(str(p), rt.COMMENTED_CODE) is True, name
        assert rt.matches(str(p), rt.PROSE_OR_COMMENTED_CODE) is True, name


def test_matches_drift_accepts_python_js_ts_shell_only(tmp_path):
    for name, body in [
        ("m.py", "x = 1\n"),
        ("c.test.mjs", "test('x', () => {});\n"),
        ("j.js", "let x = 1;\n"),
        ("t.ts", "let x = 1;\n"),
        ("s.sh", "#!/usr/bin/env bash\n"),
    ]:
        p = tmp_path / name
        p.write_text(body, encoding="utf-8")
        assert rt.matches(str(p), rt.DRIFT) is True, name
    md = tmp_path / "notes.md"
    md.write_text("# heading\n", encoding="utf-8")
    assert rt.matches(str(md), rt.DRIFT) is False


def test_matches_prose_or_commented_code_accepts_prose(tmp_path):
    for name in ("notes.md", "doc.rst"):
        p = tmp_path / name
        p.write_text("text\n", encoding="utf-8")
        assert rt.matches(str(p), rt.PROSE_OR_COMMENTED_CODE) is True, name
    p = tmp_path / "Dockerfile"
    p.write_text("FROM scratch\n", encoding="utf-8")
    assert rt.matches(str(p), rt.PROSE_OR_COMMENTED_CODE) is False


# ── selected_files / run_check ────────────────────────────────────────────
def test_a_content_lint_with_no_file_of_its_kind_cannot_run(tmp_path):
    """None, not an empty list: the caller must tell 'nothing to scan' from a
    pass, because both would otherwise be exit 0."""
    p = tmp_path / "m.py"
    p.write_text("x = 1\n", encoding="utf-8")
    assert rt.selected_files(rt.SHELL, [str(p)]) is None


def test_a_content_lint_receives_only_the_files_of_its_kind(tmp_path):
    py = tmp_path / "m.py"
    py.write_text("x = 1\n", encoding="utf-8")
    sh = tmp_path / "s.sh"
    sh.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    assert rt.selected_files(rt.SHELL, [str(py), str(sh)]) == [str(sh)]


def test_a_workflow_lint_ignores_the_files_and_still_runs():
    """It self-discovers `.github/*`, so it takes no arguments and is never the
    skipped case, whatever the commit touched."""
    assert rt.selected_files(rt.WORKFLOW, ["ignored.py"]) == []
    assert rt.selected_files(rt.WORKFLOW, []) == []


def test_run_check_spawns_the_module_with_its_files(monkeypatch):
    captured = {}

    class _Done:
        returncode = 0

        stdout = b""

        stderr = b""

    def _fake(cmd, check, capture_output=False):
        captured["cmd"] = cmd
        return _Done()

    monkeypatch.setattr(rt.subprocess, "run", _fake)
    assert rt.run_check("check_pr_paths", []) == (0, b"", b"")
    assert captured["cmd"][1:] == ["-m", "ci_truth_serum.check_pr_paths"]


def test_run_check_reports_the_module_exit_code(monkeypatch):
    class _Done:
        returncode = 1
        stdout = b""
        stderr = b""

    monkeypatch.setattr(
        rt.subprocess, "run", lambda cmd, check, capture_output=False: _Done()
    )
    assert rt.run_check("check_pr_paths", []) == (1, b"", b"")


# ── main ──────────────────────────────────────────────────────────────────
def test_main_rejects_unknown_tier(capsys):
    assert _run(["nope"]) == 2
    assert "usage: run_tier" in capsys.readouterr().err


def test_main_rejects_missing_tier(capsys):
    assert _run([]) == 2


# ── --skip ────────────────────────────────────────────────────────────────
def test_skip_removes_named_member(tmp_path, monkeypatch):
    # A shell file triggers both SHELL members in tier 1 (check_exit_suppression
    # and check_stderr_suppression). Skipping one should leave the other called.
    shell_file = tmp_path / "s.sh"
    shell_file.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")

    called: list[str] = []

    class _Done:
        returncode = 0

        stdout = b""

        stderr = b""

    def _fake(cmd, check, capture_output=False):
        # cmd = [sys.executable, "-m", "ci_truth_serum.<module>", ...]
        called.append(cmd[2].removeprefix("ci_truth_serum."))
        return _Done()

    monkeypatch.setattr(rt.subprocess, "run", _fake)
    # A per-file member never reaches `subprocess.run` — `run_tier` calls it in
    # this interpreter so the members of one file share its parse. Both routes
    # are recorded, so the question this test asks ("is the peer still run?")
    # is answered whichever route runs the peer.
    monkeypatch.setattr(
        rt, "run_in_process", lambda module, argv: called.append(module) or 0
    )
    rc = _run(["1", "--skip", "check_exit_suppression", str(shell_file)])
    assert rc == 0
    assert "check_exit_suppression" not in called
    # check_stderr_suppression is a SHELL peer that was NOT skipped
    assert "check_stderr_suppression" in called


def test_skip_unknown_name_exits_nonzero(capsys):
    rc = _run(["1", "--skip", "check_does_not_exist"])
    assert rc == 2
    assert "check_does_not_exist names no check in this pack" in capsys.readouterr().err


@pytest.mark.parametrize("spelling", ["check_cwd_scoped_git", "check-cwd-scoped-git"])
def test_a_check_from_another_tier_is_named_with_the_hook_that_runs_it(
    capsys, spelling
):
    """A consumer put an extras check under the tier 2 hook. The check exists, so
    the error says where it runs instead of calling it unknown."""
    assert _run(["2", "--skip", spelling]) == 2
    err = capsys.readouterr().err
    assert "error: not in tier '2':" in err
    assert (
        "check_cwd_scoped_git runs in tier 'extras'; pass it to `check-extras`" in err
    )


def test_a_hook_id_spelling_skips_like_the_module_name(tmp_path, monkeypatch):
    called = _record_argv(monkeypatch)
    shell_file = tmp_path / "x.sh"
    shell_file.write_text("echo hi\n", encoding="utf-8")
    assert _run(["1", "--skip", "check-exit-suppression", str(shell_file)]) == 0
    assert "check_exit_suppression" not in called


def test_a_misspelled_flag_is_not_a_filename(capsys):
    """`--skp <name>` read as two paths would run the tier with the check the
    caller meant to drop still in it."""
    rc = _run(["1", "--skp", "check_exit_suppression"])
    assert rc == 2
    assert "unknown option" in capsys.readouterr().err


def test_skip_without_argument_exits_nonzero(capsys):
    rc = _run(["1", "--skip"])
    assert rc == 2
    assert "requires an argument" in capsys.readouterr().err


# ── --check-arg ───────────────────────────────────────────────────────────
def _record_argv(monkeypatch) -> dict[str, list[str]]:
    """Capture the argv each member subprocess would have received."""
    seen: dict[str, list[str]] = {}

    class _Done:
        returncode = 0

        stdout = b""

        stderr = b""

    def _fake(cmd, check, capture_output=False):
        seen[cmd[2].removeprefix("ci_truth_serum.")] = cmd[3:]
        return _Done()

    monkeypatch.setattr(rt.subprocess, "run", _fake)
    # Same reason as `test_skip_removes_named_member`: a per-file member is run
    # in process, so its argv has to be recorded there to be seen at all.
    monkeypatch.setattr(
        rt, "run_in_process", lambda module, argv: seen.__setitem__(module, argv) or 0
    )
    return seen


def test_check_arg_reaches_only_its_member_and_precedes_the_files(
    tmp_path, monkeypatch
):
    shell_file = tmp_path / "s.sh"
    shell_file.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    seen = _record_argv(monkeypatch)

    rc = _run(
        [
            "2",
            "--check-arg",
            "check_retry_loop=--wrapper=retry_cmd",
            "--check-arg",
            "check_retry_loop=--retry-helper=bin/lib/retry.bash",
            str(shell_file),
        ]
    )

    assert rc == 0
    assert seen["check_retry_loop"] == [
        "--wrapper=retry_cmd",
        "--retry-helper=bin/lib/retry.bash",
        str(shell_file),
    ]
    # A SHELL peer in the same tier gets the files and none of the flags.
    assert seen["check_curl_retry"] == [str(shell_file)]


def test_check_arg_reaches_a_workflow_member_that_takes_no_files(monkeypatch):
    """A WORKFLOW member self-discovers `.github/*` and is passed no files, so
    its flags are the whole argv."""
    seen = _record_argv(monkeypatch)

    rc = _run(
        ["2", "--check-arg", "check_failure_notifier_coverage=--require-notifier"]
    )

    assert rc == 0
    assert seen["check_failure_notifier_coverage"] == ["--require-notifier"]


def test_a_config_file_gives_its_member_flags_ahead_of_check_arg(tmp_path, monkeypatch):
    """`.ci-truth-serum.toml` in the hook's directory configures a member by hook id,
    and a `--check-arg` for the same member follows the configured flags."""
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-retry-loop]\nargs = ["--wrapper=retry_cmd"]\n', encoding="utf-8"
    )
    shell_file = tmp_path / "s.sh"
    shell_file.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    seen = _record_argv(monkeypatch)

    rc = _run(
        [
            "2",
            "--check-arg",
            "check_retry_loop=--retry-helper=lib.bash",
            str(shell_file),
        ]
    )

    assert rc == 0
    assert seen["check_retry_loop"] == [
        "--wrapper=retry_cmd",
        "--retry-helper=lib.bash",
        str(shell_file),
    ]
    assert seen["check_curl_retry"] == [str(shell_file)]


def test_a_config_file_that_names_no_aggregated_check_exits_nonzero(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-retry-lop]\nargs = ["--wrapper=x"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    _record_argv(monkeypatch)

    assert _run(["2"]) == 2
    assert "[checks.check-retry-lop] names no check" in capsys.readouterr().err


def test_check_arg_for_a_check_outside_the_tier_exits_nonzero(capsys):
    rc = _run(["1", "--check-arg", "check_retry_loop=--flag"])
    assert rc == 2
    assert (
        "check_retry_loop runs in tier '2'; pass it to `check-tier2`"
        in capsys.readouterr().err
    )


def test_check_arg_without_an_equals_exits_nonzero(capsys):
    """`--check-arg check_retry_loop --wrapper=x` would otherwise read the
    check name as the flag and the flag as a filename."""
    rc = _run(["2", "--check-arg", "check_retry_loop"])
    assert rc == 2
    assert "<check>=<flag>" in capsys.readouterr().err


def test_check_arg_with_an_empty_half_exits_nonzero(capsys):
    rc = _run(["2", "--check-arg", "check_retry_loop="])
    assert rc == 2
    assert "<check>=<flag>" in capsys.readouterr().err


def test_check_arg_without_argument_exits_nonzero(capsys):
    rc = _run(["2", "--check-arg"])
    assert rc == 2
    assert "requires an argument" in capsys.readouterr().err


def test_check_arg_on_a_skipped_check_exits_nonzero(capsys):
    """Silently dropping the flags would leave the caller believing they
    configured a check that never ran."""
    rc = _run(
        [
            "2",
            "--skip",
            "check_retry_loop",
            "--check-arg",
            "check_retry_loop=--wrapper=retry_cmd",
        ]
    )
    assert rc == 2
    assert "--skip removes" in capsys.readouterr().err


def test_a_flag_value_may_itself_contain_an_equals(tmp_path, monkeypatch):
    """The split is on the FIRST `=`, so `--wrapper=a=b` survives intact."""
    shell_file = tmp_path / "s.sh"
    shell_file.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    seen = _record_argv(monkeypatch)

    assert (
        _run(["2", "--check-arg", "check_retry_loop=--wrapper=a=b", str(shell_file)])
        == 0
    )
    assert seen["check_retry_loop"][0] == "--wrapper=a=b"


def _tmp_repo_with_pr_paths_violation(tmp_path: Path) -> Path:
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    # A paths: filter on pull_request — a Tier 1 (check-pr-paths) violation.
    (wf / "bad.yaml").write_text(
        "name: x\non:\n  pull_request:\n    paths: ['src/**']\njobs: {}\n",
        encoding="utf-8",
    )
    return tmp_path


def test_main_tier1_flags_a_real_violation(tmp_path, monkeypatch):
    # Real subprocess wiring: run_tier shells out to the installed hooks package,
    # which self-discovers .github/workflows under cwd.
    repo = _tmp_repo_with_pr_paths_violation(tmp_path)
    monkeypatch.chdir(repo)
    assert _run(["1"]) == 1


def test_a_hand_run_with_no_files_says_which_checks_did_not_run(
    tmp_path, monkeypatch, capsys
):
    """The failure this note exists to prevent. `run_tier 1` with no arguments
    runs every workflow lint and exits 0, so the run reads as a clean tier while
    every content lint sat out. The note is the only thing that says otherwise."""
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ok.yaml").write_text(
        "name: x\non:\n  push:\n    branches: [main]\n  pull_request:\njobs: {}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    # The start marker is printed only under Actions, and it names every member
    # that runs. Set here rather than left to the ambient environment, so this
    # exercises the same output a CI run produces — the gap that let two of
    # these assertions reach CI red while passing locally.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert _run(["1"]) == 0
    err = capsys.readouterr().err
    assert "did not run" in err
    note = unscanned_note(err)
    # Names each one, so the reader can see the shell lints are the gap.
    assert "check_exit_suppression" in note
    assert "check_pinned_base_images" in note
    # A workflow lint DID run, so it must not be named as unscanned.
    assert "check_pr_paths" not in note
    # The command that scans the whole tree, which is the remedy.
    assert "git ls-files -z | xargs -0" in err


def test_the_whole_tree_remedy_is_absent_when_files_were_passed(
    tmp_path, monkeypatch, capsys
):
    """A repository with no Dockerfile leaves the Dockerfile lint unscanned even
    on a whole-tree run. Naming it is right; telling the caller to scan the whole
    tree is not, because that is what they just did."""
    monkeypatch.setattr(
        rt,
        "TIERS",
        {"1": [("check_pinned_base_images", rt.DOCKERFILE)]},
    )
    py = tmp_path / "m.py"
    py.write_text("x = 1\n", encoding="utf-8")
    assert _run(["1", str(py)]) == 0
    err = capsys.readouterr().err
    assert "check_pinned_base_images" in err
    assert "git ls-files" not in err


def test_a_run_that_scans_every_member_prints_no_note(monkeypatch, capsys):
    """Non-vacuity for the note: it must be absent when nothing sat out, or it
    would be noise on every run and get ignored."""
    monkeypatch.setattr(rt, "TIERS", {"1": [("check_pr_paths", rt.WORKFLOW)]})

    class _Done:
        returncode = 0

        stdout = b""

        stderr = b""

    monkeypatch.setattr(
        rt.subprocess, "run", lambda cmd, check, capture_output=False: _Done()
    )
    assert _run(["1"]) == 0
    assert "did not run" not in capsys.readouterr().err


def test_a_skipped_member_is_not_reported_as_unscanned(monkeypatch, capsys):
    """`--skip` is the caller's own choice, already visible in their command, so
    listing it as unscanned would bury the members they did not choose."""
    monkeypatch.setattr(
        rt,
        "TIERS",
        {"1": [("check_pr_paths", rt.WORKFLOW), ("check_exit_suppression", rt.SHELL)]},
    )

    class _Done:
        returncode = 0

        stdout = b""

        stderr = b""

    monkeypatch.setattr(
        rt.subprocess, "run", lambda cmd, check, capture_output=False: _Done()
    )
    assert _run(["1", "--skip", "check_exit_suppression"]) == 0
    assert "did not run" not in capsys.readouterr().err


def test_main_tier1_passes_on_clean_repo(tmp_path, monkeypatch):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    # Clean: a branches filter on PUSH is ignored (only pull_request is checked),
    # and the pull_request trigger itself carries no paths/branches filter.
    (tmp_path / ".github" / "workflows" / "ok.yaml").write_text(
        "name: x\non:\n  push:\n    branches: [main]\n  pull_request:\njobs: {}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert _run(["1"]) == 0


# ── run_in_process ────────────────────────────────────────────────────────────
# The per-file pass runs its members here rather than in a subprocess, which is
# what lets them share a file's parse. The subprocess it replaced gave failure
# isolation for free, so these pin what this function must do instead.


class _Stub:
    """A member module whose `main` does whatever the test needs."""

    def __init__(self, main):
        self.main = main


def _stub_module(monkeypatch, main):
    monkeypatch.setattr(rt.importlib, "import_module", lambda name: _Stub(main))


def test_run_in_process_reports_the_members_own_status(monkeypatch):
    _stub_module(monkeypatch, lambda argv: 0)
    assert rt.run_in_process("anything", ["a.py"]) == 0
    _stub_module(monkeypatch, lambda argv: 1)
    assert rt.run_in_process("anything", ["a.py"]) == 1


def test_run_in_process_passes_the_argv_through(monkeypatch):
    seen = []
    _stub_module(monkeypatch, lambda argv: seen.append(argv) or 0)
    rt.run_in_process("anything", ["--flag", "a.py"])
    assert seen == [["--flag", "a.py"]]


@pytest.mark.parametrize(
    ("code", "status"),
    [(0, 0), (None, 0), (1, 1), (2, 2), ("a message", 1)],
    ids=str,
)
def test_run_in_process_maps_a_members_exit_code(monkeypatch, code, status):
    """`run_file_cli` exits 2 for a usage error and 1 for findings, and a member
    that completes exits 0. The code survives as it is, because the gate clears
    only a 1 that findings explain: a 2 read as a 1 could be cleared."""

    def _exit(argv):
        raise SystemExit(code)

    _stub_module(monkeypatch, _exit)
    assert rt.run_in_process("anything", ["a.py"]) == status


def test_a_message_exit_prints_its_message_as_the_interpreter_does(monkeypatch, capsys):
    def _exit(argv):
        raise SystemExit("error: the config names no such file")

    _stub_module(monkeypatch, _exit)
    assert rt.run_in_process("anything", ["a.py"]) == 1
    assert capsys.readouterr().err == "error: the config names no such file\n"


def test_a_raising_member_is_a_failure_and_still_prints_its_traceback(
    monkeypatch, capsys
):
    """The subprocess printed the traceback and left the other members to run.
    Swallowing it here would turn a crashing check into a silent pass."""

    def _boom(argv):
        raise RuntimeError("boom")

    _stub_module(monkeypatch, _boom)
    assert rt.run_in_process("anything", ["a.py"]) == 1
    assert "RuntimeError: boom" in capsys.readouterr().err


def test_a_member_that_cannot_be_imported_is_a_failure_not_an_abort(
    monkeypatch, capsys
):
    """The import runs inside the isolation boundary too.

    A member whose module fails to import — a missing dependency, a failure at
    import time — used to end the whole tier, because the import sat above the
    `try`. The subprocess it replaced recorded that member as failed and let
    every other member run.
    """

    def _no_module(name):
        raise ImportError("no module named " + name)

    monkeypatch.setattr(rt.importlib, "import_module", _no_module)
    assert rt.run_in_process("anything", ["a.py"]) == 1
    assert "ImportError" in capsys.readouterr().err


def test_one_broken_member_does_not_stop_the_per_file_pass(monkeypatch, capsys):
    """The isolation property, end to end: the member after a raising one runs."""
    ran = []

    def _import(name):
        module = name.removeprefix("ci_truth_serum.")
        if module == "breaks":

            def _boom(argv):
                raise RuntimeError("boom")

            return _Stub(_boom)
        return _Stub(lambda argv: ran.append((module, argv)) or 0)

    monkeypatch.setattr(rt.importlib, "import_module", _import)
    seconds: dict[str, float] = {}
    members = [("breaks", ["a.py"]), ("runs", ["a.py"])]
    assert rt.run_per_file(members, ["a.py"], {}, seconds) == 1
    assert ran == [("runs", ["a.py"])]
    assert "RuntimeError: boom" in capsys.readouterr().err
    # Both members are timed, including the one that raised.
    assert set(seconds) == {"breaks", "runs"}


# ── run_whole_list ────────────────────────────────────────────────────────────


def test_whole_list_output_is_written_before_the_pool_drains(monkeypatch):
    """A member's findings reach the log when IT finishes, not when the last one does.

    Actions cancels the capped job this runner exists for, and the members run
    with their output captured rather than inherited. Holding every member's
    output until the pool drains therefore loses every finding already in hand —
    the inherited streams this replaced showed them as they were produced.

    The stream is a stub that notes the write as it happens. Polling a capture
    with `readouterr` would not do: it reads, then truncates, so a write landing
    between the two is lost and the test fails with the runner correct.
    """
    released = threading.Event()
    fast_written = threading.Event()

    class _Stream:
        def __init__(self) -> None:
            self.buffer = self

        def write(self, data: bytes) -> int:
            if b"fast finding" in data:
                fast_written.set()
            return len(data)

        def flush(self) -> None:
            pass

    def _fake_run(module, argv):
        if module == "slow":
            # Finishes only once the test has seen the fast member's output.
            released.wait(timeout=10)
            return rt.CheckRun(0, b"", b"slow finding\n")
        return rt.CheckRun(0, b"", b"fast finding\n")

    monkeypatch.setattr(rt, "run_check", _fake_run)
    monkeypatch.setattr(sys, "stdout", _Stream())
    monkeypatch.setattr(sys, "stderr", _Stream())

    seconds: dict[str, float] = {}
    members = [("fast", ["a.sh"]), ("slow", ["b.sh"])]
    done = []
    worker = threading.Thread(
        target=lambda: done.append(rt.run_whole_list(members, seconds))
    )
    worker.start()
    try:
        seen_first = fast_written.wait(timeout=10)
    finally:
        released.set()
        worker.join(timeout=10)

    assert seen_first, (
        "the fast member's finding did not reach stderr until the slow member "
        "finished, so a job cancelled at its cap would print neither"
    )
    assert done == [0]


# ── the per-file pass across worker processes ─────────────────────────────────
# `run_per_file` cuts the files into slices and runs each slice in a spawned
# worker. The worker re-imports this module by name, so these tests drive the
# package module, not the `load_hook` copy the rest of this file uses: a function
# `pickle` cannot find by its module name cannot reach a worker at all.


def _real_pool_spy(monkeypatch) -> list[int]:
    """Force the parallel path and record each real pool it builds.

    The serial fallback prints the same bytes, so a test that only compares
    output would stay green if the pool never started. The caller asserts the
    list is not empty."""
    monkeypatch.setattr(package_rt, "PARALLEL_MIN_FILES", 2)
    monkeypatch.setattr(package_rt, "workers", lambda: 2)
    real_pool = package_rt.ProcessPoolExecutor
    built: list[int] = []

    def _spy(**kwargs):
        built.append(kwargs["max_workers"])
        return real_pool(**kwargs)

    monkeypatch.setattr(package_rt, "ProcessPoolExecutor", _spy)
    return built


def _parallel_tree(tmp_path: Path) -> list[str]:
    """Enough shell files to cross `PARALLEL_MIN_FILES`, every third one with a
    finding for each member, and a clean file between them."""
    files = []
    for index in range(40):
        path = tmp_path / f"s{index:02}.sh"
        body = 'mkdir -p "$d"\nv=$(cmd || echo x)\n' if index % 3 == 0 else "true\n"
        path.write_text(body, encoding="utf-8")
        files.append(str(path))
    return files


def test_the_parallel_pass_prints_what_the_serial_pass_prints(
    tmp_path, monkeypatch, capsys
):
    files = _parallel_tree(tmp_path)
    members = [("check_bare_mkdir", files), ("check_echo_fallback", files)]

    serial: dict[str, float] = {}
    serial_rc = package_rt._run_files(
        members, files, {}, serial, package_rt.Gate({}, None), package_rt.Tally()
    )
    expected = capsys.readouterr()

    pools = _real_pool_spy(monkeypatch)
    parallel: dict[str, float] = {}
    parallel_rc = package_rt.run_per_file(members, files, {}, parallel)
    got = capsys.readouterr()

    assert pools == [2], "the pass fell back to the serial loop"
    assert len(expected.err.splitlines()) == 28, "the fixture must produce findings"
    assert (parallel_rc, got.out, got.err) == (serial_rc, expected.out, expected.err)
    assert set(parallel) == set(serial) == {"check_bare_mkdir", "check_echo_fallback"}


def test_the_parallel_pass_holds_findings_to_the_baseline_as_the_serial_does(
    tmp_path, monkeypatch, capsys
):
    """The gate is pickled into each worker and the tallies are merged back, so
    a baseline must clear the same findings there as in the serial loop."""
    monkeypatch.chdir(tmp_path)
    files = _parallel_tree(tmp_path)
    members = [("check_bare_mkdir", files), ("check_echo_fallback", files)]
    recorded = package_rt.Tally()
    package_rt._run_files(
        members, files, {}, {}, package_rt.Gate({}, None, update=True), recorded
    )
    baseline = {module: dict(paths) for module, paths in recorded.observed.items()}
    del baseline["check_bare_mkdir"]["s00.sh"]
    gate = package_rt.Gate({}, baseline)
    capsys.readouterr()

    serial = package_rt.Tally()
    serial_rc = package_rt._run_files(members, files, {}, {}, gate, serial)
    expected = capsys.readouterr()

    pools = _real_pool_spy(monkeypatch)
    parallel = package_rt.Tally()
    parallel_rc = package_rt.run_per_file(members, files, {}, {}, gate, parallel)
    got = capsys.readouterr()

    assert pools == [2], "the pass fell back to the serial loop"
    assert serial_rc == parallel_rc == 1
    assert [line for line in got.err.splitlines() if ".sh:" in line] == [
        f"{files[0]}:1: " + next(iter(recorded.observed["check_bare_mkdir"]["s00.sh"]))
    ]
    assert (got.out, got.err) == (expected.out, expected.err)
    assert parallel.observed == serial.observed == recorded.observed
    assert parallel.suppressed == serial.suppressed == recorded.suppressed - 1


def test_a_worker_that_dies_ends_the_tier(tmp_path, monkeypatch):
    """A worker killed mid-slice (a segfault in a C parser) must not read as a
    pass. The pool reports it by raising, and nothing here may catch that."""

    class _DyingPool:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def map(self, *_args, **_kwargs):
            raise BrokenProcessPool("a worker died")

    monkeypatch.setattr(package_rt, "ProcessPoolExecutor", _DyingPool)
    monkeypatch.setattr(package_rt, "PARALLEL_MIN_FILES", 2)
    monkeypatch.setattr(package_rt, "workers", lambda: 2)
    files = _parallel_tree(tmp_path)
    with pytest.raises(BrokenProcessPool):
        package_rt.run_per_file([("check_bare_mkdir", files)], files, {}, {})


def test_chunks_are_contiguous_and_cover_every_file():
    files = [f"f{i}" for i in range(10)]
    chunks = rt._chunks(files, 4)
    assert chunks == [
        ["f0", "f1", "f2"],
        ["f3", "f4", "f5"],
        ["f6", "f7"],
        ["f8", "f9"],
    ]
    assert rt._chunks(["a"], 4) == [["a"]]


class _Merged:
    """One of two streams writing into a single shared log, the way pre-commit
    reads a hook: stderr merged into stdout's pipe."""

    def __init__(self, log: list[tuple[str, str]], name: str) -> None:
        self._log, self._name = log, name
        self.encoding, self.errors = "utf-8", "strict"

    def write(self, text: str) -> int:
        self._log.append((self._name, text))
        return len(text)

    def flush(self) -> None:
        pass


def test_the_parallel_pass_interleaves_the_streams_as_the_serial_pass(
    tmp_path, monkeypatch
):
    """One member reports on stdout and one on stderr, so a merged reader sees
    their lines interleave file by file. Replaying a slice's stdout and then its
    stderr would regroup them."""
    files = []
    for index in range(20):
        path = tmp_path / f"m{index:02}.py"
        path.write_text('import re\nre.compile("(a)")\nopen("f")\n', encoding="utf-8")
        files.append(str(path))
    members = [
        ("check_unnamed_regex_groups", files),
        ("check_unspecified_encoding", files),
    ]

    serial: list[tuple[str, str]] = []
    monkeypatch.setattr(sys, "stdout", _Merged(serial, "out"))
    monkeypatch.setattr(sys, "stderr", _Merged(serial, "err"))
    serial_rc = package_rt._run_files(
        members, files, {}, {}, package_rt.Gate({}, None), package_rt.Tally()
    )

    parallel: list[tuple[str, str]] = []
    monkeypatch.setattr(sys, "stdout", _Merged(parallel, "out"))
    monkeypatch.setattr(sys, "stderr", _Merged(parallel, "err"))
    pools = _real_pool_spy(monkeypatch)
    parallel_rc = package_rt.run_per_file(members, files, {}, {})

    assert pools == [2], "the pass fell back to the serial loop"
    assert {name for name, _ in serial} == {"out", "err"}
    assert (parallel_rc, parallel) == (serial_rc, serial)


def test_a_write_the_real_stream_cannot_encode_fails_inside_the_member():
    """The real stream refuses such text inside the member's own `print`, where
    `run_in_process` marks that one member failed. The recorder must refuse it
    there too, not leave it for the parent's replay to raise over the tier."""
    real = _Merged([], "out")
    real.encoding = "ascii"
    recorder = rt._Recorder([], "stdout", real)
    with pytest.raises(UnicodeEncodeError):
        recorder.write("café\n")


def test_a_recorder_over_a_recorder_refuses_what_the_real_stream_refuses():
    """A worker's member call is captured by a recorder that writes into the
    worker's own recorder, so the inner one must read the encoding through it."""
    real = _Merged([], "out")
    real.encoding = "ascii"
    inner = rt._Recorder([], "stdout", rt._Recorder([], "stdout", real))
    assert (inner.encoding, inner.errors) == ("ascii", real.errors)
    with pytest.raises(UnicodeEncodeError):
        inner.write("café\n")


def test_a_host_that_cannot_start_a_pool_runs_the_pass_serially(
    tmp_path, monkeypatch, capsys
):
    def _no_semaphores(**_kwargs):
        raise NotImplementedError("sem_open is not available")

    files = _parallel_tree(tmp_path)
    members = [("check_bare_mkdir", files)]
    serial_rc = package_rt._run_files(
        members, files, {}, {}, package_rt.Gate({}, None), package_rt.Tally()
    )
    expected = capsys.readouterr()

    monkeypatch.setattr(package_rt, "ProcessPoolExecutor", _no_semaphores)
    monkeypatch.setattr(package_rt, "PARALLEL_MIN_FILES", 2)
    monkeypatch.setattr(package_rt, "workers", lambda: 2)
    assert package_rt.run_per_file(members, files, {}, {}) == serial_rc == 1
    assert capsys.readouterr() == expected


def test_a_config_file_table_for_a_skipped_check_is_not_an_error(tmp_path, monkeypatch):
    """The file is shared: a consumer that skips a check here can re-add it as its own
    `check-select` hook, which reads the same table."""
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-retry-loop]\nargs = ["--wrapper=x"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    seen = _record_argv(monkeypatch)

    assert _run(["2", "--skip", "check_retry_loop"]) == 0
    assert "check_retry_loop" not in seen
