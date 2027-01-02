"""Tests for ci_truth_serum/_cts_fastyaml.py, the one loader the pack parses through.

- The pack must reach libyaml when PyYAML has it: the pure-Python scanner is the
  pack's dominant cost.
- The two loaders must agree, because a shifted mark or a dropped key moves findings.
  The agreement runs one way: libyaml accepts a little more, and
  `test_the_c_loader_accepts_a_trailing_tab_the_python_one_rejects` pins that case.
"""

import importlib.util
import subprocess

import pytest
import yaml
from hypothesis import assume, given
from hypothesis import strategies as st

from tests._helpers import HOOKS_DIR, REPO_ROOT, load_hook

mod = load_hook("_cts_fastyaml.py", "_cts_fastyaml")
wf = load_hook("_cts_workflow.py", "_cts_workflow")
views = load_hook("_cts_yaml_views.py", "_cts_yaml_views")
cwp = load_hook("check_workflow_pipefail.py", "check_workflow_pipefail")

# It shares `_cts_workflow`'s mapping constructor, so only the parser underneath differs.
PureLineLoader = type("PureLineLoader", (yaml.SafeLoader,), {})
PureLineLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, wf._mapping_with_line
)

_DOC = "on:\n  push:\n    branches: [main]\njobs:\n  a:\n    steps:\n      - run: x\n"


class _PureScannerReached(Exception):
    """Raised in place of PyYAML's Python scanner, to prove it never runs."""


# ── the fast loader is the one that runs ─────────────────────────────────
@pytest.mark.skipif(
    not hasattr(yaml, "CSafeLoader"), reason="PyYAML built without libyaml"
)
@pytest.mark.parametrize("loader", [mod.SafeLoader, wf.LineLoader, cwp._LineLoader])
def test_pack_loaders_never_enter_the_python_scanner(
    monkeypatch: pytest.MonkeyPatch, loader: type
) -> None:
    def _boom(self: object) -> None:
        raise _PureScannerReached

    monkeypatch.setattr(yaml.scanner.Scanner, "fetch_more_tokens", _boom)
    assert yaml.load(_DOC, Loader=loader)["jobs"]["a"]["steps"][0]["run"] == "x"


@pytest.mark.skipif(
    not hasattr(yaml, "CSafeLoader"), reason="PyYAML built without libyaml"
)
def test_the_python_scanner_probe_is_not_vacuous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe above proves something only if the pure loader trips it."""

    def _boom(self: object) -> None:
        raise _PureScannerReached

    monkeypatch.setattr(yaml.scanner.Scanner, "fetch_more_tokens", _boom)
    with pytest.raises(_PureScannerReached):
        yaml.load(_DOC, Loader=PureLineLoader)


def test_falls_back_to_the_python_loader_without_libyaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PyYAML built from source has no `CSafeLoader`; the pack still parses."""
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    spec = importlib.util.spec_from_file_location(
        "_fastyaml_nolibyaml", HOOKS_DIR / "_cts_fastyaml.py"
    )
    fallback = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fallback)

    assert fallback.SafeLoader is yaml.SafeLoader
    assert fallback.safe_load(_DOC)["jobs"]["a"]["steps"][0]["run"] == "x"


# ── the two loaders agree ────────────────────────────────────────────────
def _corpus() -> list[str]:
    """Every YAML file this repo tracks."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "*.yml", "*.yaml"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(p for p in out.split("\0") if p)


CORPUS = _corpus()


# Shapes the repo's own workflows do not carry, where two YAML implementations
# are most likely to disagree.
EDGE_DOCUMENTS = {
    "anchor_and_alias": "base: &b {a: 1}\nuse: *b\n",
    "merge_key": "base: &b {a: 1}\nuse:\n  <<: *b\n  c: 2\n",
    "duplicate_key": "a: 1\na: 2\n",
    "yaml_1_1_booleans": "on: yes\noff: no\nn: n\n",
    "sexagesimal_like": "t: 12:30\nv: 1:2:3\n",
    "block_scalars": "a: |\n  one\n  two\nb: >-\n  three\n  four\n",
    "empty_and_nulls": "a:\nb: ~\nc: null\n",
    "unicode_and_escapes": 'a: "caf\\u00e9 \\t tab"\nb: 🙂\n',
    "quoted_hash": 'a: "#general"\nb: v # comment\n',
    "explicit_tags": "a: !!str 7\nb: !!int '8'\nc: !!binary aGk=\n",
    "nested_flow": "a: [{b: [1, 2]}, {c: {d: e}}]\n",
    "multi_document": "a: 1\n---\nb: 2\n",
    "empty_document": "",
}


def _shape(node: yaml.Node, seen: set[int] | None = None) -> object:
    """A node's kind, tag, marks and children — everything a check reads."""
    seen = set() if seen is None else seen
    if node is None or id(node) in seen:
        return None if node is None else ("alias", node.tag)
    seen = seen | {id(node)}
    marks = (
        type(node).__name__,
        node.tag,
        node.start_mark.line,
        node.start_mark.column,
        node.end_mark.line,
        node.end_mark.column,
    )
    if isinstance(node, yaml.ScalarNode):
        return marks + (node.value,)
    if isinstance(node, yaml.SequenceNode):
        return marks + tuple(_shape(child, seen) for child in node.value)
    return marks + tuple(
        (_shape(k, seen), _shape(v, seen))
        for k, v in node.value  # mapping pairs
    )


def _scalar_spans(text: str, loader: type) -> list[tuple[int, int]]:
    return [
        (token.start_mark.index, token.end_mark.index)
        for token in yaml.scan(text, Loader=loader)
        if isinstance(token, yaml.tokens.ScalarToken)
    ]


def test_the_corpus_is_populated() -> None:
    """Non-vacuity: with no files, the parity test below collects zero cases."""
    assert len(CORPUS) > 20, f"only {len(CORPUS)} tracked YAML files — glob broke?"


@pytest.mark.parametrize("relpath", CORPUS)
def test_loaders_agree_on_the_repo_corpus(relpath: str) -> None:
    assert CORPUS, "no tracked YAML found — the corpus glob broke"
    text = (REPO_ROOT / relpath).read_text(encoding="utf-8")

    assert yaml.load(text, Loader=wf.LineLoader) == yaml.load(
        text, Loader=PureLineLoader
    ), f"{relpath}: the two loaders built different documents"
    assert _shape(mod.compose(text)) == _shape(
        yaml.compose(text, Loader=yaml.SafeLoader)
    ), f"{relpath}: the two loaders placed nodes at different marks"
    assert _scalar_spans(text, mod.SafeLoader) == _scalar_spans(
        text, yaml.SafeLoader
    ), f"{relpath}: the two scanners disagree on where scalars end"


@pytest.mark.parametrize("name", sorted(EDGE_DOCUMENTS))
def test_loaders_agree_on_edge_shapes(name: str) -> None:
    text = EDGE_DOCUMENTS[name]

    def _load(loader: type) -> object:
        return _outcome(lambda t: yaml.load(t, Loader=loader), text)

    assert _load(wf.LineLoader) == _load(PureLineLoader)
    assert _scalar_spans(text, mod.SafeLoader) == _scalar_spans(text, yaml.SafeLoader)


def test_line_tags_survive_the_c_parser() -> None:
    """The `__line__` tag is why the pack subclasses a loader at all: a finding
    must land on the step's own line."""
    doc = yaml.load(_DOC, Loader=wf.LineLoader)
    assert doc["__line__"] == 1
    assert doc["jobs"]["a"]["__line__"] == 6  # `steps:`, the mapping's first key
    assert doc["jobs"]["a"]["steps"][0]["__line__"] == 7


# ── the two loaders agree on generated input too ─────────────────────────
_FRAGMENTS = [
    "on:\n  push:\n    branches: [main]",
    "jobs:\n  a:\n    steps:\n      - run: echo hi",
    "a: &anchor {k: v}\nb: *anchor",
    "x: |\n  line\n   deeper",
    "y: >-\n  folded\n  text",
    "- 1\n- 2\n- {a: b}",
    "k: '#not a comment'  # a comment",
    "dup: 1\ndup: 2",
    "\ttab",
    "---\nz: 1\n---\nz: 2",
    "unicode: héllo 🙂",
    "empty:",
]


@st.composite
def _yaml_text(draw: st.DrawFn) -> str:
    """Concatenated YAML fragments plus optional garbage."""
    parts = draw(st.lists(st.sampled_from(_FRAGMENTS), max_size=4))
    if draw(st.booleans()):
        parts.append(draw(st.text(max_size=60)))
    return "\n".join(parts)


REFUSED = ("refused",)


def _outcome(load: object, text: str) -> object:
    """The document LOAD builds from TEXT, or `("refused",)` when it will not.

    The refusal names no error class, because the two parsers pick different
    `yaml.YAMLError` subclasses and every check catches the base class."""
    try:
        return ("parsed", load(text))
    except yaml.YAMLError:
        return REFUSED


@given(text=_yaml_text())
def test_the_c_loader_builds_what_the_python_loader_built(text: str) -> None:
    """When the Python loader parses an input, the pack's loader builds the same
    document. An error other than `yaml.YAMLError` escapes `_outcome` and fails here."""
    expected = _outcome(yaml.safe_load, text)
    assume(expected != REFUSED)  # libyaml accepts a superset — see the tab case
    assert _outcome(mod.safe_load, text) == expected
    assert _outcome(lambda t: yaml.load(t, Loader=wf.LineLoader), text) == _outcome(
        lambda t: yaml.load(t, Loader=PureLineLoader), text
    )


@given(text=_yaml_text())
def test_scalar_spans_agree_on_generated_input(text: str) -> None:
    """`strip_yaml_comments` blanks comments off these spans, so a scanner that
    ended a scalar elsewhere would hide a real finding or invent one."""
    expected = _outcome(lambda t: _scalar_spans(t, yaml.SafeLoader), text)
    assume(expected != REFUSED)
    assert _outcome(lambda t: _scalar_spans(t, mod.SafeLoader), text) == expected


_BOM_DOC = '\ufeffjobs:\n  a:\n    name: "x  # not a comment"\n    runs-on: os\n'


def test_compose_marks_index_a_text_that_opens_with_a_byte_order_mark() -> None:
    """A check slices its own text by these marks, BOM included."""
    nodes = [v for _k, v in mod.compose(_BOM_DOC).value[0][1].value[0][1].value]
    assert [_BOM_DOC[n.start_mark.index : n.end_mark.index] for n in nodes] == [
        '"x  # not a comment"',
        "os",
    ]


def test_scan_spans_index_a_text_that_opens_with_a_byte_order_mark() -> None:
    spans = [
        _BOM_DOC[t.start_mark.index : t.end_mark.index]
        for t in mod.scan(_BOM_DOC)
        if isinstance(t, yaml.ScalarToken)
    ]
    assert spans == ["jobs", "a", "name", '"x  # not a comment"', "runs-on", "os"]


def test_a_marker_in_a_quoted_run_survives_a_byte_order_mark() -> None:
    # A span one character early leaves the closing quote in the script, and bash then
    # reads the marker as part of an unclosed string.
    text = "\ufeffjobs:\n  a:\n    steps:\n      - run: 'echo hi  # keep: me'\n"
    view = [line.strip() for line in views.yaml_script_view(text)]
    assert view == ["", "", "", "# keep: me"]


def test_the_c_loader_accepts_a_trailing_tab_the_python_one_rejects() -> None:
    """PyYAML's Python scanner refuses a tab after a plain scalar. libyaml reads it as
    separation whitespace, as YAML does.

    `compose` and `scan` send a file with a byte-order mark to the Python scanner, so
    they refuse the tab there. `safe_load` accepts it."""
    text = "jobs:\n  a:\n    steps:\n      - run: echo hi\t\n"
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    assert mod.safe_load(text) == {"jobs": {"a": {"steps": [{"run": "echo hi"}]}}}
    assert mod.safe_load("\ufeff" + text) == mod.safe_load(text)
    with pytest.raises(yaml.YAMLError):
        mod.compose("\ufeff" + text)
