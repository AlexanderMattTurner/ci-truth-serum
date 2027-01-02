"""Every hook matches its annotation tokens through the shared matcher.

A bare ``"some-token-ok" in line`` honors the token in live data, so a string
value can disable the lint. ``annotation_re`` and ``annotated`` read it only from a
comment. ``opted_out``, the whole-file scan, delegates to ``annotation_re``.

A hand-rolled ``re.compile(r"#\\s*<token>:\\s*\\S")`` is also banned: ``\\s*``
crosses a newline, so a bare ``# <token>:`` takes the next line as its reason.

A matcher that parses a VALUE out of the annotation through a named group, such as
``# gate-deps: <paths>``, is a reader with its own grammar and is allowed.
"""

import re

import pytest

from tests._helpers import HOOKS_DIR, load_hook

annotations = load_hook("_cts_annotations.py", "annotations_for_annotation_contract")

# The banned containment test, on a token literal or on the constant that names one.
_BARE_TOKEN_LITERAL = re.compile(
    r"""["'](?:allow-[\w-]+|[\w-]+-(?:ok|exempt))["']\s+in\s+"""
)
_BARE_TOKEN_CONSTANT = re.compile(r"\b(?:_ALLOW|ALLOW|OPT_OUT)\s+in\s+")

# A compiled pattern that is comment-scoped and only asserts that a reason is present.
_COMPILED_PATTERN = re.compile(r"""re\.compile\(\s*r?f?(?P<q>["'])(?P<pat>.*?)(?P=q)""")
_COMMENT_SCOPED_REASON_TAIL = re.compile(r"#.*:\\s\*(?:\\S|\[\^\\s\])")


def _hook_sources() -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(HOOKS_DIR.glob("check_*.py"))
    }


def test_no_hook_uses_a_bare_substring_annotation_predicate() -> None:
    offenders = []
    for name, src in _hook_sources().items():
        for lineno, line in enumerate(src.splitlines(), 1):
            if _BARE_TOKEN_LITERAL.search(line) or _BARE_TOKEN_CONSTANT.search(line):
                offenders.append(f"{name}:{lineno}")
    assert offenders == [], f"bare-substring annotation predicates: {offenders}"


def _handrolled_annotation_matchers(src: str) -> list[int]:
    """1-based lines of SRC whose compiled pattern reimplements `annotation_re(token)`."""
    hits = []
    for lineno, line in enumerate(src.splitlines(), 1):
        for match in _COMPILED_PATTERN.finditer(line):
            pat = match.group("pat")
            if _COMMENT_SCOPED_REASON_TAIL.search(pat) and "(?P<" not in pat:
                hits.append(lineno)
    return hits


def test_no_hook_hand_rolls_the_shared_annotation_matcher() -> None:
    offenders = {
        name: lines
        for name, src in _hook_sources().items()
        if (lines := _handrolled_annotation_matchers(src))
    }
    assert offenders == {}, (
        "these compiled patterns reimplement annotation_re(token) — build the "
        f"matcher with _cts_annotations.annotation_re instead: {offenders}"
    )


def test_handrolled_matcher_detector_actually_matches() -> None:
    """The detector finds the hand-rolled spellings and skips the value readers."""
    assert _handrolled_annotation_matchers(
        '_ALLOW_RE = re.compile(rf"#\\s*{ALLOW}\\s*:\\s*\\S")'
    ) == [1]
    assert _handrolled_annotation_matchers(
        '_ALLOW_WITH_REASON = re.compile(r"#\\s*allow-no-timeout:\\s*\\S")'
    ) == [1]
    assert _handrolled_annotation_matchers(
        '_A = re.compile(r"#\\s*tok:\\s*[^\\s]")'
    ) == [1]
    assert (
        _handrolled_annotation_matchers(
            '_GATE_DEPS = re.compile(r"#\\s*gate-deps:\\s*(?P<paths>\\S.*?)\\s*$")'
        )
        == []
    )
    assert _handrolled_annotation_matchers("_RE = annotation_re(ALLOW)") == []


def test_banned_idiom_detectors_actually_match() -> None:
    """Non-vacuity: the detectors still recognize each banned spelling."""
    assert _BARE_TOKEN_LITERAL.search('if "pipefail-grep-ok" in raw:')
    assert _BARE_TOKEN_LITERAL.search("if 'pin-exempt' in line:")
    assert _BARE_TOKEN_LITERAL.search('if "allow-stderr-suppress" in line:')
    assert _BARE_TOKEN_CONSTANT.search("if OPT_OUT in logical or x:")
    assert _BARE_TOKEN_CONSTANT.search("if _ALLOW in physical[lineno - 2]:")
    assert not _BARE_TOKEN_LITERAL.search('annotated(line, "pin-exempt")')
    assert not _BARE_TOKEN_CONSTANT.search("annotated(raw, _ALLOW)")
    assert not _BARE_TOKEN_CONSTANT.search("opted_out(text, OPT_OUT)")


def test_hooks_route_through_the_shared_matcher() -> None:
    """Most hook modules use the shared matcher, so the ban above is not vacuous."""
    users = [
        name
        for name, src in _hook_sources().items()
        if re.search(r"\b(?:annotated|annotation_re|opted_out)\(", src)
    ]
    assert len(users) >= 15, f"only {len(users)} hooks use the shared matcher: {users}"


def test_shared_matcher_is_comment_scoped_and_reason_bearing() -> None:
    token = "example-ok"
    # comment-scoped, reason present
    assert annotations.annotated("cmd  # example-ok: bounded output", token)
    assert annotations.annotated("<!-- example-ok: documents the token -->", token)
    assert annotations.annotated("code // example-ok: reason", token)
    # no reason -> only the require_reason=False form matches
    assert not annotations.annotated("cmd  # example-ok", token)
    assert annotations.annotated("cmd  # example-ok", token, require_reason=False)
    # outside any comment: never a suppression, reason or not
    assert not annotations.annotated('group: "example-ok: yes"', token)
    assert not annotations.annotated(
        "echo example-ok: reason", token, require_reason=False
    )


def test_the_required_reason_may_not_be_borrowed_from_the_next_line() -> None:
    """The reason must sit on the annotation's OWN line.

    Several hooks match a multi-line span, where a reason tail that crossed a line
    would let a bare `# <token>:` suppress the lint. Python splits lines on each
    boundary below."""
    token = "example-ok"
    for boundary in ("\n", "\r\n", "\v", "\f", "\x1c", "\x85", "\u2028"):
        block = f"    # {token}:{boundary}    - run: echo hi\n"
        assert not annotations.annotated(block, token), repr(boundary)
    # Non-vacuity: a reason on the same line does suppress.
    assert annotations.annotated(
        f"    # {token}: vendored\n    - run: echo hi\n", token
    )


# ── the annotation window ────────────────────────────────────────────────
# `annotation_window` decides which lines may carry an annotation, so no hook
# indexes a neighbouring line itself. Scan the WHOLE source, because a formatter
# splits a long `annotated(...)` call over several lines.
_HANDROLLED_WINDOW = re.compile(r"\bannotated\(\s*[\w.]+\[[^\]]*[-+]\s*\d+\s*\]")


def _handrolled_windows(src: str) -> list[int]:
    """The 1-based lines where SRC opens an ``annotated(...)`` call that indexes a
    neighbouring line."""
    return [
        src.count("\n", 0, match.start()) + 1
        for match in _HANDROLLED_WINDOW.finditer(src)
    ]


def test_no_hook_hand_rolls_the_annotation_window() -> None:
    offenders = {
        name: lines
        for name, src in _hook_sources().items()
        if (lines := _handrolled_windows(src))
    }
    assert offenders == {}, (
        "these reach for a neighbouring line by hand instead of asking "
        f"_cts_annotations.annotation_window (via annotated_near): {offenders}"
    )


def test_the_handrolled_window_detector_actually_matches() -> None:
    """Non-vacuity: the detector finds each banned spelling."""
    assert _handrolled_windows("if annotated(lines[lineno - 2], _ALLOW):") == [1]
    assert _handrolled_windows("start >= 2 and annotated(raw[start - 2], OPT_OUT)") == [
        1
    ]
    assert _handrolled_windows("annotated(physical[lineno - 1], OPT_OUT)") == [1]
    # A call that a formatter split reports at the line it opens.
    assert _handrolled_windows(
        "opted = annotated(\n    comments[line - 1], OPT_OUT\n)"
    ) == [1]
    # Allowed: a bare line, a loop variable, and the shared helper.
    assert _handrolled_windows("if annotated(line, OPT_OUT):") == []
    assert _handrolled_windows("annotated_near(lines, lineno, OPT_OUT)") == []


# ── a marker that a command prints marks nothing ─────────────────────────
# A lint's own error prints `annotate # <token>: <why>`, so a script that echoes
# it must not clear the finding on the next line.
_SHELL_OPT_OUT_CASES = {
    "check_exit_suppression": "cmd || true",
    "check_soft_timeout": "timeout 60 make test",
    "check_redirect_order": 'read -r x <"$f" 2>/dev/null',
    "check_curl_retry": "curl -fsSL -o f https://example.com/x",
    "check_pinned_downloads": "curl -fsSL https://x/y.sh | bash",
    "check_bare_mkdir": 'mkdir -p "$D"',
    "check_echo_fallback": "x=$(cmd || echo fallback)",
    "check_main_push": "git push origin HEAD:main",
    "check_versionless_install": "pip install requests",
    "check_truncating_pr_json": "gh pr view 1 --json files",
}


@pytest.mark.parametrize(("name", "command"), sorted(_SHELL_OPT_OUT_CASES.items()))
def test_a_printed_or_heredoc_marker_does_not_suppress(name: str, command: str) -> None:
    check = load_hook(f"{name}.py", f"{name}_for_comment_surface")
    token = check.OPT_OUT
    base = check.violations(f"#!/bin/bash\n{command}\n")
    printed = check.violations(
        f'#!/bin/bash\necho "to opt out, write # {token}: because"\n{command}\n'
    )
    heredoc = check.violations(
        f"#!/bin/bash\ncat > notes.md <<'EOF'\n# {token}: generated docs\nEOF\n{command}\n"
    )
    real = check.violations(f"#!/bin/bash\n# {token}: vendored upstream\n{command}\n")
    assert base, "non-vacuity: the command is a finding"
    assert real == [], "non-vacuity: a real comment suppresses it"
    assert (len(printed), len(heredoc)) == (len(base), len(base))


def test_a_url_fragment_is_not_a_marker() -> None:
    pinned = load_hook("check_pinned_downloads.py", "pinned_for_url_fragment")
    assert pinned.violations(
        '#!/bin/bash\ncurl -fsSL "https://x/i.sh#pin-exempt:ok" | bash\n'
    )


def test_a_template_slot_is_no_reason() -> None:
    """A copy of the `# <token>: <reason>` that the errors print states no reason."""
    for slot in ("<reason>", "<why>", "<reason> -->", '<reason>"'):
        assert not annotations.annotated(f"# example-ok: {slot}", "example-ok"), slot
    assert not annotations.annotated("# example-ok: n/a", "example-ok")
    # Non-vacuity: prose that merely contains a slot is a reason.
    assert annotations.annotated("# example-ok: <x> is vendored", "example-ok")


# ── a lone `\r` must not move the window off the comment map ─────────────
# tree-sitter counts only `\n`, Python's `ast` also counts `\r`, and
# `str.splitlines()` counts `\v`, `\f` and U+2028 too.
@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "check_exit_suppression",
            "#!/bin/bash\n: a\rb\n# allow-exit-suppress: wraps onto\n"
            "# a second comment line\ncmd || true\n",
        ),
        (
            "check_global_stdio_swap",
            "import sys\nx = 1\ry = 2\n# allow-stdio-swap: wraps onto\n"
            "# a second comment line\nsys.stdout = None\n",
        ),
    ],
)
def test_a_lone_carriage_return_keeps_the_marker_on_its_line(
    name: str, text: str
) -> None:
    check = load_hook(f"{name}.py", f"{name}_for_lone_cr")
    assert check.violations(text) == []
    # Non-vacuity: the same file without the marker is a finding.
    unmarked = text.replace(check.OPT_OUT, "no-such-marker")
    assert check.violations(unmarked) != []
