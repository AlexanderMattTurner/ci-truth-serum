"""Match the opt-out markers that accept a finding, and record each marker that a check reads."""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import NamedTuple

# A comment introducer: `#` (shell/YAML/Python), `<!--` (Markdown/HTML), or `//`
# (JS/TS). An annotation token counts only AFTER one of these on its line, so a
# token smuggled into live data (a `group: "<token>"` string value, a printed
# message, a URL fragment) can never silently disable a lint — that would be a
# fail-open. One SSOT for every annotation-matching hook in this package.
_COMMENT_INTRO = r"(?:#|<!--|//)"
# Every character Python treats as a line boundary, as a regex class body. The
# reason-required tail must not cross one: a plain `\s*` there would let the gap
# after `<token>:` swallow the newline and accept the NEXT line's first character
# as the "reason", so a bare `# <token>:` at the end of a line would suppress the
# lint — a fail-open on every hook whose opt-out scan runs over multi-line text
# (a job block, a whole file) rather than one line at a time.
_LINE_BOUNDARY_CLASS = r"\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
# The same characters as a set, for the code that walks text rather than matching
# it. `test_line_boundary_spellings_agree` pins the two spellings together.
_LINE_BOUNDARY = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


# The characters an annotation token may not be glued to on either side. `\b`
# will not do: nearly every token in this package is hyphenated, and `\b` matches
# at a word/`-` transition, so a `\b` HEAD is satisfied by any longer slug that
# merely ENDS with the token (`# really-allow-unbounded:` suppressing
# `allow-unbounded`) and a `\b` TAIL by any longer slug that merely STARTS with
# it (`# pin-comment-ok-ish` suppressing `pin-comment-ok`). Either way one hook's
# opt-out silently disarms another's — a fail-open. The guarantee is stated on
# BOTH ends so it is symmetric: only the characters a token is spelled from
# (`[\w-]`) disqualify a neighbour, so `# nope.allow-x:` — where the `.` cannot
# be part of any token — still reads as the annotation it looks like.
_TOKEN_EDGE = r"[\w-]"


class AnnotationMatcher(NamedTuple):
    """The comment-scoped matcher for one annotation TOKEN (see ``annotation_re``).

    A compiled pattern alone cannot judge the REASON, because the placeholder
    test normalizes it first (``is_placeholder_reason``). So ``search`` walks the
    pattern's matches and returns the first one that states a reason. A caller
    uses it exactly like a ``re.Pattern``: a truthy match, or None.
    """

    pattern: "re.Pattern[str]"
    require_reason: bool
    token: str = ""

    def search(self, text: str) -> "re.Match[str] | None":
        """The first annotation in TEXT that satisfies this token's contract.

        Under ``audit_opt_outs`` this records the token as read for the whole
        file: this call is not told a line, so it cannot say which one it read.
        """
        audit = _AUDIT.get()
        if audit is not None:
            audit.whole_file.add(self.token)
        return self.first(text)

    def first(self, text: str) -> "re.Match[str] | None":
        """``search`` without the audit record. Only the pack's own helpers
        that record a more exact answer call this."""
        for match in self.pattern.finditer(text):
            if not self.require_reason or not is_placeholder_reason(
                match.group("reason")
            ):
                return match
        return None


# Memoized: a check asks for its token's matcher once per line it judges, and
# building the pattern string each time cost more than the search it served.
@lru_cache(maxsize=None)
def annotation_re(token: str, require_reason: bool = True) -> AnnotationMatcher:
    """The matcher for an opt-out/annotation TOKEN on one line.

    Comment-scoped: the token must follow a comment introducer. With
    REQUIRE_REASON (the default), the token must also carry `: <reason>` ON THE
    SAME LINE, and that reason must state something: a bare marker, and a
    placeholder such as the literal `<reason>` every error message prints, or
    `n/a`, states nothing and does not suppress (``is_placeholder_reason``).
    Either way the token must stand ALONE: a longer slug that merely contains
    it, at either end, is a DIFFERENT annotation and never satisfies this one.
    Every hook that recognizes a per-line annotation builds its matcher here;
    the meta-test in tests/cts/test_annotation_predicates.py bans the bare
    `token in line` substring predicate this replaces."""
    same_line = f"[^{_LINE_BOUNDARY_CLASS}]"
    # With a reason required, the literal `:` already supplies the right edge (it
    # is not a `[\w-]` character); without one, a lookahead has to supply it.
    tail = (
        rf":(?P<reason>{same_line}*)"
        if require_reason
        else rf"(?!{_TOKEN_EDGE})(?P<reason>)"
    )
    # The left edge, spelled as an alternation rather than a lookbehind, because
    # `<!--` and `//` END in characters a lookbehind would reject: the token may
    # either follow the comment introducer directly (`<!--allow-x:`) or follow
    # same-line text whose last character is not part of a token. Lazy, so the
    # FIRST token on a line is tried first and its reason runs to the line's end.
    lead = rf"(?:{same_line}*?[^{_LINE_BOUNDARY_CLASS}\w-])?"
    return AnnotationMatcher(
        re.compile(rf"{_COMMENT_INTRO}{lead}{re.escape(token)}{tail}"),
        require_reason,
        token,
    )


def annotated(line: str, token: str, require_reason: bool = True) -> bool:
    """True when LINE carries the comment-scoped annotation TOKEN (see
    ``annotation_re``)."""
    return bool(annotation_re(token, require_reason).search(line))


# A line whose first non-blank character opens a comment in one of the languages
# this pack reads. Used only to walk the run of comment lines attached to a
# construct — never to decide whether a `#` inside code is a comment, which is
# the structural question `_cts_comments` answers with each language's own grammar.
_COMMENT_ONLY = re.compile(r"^[ \t]*(?:#|//|/\*|\*(?!/)|<!--)")


def comment_block_above(lines: list[str], lineno: int) -> range:
    """The 1-based line numbers of the unbroken run of comment-only lines that
    sits directly above 1-based LINENO.

    A construct's reason is written as prose, and prose wraps. Stopping at the
    single line above would accept a one-line reason and reject the same reason
    split over two, so an author who explains WHY at any length is told to
    reformat rather than to explain. The run stops at the first line that is not
    a comment, so the block belongs to this construct and not to the one before
    it. A blank line ends the run too: a comment separated by whitespace reads
    as narration about the section, not about this line.
    """
    start = lineno
    while start >= 2 and _COMMENT_ONLY.match(lines[start - 2]):
        start -= 1
    return range(start, lineno)


class CommentMap(dict[int, str]):
    """1-based line -> the comment text on it, plus where constructs OPEN.

    OPENS holds each line whose trailing comment speaks for the next line too.
    That is true when the construct that the line's last code token belongs to
    continues onto the next line: `if` opens an `if` statement, `key:` opens
    its value, and `>-` opens a block scalar. A separator (`;`, `&`, `,`)
    belongs to the list it separates, so its line opens nothing.

    Only a language's own parser can say this, so each comment reader that has
    one fills OPENS. A plain dict carries none, and ``annotation_window`` then
    reads no code line above a finding: an opt-out can be lost, never invented.

    OPENS may be a function that computes the lines. It then runs once, on the
    first read. Most files have no finding and so no opt-out lookup, and for
    Python the computation is a second tokenize, parse and tree walk of the file.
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
        """The opener lines, computed on the first read when OPENS was a function."""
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
    """The 1-based lines that may carry the opt-out for a construct spanning
    START..END (1-based, inclusive; END defaults to START).

    **This is the pack's ONE answer to "where may the reason go".** Every check
    asks it, so an author learns the rule once instead of per hook. What a check
    still owns is its SPAN, which is genuinely per-language and cannot be
    shared: a shell logical line, a Python call node, a single comment line. It
    passes that span here and this decides the rest.

    The window is the span itself plus the unbroken comment block directly above
    it. A reason is prose, prose wraps, and an author who explains WHY over two
    lines means the same thing as one who fits it on one. Before this was one
    definition, the pack held roughly twenty open-coded ones — some accepting
    the line above, some the whole span, some only the flagged line — so the
    same annotation was honoured by one check and rejected by its neighbour.

    Widening is bounded, not a fail-open: the token must still sit in a real
    comment and still carry a reason (``annotation_re``), and the block stops at
    the first line that is not a comment. A blank line therefore ends it, so an
    annotation written about something else cannot drift down onto a later
    construct.

    The code line directly above counts only when it is in OPENS (see
    ``CommentMap``). `if  # pin-exempt: …` opens the statement that holds the
    `curl` below it, so its reason covers that `curl`. `- macos-latest  # …`
    closes its entry, so its reason does not cover the sibling entry below.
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
    """What the checks run under ``audit_opt_outs`` read while judging one file.

    READS holds each (1-based line, token, comment text) where an
    ``annotated_near`` window found the opt-out. The line counts from the text
    the check passed in, which is not always the file (a script the check
    found inside a heredoc), so the reader of this record matches the comment
    text too. SCRIPTS holds (line, token) for every line of a `run:` value that
    held one, because there the window counts lines from the decoded value
    (``per_run_script``). WHOLE_FILE holds each token that a read without a
    line asked about, so every annotation of that token in the file counts as
    read.
    """

    def __init__(self) -> None:
        self.reads: set[OptOutRead] = set()
        self.scripts: set[tuple[int, str]] = set()
        self.whole_file: set[str] = set()


_AUDIT: "ContextVar[OptOutAudit | None]" = ContextVar("opt_out_audit", default=None)
# The 1-based lines of the `run:` value that ``per_run_script`` is judging. The
# check reads that value as decoded text, so its line numbers count from the
# value and not from the file. The record then credits the whole value.
_SCRIPT_LINES: "ContextVar[range | None]" = ContextVar("script_lines", default=None)


@contextmanager
def audit_opt_outs() -> Iterator[OptOutAudit]:
    """Record which opt-out annotations the checks find while they run.

    Every lookup still returns its real answer, so a check takes the same path
    as in a normal run. An opt-out that gates a second lookup therefore still
    reaches it. ``check_stale_opt_out`` reads the record: an annotation that no
    lookup found can change no lookup's answer, so deleting it changes nothing.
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
    """True when TOKEN annotates the construct at 1-based LINENO (see
    ``annotation_window``, which owns the placement rule).

    PROBLEM CLASS — an opt-out read from raw source lines. A `#` on a raw line
    may sit inside a string a command prints, a heredoc body, a URL fragment or
    a quoted YAML value, so `echo "to opt out, write # <token>: why"` on the line
    above a finding cleared it. COMMENTS is therefore REQUIRED: there is no
    raw-line fallback for a caller to reach.

    LINES shapes the window, because that is a question about the source as
    written: which lines are blank, and which carry only a comment.

    COMMENTS maps each 1-based line to the comment text that line SAYS, as the
    language's own grammar reports it — ``_cts_comments.comment_lines`` (or
    ``shell_comments`` / ``py_comments`` for a text with no path), and
    ``yaml_marker_comments`` for a workflow. A line it leaves out says nothing.
    A ``CommentMap`` also says which code lines open a construct (OPENS).

    Under ``audit_opt_outs`` this also records each window line that held it.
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


# A reason that states nothing. Normalized (lowercased, non-alphanumerics folded
# to single spaces) before lookup, so "N/A", "n/a.", and "-- none --" all land
# here. An opt-out marker exists to record WHY the default obligation does not
# apply; a placeholder records only that someone wanted the check to stop.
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


# A template SLOT copied out of a message: `<reason>`, `<why>`, `<what actually
# happens>`. Every error in this pack prints its opt-out with such a slot, so an
# author who pastes the message verbatim — or a script that echoes it — writes a
# marker that names no reason at all. Trailing non-word characters are allowed,
# because the slot is usually followed by a comment closer or a quote.
_TEMPLATE_SLOT = re.compile(r"\s*<[^<>]*>[\W_]*")


def is_placeholder_reason(reason: str) -> bool:
    """True when REASON is a negative placeholder or a template slot rather
    than a stated reason."""
    if _TEMPLATE_SLOT.fullmatch(reason):
        return True
    normalized = re.sub(r"[^a-z0-9]+", " ", reason.lower()).strip()
    return normalized in MARKER_PLACEHOLDERS


def parse_optout_marker(lines: list[str], token: str) -> tuple[str | None, str | None]:
    """Read a `# TOKEN: false  # <reason>` opt-out from LINES.

    Returns `(reason, error)`: `(None, None)` when no marker is present,
    `(None, message)` when one is present but does not state a reason (or names
    an unrecognized value), and `(reason, None)` when it is well formed. The
    reason's `#` introducer is optional — the substance, not the punctuation, is
    what this enforces.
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
