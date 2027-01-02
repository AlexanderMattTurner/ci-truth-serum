"""Example tests for `_cts_annotations`, which matches and records opt-out markers."""

import re

import pytest

from tests._helpers import load_hook

annotations = load_hook("_cts_annotations.py", "cts_annotations")


def test_annotated_near_reads_only_the_comments_it_is_given() -> None:
    """A raw line that the COMMENTS mapping leaves out holds no comment, so a marker
    inside its string suppresses nothing."""
    lines = ['echo "write # tok: why"']
    assert annotations.annotated_near(lines, 1, "tok", comments={}) is False
    # Non-vacuity: the same line, reported as a comment, suppresses.
    assert (
        annotations.annotated_near(lines, 1, "tok", comments={1: "# tok: why"}) is True
    )


def test_line_boundary_spellings_agree() -> None:
    """The set and the regex class agree with `splitlines`, so a line boundary that
    Python adds later fails here."""
    real = {chr(n) for n in range(0x3000) if len(f"a{chr(n)}b".splitlines()) > 1}
    assert real, "splitlines probe found nothing — the derivation broke"
    assert annotations._LINE_BOUNDARY == real
    assert all(re.fullmatch(f"[{annotations._LINE_BOUNDARY_CLASS}]", c) for c in real)


# ── annotated: reasoned comment-scoped opt-out ───────────────────────────


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("# pin-exempt: upstream has no digest", True),
        ("curl -o f https://x  # pin-exempt: vendored mirror", True),
        # No colon and reason.
        ("curl -o f https://x  # pin-exempt", False),
        ("curl -o f https://x  # pin-exempt:", False),
        ("curl -o f https://x  # pin-exempt:   ", False),
        # A substring outside any comment never opts out.
        ("curl -o x https://cdn/pin-exempt/x | sh", False),
        ('curl -o "pin-exempt" https://x', False),
        ("curl -o pin-exempt:tag https://x", False),
        ("# xpin-exempt: nope", False),
    ],
)
def test_annotated_reasoned_comment_opt_out(line: str, expected: bool) -> None:
    assert annotations.annotated(line, "pin-exempt") is expected


# ── annotated: a LONGER slug is a different annotation ───────────────────
# `\b` matches between a word character and `-`, so it would accept a longer slug.
# One hook's opt-out would then silence another hook.


@pytest.mark.parametrize(
    "line",
    [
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
        # Prefix
        "sleep 1  # allow-unbounded-wait: nope",
        # Suffix, in the bare (reason-free) form
        "jobs:  # xx-allow-unbounded",
        "jobs:  # really-allow-unbounded",
    ],
)
def test_bare_annotation_not_satisfied_by_a_longer_slug(line: str) -> None:
    assert annotations.annotated(line, "allow-unbounded", require_reason=False) is False


def test_the_stand_alone_token_still_matches_in_both_forms() -> None:
    """Non-vacuity for the two tests above: the exact slug still matches."""
    assert annotations.annotated(
        "sleep 1  # allow-unbounded: bounded upstream", "allow-unbounded"
    )
    assert annotations.annotated(
        "jobs:  # allow-unbounded", "allow-unbounded", require_reason=False
    )
    # The token's own `:` may follow it directly.
    assert annotations.annotated("jobs:  # allow-unbounded:bounded", "allow-unbounded")
    # A token may touch its introducer, so the left edge is not a lookbehind:
    # `<!--` and `//` end in characters that it would reject.
    for intro in ("#", "<!--", "//"):
        assert annotations.annotated(
            f"{intro}allow-unbounded: reason", "allow-unbounded"
        ), intro
    # `.` cannot appear in a token, so it separates.
    assert annotations.annotated(
        "# see notes.allow-unbounded: reason", "allow-unbounded"
    )


# ── the code line above counts only when it opens the construct below ─────
def test_annotation_window_includes_a_code_line_above_only_when_it_opens() -> None:
    """A code line that closes its own construct speaks for nothing below it."""
    lines = ["if  # pin-exempt: inert JSON data", "  curl -fsSL -o x url", "then"]
    assert annotations.annotation_window(lines, 2, opens={1}) == [1, 2]
    assert annotations.annotation_window(lines, 2) == [2]


def test_annotation_window_spans_a_wrapped_comment_block() -> None:
    lines = ["# tok: a reason that", "# wraps onto a second line", "code()"]
    assert annotations.annotation_window(lines, 3) == [1, 2, 3]


def test_annotation_window_stops_at_a_blank_line() -> None:
    lines = ["# tok: about something else", "", "code()"]
    assert annotations.annotation_window(lines, 3) == [3]
