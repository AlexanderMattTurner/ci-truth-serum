"""Tests for ci_truth_serum/check_pipefail_grep_pipe.py, the lint that bans a TESTED
pipeline whose last reader answers before its input ends. The producer then dies with
SIGPIPE (141), and pipefail makes a MATCH read as NO-MATCH.

Each enumerated set comes from the module's own constant, so a new member is tested.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers import HOOKS_DIR, REPO_ROOT, load_hook

_SRC = HOOKS_DIR / "check_pipefail_grep_pipe.py"
mod = load_hook("check_pipefail_grep_pipe.py", "check_pipefail_grep_pipe")

_PIPEFAIL = "set -euo pipefail\n"

CONSUMER_FIXTURES = Path(__file__).parent / "fixtures" / "consumer"


def _flag(body: str) -> list[int]:
    """Line numbers flagged in BODY under pipefail, offset by the 1 declaration line."""
    return mod.violations(_PIPEFAIL + body)


def _tested(pipeline: str) -> list[int]:
    """Line numbers flagged when PIPELINE's status is read by an enclosing `if`."""
    return _flag(f"if {pipeline}; then :; fi\n")


# --- a real consumer defect ------------------------------------------------------
# The fixture holds the `deny-annotate.sh` hook that agent-glovebox's
# `sbx-kit/image/lib/create-users.sh` writes out of a `<<'HOOK'` heredoc, at `d9992573`.
def test_flags_the_consumer_defect_at_the_shipping_commit() -> None:
    """Line 38 needs three rules: the heredoc descent, the literal-argument rule for
    `printf`, and the pipeline's `!` as a read of the status."""
    text = (CONSUMER_FIXTURES / "create-users-d9992573.sh.txt").read_text(
        encoding="utf-8"
    )
    assert mod.violations(text) == [38]
    flagged = text.splitlines()[37]
    assert flagged.startswith("""if ! printf '%s' "$input" | grep -qiE """), flagged


def test_consumer_here_string_fix_is_clean() -> None:
    """A here-string in place of the pipe clears the finding."""
    text = (CONSUMER_FIXTURES / "create-users-d9992573.sh.txt").read_text(
        encoding="utf-8"
    )
    lines = text.splitlines()
    pipe, pattern = lines[37].split(" | grep -qiE ", maxsplit=1)
    producer = pipe.removeprefix("if ! ")
    assert producer == '''printf '%s' "$input"''', producer
    lines[37] = f'if ! grep -qiE {pattern.removesuffix("; then")} <<<"$input"; then'
    assert mod.violations("\n".join(lines) + "\n") == []


# --- real consumer shell, one extract per gap ------------------------------------
# Verbatim ranges from AlexanderMattTurner/agent-glovebox at `dbf665e`. Shell written
# for another purpose shows an over-fire that the unit cases cannot.
@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        # `printf '%s' "$err" | grep -qi … && return 0` in a sourced lib
        ("bin_lib_docker-probe.bash.txt", [27]),
        # `$(sbx version | head -n1 || echo '?')`, with its marker removed
        ("bin_probe-sbx-erofs-layer-drop.bash.txt", [39]),
    ],
)
def test_verdicts_on_real_consumer_shell(fixture: str, expected: list[int]) -> None:
    assert (
        mod.violations((CONSUMER_FIXTURES / fixture).read_text(encoding="utf-8"))
        == expected
    )


# --- gap 1: the bounded-producer exemption needs LITERAL arguments ---------------
@pytest.mark.parametrize("producer", sorted(mod._BOUNDED_PRODUCERS))
def test_every_bounded_producer_keeps_its_exemption_on_a_literal(producer: str) -> None:
    """A builtin that writes a literal cannot overfill the 64 KiB pipe buffer."""
    assert _tested(f"{producer} hello | grep -q x") == []


@pytest.mark.parametrize(
    "producer",
    [
        'printf "%s" "$input"',  # a double-quoted expansion — the shape that shipped
        "printf %s $input",  # an unquoted expansion
        "echo ${input}",  # a braced expansion
        'echo "$(cat)"',  # a command substitution
        "echo prefix-$input",  # a concatenation carrying one
        'printf "%s" "${input:-}"',  # an expansion with a default
    ],
)
def test_an_expanding_argument_denies_the_exemption(producer: str) -> None:
    """An argument that the shell expands has no size the source can bound."""
    assert _tested(f"{producer} | grep -q x") == [2]


@pytest.mark.parametrize(
    "producer",
    ["printf '%s\\n' done", 'printf "%s" literal', "echo one two three", ":"],
)
def test_more_literal_argument_shapes_keep_the_exemption(producer: str) -> None:
    assert _tested(f"{producer} | grep -q x") == []


# --- gap 2: a heredoc body that holds a shell script is scanned ------------------
def _hook_heredoc(inner: str) -> str:
    """A generator script that writes a hook out of a quoted heredoc."""
    return (
        "#!/bin/bash\n"  # 1
        "set -euo pipefail\n"  # 2
        "tee /hooks/x.sh >/dev/null <<'HOOK'\n"  # 3
        "#!/bin/bash\n"  # 4 — the body's first line
        "set -uo pipefail\n"  # 5
        f"{inner}\n"  # 6
        "HOOK\n"
    )


def test_heredoc_shell_script_is_scanned_at_enclosing_line_numbers() -> None:
    """A heredoc body whose first line is a shell shebang is a script. The hit
    reports at the ENCLOSING file's line."""
    text = _hook_heredoc('if printf "%s" "$input" | grep -q pat; then :; fi')
    assert mod.violations(text) == [6]


def test_heredoc_body_without_a_shebang_stays_data() -> None:
    """Without a shell shebang the body is documentation or data, never a script."""
    text = (
        "#!/bin/bash\nset -euo pipefail\ncat <<'EOF' >doc.txt\n"
        'if printf "%s" "$input" | grep -q pat; then :; fi\nEOF\n'
    )
    assert mod.violations(text) == []


@pytest.mark.parametrize("shebang", ["#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash"])
def test_each_shell_shebang_opens_the_descent(shebang: str) -> None:
    text = (
        "#!/bin/bash\nset -euo pipefail\ntee /hooks/x.sh >/dev/null <<'HOOK'\n"
        f"{shebang}\nset -uo pipefail\n"
        'if printf "%s" "$input" | grep -q pat; then :; fi\nHOOK\n'
    )
    assert mod.violations(text) == [6]


def test_heredoc_script_gate_and_annotation_are_the_body_s_own() -> None:
    """The written file's own `set -o pipefail` arms the check, and a
    `# pipefail-grep-ok:` inside the body suppresses it."""
    no_pipefail_body = (
        "#!/bin/bash\ntee /hooks/x.sh >/dev/null <<'HOOK'\n#!/bin/bash\n"
        'if printf "%s" "$input" | grep -q pat; then :; fi\nHOOK\n'
    )
    assert mod.violations(no_pipefail_body) == []
    annotated = _hook_heredoc(
        "# pipefail-grep-ok: the payload is one line\n"
        'if printf "%s" "$input" | grep -q pat; then :; fi'
    )
    assert mod.violations(annotated) == []


def test_descent_is_one_level_only() -> None:
    """A heredoc inside a heredoc body stays data."""
    text = (
        "#!/bin/bash\nset -euo pipefail\ntee a.sh >/dev/null <<'OUTER'\n"
        "#!/bin/bash\nset -uo pipefail\ntee b.sh >/dev/null <<'INNER'\n"
        "#!/bin/bash\nset -uo pipefail\n"
        'if printf "%s" "$x" | grep -q pat; then :; fi\nINNER\nOUTER\n'
    )
    assert mod.violations(text) == []


# --- gap 3: the reader set --------------------------------------------------------
@pytest.mark.parametrize("name", sorted(mod._GREP_COMMANDS))
def test_every_grep_spelling_is_a_reader(name: str) -> None:
    assert _tested(f"producer | {name} -q pat") == [2]


@pytest.mark.parametrize("letter", sorted(mod._GREP_EARLY_LETTERS))
def test_every_early_grep_letter_is_recognized(letter: str) -> None:
    """`-q` answers at the first matching line, `-l` at the first match, `-m N` at
    the Nth."""
    assert _tested(f"producer | grep -{letter} 1 pat") == [2]
    assert _tested(f"producer | grep -i{letter} 1 pat") == [2], "inside a cluster"


@pytest.mark.parametrize("option", sorted(mod._GREP_EARLY_LONG))
def test_every_early_grep_long_option_is_recognized(option: str) -> None:
    """Covers the bare and the `=value` spelling."""
    assert _tested(f"producer | grep {option} 1 pat") == [2]
    assert _tested(f"producer | grep {option}=1 pat") == [2]


@pytest.mark.parametrize("option", sorted(mod._HEAD_COUNT_OPTS))
def test_every_head_count_option_takes_a_negative_count(option: str) -> None:
    """A positive count makes head answer early. A NEGATIVE one makes it read to the
    end, so it is safe."""
    assert _tested(f"producer | head {option} 5") == [2]
    assert _tested(f"producer | head {option} -5") == []
    assert _tested(f"producer | head {option}=5") == [2]
    assert _tested(f"producer | head {option}=-5") == []


def test_bare_head_and_obsolete_count_exit_early() -> None:
    assert _tested("producer | head") == [2]
    assert _tested("producer | head -5") == [2]


# Listed here because `_SED_ADDRESS` is one regex, not a set of members.
@pytest.mark.parametrize(
    "script",
    [
        "q",  # no address
        "q5",  # a quit with an exit code
        "Q",  # the GNU immediate-quit spelling
        "1q",  # a line address
        "$q",  # the last-line address
        "/marker/q",  # a regex address
        "/a\\/b/q",  # a regex address with an escaped delimiter
        "2,3q",  # an address range
        "$!q",  # a negated address
        "1,/end/q",  # a mixed range
        "-e",  # placeholder replaced below
    ],
)
def test_each_sed_quit_form_exits_early(script: str) -> None:
    if script == "-e":
        assert _tested("producer | sed -n -e '1d' -e '2q'") == [2]
        return
    assert _tested(f"producer | sed '{script}'") == [2]


@pytest.mark.parametrize(
    "script",
    [
        "s/query/x/",  # a `q` inside a substitution regex
        "s/x/quit/",  # a `q` inside a replacement
        "/query/d",  # a `q` inside an address regex
        "y/q/Q/",  # a `q` inside a transliteration
    ],
)
def test_sed_without_a_quit_command_drains(script: str) -> None:
    assert _tested(f"producer | sed '{script}'") == []


@pytest.mark.parametrize(
    "reader",
    [
        "grep -c pat",  # counts every match, so it must read everything
        "grep -L pat",  # names files WITHOUT a match — knowable only at the end
        "grep -v pat",  # inverts; still streams every line
        "grep -o pat",
        "grep -n pat",
        "grep -5 pat",  # a context count, not a `-5` option cluster
        "grep -c -n",
        "tail -1",
        "wc -l",
        "sort",
        "cat",
    ],
)
def test_readers_that_drain_are_not_flagged(reader: str) -> None:
    assert _tested(f"producer | {reader}") == []


def test_option_terminator_ends_the_grep_option_scan() -> None:
    """After `--` every word is a pattern or a path."""
    assert _tested("producer | grep -c -- -q") == []


# --- the precision lever: the status must actually be READ ------------------------
@pytest.mark.parametrize(
    "body",
    [
        "if producer | grep -q pat; then :; fi",
        "if x; then :; elif producer | grep -q pat; then :; fi",
        "while producer | grep -q pat; do :; done",
        "until producer | grep -q pat; do :; done",
        "producer | grep -q pat && do_thing",
        "producer | grep -q pat || do_thing",
        "! producer | grep -q pat",
        "if ! producer | grep -q pat; then :; fi",
    ],
)
def test_every_status_reading_context_arms_the_check(body: str) -> None:
    hits = mod.violations(_PIPEFAIL + body + "\n")
    assert hits == [2], body


@pytest.mark.parametrize(
    "body",
    [
        # only `set -e` could see the status, and the text cannot show that `-e` is on
        "producer | grep -q pat",
        "producer | grep -q pat >/dev/null",
        # the body of an `if`, not its condition
        "if x; then producer | grep -q pat; fi",
        # the body of a `while`, not its condition
        "while x; do producer | grep -q pat; done",
    ],
)
def test_an_untested_pipeline_is_not_flagged(body: str) -> None:
    assert mod.violations(_PIPEFAIL + body + "\n") == []


@pytest.mark.parametrize("discard", sorted(mod._STATUS_DISCARD_WORDS))
def test_a_discarded_status_is_not_read(discard: str) -> None:
    """`cmd || true` runs the same thing next whatever `cmd` returned."""
    assert _flag(f"producer | grep -q pat || {discard}\n") == []


def test_a_real_fallback_still_counts_as_reading_the_status() -> None:
    """`|| handle` changes what runs next, so the 141 IS read."""
    assert _flag("producer | grep -q pat || handle_missing\n") == [2]


@pytest.mark.parametrize(
    "body",
    [
        "if { producer | grep -q pat; }; then :; fi",
        "if ! { producer | grep -q pat; }; then :; fi",
        "if ( producer | grep -q pat ); then :; fi",
        "! ( producer | grep -q pat )",
        "! { producer | grep -q pat; }",
        "if { producer | grep -q pat; } 2>/dev/null; then :; fi",
        "{ producer | grep -q pat; } && next",
    ],
)
def test_a_group_hands_on_the_status_of_its_last_pipeline(body: str) -> None:
    """A `{ …; }` or `( … )` exits with its last statement's status, so a test
    of the group reads the pipeline's 141."""
    assert mod.violations(_PIPEFAIL + body + "\n") == [2]


@pytest.mark.parametrize(
    "body",
    [
        "if { producer | grep -q pat; other; }; then :; fi",
        "{ producer | grep -q pat; } || true",
        "{ producer | grep -q pat; }",
        "if { producer | grep -q pat & }; then :; fi",
        "if ( producer | grep -q pat & ); then :; fi",
    ],
)
def test_a_group_whose_status_is_not_the_pipeline_s_is_not_read(body: str) -> None:
    """None of these hands the pipeline's status to anything that reads it."""
    assert mod.violations(_PIPEFAIL + body + "\n") == []


def test_only_the_last_stage_answers() -> None:
    """A reader that is not the last stage does not decide the pipeline's status."""
    assert _tested("producer | grep -q pat | cat") == []
    assert _tested("producer | head -1 | wc -l") == []


# --- what the grammar buys: names, strings, redirects -----------------------------
@pytest.mark.parametrize(
    "line",
    [
        # THE remediation: a here-string has no pipe feeding the reader
        'if grep -q pat <<<"$var"; then :; fi',
        'if grep -qF "$name" <<<"$(container ls 2>/dev/null)"; then :; fi',
        # a reader reading a file / plain args, no pipe
        "if grep -q pat file.txt; then :; fi",
        # `||` is a logical-or, not a pipe into the reader
        "if do_thing || grep -q pat file; then :; fi",
        # a clobber redirect `>|` is not a pipe into the reader
        "producer >| out.txt; grep -q pat file && x",
        # a comment or printed hint that merely cites the banned form
        "# never write producer | grep -q pat",
        'echo "avoid producer | grep -q pat"',
    ],
)
def test_does_not_flag_safe_lines(line: str) -> None:
    assert _flag(line + "\n") == []


def test_a_computed_command_word_names_no_program() -> None:
    """The lint cannot know what `"$GREP"` runs, so it accepts the false negative."""
    assert _tested('producer | "$GREP" -q pat') == []
    assert _tested('producer | "$tools/grep" -q pat') == []


@pytest.mark.parametrize(
    "line",
    [
        # a subshell / group producer is not a bounded builtin
        "if (echo a; producer) | grep -q pat; then :; fi",
        "if { producer; } | grep -q pat; then :; fi",
    ],
)
def test_compound_producer_is_not_bounded(line: str) -> None:
    assert _flag(line + "\n") == [2]


@pytest.mark.parametrize(
    "line",
    [
        "if secret_store ls | grep -q github; then :; fi",
        'if container ls 2>/dev/null | grep -qF "$name"; then :; fi',
        # the `|&` (pipe-stderr-too) form still feeds the reader
        "if producer |& grep -q pat; then :; fi",
        # a streaming multi-stage producer feeding the reader
        "if docker info | grep -q runsc; then :; fi",
        "if id -nG | tr ' ' '\\n' | grep -qx docker; then :; fi",
        # a reader whose own path is absolute
        "if producer | /bin/grep -q pat; then :; fi",
    ],
)
def test_flags_streaming_producer_into_early_reader(line: str) -> None:
    assert _flag(line + "\n") == [2]


# --- pipelines wrapped over several lines ----------------------------------------
@pytest.mark.parametrize(
    "body",
    [
        # trailing-pipe continuation: producer on one line, reader on the next
        "producer arg |\n  grep -q pat && ok",
        # backslash continuation before the pipe
        "producer arg \\\n  | grep -q pat && ok",
        # both stages wrapped
        "producer \\\n  arg |\n  grep \\\n  -q pat && ok",
    ],
)
def test_wrapped_pipeline_is_still_one_pipeline(body: str) -> None:
    """A pipeline over several physical lines is one node, and the hit reports at the
    reader stage's line."""
    hits = _flag(body + "\n")
    assert len(hits) == 1
    grep_line = next(
        i for i, ln in enumerate((_PIPEFAIL + body).splitlines(), 1) if "grep" in ln
    )
    assert hits == [grep_line]


def test_pipefail_after_the_pipeline_does_not_clear_it() -> None:
    """`set -o pipefail` covers only the pipelines AFTER it. One that ran before it
    is out of this lint's scope."""
    text = "#!/bin/bash\n! early | grep -q pat\nset -o pipefail\n! late | grep -q pat\n"
    assert mod.violations(text) == [4]


def test_pipeline_in_function_body_is_gated_on_pipefail_anywhere() -> None:
    """A function defined ABOVE `set -o pipefail` still runs under it at call time."""
    text = (
        "#!/bin/bash\n"
        "check() {\n"
        "  producer | grep -q pat && return 0\n"
        "}\n"
        "set -euo pipefail\n"
        "check\n"
    )
    assert mod.violations(text) == [3]


def test_pipe_inside_string_or_plain_heredoc_is_data() -> None:
    """A `|` inside a quoted string or a non-script heredoc body is no pipeline."""
    text = (
        "#!/bin/bash\nset -euo pipefail\n"
        'msg="if producer | grep -q pat; then :; fi"\n'
        "cat <<'EOF'\nif producer | grep -q pat; then :; fi\nEOF\n"
    )
    assert mod.violations(text) == []


# --- the pipefail gate: the SAME line flips verdict on pipefail presence ---------
def test_non_pipefail_file_is_not_flagged() -> None:
    """Without pipefail, a pipeline returns the reader's own status."""
    line = "! producer | grep -qF pat\n"
    assert mod.violations("#!/bin/bash\n" + line) == []
    assert mod.violations("#!/bin/bash\nset -euo pipefail\n" + line) == [3]


@pytest.mark.parametrize(
    "setline",
    ["set -o pipefail", "set -euo pipefail", "set -Eeuo pipefail", "set -eo pipefail"],
)
def test_each_pipefail_spelling_enables_the_gate(setline: str) -> None:
    assert mod.violations(f"#!/bin/bash\n{setline}\n! producer | grep -qF x\n") == [3]


@pytest.mark.parametrize(
    "line",
    [
        # a command that PRINTS the arming text changes no shell option
        'echo "set -euo pipefail"',
        "printf '%s\\n' 'set -o pipefail'",
        # the words are there but not as one `set` command
        "set -eu; other -o pipefail",
        # a `set` that names a different option
        "set -o errexit",
        # the option name is not the next word
        "set -o noglob pipefail",
    ],
)
def test_only_a_real_set_command_arms_the_gate(line: str) -> None:
    """`_enables_pipefail` reads the grammar, so an argument cannot arm the check."""
    assert mod.violations(f"#!/bin/bash\n{line}\nif p | grep -q x; then :; fi\n") == []


def test_disabling_pipefail_still_flags_when_never_enabled() -> None:
    """A `set +o pipefail` (disable) line does NOT count as enabling pipefail."""
    assert (
        mod.violations("#!/bin/bash\nset +o pipefail\n! producer | grep -qF x\n") == []
    )


# --- sourced bash libraries inherit strict mode ----------------------------------
def test_sourced_bash_lib_is_pipefail_scoped() -> None:
    """A lib with no shebang that declares `# shellcheck shell=bash` runs under its
    callers' pipefail, so the check applies with no in-file `set -o pipefail`."""
    lib = "# shellcheck shell=bash\n! secret_store ls | grep -qiE github\n"
    assert mod.violations(lib) == [2]
    # A shebang'd script with the same declaration but no pipefail is NOT scoped.
    script = "#!/usr/bin/env bash\n# shellcheck shell=bash\n! secret_store ls | grep -qiE x\n"
    assert mod.violations(script) == []


# --- the opt-out annotation -------------------------------------------------------
def test_same_line_annotation_suppresses() -> None:
    assert _flag("! producer | grep -qF x  # pipefail-grep-ok: bounded\n") == []


def test_preceding_line_annotation_suppresses() -> None:
    assert _flag("# pipefail-grep-ok: bounded\n! producer | grep -qF x\n") == []


def test_annotation_on_the_pipeline_s_first_line_covers_a_wrapped_pipeline() -> None:
    """The window is the whole pipeline, so a reason at its START covers a later
    reader."""
    assert (
        _flag("producer |  # pipefail-grep-ok: one line of output\n  grep -q x\n") == []
    )


def test_annotation_two_lines_above_does_not_count() -> None:
    assert _flag("# pipefail-grep-ok: stale\nnoop\n! producer | grep -qF x\n") == [4]


def test_allow_bare_substring_does_not_suppress() -> None:
    # `pipefail-grep-ok` in a URL path or a quoted argument must NOT opt out.
    assert _flag("! curl https://cdn/pipefail-grep-ok/x | grep -qF foo\n") == [2]
    assert _flag('! emit "pipefail-grep-ok" | grep -qF foo\n') == [2]
    # A marker with no reason does not suppress.
    assert _flag("! producer | grep -qF x  # pipefail-grep-ok\n") == [2]
    assert _flag("! producer | grep -qF x  # pipefail-grep-ok:\n") == [2]


def test_reasoned_allow_still_suppresses() -> None:
    assert _flag("! producer | grep -qF x  # pipefail-grep-ok: bounded output\n") == []
    assert _flag("# pipefail-grep-ok: bounded output\n! producer | grep -qF x\n") == []


def test_main_wires_violations_and_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """main() emits THIS message on a real hit."""
    bad = tmp_path / "bad.bash"
    bad.write_text(
        "set -euo pipefail\nif container ls | grep -qF x; then :; fi\n",
        encoding="utf-8",
    )
    assert mod.main([str(bad)]) == 1
    assert "reader that stops early under `set -o pipefail`" in capsys.readouterr().err


def _run_module(*paths: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ci_truth_serum.check_pipefail_grep_pipe", *paths],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_module_rejects_and_accepts(tmp_path: Path) -> None:
    bad = tmp_path / "bad.bash"
    bad.write_text(
        "set -euo pipefail\nif container ls | grep -qF x; then :; fi\n",
        encoding="utf-8",
    )
    good = tmp_path / "good.bash"
    good.write_text(
        'set -euo pipefail\nif grep -qF x <<<"$(container ls)"; then :; fi\n',
        encoding="utf-8",
    )
    assert _run_module(str(bad)).returncode == 1
    ok = _run_module(str(good))
    assert ok.returncode == 0
    assert ok.stderr == ""


def _is_shell(path: Path) -> bool:
    """Match the hook's `types: [shell]` selection: a .bash/.sh file, or an
    extensionless script whose shebang names a shell."""
    if path.suffix in (".bash", ".sh"):
        return True
    if path.suffix:
        return False
    try:
        first = path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
    except (OSError, IndexError):
        return False
    return bool(first) and first[0].startswith("#!") and "sh" in first[0]


def tracked_shell_paths(root: Path) -> list[Path]:
    """Every tracked file under ROOT that the hook's `types: [shell]` selection picks."""
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    return [
        root / rel
        for rel in tracked
        if rel and (root / rel).is_file() and _is_shell(root / rel)
    ]


def test_own_shell_surface_is_clean() -> None:
    """Every tracked shell file in this repo must pass."""
    offenders = []
    for path in tracked_shell_paths(REPO_ROOT):
        hits = mod.violations(path.read_text(encoding="utf-8", errors="replace"))
        offenders += [f"{path.relative_to(REPO_ROOT)}:{n}" for n in hits]
    assert offenders == [], f"early-reader pipelines in own shell surface: {offenders}"


def test_a_comment_before_the_discard_word_still_discards() -> None:
    """A comment line between `||` and `true` is a child of the `list` node, so the
    lint must not read it as the right operand."""
    assert _flag("producer | grep -q pat ||\n  # why\n  true\n") == []
