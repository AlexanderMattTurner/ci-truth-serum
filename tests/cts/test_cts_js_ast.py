"""Example-based tests for ci_truth_serum/_cts_js_ast.py, the tree-sitter wrapper that
the JS and TS lints parse through.

``test_fuzz_comments.py`` holds the property and fuzz invariants.
"""

import pytest

from tests._helpers import load_hook

js_ast = load_hook("_cts_js_ast.py", "check_js_ast")


@pytest.mark.parametrize(
    "path, expected",
    [
        ("a.js", True),
        ("a.mjs", True),
        ("a.cjs", True),
        ("a.jsx", True),
        ("a.ts", True),
        ("a.mts", True),
        ("a.cts", True),
        ("a.tsx", True),
        # A dotted name and a Windows separator both resolve.
        ("dir/sub/chars.test.mjs", True),
        (r"dir\sub\chars.test.mjs", True),
        ("A.MJS", True),
        ("a.py", False),
        ("a.sh", False),
        ("a.json", False),
        ("a.md", False),
        # No suffix, so `name.rindex(".")` must not run.
        ("hooks/pre-commit", False),
        # A name that only LOOKS like it carries one of our suffixes.
        ("a.mjs.bak", False),
        ("mjs", False),
    ],
)
def test_is_js_source(path: str, expected: bool) -> None:
    assert js_ast.is_js_source(path) is expected


def test_parse_returns_the_program_root() -> None:
    root = js_ast.parse("const x = 1;", "a.js")
    assert root.type == "program"
    assert root.text.decode() == "const x = 1;"


def test_parse_is_reusable_across_calls_and_grammars() -> None:
    # The parser cache must not hand the JS parser a TypeScript file, or the reverse.
    assert js_ast.parse("const a = 1;", "a.js").type == "program"
    assert js_ast.parse("let b: string;", "b.ts").type == "program"
    assert js_ast.parse("const c = 2;", "c.mjs").type == "program"


@pytest.mark.parametrize(
    "path, source",
    [
        # A type annotation is a syntax error under the JavaScript grammar.
        ("a.ts", "function f(x: number): string { return String(x); }"),
        # A JSX element is a syntax error under the plain TypeScript grammar.
        ("a.tsx", "const el = <div className='x'>hi</div>;"),
        ("a.jsx", "const el = <div className='x'>hi</div>;"),
    ],
)
def test_each_suffix_gets_a_grammar_that_accepts_its_syntax(
    path: str, source: str
) -> None:
    """The wrong grammar gives a tree of ERROR nodes and loses every comment after the
    first error."""
    assert not js_ast.parse(source, path).has_error


def test_parse_rejects_a_path_it_has_no_grammar_for() -> None:
    """A `.py` file parsed as JavaScript would report comments that are not there."""
    with pytest.raises(ValueError, match="not a JavaScript/TypeScript path"):
        js_ast.parse("x = 1", "a.py")


def test_parse_yields_a_tree_for_malformed_source() -> None:
    """tree-sitter never raises on bad input, so a half-written file cannot stop a hook."""
    root = js_ast.parse("function ( { const // ", "a.js")
    assert root.type == "program"
    assert root.has_error
