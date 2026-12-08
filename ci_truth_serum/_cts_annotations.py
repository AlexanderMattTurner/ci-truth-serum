"""Match opt-out markers, and record each marker that a check reads."""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import NamedTuple

# A token counts only after a comment introducer, so a string value cannot
# disable a lint.
_COMMENT_INTRO = r"(?:#|<!--|//)"
# Python's line boundaries. A reason may not cross one, or a bare `# <token>:`
# takes the next line as its reason.
_LINE_BOUNDARY_CLASS = r"\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_LINE_BOUNDARY = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


# A token may touch none of these on either side. With `\b`, the longer token in
# `# really-allow-x:` would suppress `allow-x`.
_TOKEN_EDGE = r"[\w-]"


class AnnotationMatcher(NamedTuple):
    """The matcher for one TOKEN, used like a ``re.Pattern``."""

    pattern: "re.Pattern[str]"
    require_reason: bool
    token: str = ""

    def search(self, text: str) -> "re.Match[str] | None":
        """The first valid annotation in TEXT. The audit marks TOKEN read file-wide."""
        audit = _AUDIT.get()
        if audit is not None:
            audit.whole_file.add(self.token)
        return self.first(text)

    def first(self, text: str) -> "re.Match[str] | None":
        """``search`` with no audit record."""
        for match in self.pattern.finditer(text):
            if not self.require_reason or not is_placeholder_reason(
                match.group("reason")
            ):
                return match
        return None


@lru_cache(maxsize=None)
def annotation_re(token: str, require_reason: bool = True) -> AnnotationMatcher:
    """The matcher for an opt-out TOKEN that stands alone after a comment introducer.

    With REQUIRE_REASON, it needs a same-line `: <reason>` that is no placeholder."""
    same_line = f"[^{_LINE_BOUNDARY_CLASS}]"
    # The `:` is the right edge; with no reason, a lookahead is.
    tail = (
        rf":(?P<reason>{same_line}*)"
        if require_reason
        else rf"(?!{_TOKEN_EDGE})(?P<reason>)"
    )
    # No lookbehind: `<!--` ends in a token character. Lazy, so the first token wins.
    lead = rf"(?:{same_line}*?[^{_LINE_BOUNDARY_CLASS}\w-])?"
    return AnnotationMatcher(
        re.compile(rf"{_COMMENT_INTRO}{lead}{re.escape(token)}{tail}"),
        require_reason,
        token,
    )


def annotated(line: str, token: str, require_reason: bool = True) -> bool:
    """True when LINE carries TOKEN (see ``annotation_re``)."""
    return bool(annotation_re(token, require_reason).search(line))


# A comment-only line. It walks a comment run and never judges a `#` in code.
_COMMENT_ONLY = re.compile(r"^[ \t]*(?:#|//|/\*|\*(?!/)|<!--)")


def comment_block_above(lines: list[str], lineno: int) -> range:
    """The 1-based comment-only lines directly above LINENO, so a reason can wrap.
    A blank line ends the run."""
    start = lineno
    while start >= 2 and _COMMENT_ONLY.match(lines[start - 2]):
        start -= 1
    return range(start, lineno)


class CommentMap(dict[int, str]):
    """1-based line -> comment text, plus OPENS: lines whose comment covers the next.

    A line opens when its last token's construct continues (`if`, `key:`, `>-`).
    Only a parser knows this, so a plain dict has no OPENS. It can lose an opt-out
    but never invent one.
    """

    def __init__(
        self,
        items: Iterable[tuple[int, str]] = (),
        opens: "Iterable[int] | Callable[[], Iterable[int]]" = (),
    ) -> None:
        super().__init__(items)
        self._opens = opens

    @property
    def opens(self) -> frozenset[int]:
        """The opener lines. A function OPENS runs on the first read."""
        if callable(self._opens):
            self._opens = self._opens()
        if not isinstance(self._opens, frozenset):
            self._opens = frozenset(self._opens)
        return self._opens


def annotation_window(
    lines: list[str],
    start: int,
    end: int | None = None,
    opens: "frozenset[int] | set[int]" = frozenset(),
) -> list[int]:
    """The 1-based lines that may hold the opt-out for START..END (inclusive).

    Every check uses this one rule. The window is the span, the comment block
    above it, and the code line above if OPENS holds it.
    """
    end = start if end is None else end
    span = range(start, min(end, len(lines)) + 1)
    direct = [start - 1] if start - 1 in opens else []
    candidates = {*comment_block_above(lines, start), *direct, *span}
    return sorted(n for n in candidates if 1 <= n <= len(lines))


class OptOutRead(NamedTuple):
    """One opt-out that an ``annotated_near`` window found."""

    line: int
    token: str
    text: str


class OptOutAudit:
    """The opt-outs that the checks under ``audit_opt_outs`` read in one file.

    READS lines count from the checked text, so match their comment text too.
    SCRIPTS covers whole `run:` values. WHOLE_FILE holds tokens read with no line.
    """

    def __init__(self) -> None:
        self.reads: set[OptOutRead] = set()
        self.scripts: set[tuple[int, str]] = set()
        self.whole_file: set[str] = set()


_AUDIT: "ContextVar[OptOutAudit | None]" = ContextVar("opt_out_audit", default=None)
# The lines of the `run:` value that ``per_run_script`` judges.
_SCRIPT_LINES: "ContextVar[range | None]" = ContextVar("script_lines", default=None)


@contextmanager
def audit_opt_outs() -> Iterator[OptOutAudit]:
    """Record the opt-outs that checks find, for ``check_stale_opt_out``.

    Each lookup still returns its real answer.
    """
    token = _AUDIT.set(OptOutAudit())
    try:
        yield _AUDIT.get()
    finally:
        _AUDIT.reset(token)


def annotated_near(
    lines: list[str],
    lineno: int,
    token: str,
    *,
    comments: "Mapping[int, str]",
    require_reason: bool = True,
    span_end: int | None = None,
) -> bool:
    """True when TOKEN annotates the construct at LINENO (see ``annotation_window``).

    PROBLEM CLASS — an opt-out read from raw lines, where a `#` can sit in a string.
    So COMMENTS, which maps each line to its grammar's comment, is required. LINES
    shapes the window.
    """
    opens = comments.opens if isinstance(comments, CommentMap) else frozenset()
    window = annotation_window(lines, lineno, span_end, opens)
    matcher = annotation_re(token, require_reason)
    audit = _AUDIT.get()
    if audit is None:
        return any(matcher.first(comments.get(n, "")) for n in window)
    held = [n for n in window if matcher.first(comments.get(n, ""))]
    script = _SCRIPT_LINES.get()
    if held and script is None:
        audit.reads.update(OptOutRead(n, token, comments[n].strip()) for n in held)
    elif held:
        audit.scripts.update((n, token) for n in script)
    return bool(held)


# Reasons that state nothing, after lowercasing and folding non-alphanumerics.
MARKER_PLACEHOLDERS = frozenset(
    {
        "",
        "n a",
        "na",
        "nil",
        "no",
        "none",
        "nope",
        "none needed",
        "no reason",
        "not needed",
        "not applicable",
        "not required",
        "nothing",
        "nothing to do",
        "obvious",
        "see above",
        "self explanatory",
        "tbd",
        "todo",
        "unnecessary",
        "x",
    }
)


# A template slot such as `<reason>`, pasted from an error message.
_TEMPLATE_SLOT = re.compile(r"\s*<[^<>]*>[\W_]*")


def is_placeholder_reason(reason: str) -> bool:
    """True when REASON states nothing."""
    if _TEMPLATE_SLOT.fullmatch(reason):
        return True
    normalized = re.sub(r"[^a-z0-9]+", " ", reason.lower()).strip()
    return normalized in MARKER_PLACEHOLDERS


def parse_optout_marker(lines: list[str], token: str) -> tuple[str | None, str | None]:
    """Read `# TOKEN: false  # <reason>` from LINES as (reason, error).

    Both are None when there is no marker. The reason's `#` is optional.
    """
    pattern = re.compile(
        rf"#\s*{re.escape(token)}\s*:\s*(?P<value>\S+)(?P<rest>.*)$", re.IGNORECASE
    )
    for line in lines:
        match = pattern.search(line)
        if not match:
            continue
        value = match.group("value").strip(",;\"'").lower()
        if value != "false":
            return None, (
                f"`# {token}: {match.group('value')}` names an unrecognized value — "
                f"the only opt-out this marker accepts is `# {token}: false  "
                "# <reason>`."
            )
        reason = match.group("rest").strip().lstrip("#").strip()
        if is_placeholder_reason(reason):
            detail = f"states only {reason!r}" if reason else "carries no reason"
            return None, (
                f"`# {token}: false` {detail}. The reason IS the marker — write "
                f"`# {token}: false  # <why this workflow does not need it>` so a "
                "reviewer can check the argument instead of the annotation."
            )
        return reason, None
    return None, None
