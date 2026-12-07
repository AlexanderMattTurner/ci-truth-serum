"""Example tests for `_cts_annotations`, which matches and records opt-out markers."""

import re

import pytest

from tests._helpers import load_hook

annotations = load_hook("_cts_annotations.py", "cts_annotations")


def test_annotated_near_reads_only_the_comments_it_is_given() -> None:
    """The window's line numbers index the COMMENTS mapping, and a line it leaves
    out says nothing. A raw line that carries a marker inside a string is that
    case: the marker is data, so it suppresses nothing."""
    lines = ['echo "write # tok: why"']
    assert annotations.annotated_near(lines, 1, "tok", comments={}) is False
    # Non-vacuity: the same line, reported as a comment, suppresses.
    assert (
        annotations.annotated_near(lines, 1, "tok", comments={1: "# tok: why"}) is True
    )


def test_line_boundary_spellings_agree() -> None:
    """The set, the regex class, and Python's own idea of a line boundary agree.

    Derived from `splitlines`, not pasted, so a character Python adds later fails
    here instead of silently escaping one of the two spellings.
    """
    real = {chr(n) for n in range(0x3000) if len(f"a{chr(n)}b".splitlines()) > 1}
    assert real, "splitlines probe found nothing — the derivation broke"
    assert annotations._LINE_BOUNDARY == real
    assert all(re.fullmatch(f"[{annotations._LINE_BOUNDARY_CLASS}]", c) for c in real)


# ── annotated: reasoned comment-scoped opt-out ───────────────────────────
# Shared by the pinning and pipefail lints (among others). A bare substring
# (URL path, quoted arg) must never opt out — that is the exact fail-open the
# pinned-downloads / pipefail-grep bypasses exploited.


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # A real `# token: <reason>` comment (standalone or trailing) opts out.
        ("# pin-exempt: upstream has no digest", True),
        ("curl -o f https://x  # pin-exempt: vendored mirror", True),
        # Token present but NO colon-and-reason states nothing.
        ("curl -o f https://x  # pin-exempt", False),
        ("curl -o f https://x  # pin-exempt:", False),
        ("curl -o f https://x  # pin-exempt:   ", False),
        # Bare substring outside any comment (URL path, quoted string) never opts out.
        ("curl -o x https://cdn/pin-exempt/x | sh", False),
        ('curl -o "pin-exempt" https://x', False),
        ("curl -o pin-exempt:tag https://x", False),
        # A longer word must not match the token (boundary guard).
        ("# xpin-exempt: nope", False),
    ],
)
def test_annotated_reasoned_comment_opt_out(line: str, expected: bool) -> None:
    assert annotations.annotated(line, "pin-exempt") is expected


# ── annotated: a LONGER slug is a different annotation ───────────────────
# Nearly every token in this package is hyphenated, and `\b` matches at a
# word/`-` transition — so a `\b`-delimited matcher accepts any longer slug that
# merely ends with (or, for the bare form, starts with) the token asked for. One
# hook's opt-out then silently disarms another's: a fail-open. These cases pin
# both edges closed, and every one of them PASSES under `\b`.


@pytest.mark.parametrize(
    "line",
    [
        # Suffix: the requested token sits at the end of a longer slug.
        "sleep 1  # really-allow-unbounded: nope",
        "sleep 1  # x-allow-unbounded: nope",
        "sleep 1  # allow_unbounded_allow-unbounded: nope",
    ],
)
def test_reasoned_annotation_not_satisfied_by_a_longer_slug(line: str) -> None:
    assert annotations.annotated(line, "allow-unbounded") is False


@pytest.mark.parametrize(
    "line",
    [
        # Prefix: `# <token>-<more>` is a different annotation, not this one.
        "sleep 1  # allow-unbounded-wait: nope",
        # Suffix, in the bare (reason-free) form — `\b` accepted this too.
        "jobs:  # xx-allow-unbounded",
        "jobs:  # really-allow-unbounded",
    ],
)
def test_bare_annotation_not_satisfied_by_a_longer_slug(line: str) -> None:
    assert annotations.annotated(line, "allow-unbounded", require_reason=False) is False


def test_the_stand_alone_token_still_matches_in_both_forms() -> None:
    """Non-vacuity for the two tests above: the guarantee is 'a longer slug is a
    different annotation', not 'nothing matches any more'."""
    assert annotations.annotated(
        "sleep 1  # allow-unbounded: bounded upstream", "allow-unbounded"
    )
    assert annotations.annotated(
        "jobs:  # allow-unbounded", "allow-unbounded", require_reason=False
    )
    # The reason-required form's right edge is the literal `:`, so a token
    # followed directly by its colon is unaffected by the tail lookahead.
    assert annotations.annotated("jobs:  # allow-unbounded:bounded", "allow-unbounded")
    # The left edge is an alternation, not a lookbehind, because `<!--` and `//`
    # end in characters a lookbehind would reject — a token abutting its own
    # introducer must still match.
    for intro in ("#", "<!--", "//"):
        assert annotations.annotated(
            f"{intro}allow-unbounded: reason", "allow-unbounded"
        ), intro
    # A separator that cannot appear in a token still reads as a real annotation.
    assert annotations.annotated(
        "# see notes.allow-unbounded: reason", "allow-unbounded"
    )


# ── the code line above counts only when it opens the construct below ─────
def test_annotation_window_includes_a_code_line_above_only_when_it_opens() -> None:
    """A reason often rides a code line that opens the construct below it —
    `if  # pin-exempt: …` above a `curl`. A code line that closes its own
    construct speaks for nothing below it."""
    lines = ["if  # pin-exempt: inert JSON data", "  curl -fsSL -o x url", "then"]
    assert annotations.annotation_window(lines, 2, opens={1}) == [1, 2]
    assert annotations.annotation_window(lines, 2) == [2]


def test_annotation_window_spans_a_wrapped_comment_block() -> None:
    lines = ["# tok: a reason that", "# wraps onto a second line", "code()"]
    assert annotations.annotation_window(lines, 3) == [1, 2, 3]


def test_annotation_window_stops_at_a_blank_line() -> None:
    lines = ["# tok: about something else", "", "code()"]
    assert annotations.annotation_window(lines, 3) == [3]
