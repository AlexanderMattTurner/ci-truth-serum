"""Tests for ci_truth_serum/_cts_baseline.py: reading findings out of a member's
output, scoping them, and holding them to `.ci-truth-serum-baseline.json`. The
end-to-end cases run the real `run_tier` over a real check in a tmp repo."""

import json
import subprocess
from collections import Counter

import pytest

from tests._helpers import load_hook

mod = load_hook("_cts_baseline.py", "_cts_baseline")
rt = load_hook("run_tier.py", "run_tier_for_baseline")

MODULE = "check_exit_suppression"
SPACED = "dir with spaces/b.sh"
BAD, WORSE, OTHER = (MODULE, "a.sh", "bad"), (MODULE, "b.sh", "w"), ("x", "c.sh", "m")
A1, A5, END = "a.sh:1: bad", "a.sh:5: bad", "ERROR"
ANN, VENDOR = "::error::m", "v/a:1: m"
SWALLOW = "#!/usr/bin/env bash\nset -e\nrm -f x || true\n"


@pytest.fixture(autouse=True)
def tree(tmp_path, monkeypatch):
    """A git work tree that holds every path the cases below name."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "dir with spaces").mkdir()
    for name in ("a.sh", "b.sh", "c.sh", SPACED):
        (tmp_path / name).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("line", "finding"),
    [
        ("a.sh:12:4: bad thing", ("a.sh", "bad thing")),
        ("./a.sh:12: bad thing\r", ("a.sh", "bad thing")),
        ("dir\\a.sh:3: bad", ("dir/a.sh", "bad")),
        ("::error file=w.yml,line=4::job x is wrong", ("w.yml", "job x is wrong")),
        ("::notice title=t,file=a%2Cb.yml,line=1::m", ("a,b.yml", "m")),
        (ANN, ("", "m")),
        ("a.sh: could not parse", ("a.sh", "could not parse")),
        (f"{SPACED}:3: bad", (SPACED, "bad")),
        (f"{SPACED}: could not parse", (SPACED, "could not parse")),
        ("/elsewhere/a.sh:1: m", ("/elsewhere/a.sh", "m")),
        ("see a.sh:3: the remedy", None),
        ("missing.sh: not a file on disk", None),
        ("ERROR: 3 violation(s) found.", None),
        ("  indented: remedy text", None),
        ("Traceback (most recent call last):", None),
    ],
)
def test_parse_finding_reads_each_shape(line, finding):
    assert mod.parse_finding(line) == finding


def test_an_absolute_path_inside_the_tree_is_made_relative(tree):
    assert mod.parse_finding(f"{tree}/a.sh:1: m") == ("a.sh", "m")


def _write(tree, data) -> None:
    text = data if isinstance(data, str) else json.dumps(data)
    (tree / mod.BASELINE_FILE).write_text(text, encoding="utf-8")


def test_load_reads_counts_and_dump_writes_sorted_json(tree):
    assert mod.load({MODULE}) == Counter()
    _write(tree, {MODULE: {"b.sh": {"w": 1, "a": 2}, "a.sh": {"bad": 1}}})
    ledger = mod.load({MODULE})
    assert ledger == Counter({WORSE: 1, (MODULE, "b.sh", "a"): 2, BAD: 1})
    assert mod.dump(ledger) == (
        f'{{\n  "{MODULE}": {{\n    "a.sh": {{\n      "bad": 1\n    }},\n'
        '    "b.sh": {\n      "a": 2,\n      "w": 1\n    }\n  }\n}\n'
    )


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
def test_a_malformed_baseline_is_refused(tree, data, said):
    _write(tree, data)
    with pytest.raises(mod.BaselineFileError) as refused:
        mod.load({MODULE})
    assert said in str(refused.value)


def _judge(texts, status=1, baseline=(), update=False, **scope):
    gate = mod.Gate({MODULE: mod.CheckConfig(**scope)}, Counter(baseline), update)
    failed, kept = gate.judge(MODULE, status, [("stderr", text) for text in texts])
    return failed, [text for _, text in kept], gate.observed, gate.suppressed


@pytest.mark.parametrize(
    ("texts", "gate", "expected"),
    [
        ([END], {"status": 0}, (False, [END], {}, 0)),
        ([A1, END], {"baseline": [BAD]}, (False, [], {BAD: 1}, 1)),
        ([A1, A5, END], {"baseline": [BAD]}, (True, [A5, END], {BAD: 2}, 1)),
        ([A1, END], {"baseline": [("x", *BAD[1:])]}, (True, [A1, END], {BAD: 1}, 0)),
        ([VENDOR, END], {"exclude": ("v/",)}, (False, [], {}, 0)),
        ([ANN], {"files": ("src/",)}, (True, [ANN], {(MODULE, "", "m"): 1}, 0)),
        ([A1, A5, END], {"update": True}, (False, [], {BAD: 2}, 2)),
    ],
    ids="pass held per-occurrence other-check out-of-scope no-path update".split(),
)
def test_judge(texts, gate, expected):
    assert _judge(texts, **gate) == expected


@pytest.mark.parametrize("update", [True, False])
@pytest.mark.parametrize(
    ("status", "texts"),
    [(2, [A1]), (1, [A1, "Traceback (most recent call last):"]), (1, [END])],
    ids=["usage error", "traceback", "no finding"],
)
def test_a_failure_no_finding_explains_is_never_cleared(status, texts, update):
    gate = mod.Gate({}, Counter([BAD]), update)
    lines = [("stderr", text) for text in texts]
    assert gate.judge(MODULE, status, lines) == (True, lines)
    assert (gate.observed, gate.suppressed, gate.unexplained) == ({}, 0, {MODULE})


def _ran(owned, observed=(BAD,), baseline=(BAD, BAD, WORSE, OTHER)):
    gate = mod.Gate(baseline=Counter(baseline))
    gate.owned, gate.observed = owned, Counter(observed)
    return gate


@pytest.mark.parametrize(
    ("owned", "stale"),
    [
        ({MODULE: frozenset({"a.sh"})}, [(*BAD, 1)]),
        ({MODULE: None}, [(*BAD, 1), (*WORSE, 1)]),
        ({}, []),
    ],
    ids=["a content run owns what it read", "a workflow run owns all", "not run"],
)
def test_a_run_judges_only_the_entries_it_owns(owned, stale):
    assert _ran(owned).stale() == stale


def test_updated_replaces_only_what_the_run_judged():
    gate = _ran({MODULE: frozenset({"a.sh", "n.sh"})}, [BAD, (MODULE, "n.sh", "m")])
    assert gate.updated() == Counter([BAD, WORSE, (MODULE, "n.sh", "m"), OTHER])


def test_every_run_owns_the_entries_of_a_deleted_path(tree):
    """Pre-commit never passes a deleted file. Before the delete, the same run
    does not judge b.sh. No path is gone for a path-less entry."""
    gate = _ran({MODULE: frozenset({"a.sh"})}, [BAD, BAD])
    assert gate.stale() == []
    (tree / "b.sh").unlink()
    assert gate.stale() == [(*WORSE, 1)]
    assert gate.updated() == Counter([BAD, BAD, OTHER])
    assert _ran(gate.owned, baseline=[(MODULE, "", "m")]).stale() == []


def test_an_update_writes_no_empty_file_and_nothing_after_an_unexplained_failure(
    tree, capsys
):
    assert rt.settle(rt.Gate(update=True), 0, "") == 0
    gate = rt.Gate(baseline=Counter([BAD]), update=True)
    gate.unexplained.add(MODULE)
    assert rt.settle(gate, 1, "") == 1
    assert "not written" in capsys.readouterr().err
    assert not (tree / mod.BASELINE_FILE).exists()


def _tier1(*argv):
    try:
        rt.main(["1", "--skip", "check_stderr_suppression", *argv])
    except SystemExit as stop:
        return stop.code
    return 0


# not-a-drift-guard: it reads the baseline file the run under test wrote
def test_a_baseline_fails_only_a_new_finding_or_a_fixed_one_in_scope(tree, capsys):
    for name in ("a.sh", "b.sh"):
        (tree / name).write_text(SWALLOW, encoding="utf-8")
    assert _tier1("--update-baseline", "a.sh", "b.sh") == 0
    recorded = json.loads((tree / mod.BASELINE_FILE).read_text(encoding="utf-8"))
    assert list(recorded[MODULE]) == ["a.sh", "b.sh"]
    (tree / "c.sh").write_text(SWALLOW, encoding="utf-8")
    capsys.readouterr()
    assert _tier1("a.sh", "b.sh", "c.sh") == 1
    err = capsys.readouterr().err
    assert "c.sh:3:" in err and "a.sh:" not in err
    assert "2 finding(s) are in .ci-truth-serum-baseline.json" in err
    (tree / ".ci-truth-serum.toml").write_text(
        '[checks.check-exit-suppression]\nexclude = ["c.sh"]\n', encoding="utf-8"
    )
    assert _tier1("a.sh", "b.sh", "c.sh") == 0

    (tree / "a.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    assert _tier1("b.sh") == 0  # a.sh was not read, so its entry is not judged
    assert _tier1("a.sh", "b.sh") == 1
    err = capsys.readouterr().err
    assert "holds 1 finding(s) that no longer occur" in err
    assert f"  {MODULE}: a.sh: " in err
    _write(tree, "[]")
    assert _tier1("a.sh") == 2  # a malformed baseline is a config error
