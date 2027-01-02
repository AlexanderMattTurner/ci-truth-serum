"""Property/fuzz tests for ci_truth_serum/_cts_comments and its _cts_js_ast parser.

For ALL inputs, in every language:

  * ``comment_lines`` never raises;
  * every reported line number is a real 1-based line of the text;
  * the reported body occurs on that line;
  * the result is deterministic, and the path alone picks the grammar.
"""

import string

from hypothesis import example, given
from hypothesis import strategies as st

from tests._helpers import load_hook

comments = load_hook("_cts_comments.py", "fuzz_comments")
sources = load_hook("_cts_sources.py", "fuzz_comments_sources")
js_ast = load_hook("_cts_js_ast.py", "fuzz_js_ast")

# Constructs a text scan gets wrong: delimiters inside strings, split block comments,
# heredocs, and a trailing `#`/`//` with and without a space.
_TOKENS = [
    "// line",
    "/* block */",
    "/**",
    " * jsdoc",
    " */",
    "# hash",
    "x = 1  # trailing",
    "run();  // trailing",
    'const m = "see // not a comment";',
    "const t = `a ${/* real */ 1} b`;",
    "cat <<'EOF'",
    "EOF",
    'echo "# printed"',
    "let x: number = 1;",
    "<div className='x'>hi</div>",
    "'",
    '"',
    "`",
    "\\",
    "/*",
    "*/",
]
# Escapes, so no invisible byte hides here: RLO, ZWSP, ZWJ, BOM, combining accent,
# astral emoji, and the two Unicode line separators that end a line in JS.
_WEIRD = "\u202e\u200b\u200d\ufeff\u0301\U0001f600\u2028\u2029"
_LINE = st.one_of(
    st.sampled_from(_TOKENS),
    st.text(alphabet=string.printable + _WEIRD, max_size=40),
)
# One path per branch of the dispatcher, including the two with no grammar.
_PATHS = st.sampled_from(
    [
        "a.py",
        "a.pyi",
        "a.sh",
        ".hooks/pre-commit",
        "a.js",
        "suite.test.mjs",
        "a.ts",
        "a.tsx",
        "a.yaml",
        "a.md",
        "no_suffix",
    ]
)


@st.composite
def _sources(draw) -> str:
    return draw(st.sampled_from(["\n", "\r\n", "\n\n", " "])).join(
        draw(st.lists(_LINE, max_size=16))
    )


@given(_sources(), _PATHS)
# A lone `\r` breaks a line only in Python's grammar, so the readers and this oracle
# both number lines through `source_lines`.
@example(source="[\n\r0\n// line\n/* block */", path="a.py")
@example(source="[\n\r0\n// line", path="a.py")
def test_comment_lines_never_crashes_and_reports_real_lines(
    source: str, path: str
) -> None:
    found = comments.comment_lines(source, path)
    lines = sources.source_lines(source, path)
    for lineno, body in found.items():
        assert 1 <= lineno <= len(lines)
        # An extractor that slid a span would report text the line does not hold.
        for fragment in body.split("\n"):
            assert fragment in lines[lineno - 1]


@given(_sources(), _PATHS)
def test_comment_lines_is_deterministic(source: str, path: str) -> None:
    assert comments.comment_lines(source, path) == comments.comment_lines(source, path)


@given(_sources())
def test_grammar_choice_is_a_function_of_the_path_alone(source: str) -> None:
    """A content sniff would let whoever shapes the file pick the grammar, and so change
    a lint's verdict."""
    assert js_ast.is_js_source("a.ts") and not js_ast.is_js_source("a.sh")
    assert comments.comment_lines(source, "a.ts") == comments.js_comments(
        source, "a.ts"
    )


@given(_sources(), st.sampled_from([".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"]))
def test_js_parse_never_crashes_and_stays_in_range(source: str, suffix: str) -> None:
    root = js_ast.parse(source, f"a{suffix}")
    # Input that parses to nothing valid has an ERROR root, not a `program`.
    nbytes = len(source.encode("utf-8"))
    assert 0 <= root.start_byte <= root.end_byte <= nbytes
    for node in root.children:
        assert 0 <= node.start_byte <= node.end_byte <= nbytes
