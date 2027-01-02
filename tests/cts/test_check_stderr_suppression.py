"""Tests for ci_truth_serum/check_stderr_suppression.py, the lint that bans stderr
suppression on container launch and build commands."""

import subprocess
from pathlib import Path

import pytest

from tests._helpers import HOOKS_DIR, REPO_ROOT, load_hook

_SRC = HOOKS_DIR / "check_stderr_suppression.py"
mod = load_hook("check_stderr_suppression.py", "check_stderr_suppression")


@pytest.mark.parametrize(
    "line",
    [
        'devcontainer up "${args[@]}" 2>/dev/null || rc=$?',
        "devcontainer build . 2>/dev/null",
        "docker compose -f x.yml up -d 2> /dev/null",
        "docker compose build app 2>/dev/null",
        "docker-compose up 2>/dev/null",
        "docker build -t img . 2>/dev/null",
        "docker buildx build --platform linux/amd64 . 2>/dev/null",
        # &>/dev/null discards stdout and stderr
        'devcontainer up "${args[@]}" &>/dev/null || rc=$?',
        "docker compose -f x.yml up -d &> /dev/null",
        "docker build -t img . &>/dev/null",
        # so does `>/dev/null 2>&1`, although neither token is `2>/dev/null`
        "docker build -t img . >/dev/null 2>&1",
        "docker compose -f x.yml up -d >/dev/null 2>&1",
        "devcontainer build . 1>/dev/null 2>&1",
    ],
)
def test_fires_on_literal_launchers(line: str) -> None:
    assert mod.violations(line) == [1]


def test_fires_on_array_variable_launcher() -> None:
    # Only the array names the launcher, so the scan must connect
    # `DC=(docker compose …)` to `"${DC[@]}" up`.
    text = 'DC=(docker compose -p proj -f x.yml)\n"${DC[@]}" up -d 2>/dev/null\n'
    assert mod.violations(text) == [2]


def test_array_build_verb_also_fires() -> None:
    text = 'COMPOSE=(docker-compose)\n"${COMPOSE[@]}" build 2>/dev/null\n'
    assert mod.violations(text) == [2]


def test_fires_on_array_variable_launcher_ampersand() -> None:
    text = 'DC=(docker compose -p proj -f x.yml)\n"${DC[@]}" up -d &>/dev/null\n'
    assert mod.violations(text) == [2]


@pytest.mark.parametrize(
    "text",
    [
        # opt-out annotation on the same line
        "docker compose up 2>/dev/null  # allow-stderr-suppress: probe only",
        "docker compose up &>/dev/null  # allow-stderr-suppress: probe only",
        "docker build . >/dev/null 2>&1  # allow-stderr-suppress: probe only",
        # whole-line comment
        "# docker compose up 2>/dev/null is bad",
        # suppression but not a launch/build verb (a probe/exec)
        "docker compose exec app test -f /x 2>/dev/null",
        "command -v docker 2>/dev/null",
        "command -v docker &>/dev/null",
        # a lone `2>&1` merges stderr into a LIVE stdout and discards nothing
        "docker build -t img . 2>&1 | tee build.log",
        "docker compose up -d 2>&1",
        # stderr stays visible
        "docker build -t img . >/dev/null",
        # a launch with no suppression
        "docker compose up -d",
        # array launcher invoked without suppression
        'DC=(docker compose)\n"${DC[@]}" up -d',
        # an unrelated array (not a launcher) used with `up`/`build` words
        'opts=(--build)\n"${opts[@]}" 2>/dev/null',
        # `--build` is a flag to `run`, not the `build` subcommand
        "docker compose run --build svc 2>/dev/null",
        # a launcher inside a printed message is not a command
        'echo "run: docker compose up 2>/dev/null"',
        'warn "docker build -t img . 2>/dev/null fails on a bad base"',
    ],
)
def test_clean_lines_do_not_fire(text: str) -> None:
    assert mod.violations(text) == []


# ── verdicts only the grammar can reach ──────────────────────────────────
@pytest.mark.parametrize(
    "name, text, expected",
    [
        # Bash applies redirects left to right: stderr joins the STILL-LIVE stdout,
        # then only stdout moves, so stderr survives.
        ("dup before the stdout redirect", "docker build -t img . 2>&1 >/dev/null", []),
        ("dup after the stdout redirect", "docker build -t img . >/dev/null 2>&1", [1]),
        # `>&word` with no descriptor moves both streams, the same as `&>word`.
        ("both streams through >&", "docker build -t img . >&/dev/null", [1]),
        # A logging call at the head of the line does not excuse the launch after it.
        ("launch after a logging call", 'log "up"; docker compose up 2>/dev/null', [1]),
        ("launch behind sudo", "sudo docker compose up -d 2>/dev/null", [1]),
        ("launch behind an absolute path", "/usr/bin/docker build . 2>/dev/null", [1]),
        # A group's redirect suppresses every command inside it.
        ("suppressed by a group redirect", "{ docker build . ; } >/dev/null 2>&1", [1]),
        (
            "launch inside a negated group",
            "if ! { docker build . >/dev/null 2>&1; }; then exit 1; fi",
            [1],
        ),
        # The verb may come from the array itself, not only from the call site.
        (
            "verb inside the launcher array",
            'DC=(docker compose up)\n"${DC[@]}" 2>/dev/null\n',
            [2],
        ),
        # A flag's VALUE is not a subcommand: this runs `run`, not `build`.
        (
            "build-named file passed to -f",
            "docker compose -f build.yml run s 2>/dev/null",
            [],
        ),
    ],
)
def test_grammar_reachable_verdicts(name: str, text: str, expected: list[int]) -> None:
    assert mod.violations(text) == expected, name


def _is_shell(path: Path) -> bool:
    """Match the pre-commit hook's `types: [shell]` selection."""
    if path.suffix in (".bash", ".sh"):
        return True
    if path.suffix:
        return False
    try:
        first = path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
    except (OSError, IndexError):
        return False
    return bool(first) and first[0].startswith("#!") and "sh" in first[0]


def test_main_wires_violations_and_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """main() emits THIS message; test_cts_linecheck.py covers the shared loop."""
    bad = tmp_path / "bad.sh"
    bad.write_text("docker build -t img . 2>/dev/null\n", encoding="utf-8")
    assert mod.main([str(bad)]) == 1
    assert f"{bad}:1: stderr suppressed" in capsys.readouterr().err


def test_own_shell_tree_is_clean() -> None:
    """ci-truth-serum's own shell hooks must pass the lint."""
    tracked = subprocess.check_output(
        ["git", "ls-files", "ci_truth_serum/"], text=True, cwd=REPO_ROOT
    ).split()
    offenders = []
    for rel in tracked:
        path = REPO_ROOT / rel
        if not _is_shell(path):
            continue
        hits = mod.violations(path.read_text(encoding="utf-8", errors="replace"))
        offenders += [f"{rel}:{n}" for n in hits]
    assert offenders == [], (
        f"unannotated launch-command stderr suppression: {offenders}"
    )


# ── continuation-wrapped launches are one logical line ────────────────────
def test_wrapped_launch_with_suppression_is_flagged() -> None:
    """A suppression on a continuation line belongs to the launch it continues."""
    assert mod.violations("docker compose up \\\n  2>/dev/null\n") == [1]


@pytest.mark.parametrize(
    "word", ["${SUB}", "$SUB", '"$SUB"'], ids=["braced", "bare", "quoted"]
)
def test_an_opaque_word_blocks_the_subcommand_scan_in_every_spelling(word: str) -> None:
    """The lint cannot know what `docker <expansion> build .` runs, so it stays silent
    for every spelling of the expansion."""
    assert mod.violations(f"docker {word} build . 2>/dev/null\n") == []
    # The same command with no opaque word still fires.
    assert mod.violations("docker build . 2>/dev/null\n") == [1]
