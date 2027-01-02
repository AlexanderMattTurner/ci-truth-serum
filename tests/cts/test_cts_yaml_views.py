"""Example tests for `_cts_yaml_views`, which reads the comments and `run:` scripts of YAML."""

import sys

import pytest

from tests._helpers import load_hook

views = load_hook("_cts_yaml_views.py", "cts_yaml_views")
# `annotated_near` tells a `CommentMap` by its class, so these tests need the module
# object that `views` imported, not a second copy loaded by path.
annotations = sys.modules["_cts_annotations"]
sources = load_hook("_cts_sources.py", "cts_sources")


# ── yaml_comment_view ────────────────────────────────────────────────────────


def test_yaml_comment_view_keeps_only_yaml_comments() -> None:
    """Code becomes blanks, so every line and column still matches the source."""
    text = 'name: "# x"  # real: why\nrun: echo hi\n'
    assert views.yaml_comment_view(text) == [" " * 13 + "# real: why", " " * 12]


def test_yaml_comment_view_blanks_a_marker_inside_a_block_scalar() -> None:
    """A `run:` script is a string value, so a comment introducer in it is data."""
    text = "run: |\n  // allow-x: not a comment\n"
    assert views.yaml_comment_view(text) == ["      ", " " * 27]


def test_yaml_comment_view_line_count_matches_the_source() -> None:
    """One view line per source line, so a caller may index it by line number."""
    text = "a: 1  # one\nb: 2\n\nc: 3  # three\n"
    assert len(views.yaml_comment_view(text)) == len(text.splitlines())


def test_yaml_comment_view_errs_closed_on_untokenizable_text() -> None:
    """When PyYAML cannot scan the text, the view is blank. A suppression is then lost,
    and the finding stands."""
    broken = "a: 'unterminated\n# my-token\n"
    assert [line.strip() for line in views.yaml_comment_view(broken)] == ["", ""]


# ── yaml_script_view / yaml_run_scalars ──────────────────────────────────────
# A marker beside a `run:` line sits in a shell comment, which the comment view blanks.
# The KEY picks that value, not the block STYLE.


def test_yaml_script_view_keeps_a_block_scalar_body() -> None:
    text = '-\n  name: "# tok: fake"\n  run: |\n    echo hi  # tok: real\n'
    shown = views.yaml_script_view(text)
    assert shown[1].strip() == "", "a quoted scalar is a value, not a marker"
    assert shown[3].strip() == "# tok: real"


def test_yaml_script_view_keeps_only_the_comments_of_a_run_script() -> None:
    """A string that a command prints is a value, so it is no marker."""
    text = (
        "-\n  run: |\n"
        '    echo "annotate with # tok: <reason>"\n'
        "    make  # tok: vendored\n"
    )
    shown = [line.strip() for line in views.yaml_script_view(text)]
    assert shown == ["", "", "", "# tok: vendored"]


def test_yaml_script_view_gives_nothing_back_from_a_non_bash_script() -> None:
    """The bash grammar cannot find a `pwsh` script's comments.
    Non-vacuity: the same step under bash keeps its comment."""
    step = "-\n  run: |\n    make  # tok: vendored\n"
    assert views.yaml_script_view(step + "  shell: pwsh\n")[2].strip() == ""
    assert (
        views.yaml_script_view(step + "  shell: bash\n")[2].strip() == "# tok: vendored"
    )


def test_yaml_script_view_keeps_a_quoted_one_line_run() -> None:
    """The marker's surface is the `run:` VALUE, whatever YAML style writes it."""
    text = "-\n  run: 'git diff  # tok: real'\n"
    assert "# tok: real" in views.yaml_script_view(text)[1]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("description: |\n  # tok: fake\n", id="block-prose"),
        pytest.param(
            "if: >\n  github.event_name == 'push'\n  # tok: fake\n", id="folded-if"
        ),
    ],
)
def test_yaml_script_view_blanks_a_block_scalar_that_is_not_a_script(text: str) -> None:
    """A `description:` body and an `if:` body never reach a shell, so a `#` in one is
    content. Reading it as a marker would suppress a real finding."""
    assert [line.strip() for line in views.yaml_script_view(text)] == [""] * len(
        text.splitlines()
    )


def test_yaml_script_view_keeps_every_column_and_line() -> None:
    """Callers index the view by line number and slice it by column."""
    text = '-\n  name: "# tok: fake"\n  run: |\n    echo hi  # tok: real\n'
    assert len(views.yaml_script_view(text)) == len(text.splitlines())
    assert [len(line) for line in views.yaml_script_view(text)] == [
        len(line) for line in text.splitlines()
    ]


def test_yaml_script_view_reads_an_indented_block_fragment() -> None:
    """Several checks pass one job's lines. That fragment starts indented, and PyYAML
    still scans it."""
    block = '  build:\n    name: "# tok: fake"\n    steps:\n      - run: |\n          # tok: real\n'
    shown = views.yaml_script_view(block)
    assert shown[1].strip() == ""
    assert shown[4].strip() == "# tok: real"


def test_yaml_script_view_errs_closed_on_untokenizable_text() -> None:
    """No span survives, so every suppression is lost and the finding stands."""
    broken = "a: 'unterminated\n# tok: real\n"
    assert [line.strip() for line in views.yaml_script_view(broken)] == ["", ""]


def test_yaml_run_scalars_ignore_a_defaults_run_mapping() -> None:
    """`defaults.run:` holds a MAPPING, so it has no scalar value.
    Non-vacuity: a real step's `run:` in the same file is still found."""
    text = "defaults:\n  run:\n    shell: bash\njobs:\n  a:\n    steps:\n      - run: echo hi\n"
    (scalar,) = views.yaml_run_scalars(text)
    assert text[scalar.start : scalar.end] == "echo hi"


def test_yaml_run_script_blanks_the_yaml_that_writes_the_scalar() -> None:
    """Bash must see a script, not a YAML string, and every byte keeps its offset."""
    block = "run: |\n  echo hi\n"
    (scalar,) = views.yaml_run_scalars(block)
    assert views.yaml_run_script(block, scalar) == " \n  echo hi\n"
    quoted = "run: 'echo hi'\n"
    (scalar,) = views.yaml_run_scalars(quoted)
    assert views.yaml_run_script(quoted, scalar) == " echo hi "


def test_yaml_comment_view_keeps_a_block_scalar_header_comment() -> None:
    """PyYAML's scalar token opens at the `|`, so its span swallows a real YAML comment
    after the indicator. The view must give that comment back."""
    text = "description: | # tok: real\n  body\n"
    assert views.yaml_comment_view(text)[0].strip() == "# tok: real"
    # Non-vacuity: the body below the header is still a value.
    assert views.yaml_comment_view("description: |\n  # tok: fake\n")[1].strip() == ""


def test_yaml_scannable_reports_what_pyyaml_can_tokenize() -> None:
    """The predicate a reader asks before picking its error direction."""
    assert views.yaml_scannable("a: 1\n# c\n")
    assert not views.yaml_scannable("a: 'unterminated\n")


def test_yaml_block_scalar_spans_start_at_the_indicator() -> None:
    text = "-\n  run: |\n    echo hi\n"
    (start, end), *rest = views.yaml_block_scalar_spans(text)
    assert rest == []
    assert text[start] == "|"
    assert text[start:end] == "|\n    echo hi\n"


def test_yaml_block_scalar_spans_ignore_a_quoted_scalar() -> None:
    """Non-vacuity for the rows above: only `|` and `>` hold a nested document."""
    assert views.yaml_block_scalar_spans('a: "# tok: fake"\nb: plain\n') == []
    assert views.yaml_block_scalar_spans("a: >\n  folded\n")


# ── opted_out ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("# my-token\nconcurrency:\n  group: x\n", True),
        ("concurrency:  # my-token\n  group: x\n", True),
        # A string VALUE must not opt out.
        ('concurrency:\n  group: "my-token"\n', False),
        # Before the `#`, the token is value text.
        ("group: my-token # unrelated\n", False),
        ("concurrency:\n  group: x\n", False),
        # A longer slug CONTAINING the token is a different annotation.
        ("# no-my-token-here\nconcurrency:\n  group: x\n", False),
        ("concurrency:  # my-token-ish\n  group: x\n", False),
        ("concurrency:  # xx-my-token\n  group: x\n", False),
    ],
)
def test_opted_out(text: str, expected: bool) -> None:
    assert views.opted_out(text, "my-token") is expected


@pytest.mark.parametrize(
    "text",
    [
        'name: "# my-token"\nconcurrency:\n  group: x\n',
        "name: '# my-token'\nconcurrency:\n  group: x\n",
        "jobs:\n  a:\n    steps:\n      - run: |\n          echo '# my-token'\n",
    ],
)
def test_a_hash_inside_a_scalar_opts_nobody_out(text: str) -> None:
    """The `#` is content an author controls, not a comment."""
    assert views.opted_out(text, "my-token") is False


# ── key_block_lines ──────────────────────────────────────────────────────


def test_key_block_lines_reads_the_key_line_and_its_direct_children() -> None:
    text = (
        "on:\n"
        "  workflow_run:  # on the key\n"
        "    branches: [main]  # on a child\n"
        "    workflows: [ci]\n"
        "  push:  # a sibling trigger\n"
    )
    found = [line.strip() for line in views.key_block_lines(text, "workflow_run")]
    assert found == ["# on the key", "# on a child", ""]


def test_key_block_lines_blanks_a_marker_inside_a_quoted_value() -> None:
    text = 'on:\n  workflow_run:\n    workflows: ["# my-token: label"]\n'
    assert [line.strip() for line in views.key_block_lines(text, "workflow_run")] == [
        "",
        "",
    ]


def test_key_block_lines_skips_a_deeper_descendant() -> None:
    """Only direct children are eligible."""
    text = "on:\n  workflow_run:\n    branches:\n      - main  # too deep\n"
    assert [line.strip() for line in views.key_block_lines(text, "workflow_run")] == [
        "",
        "",
    ]


def test_key_block_lines_absent_key_yields_nothing() -> None:
    assert views.key_block_lines("on:\n  push:\n", "workflow_run") == []


def test_yaml_run_scalars_reads_only_the_places_github_runs() -> None:
    """A `run` key under `env:` or `with:` is data, not a script.
    Non-vacuity: the step's own `run:` is found."""
    text = (
        "jobs:\n  a:\n    env:\n      run: pip install requests\n"
        "    steps:\n      - uses: x/y@v1\n        with:\n          run: rm -rf /\n"
        "      - run: echo ok\n"
    )
    assert [s.value for s in views.yaml_run_scalars(text)] == ["echo ok"]


def test_an_aliased_step_is_judged_under_each_job_shell() -> None:
    """An alias can reuse a `pwsh` job's step in a bash job, where it runs under bash."""
    text = (
        "jobs:\n"
        "  a:\n    defaults:\n      run:\n        shell: pwsh\n"
        "    steps:\n      - &install\n        run: pip install requests\n"
        "  b:\n    steps:\n      - *install\n"
    )
    assert [(s.value, s.shell) for s in views.yaml_run_scalars(text)] == [
        ("pip install requests", "bash"),
        ("pip install requests", "pwsh"),
    ]
    assert [s.value for s in views.bash_run_scripts(text)] == ["pip install requests"]


def test_yaml_script_view_errs_closed_on_an_escaped_double_quoted_run() -> None:
    """A `\\n` escape decodes to a line break, so the script's comment has no exact
    offset in the source. The view gives nothing back, and the finding stands.
    Non-vacuity: the same script as a `|` block keeps its comment."""
    quoted = '-\n  run: "echo ok\\n# tok: reviewed"\n'
    assert [line.strip() for line in views.yaml_script_view(quoted)] == ["", ""]
    block = "-\n  run: |\n    echo ok\n    # tok: reviewed\n"
    assert views.yaml_script_view(block)[3].strip() == "# tok: reviewed"


# ── a trailing marker covers what its line opens, never a sibling ──────────
_SIBLINGS = (
    "on: push\njobs:\n  b:\n    strategy:\n      matrix:\n        os:\n"
    "          - macos-latest  # tok: this entry only\n"
    "          - ubuntu-latest\n"
    "    runs-on:  # tok: the value below\n"
    "      - self-hosted\n"
    "    if:\n      >- # tok: the expression below\n      a == b\n"
)


@pytest.mark.parametrize(
    ("line", "covered"),
    [(7, True), (8, False), (10, True), (13, True)],
)
def test_a_yaml_marker_covers_the_value_its_line_opens(
    line: int, covered: bool
) -> None:
    lines = sources.source_lines(_SIBLINGS)
    comments = views.yaml_marker_comments(_SIBLINGS)
    assert annotations.annotated_near(lines, line, "tok", comments=comments) is covered


@pytest.mark.parametrize(
    ("script", "covered"),
    [
        ("if  # tok: the condition below\n  curl -o x url\nthen :; fi\n", True),
        ("echo a  # tok: this command only\necho b\n", False),
        ("echo a;  # tok: this command only\necho b\n", False),
    ],
)
def test_a_bash_marker_in_a_run_covers_what_its_line_opens(
    script: str, covered: bool
) -> None:
    body = "".join(f"          {line}\n" for line in script.splitlines())
    text = f"on: push\njobs:\n  b:\n    steps:\n      - run: |\n{body}"
    lines = sources.source_lines(text)
    comments = views.yaml_marker_comments(text)
    assert annotations.annotated_near(lines, 7, "tok", comments=comments) is covered
