"""Tests for ci_truth_serum/_cts_baseline.py — reading findings out of a member's
output, scoping them, and holding them to `.ci-truth-serum-baseline.json`.

The end-to-end cases run the real `run_tier` over a real check in a tmp repo, so
the ratchet is proved on the path a consumer takes: adopt with a baseline, add a
new finding, fix an old one.
"""

import json
import os
import subprocess
from collections import Counter

import pytest

from tests._helpers import load_hook

mod = load_hook("_cts_baseline.py", "_cts_baseline")
config = load_hook("_cts_config.py", "_cts_config_for_baseline")
rt = load_hook("run_tier.py", "run_tier_for_baseline")

MODULE = "check_exit_suppression"


# ── parse_finding ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("line", "finding"),
    [
        ("a.sh:12: bad thing", ("a.sh", "bad thing")),
        ("a.sh:12:4: bad thing", ("a.sh", "bad thing")),
        ("./a.sh:12: bad thing\r", ("a.sh", "bad thing")),
        ("dir\\a.sh:3: bad", ("dir/a.sh", "bad")),
        ("::error file=w.yml,line=4::job x is wrong", ("w.yml", "job x is wrong")),
        ("::error file=w.yml::no line here", ("w.yml", "no line here")),
        ("::warning file=a%2Cb.yml,line=1::m", ("a,b.yml", "m")),
        ("::error::no file at all", ("", "no file at all")),
        ("::notice title=t,file=x.yml::m", ("x.yml", "m")),
        ("ERROR: 3 violation(s) found.", None),
        ("note: these checks did not run", None),
        ("  indented: remedy text", None),
        ("Traceback (most recent call last):", None),
        ("A plain sentence: with a colon", None),
        ("missing.sh: not a file on disk", None),
    ],
)
def test_parse_finding_reads_each_shape(line, finding, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected = None if finding is None else mod.Reported(*finding)
    assert mod.parse_finding(line) == expected


@pytest.mark.parametrize(
    ("line", "finding"),
    [
        ("dir with spaces/b.sh:3: bad", ("dir with spaces/b.sh", "bad")),
        (
            "dir with spaces/b.sh: could not parse",
            ("dir with spaces/b.sh", "could not parse"),
        ),
        ("see a.sh:3: the remedy", None),
    ],
)
def test_a_path_with_a_space_counts_only_when_it_exists(
    line, finding, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dir with spaces").mkdir()
    (tmp_path / "dir with spaces" / "b.sh").write_text("", encoding="utf-8")
    expected = None if finding is None else mod.Reported(*finding)
    assert mod.parse_finding(line) == expected


def test_a_new_finding_in_a_spaced_path_is_not_hidden_by_a_cleared_one(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dir with spaces").mkdir()
    (tmp_path / "dir with spaces" / "b.sh").write_text("", encoding="utf-8")
    lines = _err("a.sh:1: bad", "dir with spaces/b.sh:1: bad")
    verdict = mod.judge(MODULE, 1, lines, _gate({MODULE: {"a.sh": Counter(bad=1)}}))
    assert verdict.failed
    assert verdict.lines == _err("dir with spaces/b.sh:1: bad")


def test_a_file_level_finding_needs_the_path_to_exist(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real.sh").write_text("", encoding="utf-8")
    assert mod.parse_finding("real.sh: could not parse") == mod.Reported(
        "real.sh", "could not parse"
    )


@pytest.mark.parametrize("inside", [True, False])
def test_an_absolute_path_is_made_relative_only_inside_the_tree(
    tmp_path, monkeypatch, inside
):
    monkeypatch.chdir(tmp_path)
    path = str(tmp_path / "a.sh") if inside else "/elsewhere/a.sh"
    expected = "a.sh" if inside else "/elsewhere/a.sh"
    assert mod.parse_finding(f"{path}:1: m") == mod.Reported(expected, "m")


# ── load / dump ───────────────────────────────────────────────────────────────


def _write(tmp_path, data) -> None:
    text = data if isinstance(data, str) else json.dumps(data)
    (tmp_path / mod.BASELINE_FILE).write_text(text, encoding="utf-8")


def test_no_file_is_no_baseline(tmp_path):
    assert mod.load({MODULE}, tmp_path) is None


def test_load_reads_counts_and_dump_writes_sorted_json(tmp_path):
    _write(tmp_path, {MODULE: {"b.sh": {"z": 1, "a": 2}, "a.sh": {"m": 1}}})
    ledger = mod.load({MODULE}, tmp_path)
    assert ledger == {MODULE: {"b.sh": Counter(z=1, a=2), "a.sh": Counter(m=1)}}
    assert mod.dump(ledger) == (
        "{\n"
        f'  "{MODULE}": {{\n'
        '    "a.sh": {\n      "m": 1\n    },\n'
        '    "b.sh": {\n      "a": 2,\n      "z": 1\n    }\n'
        "  }\n}\n"
    )


def test_dump_drops_emptied_paths_and_checks():
    assert mod.dump({MODULE: {"a.sh": Counter()}, "other": {}}) == "{}\n"


@pytest.mark.parametrize(
    ("data", "said"),
    [
        ("{not json", "Expecting property name"),
        ([], "expected {check:"),
        ({"check_no_such": {}}, "names no check"),
        ({MODULE: []}, "expected {check:"),
        ({MODULE: {"a.sh": []}}, "expected {check:"),
        ({MODULE: {"a.sh": {"m": 0}}}, "expected {check:"),
        ({MODULE: {"a.sh": {"m": True}}}, "expected {check:"),
        ({MODULE: {"a.sh": {"m": "1"}}}, "expected {check:"),
    ],
)
def test_a_malformed_baseline_is_refused(tmp_path, data, said):
    _write(tmp_path, data)
    with pytest.raises(mod.BaselineFileError) as refused:
        mod.load({MODULE}, tmp_path)
    assert said in str(refused.value)


# ── judge ─────────────────────────────────────────────────────────────────────


def _gate(baseline=None, update=False, **scope):
    configs = {MODULE: config.CheckConfig(**scope)} if scope else {}
    return mod.Gate(configs, baseline, update)


def _err(*texts):
    return [("stderr", text) for text in texts]


def test_a_pass_is_left_alone():
    verdict = mod.judge(MODULE, 0, _err("note: hi"), _gate())
    assert verdict == mod.Verdict(False, _err("note: hi"), {}, 0, False)


def test_with_no_gate_a_failure_prints_everything():
    lines = _err("a.sh:1: bad", "ERROR: 1 found")
    verdict = mod.judge(MODULE, 1, lines, _gate())
    assert verdict.failed and verdict.lines == lines
    assert verdict.observed == {"a.sh": Counter(bad=1)}


def test_a_baselined_finding_is_cleared_and_its_context_dropped():
    baseline = {MODULE: {"a.sh": Counter(bad=1)}}
    verdict = mod.judge(MODULE, 1, _err("a.sh:9: bad", "ERROR: 1"), _gate(baseline))
    assert verdict == mod.Verdict(False, [], {"a.sh": Counter(bad=1)}, 1, False)


def test_the_baseline_counts_each_occurrence():
    """Two copies of one finding against a baseline of one: the second is new."""
    baseline = {MODULE: {"a.sh": Counter(bad=1)}}
    lines = _err("a.sh:1: bad", "a.sh:5: bad", "ERROR: 2")
    verdict = mod.judge(MODULE, 1, lines, _gate(baseline))
    assert verdict.failed
    assert verdict.lines == _err("a.sh:5: bad", "ERROR: 2")
    assert verdict.suppressed == 1


def test_another_checks_entry_clears_nothing():
    baseline = {"check_other": {"a.sh": Counter(bad=1)}}
    assert mod.judge(MODULE, 1, _err("a.sh:1: bad"), _gate(baseline)).failed


def test_an_out_of_scope_finding_is_dropped_and_not_observed():
    lines = _err("vendor/a.sh:1: bad", "src/b.sh:1: bad", "ERROR: 2")
    verdict = mod.judge(MODULE, 1, lines, _gate(exclude=("vendor/",)))
    assert verdict.failed
    assert verdict.lines == _err("src/b.sh:1: bad", "ERROR: 2")
    assert verdict.observed == {"src/b.sh": Counter(bad=1)}


def test_a_failure_whose_every_finding_is_out_of_scope_passes():
    lines = _err("vendor/a.sh:1: bad", "ERROR: 1")
    verdict = mod.judge(MODULE, 1, lines, _gate(exclude=("vendor/",)))
    assert verdict == mod.Verdict(False, [], {}, 0, False)


def test_a_finding_with_no_path_is_never_out_of_scope():
    verdict = mod.judge(MODULE, 1, _err("::error::m"), _gate(files=("src/",)))
    assert verdict.failed


@pytest.mark.parametrize("update", [True, False])
@pytest.mark.parametrize(
    ("status", "lines"),
    [
        (2, _err("a.sh:1: bad")),
        (1, _err("a.sh:1: bad", "Traceback (most recent call last):", "  boom")),
        (1, _err("ERROR: something no finding names")),
    ],
    ids=["usage error", "traceback", "no finding"],
)
def test_a_failure_no_finding_explains_is_never_cleared(status, lines, update):
    baseline = {MODULE: {"a.sh": Counter(bad=1)}}
    verdict = mod.judge(MODULE, status, lines, _gate(baseline, update=update))
    assert verdict == mod.Verdict(True, lines, {}, 0, True)


def test_update_records_every_in_scope_finding_and_fails_none():
    lines = _err("a.sh:1: bad", "a.sh:2: bad", "vendor/x.sh:1: bad")
    verdict = mod.judge(MODULE, 1, lines, _gate(update=True, exclude=("vendor/",)))
    assert verdict == mod.Verdict(False, [], {"a.sh": Counter(bad=2)}, 2, False)


# ── stale / updated ───────────────────────────────────────────────────────────


BASELINE = {
    MODULE: {"a.sh": Counter(bad=2), "b.sh": Counter(worse=1)},
    "check_other": {"c.sh": Counter(m=1)},
}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A working tree that holds every path BASELINE names."""
    monkeypatch.chdir(tmp_path)
    for name in ("a.sh", "b.sh", "c.sh"):
        (tmp_path / name).write_text("", encoding="utf-8")
    return tmp_path


def test_a_content_run_judges_only_the_paths_it_read(tree):
    observed = {MODULE: {"a.sh": Counter(bad=1)}}
    gone = mod.stale(BASELINE, observed, {MODULE: frozenset({"a.sh"})})
    assert gone == [mod.Stale(MODULE, "a.sh", "bad", 1)]


def test_a_whole_tree_run_judges_every_entry_of_its_check(tree):
    gone = mod.stale(BASELINE, {}, {MODULE: None})
    assert gone == [
        mod.Stale(MODULE, "a.sh", "bad", 2),
        mod.Stale(MODULE, "b.sh", "worse", 1),
    ]


def test_a_check_that_did_not_run_judges_nothing(tree):
    assert mod.stale(BASELINE, {}, {}) == []


def test_updated_replaces_only_what_the_run_judged(tree):
    observed = {MODULE: {"a.sh": Counter(bad=1), "new.sh": Counter(m=1)}}
    result = mod.updated(BASELINE, observed, {MODULE: frozenset({"a.sh", "new.sh"})})
    assert result == {
        MODULE: {
            "a.sh": Counter(bad=1),
            "b.sh": Counter(worse=1),
            "new.sh": Counter(m=1),
        },
        "check_other": {"c.sh": Counter(m=1)},
    }
    assert mod.updated(None, observed, {MODULE: None}) == observed


def test_every_run_owns_the_entries_of_a_deleted_path(tree):
    """Pre-commit never passes a deleted file. Non-vacuity: before the delete,
    the same run does not judge b.sh."""
    owned = {MODULE: frozenset({"a.sh"})}
    observed = {MODULE: {"a.sh": Counter(bad=2)}}
    assert mod.stale(BASELINE, observed, owned) == []
    (tree / "b.sh").unlink()
    assert mod.stale(BASELINE, observed, owned) == [
        mod.Stale(MODULE, "b.sh", "worse", 1)
    ]
    assert mod.updated(BASELINE, observed, owned)[MODULE] == observed[MODULE]


def test_no_run_owns_a_path_less_entry_it_did_not_read(tree):
    baseline = {MODULE: {"": Counter(m=1)}}
    assert mod.stale(baseline, {}, {MODULE: frozenset({"a.sh"})}) == []


# ── end to end through run_tier ───────────────────────────────────────────────


def _repo(tmp_path, monkeypatch, **scripts):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name, body in scripts.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    return sorted(scripts)


def _tier1(*argv):
    try:
        rt.main(["1", "--skip", "check_stderr_suppression", *argv])
    except SystemExit as stop:
        return stop.code
    return 0


SWALLOW = "#!/usr/bin/env bash\nset -e\nrm -f x || true\n"
CLEAN = "#!/usr/bin/env bash\nset -e\nrm -f x\n"


# not-a-drift-guard: it reads the baseline file the run under test wrote
def test_a_repo_adopts_with_a_baseline_then_fails_only_on_a_new_finding(
    tmp_path, monkeypatch, capsys
):
    files = _repo(tmp_path, monkeypatch, **{"a.sh": SWALLOW, "b.sh": CLEAN})
    assert _tier1(*files) == 1

    assert _tier1("--update-baseline", *files) == 0
    recorded = json.loads((tmp_path / mod.BASELINE_FILE).read_text(encoding="utf-8"))
    assert list(recorded[MODULE]) == ["a.sh"]
    capsys.readouterr()

    # Lines added above the finding move it; the baseline still holds it.
    (tmp_path / "a.sh").write_text("# moved\n" + SWALLOW, encoding="utf-8")
    assert _tier1(*files) == 0
    assert (
        "1 finding(s) are in .ci-truth-serum-baseline.json" in capsys.readouterr().err
    )

    (tmp_path / "b.sh").write_text(SWALLOW, encoding="utf-8")
    assert _tier1(*files) == 1
    err = capsys.readouterr().err
    assert "b.sh:3:" in err
    assert "a.sh:" not in err


# not-a-drift-guard: it reads the baseline file the run under test wrote
def test_a_fixed_finding_must_leave_the_baseline(tmp_path, monkeypatch, capsys):
    files = _repo(tmp_path, monkeypatch, **{"a.sh": SWALLOW, "b.sh": SWALLOW})
    assert _tier1("--update-baseline", *files) == 0
    (tmp_path / "a.sh").write_text(CLEAN, encoding="utf-8")
    capsys.readouterr()

    # Only b.sh is handed to the run, so a.sh's entry is not judged.
    assert _tier1("b.sh") == 0
    assert _tier1(*files) == 1
    err = capsys.readouterr().err
    assert "holds 1 finding(s) that no longer occur" in err
    assert f"  {MODULE}: a.sh: " in err

    assert _tier1("--update-baseline", *files) == 0
    assert list(
        json.loads((tmp_path / mod.BASELINE_FILE).read_text(encoding="utf-8"))[MODULE]
    ) == ["b.sh"]
    assert _tier1(*files) == 0


def test_an_update_with_nothing_to_record_writes_no_file(tmp_path, monkeypatch):
    files = _repo(tmp_path, monkeypatch, **{"a.sh": CLEAN})
    assert _tier1("--update-baseline", *files) == 0
    assert not (tmp_path / mod.BASELINE_FILE).exists()


def test_an_update_is_refused_when_a_check_fails_with_no_finding(
    tmp_path, monkeypatch, capsys
):
    files = _repo(tmp_path, monkeypatch, **{"a.sh": SWALLOW})
    monkeypatch.setattr(rt, "run_in_process", lambda module, argv: 2)
    assert _tier1("--update-baseline", *files) == 1
    assert "not written" in capsys.readouterr().err
    assert not (tmp_path / mod.BASELINE_FILE).exists()


def test_a_scoped_out_file_is_not_run_by_a_per_file_member(tmp_path, monkeypatch):
    files = _repo(tmp_path, monkeypatch, **{"a.sh": SWALLOW})
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-exit-suppression]\nexclude = ["a.sh"]\n', encoding="utf-8"
    )
    assert _tier1(*files) == 0


def test_a_whole_list_member_is_scoped_by_its_findings(tmp_path, monkeypatch):
    """A workflow check reads the whole tree, so only its findings can be scoped."""
    os.makedirs(tmp_path / ".github" / "workflows")
    workflow = tmp_path / ".github" / "workflows" / "w.yml"
    workflow.write_text(
        "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: echo hi\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    def tier1_alias_only(*argv):
        skips = [
            arg
            for module, _kind in rt.TIERS["1"]
            if module != "check_moving_runner_alias"
            for arg in ("--skip", module)
        ]
        try:
            rt.main(["1", *skips, *argv])
        except SystemExit as stop:
            return stop.code
        return 0

    assert tier1_alias_only() == 1
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-moving-runner-alias]\nexclude = [".github/workflows/w.yml"]\n',
        encoding="utf-8",
    )
    assert tier1_alias_only() == 0


def test_a_malformed_baseline_exits_2(tmp_path, monkeypatch, capsys):
    files = _repo(tmp_path, monkeypatch, **{"a.sh": CLEAN})
    _write(tmp_path, "[]")
    assert _tier1(*files) == 2
    assert "error: " in capsys.readouterr().err
