"""Example-based tests for ci_truth_serum/_cts_comments.py, which tells the
comment-reading lints which lines carry narration.

``test_fuzz_comments.py`` holds the property and fuzz invariants.
"""

import tokenize

import pytest

from tests._helpers import load_hook

comments = load_hook("_cts_comments.py", "check_comments")


# ── python_comments ──────────────────────────────────────────────────────
def test_python_comments_reads_tokens_not_text() -> None:
    """A `#` inside a string literal is not a comment. A real trailing comment is
    one, whatever spacing precedes it."""
    src = 'MSG = "run # canonical, mirrored"\nx = 1  # a real comment\ny = 2 #tight\n'
    assert comments.python_comments(src) == {2: "# a real comment", 3: "#tight"}


def test_python_comments_ignores_a_docstring() -> None:
    """A docstring is a value the module builds, so a `#` inside one is data."""
    src = 'def f():\n    """add a # allow-history: <reason> comment"""\n    return 1\n'
    assert comments.python_comments(src) == {}


def test_python_comments_raises_on_source_that_does_not_tokenize() -> None:
    """``comment_lines`` owns the fallback, so this layer raises."""
    with pytest.raises(tokenize.TokenError):
        comments.python_comments("# narration\nx = (\n")


# ── shell_comments ───────────────────────────────────────────────────────
def test_shell_comments_reads_the_grammar() -> None:
    """Quoted `#` and heredoc bodies are not comments."""
    script = (
        "# a real comment\n"
        "cat <<'EOF' > d.txt\n"
        "# heredoc data, not a comment\n"
        "EOF\n"
        'gb_warn "# printed, not a comment"\n'
        "x=1  # trailing\n"
    )
    assert comments.shell_comments(script) == {1: "# a real comment", 6: "# trailing"}


# ── js_comments ──────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "source, expected",
    [
        ("// a line comment", {1: "// a line comment"}),
        ("run();  // trailing", {1: "// trailing"}),
        ("run(); /* trailing block */", {1: "/* trailing block */"}),
        # A block comment is ONE node, and every line of it is narration.
        (
            "/** one\n * two\n */",
            {1: "/** one", 2: " * two", 3: " */"},
        ),
        # `//` inside a string or a template literal opens nothing.
        ('const m = "see // not a comment";', {}),
        ("const t = `a // b`;", {}),
        ('const u = "https://x/y";', {}),
        ("const t = `a ${/* real */ 1} b`;", {1: "/* real */"}),
        # Two comments on one line are joined by a newline, so a phrase never matches
        # across the pair.
        ("/*a*/ x; /*b*/", {1: "/*a*/\n/*b*/"}),
        ("", {}),
    ],
)
def test_js_comments(source: str, expected: dict[int, str]) -> None:
    assert comments.js_comments(source + "\n", "suite.test.mjs") == expected


def test_js_comments_uses_the_typescript_grammar_for_ts() -> None:
    """Under the JavaScript grammar the type annotation is a syntax error, and the
    comment after it is lost."""
    source = "const rows: Record<string, number> = load();\n// narration\n"
    assert comments.js_comments(source, "a.ts") == {2: "// narration"}


def test_js_comments_survives_malformed_source() -> None:
    """A partial tree still yields the comments before the error."""
    assert comments.js_comments("// keep me\nfunction ( {\n", "a.js") == {
        1: "// keep me"
    }


# ── text_comments: the no-grammar fallback ───────────────────────────────
def test_text_comments_scans_by_delimiter() -> None:
    text = "key: 1  # trailing\n# full line\nplain: 2\n"
    assert comments.text_comments(text) == {1: "# trailing", 2: "# full line"}


# ── yaml_comments: PyYAML's scanner, plus bash inside a `run:` body ──────
def test_yaml_comments_reads_a_quoted_scalar_as_a_value() -> None:
    """The file's own author writes a `name:` value, so an opt-out token inside one
    must not suppress the lint."""
    text = 'name: "see x.yaml  # allow-workflow-ref: fake"\nkey: 1  # real\n'
    assert comments.yaml_comments(text) == {2: "# real"}
    # Non-vacuity: the delimiter scan honours that value.
    assert 1 in comments.text_comments(text)


def test_yaml_comments_reads_a_run_body_with_the_bash_grammar() -> None:
    """In a `run: |` body, bash decides which `#` opens a comment. Line numbers stay
    the file's own."""
    text = 'jobs:\n  a:\n    steps:\n      - run: |\n          echo "# no"\n          echo hi  # yes\n'
    assert comments.yaml_comments(text) == {6: "# yes"}


def test_yaml_comments_reads_a_quoted_one_line_run_as_shell() -> None:
    """The quotes around a one-line `run:` are YAML, not shell. If bash saw them, the
    whole value would be ONE STRING with no comment in it."""
    text = "jobs:\n  a:\n    steps:\n      - run: 'git diff  # yes'\n"
    assert comments.yaml_comments(text) == {4: "# yes "}


def test_yaml_comments_falls_back_on_an_untokenizable_file() -> None:
    """A file PyYAML cannot scan falls back to the delimiter scan, because an empty
    comment map would report a malformed workflow as having no narration."""
    assert comments.yaml_comments('key: "unterminated\n# kept\n') == {2: "# kept"}
    # Non-vacuity: the scanner answers a file it can read.
    assert comments.yaml_comments('key: "# value"\n') == {}


# ── comment_lines: the dispatcher ────────────────────────────────────────
@pytest.mark.parametrize(
    "path, source, expected",
    [
        ("a.py", 'S = "# no"\n# yes\n', {2: "# yes"}),
        ("stubs/a.pyi", "# yes\n", {1: "# yes"}),
        # The second path has no suffix, so its shebang picks shell.
        ("a.sh", "cat <<'EOF'\n# no\nEOF\n# yes\n", {4: "# yes"}),
        (
            ".hooks/pre-commit",
            "#!/usr/bin/env bash\ncat <<'EOF'\n# no\nEOF\n# yes\n",
            {1: "#!/usr/bin/env bash", 5: "# yes"},
        ),
        ("a.test.mjs", 'const m = "// no";\n// yes\n', {2: "// yes"}),
        ("a.ts", "let x: number = 1; // yes\n", {1: "// yes"}),
        ("a.yaml", 'name: "# no"\nkey: 1  # yes\n', {2: "# yes"}),
        ("a.yml", "key: 1  # yes\n", {1: "# yes"}),
        ("a.md", "# yes\n", {1: "# yes"}),
    ],
)
def test_comment_lines_picks_the_grammar_the_path_names(
    path: str, source: str, expected: dict[int, str]
) -> None:
    assert comments.comment_lines(source, path) == expected


@pytest.mark.parametrize(
    "tail",
    [
        "x = (\n",  # TokenError: EOF in multi-line statement
        "\tif x:\n  pass\n",  # IndentationError, a SyntaxError subclass
    ],
)
def test_comment_lines_falls_back_when_python_does_not_tokenize(tail: str) -> None:
    """An unfinished edit keeps the lint running on the text scan, because "no
    findings" on a file that does not parse is a false green."""
    assert comments.comment_lines("# narration\n" + tail, "a.py") == {1: "# narration"}


def test_python_comments_hands_each_caller_its_own_map() -> None:
    """Callers share the tokenize pass, so one caller's edit to its map must not
    change what the next caller reads."""
    source = "x = 1  # one\n# two\n"
    first = comments.python_comments(source)
    first[99] = "added"
    assert comments.python_comments(source) == {1: "# one", 2: "# two"}


def test_yaml_comments_falls_back_on_a_workflow_that_scans_but_will_not_compose() -> (
    None
):
    """An undefined alias scans and fails only at compose time. The reader must
    still answer."""
    assert comments.yaml_comments("a: *nope  # hi\nrun: x  # y\n") == {
        1: "# hi",
        2: "# y",
    }


# ── OPENS: which code lines open a construct that continues below ──────────
@pytest.mark.parametrize(
    ("path", "text", "opens"),
    [
        ("s.sh", "if  # m\n  curl -o x url\nthen :; fi\n", {1}),
        ("s.sh", "a &&  # m\n  b\n", {1}),
        ("s.sh", "echo a  # m\necho b\n", set()),
        ("s.sh", "echo a;  # m\necho b\n", set()),
        ("m.py", "x = foo(  # m\n    1)\ny = 2  # m\nz = 3\n", {1}),
        ("m.py", "if x:  # m\n    y()\n", {1}),
        ("m.py", "def f():\n    y = 2  # m\n    z = 3\n", {1}),
        ("m.py", "t = (a,  # m\n     b)\n", set()),
        ("m.py", "s = 'caf\u00e9' + f(  # m\n    1)\n", {1}),
        ("m.js", "const a = [x,  // m\n  y];\n", set()),
        ("m.js", "if (z) {  // m\n  w();\n}\n", {1}),
        ("w.yaml", "os:\n  - a  # m\n  - b\n", {1}),
        ("w.yaml", "k:  # m\n  - b\n", {1}),
        ("w.yaml", "k: >-  # m\n  a\n  b\n", {1}),
        ("w.yaml", "e: {A: 1,  # m\n  B: 2}\n", set()),
        ("w.yaml", "a: &x foo\nb: *x  # m\nc: 1\n", set()),
        ("w.yaml", "s:\n  - &x a\n  - *x  # m\n  - b\n", {1}),
        ("notes.md", "a\nb\n", set()),
    ],
)
def test_opens_holds_each_line_whose_last_token_opens_a_construct(
    path: str, text: str, opens: set[int]
) -> None:
    assert comments.comment_lines(text, path).opens == opens


def test_python_that_does_not_parse_opens_nothing() -> None:
    assert comments.py_comments("x = foo(  # m\n").opens == frozenset()


def test_python_that_tokenizes_but_does_not_parse_keeps_its_exact_comments() -> None:
    # The delimiter fallback would read the `#` in the string as a comment. It is
    # only for source that will not tokenize.
    found = comments.py_comments("x = = 1  # m\nt = 'a # formerly z'\n")
    assert (dict(found), found.opens) == ({1: "# m"}, frozenset())


def test_python_opener_lines_are_computed_once_and_only_when_read(monkeypatch):
    """Computing `opens` is a second tokenize, parse and tree walk, and most files
    never need it, so a reader defers it to the first read."""
    calls = []

    def _counted(source):
        calls.append(source)
        return frozenset({1})

    monkeypatch.setattr(comments, "python_opening_lines", _counted)
    found = comments.py_comments("if x:  # a note\n    y = 1\n")

    assert found == {1: "# a note"}
    assert calls == []
    assert found.opens == frozenset({1})
    assert found.opens == frozenset({1})
    assert len(calls) == 1


def test_python_that_tokenizes_but_does_not_parse_has_no_opener_lines():
    found = comments.py_comments("x = = 1  # a note\n")
    assert found == {1: "# a note"}
    assert found.opens == frozenset()
