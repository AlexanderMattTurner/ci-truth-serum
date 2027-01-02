"""Tests for ci_truth_serum/check_drift_guards.py, the lint that requires a
justified @pytest.mark.drift_guard marker on a test that reads as a drift guard."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers import HOOKS_DIR, REPO_ROOT, dogfood_extras_exclude, load_hook

_SRC = HOOKS_DIR / "check_drift_guards.py"
mod = load_hook("check_drift_guards.py", "check_drift_guards")


@pytest.mark.parametrize(
    "name, doc, expected",
    [
        # Guard-intent phrasing in the docstring, with both separators of each
        # hyphen/space class.
        ("test_x", "drift guard: the two lists agree", True),
        ("test_x", "a drift-guard on the config", True),
        ("test_x", "asserted on the source so it can't drift", True),
        ("test_x", "so the two cannot drift", True),
        ("test_x", "the allowlists never drift", True),
        ("test_x", "the host list won't drift from the container's", True),
        ("test_x", "an anti-drift assertion", True),
        ("test_x", "an anti drift assertion", True),
        ("test_x", "must stay in sync with detect_provider", True),
        ("test_x", "must remain in sync with the SSOT", True),
        ("test_x", "the two can't diverge", True),
        ("test_x", "so the values never diverge", True),
        ("test_x", "the two pins move in lockstep", True),
        ("test_x", "kept in sync with the entrypoint", True),
        ("test_x", "the paths are kept in step across both", True),
        # Phrasing in the NAME (underscores read as spaces).
        ("test_configs_must_stay_in_sync", "", True),
        ("test_no_drift_guard_regression", "", True),
        ("test_values_in_lockstep", "", True),
        # Merely mentioning drift, without guard intent -> NOT detected.
        ("test_main_check_mode_detects_drift", "tool reports drift", False),
        ("test_drift_triggers_rewrite", "rewrites on drift", False),
        ("test_plain", "asserts the parsed value", False),
        # "lockstep" WITHOUT "in" often names a runtime mechanism.
        (
            "test_entrypoint_lockstep_guard_is_inert",
            "the lockstep guard is inert",
            False,
        ),
    ],
)
def test_is_drift_guard(name: str, doc: str, expected: bool) -> None:
    assert mod._is_drift_guard(name, doc) is expected


def _decorator(src: str) -> ast.expr:
    """Parse a single `@<expr>`-style decorator into its expression node."""
    func = ast.parse(f"{src}\ndef f(): ...").body[0]
    return func.decorator_list[0]


@pytest.mark.parametrize(
    "decorator_src, expected",
    [
        ('@pytest.mark.drift_guard("a stated reason")', "a stated reason"),
        ("@pytest.mark.drift_guard()", None),  # no justification arg
        ('@pytest.mark.drift_guard("")', None),  # empty justification
        ('@pytest.mark.drift_guard("   ")', None),  # whitespace-only
        ("@pytest.mark.drift_guard(123)", None),  # non-string justification
        ('@pytest.mark.parametrize("x", [])', None),  # different marker
        ("@some_function()", None),  # Call but func is a Name, not Attribute
        ("@pytest.fixture", None),  # decorator is not a Call at all
    ],
)
def test_justification(decorator_src: str, expected: str | None) -> None:
    assert mod._justification(_decorator(decorator_src)) == expected


@pytest.mark.parametrize(
    "src",
    [
        'def test_a():\n    """drift guard: lists agree"""\n',  # sync
        'async def test_a():\n    """the two cannot drift"""\n',  # async
    ],
)
def test_violations_flags_unmarked_drift_guard(src: str) -> None:
    # The finding sits on the DOCSTRING that declares the guard, not on the `def`.
    assert mod.violations(src) == [(2, "test_a", "phrase")]


def test_violations_passes_justified_drift_guard() -> None:
    src = (
        '@pytest.mark.drift_guard("the two configs live in different languages")\n'
        'def test_a():\n    """drift guard: lists agree"""\n'
    )
    assert mod.violations(src) == []


# ── A MODULE docstring declares the whole file ───────────────────────────────

_PLAIN_TEST = "def test_a():\n    assert load() == 1\n"


def test_module_docstring_declaration_is_a_finding() -> None:
    # The tests below the module docstring need no guard name and no visible comparison.
    src = f'"""These tests must stay in sync with the live config."""\n{_PLAIN_TEST}'
    assert mod.violations(src) == [(1, "<module>", "module")]


def test_module_docstring_without_guard_intent_is_silent() -> None:
    # Non-vacuity: a module docstring without intent phrasing is no declaration.
    src = f'"""Tests for the loader."""\n{_PLAIN_TEST}'
    assert mod.violations(src) == []


def test_a_module_with_no_tests_is_never_declared() -> None:
    # A lint that DETECTS drift says so in its own module docstring.
    src = '"""Fail unless the two pins must stay in sync."""\n\n\ndef check(a, b):\n    return a == b\n'
    assert mod.violations(src) == []


@pytest.mark.parametrize(
    "pytestmark_src",
    [
        'pytestmark = pytest.mark.drift_guard("the upstream value is not ours")',
        'pytestmark = [pytest.mark.drift_guard("no SSOT across the boundary")]',
        'pytestmark = (pytest.mark.slow, pytest.mark.drift_guard("cross-language"))',
        'pytestmark: list = [pytest.mark.drift_guard("cross-process boundary")]',
    ],
)
def test_a_justified_pytestmark_clears_the_module(pytestmark_src: str) -> None:
    src = f'"""These tests must stay in sync with the live config."""\n{pytestmark_src}\n{_PLAIN_TEST}'
    assert mod.violations(src) == []


@pytest.mark.parametrize(
    "pytestmark_src",
    [
        "pytestmark = pytest.mark.drift_guard",  # not a call: no reason given
        'pytestmark = pytest.mark.drift_guard("")',  # empty reason
        "pytestmark = pytest.mark.slow",  # a different marker
        'other = pytest.mark.drift_guard("bound to a name pytest ignores")',
        "pytestmark: list = []",  # annotated, and carrying no marker
    ],
)
def test_an_unjustified_pytestmark_does_not_clear_the_module(
    pytestmark_src: str,
) -> None:
    src = f'"""These tests must stay in sync with the live config."""\n{pytestmark_src}\n{_PLAIN_TEST}'
    assert mod.violations(src) == [(1, "<module>", "module")]


@pytest.mark.parametrize(
    "second, expected",
    [
        # pytest collects the LAST binding, so a rebinding drops the reason.
        ("pytest.mark.unit", [(1, "<module>", "module")]),
        ('[pytest.mark.drift_guard("the values cross a process boundary")]', []),
    ],
)
def test_only_the_last_pytestmark_binding_counts(second: str, expected: list) -> None:
    src = (
        '"""These tests must stay in sync with the live config."""\n'
        'pytestmark = pytest.mark.drift_guard("the upstream value is not ours")\n'
        f"pytestmark = {second}\n"
        f"{_PLAIN_TEST}"
    )
    assert mod.violations(src) == expected


def test_a_justified_pytestmark_clears_every_test_in_the_file() -> None:
    # pytest applies `pytestmark` to each test, so the file-wide reason answers
    # for the file-wide declaration AND for the guards under it.
    src = (
        '"""These tests must stay in sync with the live config."""\n'
        'pytestmark = pytest.mark.drift_guard("the values cross a process boundary")\n'
        'def test_a():\n    """drift guard: lists agree"""\n'
    )
    assert mod.violations(src) == []


def test_the_module_finding_joins_the_per_test_ones_in_line_order() -> None:
    src = (
        '"""These tests must stay in sync with the live config."""\n'
        'def test_a():\n    """a drift-guard on the config"""\n'
    )
    assert mod.violations(src) == [(1, "<module>", "module"), (3, "test_a", "phrase")]


# ── Laundered authority: a comment calling a copy a source of truth ───────────


@pytest.mark.parametrize(
    "comment, phrase",
    [
        # Authority word + copy word in one comment body: the laundered form.
        ("# SSOT char sets (mirrored from the per-layer suites)", "SSOT"),
        ("# the canonical list, restated here", "canonical"),
        (
            "// single source of truth — a copy of the manifest",
            "single source of truth",
        ),
        ("# canonical env names, hand-maintained beside config.json", "canonical"),
        ("# the SSOT rows, duplicated for the shell side", "SSOT"),
        # Not `kept in step`: the phrase pass claims that first.
        ("# canonical set, in step with the loader", "canonical"),
        ("    x = 1  # canonical order, mirrors the schema", "canonical"),
        # Only one half present -> not the laundered shape.
        ("# the SSOT for detector ids", None),
        ("# mirrors whatever the upstream API returns", None),
        ("# canonical form of the request path", None),
        # A denial before the copy word says the value is READ, not duplicated.
        ("# read from the SSOT, never a copy", None),
        ("# the canonical list, not restated here", None),
        ("# the SSOT, so no duplication of the row set", None),
        ("# derived from the canonical config rather than mirrored", None),
        # A denial in an EARLIER sentence does not excuse a later admission.
        ("# not the loader. the canonical rows, mirrored below", "canonical"),
        # `cannot` is not a denial, although it ends in `not`.
        ("# the canonical set cannot be regenerated, so it is mirrored", "canonical"),
        # Outside a comment the same words are a value the program builds.
        ('LABEL = "canonical copy"', None),
        ("assert msg == 'SSOT mirrored from upstream'", None),
    ],
)
def test_launders_a_copy(comment: str, phrase: str | None) -> None:
    hits = mod.text_violations(comment + "\n")
    assert hits == ([(1, phrase)] if phrase else [])


def test_violations_flags_a_laundered_body_comment() -> None:
    """A comment that calls a hand-kept copy the canonical one needs no drift word."""
    src = (
        "def test_shell_and_python_agree():\n"
        "    # canonical char set, mirrored from the per-layer suites\n"
        "    assert SHELL_CHARS == PY_CHARS\n"
    )
    assert mod.violations(src) == [(2, "test_shell_and_python_agree", "phrase")]


def test_laundered_comment_cleared_by_marker() -> None:
    src = (
        '@pytest.mark.drift_guard("the shell side cannot import the Python set")\n'
        "def test_shell_and_python_agree():\n"
        "    # canonical char set, mirrored from the per-layer suites\n"
        "    assert SHELL_CHARS == PY_CHARS\n"
    )
    assert mod.violations(src) == []


def test_laundering_is_not_cleared_by_the_structural_optout() -> None:
    """`# not-a-drift-guard:` clears a STRUCTURAL-only hit. Laundering is a
    self-declaration, so it survives the opt-out as intent phrasing does."""
    src = (
        "def test_shell_and_python_agree():\n"
        "    # not-a-drift-guard: the two are generated from one template\n"
        "    # canonical char set, mirrored from the per-layer suites\n"
        "    assert SHELL_CHARS == PY_CHARS\n"
    )
    assert mod.violations(src) == [(3, "test_shell_and_python_agree", "phrase")]


@pytest.mark.parametrize("token", ["not-a-drift-guard", "drift-guard-ok"])
def test_an_annotation_line_never_flags_itself(token: str) -> None:
    """Skip the annotation line: both tokens contain "drift-guard", and a reason
    naturally uses the words this check looks for."""
    src = (
        "def test_a():\n"
        f"    # {token}: the canonical rows are mirrored from an external vendor\n"
        "    assert f() == 1\n"
    )
    assert mod.violations(src) == []


@pytest.mark.parametrize(
    ("first_line", "suppressed"),
    [
        # The class opens on the marker's line and holds the guard.
        ("class TestSync:  # drift-guard-ok: two runtimes, no shared SSOT\n", True),
        # `X = 1` ends on its own line, so it speaks for nothing below it.
        (
            "X = 1  # drift-guard-ok: two runtimes, no shared SSOT\nclass TestSync:\n",
            False,
        ),
    ],
)
def test_a_trailing_reason_covers_a_guard_only_inside_the_construct_it_opens(
    first_line: str, suppressed: bool
) -> None:
    src = (
        first_line
        + "    def test_shell_and_python_agree(self):\n"
        + "        # canonical char set, mirrored from the per-layer suites\n"
        + "        assert SHELL_CHARS == PY_CHARS\n"
    )
    assert (mod.violations(src) == []) is suppressed


# ── comments come from the grammar, not from text that looks like one ──


@pytest.mark.parametrize(
    "literal",
    [
        # A fixture for THIS lint: the string spells the laundered form verbatim.
        '"    # canonical rows, mirrored from the loader"',
        # An error message a check prints, quoting the shape it flags.
        "'expected # canonical set, duplicated below'",
    ],
)
def test_a_string_literal_is_not_a_comment(literal: str) -> None:
    """A string that the program BUILDS claims nothing about the tree."""
    assert mod.violations(f"def test_a():\n    got = {literal}\n    assert got\n") == []


def test_a_faked_optout_in_a_string_literal_does_not_suppress() -> None:
    """An opt-out token inside a string literal is no comment, so the guard stands."""
    src = (
        "def test_examples_cover_the_config():\n"
        "    live = json.load(open('detectors.json'))\n"
        "    hint = 'add a # not-a-drift-guard: <reason> comment'\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(live)\n"
    )
    assert mod.violations(src) == [(1, "test_examples_cover_the_config", "structural")]


def test_laundering_pass_reaches_non_python_suites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The phrase pass for JS and shell also finds the laundered comment."""
    suite = tmp_path / "chars.test.mjs"
    suite.write_text(
        "// canonical char set, mirrored from the Python suite\n", encoding="utf-8"
    )
    assert mod.main([str(suite)]) == 1
    assert f"{suite}:1: drift-guard intent" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name, suite, flagged",
    [
        # Values that the program builds. The second holds a ` // ` in a string.
        (
            "template literal",
            "const s = `canonical rows, mirrored from the loader`;",
            False,
        ),
        (
            "string containing a //",
            'const m = "see // canonical rows, mirrored from the loader";',
            False,
        ),
        # A block comment after code on the same line has no ` // ` delimiter.
        (
            "trailing block comment",
            "run(); /* canonical rows, mirrored from the loader */",
            True,
        ),
        # Non-vacuity for the two string rows above.
        ("line comment", "// canonical rows, mirrored from the loader", True),
        (
            "jsdoc block",
            "/**\n * canonical rows, mirrored from the loader\n */",
            True,
        ),
    ],
)
def test_js_laundering_uses_the_grammar(
    tmp_path: Path, name: str, suite: str, flagged: bool
) -> None:
    """A `//` inside a string is no comment, and a `/* … */` block is one on every line."""
    path = tmp_path / "chars.test.mjs"
    path.write_text(suite + "\n", encoding="utf-8")
    assert mod.main([str(path)]) == int(flagged)


def test_typescript_annotations_do_not_hide_a_comment(tmp_path: Path) -> None:
    """A `.ts` suite needs the TypeScript grammar: in the JavaScript one a type
    annotation is an ERROR node and the comment after it is lost."""
    path = tmp_path / "chars.test.ts"
    path.write_text(
        "const rows: Record<string, number> = load();\n"
        "// canonical rows, mirrored from the loader\n",
        encoding="utf-8",
    )
    assert mod.main([str(path)]) == 1


@pytest.mark.parametrize(
    "name, script, flagged",
    [
        # The two shell probes of shell-lint-parsing.md: the shell runs neither.
        ("message string", 'gb_warn "canonical rows, mirrored from the loader"', False),
        (
            "heredoc body",
            "cat <<'EOF' > doc.txt\n# canonical rows, mirrored from the loader\nEOF",
            False,
        ),
        # Non-vacuity for both probes: a REAL comment must fire.
        ("real comment", "# canonical rows, mirrored from the loader", True),
        ("trailing comment", "x=1  # canonical rows, mirrored from the loader", True),
    ],
)
def test_shell_laundering_uses_the_grammar(
    tmp_path: Path, name: str, script: str, flagged: bool
) -> None:
    """Runs the audit of `.claude/rules/shell-lint-parsing.md` through `main()`."""
    suite = tmp_path / "checks.test.sh"
    suite.write_text(script + "\n", encoding="utf-8")
    assert mod.main([str(suite)]) == int(flagged)


def test_laundering_pass_respects_the_text_annotation() -> None:
    text = (
        "// drift-guard-ok: the vendor owns the upstream value\n"
        "// canonical char set, mirrored from the Python suite\n"
    )
    assert mod.text_violations(text) == []


# ── Structural trigger: a maintained copy pinned against a read source ────────
# The fixture avoids each guard phrase, and it still asserts that a hand-kept
# collection equals a file-derived one.

_LAUNDERED_GUARD = (
    "def test_examples_cover_the_config():\n"
    '    """SSOT-coverage contract: examples cover the live set."""\n'
    "    live = json.load(open('detectors.json'))\n"
    "    assert sorted(EXAMPLES.keys()) == sorted(live)\n"
)


def test_structural_trigger_catches_laundered_guard() -> None:
    """The structural trigger finds a guard that uses no intent phrase: it reads a
    source and asserts an UPPER_CASE constant's keys equal it."""
    assert mod.violations(_LAUNDERED_GUARD) == [
        (1, "test_examples_cover_the_config", "structural")
    ]


def test_structural_trigger_cleared_by_marker() -> None:
    marked = (
        '@pytest.mark.drift_guard("JS pre-gate is a distinct ReDoS-safe representation")\n'
        + _LAUNDERED_GUARD
    )
    assert mod.violations(marked) == []


def test_structural_trigger_cleared_by_optout() -> None:
    """A reasoned opt-out clears a genuine collection-equality unit test."""
    opted = (
        "def test_examples_cover_the_config():\n"
        "    live = json.load(open('detectors.json'))\n"
        "    # not-a-drift-guard: EXAMPLES is the code output, live is the fixture\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(live)\n"
    )
    assert mod.violations(opted) == []


@pytest.mark.parametrize(
    "src",
    [
        # Output against expected: the left side calls the code under test.
        (
            "def test_collector_returns_expected():\n"
            "    data = json.load(open('x.json'))\n"
            "    assertCountEqual(collect(data), {'a', 'b'})\n"
        ),
        # No source read, so this stays below the trigger (a known gap).
        (
            "def test_two_local_lists():\n"
            "    assert sorted(EXAMPLES.keys()) == ['a', 'b']\n"
        ),
        # Allowed: reads one config and checks each entry by membership.
        (
            "def test_code_handles_every_entry():\n"
            "    for e in json.load(open('cfg.json')):\n"
            "        assert handles(e)\n"
        ),
    ],
)
def test_structural_trigger_ignores_non_guards(src: str) -> None:
    assert mod.violations(src) == []


def test_assert_count_equal_needs_a_maintained_copy() -> None:
    """assertCountEqual fires only when an argument is a maintained copy pinned to
    a read source."""
    non_guard = (
        "def test_x(self):\n"
        "    got = json.load(open('x.json'))\n"
        "    self.assertCountEqual(got, expected)\n"
    )
    guard = (
        "def test_x(self):\n"
        "    got = json.load(open('x.json'))\n"
        "    self.assertCountEqual(got, EXPECTED_SET)\n"
    )
    assert mod.violations(non_guard) == []
    assert mod.violations(guard) == [(1, "test_x", "structural")]


# ── the read may sit outside the function that compares against it ────────────
# It can sit at module scope, in a fixture, or in a read accessor.

_HOISTED_GUARDS = {
    "module-level assignment": (
        '_LIVE = json.loads(Path("detectors.json").read_text())\n'
        "\n"
        "def test_examples_cover_the_config():\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(_LIVE)\n"
    ),
    "read accessor": (
        "def _live():\n"
        '    return json.load(open("detectors.json"))\n'
        "\n"
        "def test_examples_cover_the_config():\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(_live())\n"
    ),
    "fixture that reads": (
        "@pytest.fixture\n"
        "def live():\n"
        "    return yaml.safe_load(CFG.read_text())\n"
        "\n"
        "def test_examples_cover_the_config(live):\n"
        "    assert set(EXAMPLES) == set(live)\n"
    ),
}


@pytest.mark.parametrize("src", _HOISTED_GUARDS.values(), ids=list(_HOISTED_GUARDS))
def test_a_hoisted_read_still_reads_as_a_guard(src: str) -> None:
    assert [hit.name for hit in mod.violations(src)] == [
        "test_examples_cover_the_config"
    ]


def test_a_hoisted_guard_clears_with_the_marker() -> None:
    """Non-vacuity for the cases above: a stated reason clears each one."""
    for src in _HOISTED_GUARDS.values():
        marked = src.replace(
            "def test_examples_cover_the_config",
            '@pytest.mark.drift_guard("the vendor owns detectors.json")\n'
            "def test_examples_cover_the_config",
        )
        assert mod.violations(marked) == []


def test_a_transforming_helper_does_not_carry_the_read() -> None:
    """A module-level helper that reads and then TRANSFORMS is not an accessor.
    Nothing can tell its return value from the output of the code under test."""
    src = (
        "def _route(text):\n"
        "    return routing.routing(yaml.load(text), text)\n"
        "\n"
        "def test_marker_inside_a_step_is_not_a_classification():\n"
        "    route = _route(TEXT)\n"
        "    assert (route.opted_out, route.marker_error) == (False, None)\n"
    )
    assert mod.violations(src) == []


def test_a_read_disconnected_from_the_equality_is_not_a_guard() -> None:
    """A read that feeds neither side of the comparison does not count."""
    src = (
        "def test_x():\n"
        "    data = json.load(open('x.json'))\n"
        "    run(data)\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(other_thing())\n"
    )
    assert mod.violations(src) == []


# ── a guard fanned out over parametrize is still one guard ────────────────────
# The hand-kept collection sits in the decorator, so the body compares one item
# against one item.

_FANNED_OUT = (
    '_LIVE = json.loads(Path("detectors.json").read_text())\n'
    "\n"
    '@pytest.mark.parametrize("name, opts", sorted(EXPECTED_DETECTORS.items()))\n'
    "def test_detector_matches_config(name, opts):\n"
    "    assert _LIVE[name] == opts\n"
)


def test_a_fanned_out_guard_is_flagged() -> None:
    assert mod.violations(_FANNED_OUT) == [
        (4, "test_detector_matches_config", "structural")
    ]


def test_a_fanned_out_guard_reads_list_form_argnames() -> None:
    """`parametrize` takes its argnames as a comma-separated string OR as a list."""
    src = _FANNED_OUT.replace('"name, opts"', '["name", "opts"]')
    assert mod.violations(src) == [(4, "test_detector_matches_config", "structural")]


@pytest.mark.parametrize(
    "clearing",
    [
        '@pytest.mark.drift_guard("the vendor owns detectors.json")\n',
        None,
    ],
    ids=["marker", "optout"],
)
def test_a_fanned_out_guard_clears_like_any_structural_hit(
    clearing: str | None,
) -> None:
    if clearing:
        cleared = _FANNED_OUT.replace(
            "def test_detector", clearing + "def test_detector"
        )
    else:
        cleared = _FANNED_OUT.replace(
            "    assert _LIVE",
            "    # not-a-drift-guard: EXPECTED_DETECTORS is this code's own output\n"
            "    assert _LIVE",
        )
    assert mod.violations(cleared) == []


_FAN_OUT_NON_GUARDS = {
    # The compared value comes from the code under test, so provenance ends there.
    "table-driven unit test": (
        '@pytest.mark.parametrize("src, expected", [("a", 1), ("b", 2)])\n'
        "def test_compute(src, expected):\n"
        "    assert compute(src) == expected\n"
    ),
    # Allowed: fan out over the LIVE side and check that the code handles each entry.
    "fan-out over the live side": (
        '_LIVE = json.loads(Path("x.json").read_text())\n'
        "\n"
        '@pytest.mark.parametrize("entry", sorted(_LIVE))\n'
        "def test_code_handles_every_entry(entry):\n"
        "    assert handles(entry) == True\n"
    ),
    # A file that the test's own run wrote is OUTPUT, not a second copy.
    "reads back its own output": (
        '@pytest.mark.parametrize("body, expected", [("a", "A")])\n'
        "def test_script_writes(tmp_path, body, expected):\n"
        "    run(tmp_path, body)\n"
        '    assert (tmp_path / "out.txt").read_text() == expected\n'
    ),
}


@pytest.mark.parametrize(
    "src", _FAN_OUT_NON_GUARDS.values(), ids=list(_FAN_OUT_NON_GUARDS)
)
def test_fan_out_trigger_ignores_non_guards(src: str) -> None:
    assert mod.violations(src) == []


def test_an_extraction_from_the_source_is_still_the_source() -> None:
    """Extraction keeps provenance: `findall` selects a subset of the file, so the
    assert still compares the file. `test_readme_rev.py` has this shape."""
    src = (
        "def test_readme_rev_pins_name_the_released_tag():\n"
        '    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")\n'
        "    revs = _REV.findall(readme)\n"
        "    assert set(revs) == {expected}\n"
    )
    assert mod.violations(src) == [
        (1, "test_readme_rev_pins_name_the_released_tag", "structural")
    ]


def test_a_fixture_that_reads_only_to_write_supplies_no_source() -> None:
    """A fixture that reads a file, writes it elsewhere and returns the directory
    does not return the file that it read."""
    src = (
        "@pytest.fixture\n"
        "def sandbox(tmp_path):\n"
        '    (tmp_path / "s.sh").write_bytes(SESSION_SETUP.read_bytes())\n'
        "    return tmp_path\n"
        "\n"
        '@pytest.mark.parametrize("name, expected", EXPECTED.items())\n'
        "def test_hook(sandbox, name, expected):\n"
        "    assert sandbox[name] == expected\n"
    )
    assert mod.violations(src) == []


def test_an_optout_on_the_case_table_clears_a_fanned_out_guard() -> None:
    """The hand-kept collection sits in the decorator, so the source span starts at
    the first decorator. An opt-out written there must clear the finding."""
    src = (
        '_LIVE = json.loads(Path("d.json").read_text())\n'
        "\n"
        "# not-a-drift-guard: EXPECTED is this code's own output\n"
        '@pytest.mark.parametrize("name, opts", EXPECTED.items())\n'
        "def test_d(name, opts):\n"
        "    assert _LIVE[name] == opts\n"
    )
    assert mod.violations(src) == []


def test_a_comprehension_does_not_carry_the_read() -> None:
    """A comprehension ends provenance. Many dogfood tests here build `offenders`
    from a read and assert that it equals `[]`, which is a maintained copy."""
    src = (
        '_LIVE = json.loads(Path("x.json").read_text())\n'
        "\n"
        "def test_tree_is_clean():\n"
        "    offenders = [x for x in _LIVE if bad(x)]\n"
        "    assert offenders == []\n"
    )
    assert mod.violations(src) == []


@pytest.mark.parametrize(
    "source",
    [
        # Not a function (a module-level mention) -> skipped.
        '"""drift guard for the whole module"""\nx = 1\n',
        # Function whose name doesn't start with test_ -> skipped.
        'def _helper():\n    """so it can\'t drift"""\n',
        # A test that merely mentions drift without guard intent -> not flagged.
        'def test_tool_detects_drift():\n    """the checker reports drift"""\n',
        # No guard-shaped docstring, nothing to flag.
        "def test_ordinary():\n    pass\n",
        # A file that does not parse produces no findings.
        "def (:\n",
    ],
)
def test_violations_ignores_non_guards(source: str) -> None:
    assert mod.violations(source) == []


@pytest.mark.parametrize(
    "line, flagged",
    [
        ("  it('configs must stay in sync', () => {", True),
        ("  // asserted on the source so it can't drift", True),
        ("  it('the two pins move in lockstep', () => {", True),
        ("  # the host and container lists are kept in sync", True),
        # a same-line reason-bearing annotation excuses it
        ("  it('must stay in sync'); // drift-guard-ok: cross-language SSOT", False),
        # a mere mention of drift without guard intent is not flagged
        ("  // the tool reports drift and rewrites", False),
        ("  echo 'building'", False),
    ],
)
def test_text_violations_phrase_pass(line: str, flagged: bool) -> None:
    hits = mod.text_violations(line + "\n")
    assert bool(hits) is flagged
    if flagged:
        assert hits[0][0] == 1


def test_text_violations_annotation_on_preceding_line() -> None:
    text = (
        "// drift-guard-ok: two runtimes, no shared SSOT\n"
        "it('the two configs must stay in sync', () => {});\n"
    )
    assert mod.text_violations(text) == []


def test_text_violations_bare_annotation_without_reason_still_fires() -> None:
    # A reasonless `drift-guard-ok` (no colon/value) does not suppress.
    text = "it('must stay in sync'); // drift-guard-ok\n"
    assert len(mod.text_violations(text)) == 1


def test_main_flags_non_python_guard_and_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "config.test.mjs"
    bad.write_text("test('configs must stay in sync', () => {});\n", encoding="utf-8")
    assert mod.main([str(bad)]) == 1
    err = capsys.readouterr().err
    assert f"{bad}:1: drift-guard intent" in err
    assert "drift-guard-ok:" in err


def test_main_accepts_annotated_non_python_guard(tmp_path: Path) -> None:
    good = tmp_path / "check.sh"
    good.write_text(
        "# drift-guard-ok: mirrors an external upstream value, no SSOT\n"
        "assert_equal must stay in sync\n",
        encoding="utf-8",
    )
    assert mod.main([str(good)]) == 0


# ── a finding points at the line that DECLARES the guard ─────────────────────


_DECLARING_LINES = {
    "docstring below the def": (
        "def test_hosts():\n"
        '    """Check the allow list.\n'
        "\n"
        "    The two host tables can't drift apart.\n"
        '    """\n'
        "    assert f() == 1\n",
        4,
    ),
    # The name IS on the `def` line.
    "name on the def line": (
        "def test_hosts_must_stay_in_sync():\n    assert f() == 1\n",
        1,
    ),
    "name under a decorator": (
        "@pytest.mark.slow\ndef test_hosts_must_stay_in_sync():\n    assert f() == 1\n",
        2,
    ),
    "laundered body comment": (
        "def test_hosts():\n"
        "    assert f() == 1\n"
        "    # the canonical rows, mirrored from the loader\n"
        "    assert g() == 2\n",
        3,
    ),
}


@pytest.mark.parametrize(
    "src, line", _DECLARING_LINES.values(), ids=list(_DECLARING_LINES)
)
def test_a_phrase_hit_lands_on_the_declaring_line(src: str, line: int) -> None:
    assert [hit.line for hit in mod.violations(src)] == [line]


def test_a_structural_hit_lands_on_the_def() -> None:
    """The structure is the whole function, so the finding points at the `def`."""
    src = (
        "def test_examples_cover_the_config():\n"
        "    live = json.load(open('detectors.json'))\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(live)\n"
    )
    assert mod.violations(src) == [(1, "test_examples_cover_the_config", "structural")]


def test_a_phrase_split_over_two_literals_lands_on_the_first() -> None:
    """The AST joins a split docstring, so a phrase can match no single line of the
    file. The finding then uses the literal's first line."""
    src = 'def test_a():\n    ("the two must stay in "\n     "sync")\n'
    assert mod.violations(src) == [(2, "test_a", "phrase")]


# ── the hatch each route accepts ──────────────────────────────────────────────


def test_a_phrase_hit_clears_with_the_allow_annotation() -> None:
    """`# drift-guard-ok:` clears a phrasing hit, as it does in the JS and shell pass."""
    src = (
        "def test_a():\n"
        '    """drift guard: lists agree"""\n'
        "    # drift-guard-ok: the vendor owns the upstream list\n"
        "    assert f() == 1\n"
    )
    assert mod.violations(src) == []


def test_the_allow_annotation_clears_a_structural_hit_too() -> None:
    """`drift-guard-ok:` states why a guard is necessary, so it clears a hit from
    either route. `not-a-drift-guard:` clears only the structural route."""
    src = (
        "def test_examples_cover_the_config():\n"
        "    live = json.load(open('detectors.json'))\n"
        "    # drift-guard-ok: the vendor owns detectors.json\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(live)\n"
    )
    assert mod.violations(src) == []


def test_a_reasonless_allow_annotation_does_not_clear_a_phrase_hit() -> None:
    src = (
        "def test_a():\n"
        '    """drift guard: lists agree"""\n'
        "    # drift-guard-ok\n"
        "    assert f() == 1\n"
    )
    assert mod.violations(src) == [(2, "test_a", "phrase")]


def test_the_module_declaration_takes_pytestmark_and_not_an_annotation() -> None:
    """An annotation sits in one function, so it cannot answer a file-wide claim."""
    src = (
        '"""These tests must stay in sync with the live config."""\n'
        "# drift-guard-ok: the upstream value is not ours\n"
        f"{_PLAIN_TEST}"
    )
    assert mod.violations(src) == [(1, "<module>", "module")]


_HATCH_BY_ROUTE = {
    "phrase": (
        'def test_a():\n    """drift guard: lists agree"""\n',
        "drift-guard-ok:",
        "not-a-drift-guard:",
    ),
    "structural": (
        "def test_a():\n"
        "    live = json.load(open('detectors.json'))\n"
        "    assert sorted(EXAMPLES.keys()) == sorted(live)\n",
        "not-a-drift-guard:",
        "drift-guard-ok:",
    ),
}


@pytest.mark.parametrize(
    "src, hatch, other", _HATCH_BY_ROUTE.values(), ids=list(_HATCH_BY_ROUTE)
)
def test_main_names_the_hatch_the_route_accepts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    src: str,
    hatch: str,
    other: str,
) -> None:
    """Each message names the hatch that clears its own route."""
    bad = tmp_path / "bad.py"
    bad.write_text(src, encoding="utf-8")
    assert mod.main([str(bad)]) == 1
    err = capsys.readouterr().err
    assert hatch in err
    assert other not in err


def test_main_returns_one_on_violation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text('def test_a():\n    """drift guard: x"""\n', encoding="utf-8")
    assert mod.main([str(bad)]) == 1
    err = capsys.readouterr().err
    assert f"{bad}:2: drift guard 'test_a' lacks a justification" in err


def test_main_returns_zero_when_clean(tmp_path: Path) -> None:
    good = tmp_path / "good.py"
    good.write_text(
        '@pytest.mark.drift_guard("external upstream value, no SSOT")\n'
        'def test_a():\n    """drift guard: x"""\n',
        encoding="utf-8",
    )
    assert mod.main([str(good)]) == 0


def test_main_skips_an_unreadable_path(tmp_path: Path) -> None:
    assert mod.main([str(tmp_path / "absent.py")]) == 0


def _run_script(*paths: str) -> subprocess.CompletedProcess[str]:
    """Invoke the real script as pre-commit does (paths on argv)."""
    return subprocess.run(
        [sys.executable, str(_SRC), *paths],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "src",
    [
        'def test_a():\n    """drift guard: lists agree"""\n',  # drift[- ]guard
        'def test_a():\n    """an anti-drift assertion"""\n',  # anti-drift
        'def test_a():\n    """so the two cannot drift"""\n',  # cannot drift
        'def test_a():\n    """must stay in sync with the SSOT"""\n',  # in sync
        "def test_must_stay_in_sync():\n    pass\n",  # intent in the NAME
        'def test_a():\n    """A DRIFT GUARD here"""\n',  # case-insensitive
    ],
)
def test_script_rejects_unmarked_drift_guard(tmp_path: Path, src: str) -> None:
    """The script exits non-zero and names the file for each intent variant."""
    bad = tmp_path / "bad.py"
    bad.write_text(src, encoding="utf-8")
    proc = _run_script(str(bad))
    assert proc.returncode == 1
    assert str(bad) in proc.stderr
    assert "lacks a justification" in proc.stderr


def test_script_names_pytestmark_for_a_module_declaration(tmp_path: Path) -> None:
    """A file-wide finding must state the file-wide remedy, not a test to decorate."""
    bad = tmp_path / "bad.py"
    bad.write_text(
        '"""These tests must stay in sync with the live config."""\n'
        "def test_a():\n    assert load() == 1\n",
        encoding="utf-8",
    )
    proc = _run_script(str(bad))
    assert proc.returncode == 1
    assert f"{bad}:1:" in proc.stderr
    assert "pytestmark = pytest.mark.drift_guard" in proc.stderr


def test_script_accepts_marked_and_non_guard(tmp_path: Path) -> None:
    """A justified marker and a plain mention of drift both pass."""
    good = tmp_path / "good.py"
    good.write_text(
        '@pytest.mark.drift_guard("external upstream value, no SSOT")\n'
        'def test_a():\n    """drift guard: lists agree"""\n'
        'def test_tool_detects_drift():\n    """the checker reports drift"""\n',
        encoding="utf-8",
    )
    proc = _run_script(str(good))
    assert proc.returncode == 0
    assert proc.stderr == ""


def test_own_test_tree_is_clean() -> None:
    """Every guard-shaped test in this repo carries the marker, or sits in a file
    that the dogfood aggregate excludes."""
    exclude = dogfood_extras_exclude()
    offenders = [
        (rel, lineno, name)
        for p in sorted((REPO_ROOT / "tests").rglob("*.py"))
        for rel in [str(p.relative_to(REPO_ROOT))]
        if not exclude.match(rel)
        for lineno, name, _ in mod.violations(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


# ── the non-Python phrase pass is scoped to test files ────────────────────
@pytest.mark.parametrize(
    "path,is_test",
    [
        ("tests/foo.test.mjs", True),
        ("src/__tests__/bar.mjs", True),
        ("spec/thing.sh", True),
        ("scripts/widget.spec.ts", True),
        ("tests/cts/test_x.sh", True),
        ("bin/sync-required-checks.sh", False),
        ("scripts/release.sh", False),
        ("src/index.mjs", False),
    ],
)
def test_is_test_path(path: str, is_test: bool) -> None:
    assert mod.is_test_path(path) is is_test


# One case per member of the test-path set, the shortest name of each class
# included. A scope filter that drops a file misses its guards silently.
@pytest.mark.parametrize(
    "path",
    [
        # directory forms
        "tests/x.py",
        "tests/test.py",
        "test/x.py",
        "src/__tests__/bar.mjs",
        "spec/thing.sh",
        "specs/thing.sh",
        # separator-prefixed basename forms
        "x_test.py",
        "x.test.js",
        "x-spec.ts",
        "scripts/widget.spec.ts",
        # `test_`-prefixed module form
        "test_x.py",
        "tests/cts/test_x.sh",
        # BARE basename forms
        "test.py",
        "x/test.py",
        "tests.py",
        "conftest.py",
        "pkg/conftest.py",
        "spec.rb",
        "x/spec.js",
        "specs.sh",
    ],
)
def test_is_test_path_matches_every_member(path: str) -> None:
    assert mod.is_test_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        # `test` or `spec` with no `/._-` boundary before it
        "latest.py",
        "src/protest.mjs",
        "greatest.sh",
        "spectrum.ts",
        "testing.py",
        # ordinary production paths
        "bin/sync-required-checks.sh",
        "scripts/release.sh",
        "src/index.mjs",
    ],
)
def test_is_test_path_rejects_non_test_paths(path: str) -> None:
    assert mod.is_test_path(path) is False


@pytest.mark.parametrize("name", ["test.sh", "spec.js", "conftest.sh"])
def test_phrase_pass_reaches_a_bare_test_filename(
    tmp_path: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`main()` flags a guard-intent phrase in a bare-named suite."""
    suite = tmp_path / name
    suite.write_text("// the two configs must stay in sync\n", encoding="utf-8")
    assert mod.main([str(suite)]) == 1
    assert f"{suite}:1: drift-guard intent" in capsys.readouterr().err


def test_phrase_pass_skips_production_shell(tmp_path) -> None:
    """The phrase pass must not fire outside TEST files: a production script can
    describe its own sync behaviour."""
    prod = tmp_path / "sync.sh"
    prod.write_text(
        "#!/bin/bash\n# keeps the ruleset in lockstep with main\n", encoding="utf-8"
    )
    assert mod.main([str(prod)]) == 0
    test_file = tmp_path / "tests" / "sync.test.mjs"
    test_file.parent.mkdir()
    test_file.write_text(
        "// this suite is a drift guard for the ruleset\n", encoding="utf-8"
    )
    assert mod.main([str(test_file)]) == 1
