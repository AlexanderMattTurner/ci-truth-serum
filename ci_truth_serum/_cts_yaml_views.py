"""Read the comments and `run:` scripts of a YAML file by line and column, and each script's shell."""

import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import _LINE_BOUNDARY, CommentMap, annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    compose,
    scan,
)


def key_block_lines(text: str, key: str) -> list[str]:
    """The COMMENTS a per-key marker may live in: those on every `KEY:` line at
    any indent, plus those on that key's DIRECT-child lines (the block's
    shallowest child indent, where both a `- item` and a standalone comment
    beside it sit).

    Scoping a marker this way is what stops the token from being read out of an
    unrelated part of the file — the same rule `_classification_text` applies to
    `# required-check:` on a job.

    Two questions, and each gets the tool that answers it. Indentation decides
    WHICH lines are eligible, and a line scanner reads indentation exactly. What
    those lines SAY is read from `yaml_comment_view`, so a `#` inside a quoted
    value is content: `name: "# <token>"` on an eligible line marks nothing. The
    returned strings keep their column offsets, so a matcher anchored on the end
    of a line still reads the end of that line.
    """
    lines = text.splitlines()
    comments = yaml_comment_view(text)
    key_re = re.compile(rf"^(?P<indent>[ \t]*)(?P<k>{re.escape(key)})\s*:")
    eligible: list[str] = []
    for index, line in enumerate(lines):
        match = key_re.match(line)
        if not match:
            continue
        indent = len(match.group("indent"))
        block: list[tuple[int, str]] = []
        for offset, follow in enumerate(lines[index + 1 :], start=index + 1):
            if not follow.strip():
                continue
            if len(follow) - len(follow.lstrip()) <= indent:
                break
            block.append((offset, follow))
        child_indent = min(
            (len(b) - len(b.lstrip()) for _, b in block), default=None
        )  # the block's shallowest line — its direct children
        eligible.append(comments[index])
        eligible += [
            comments[i] for i, b in block if len(b) - len(b.lstrip()) == child_indent
        ]
    return eligible


# The shells `script_ends_in_failure` can read. The bash grammar covers both;
# any other value names a language this check would misparse as bash.
READABLE_SHELLS = ("bash", "sh")


def strip_yaml_comments(text: str) -> str:
    """TEXT with every YAML `#` comment blanked to spaces, line and column
    offsets preserved so a caller can still report `line=` annotations.

    A lint that hunts for a pattern in workflow *content* must not see the
    pattern when it is only being TALKED ABOUT in a comment: a step comment
    reading ``# not a `secrets.A || secrets.B` expression`` made the secret-name
    round-trip demand that A and B be added to the allowlist, and the natural
    way to silence that is to pad the allowlist with names no workflow uses —
    eroding the very guard that catches a misspelled secret.

    Comment detection is delegated to PyYAML's own scanner rather than a
    hand-rolled `split("#")`, because the naive cut is a FALSE NEGATIVE
    machine: a `#` inside a quoted scalar (`title: "#general"`) or inside a
    block scalar (a shell comment under `run: |`) is content, and cutting there
    would stop checking a real `secrets.TYPO` later on the same line. Every
    span PyYAML reports as a scalar token is protected; a `#` outside one, at
    line start or after whitespace, opens a comment that runs to end of line —
    which is exactly YAML's own rule, so what this keeps is exactly what GitHub
    parses.

    A file PyYAML cannot even tokenize is returned unchanged: nothing is known
    about where its scalars end, and blanking on a guess could hide a real
    finding.
    """
    try:
        spans = [
            (token.start_mark.index, token.end_mark.index)
            for token in scan(text)
            if isinstance(token, yaml.tokens.ScalarToken)
        ]
    except yaml.YAMLError:
        return text

    protected = bytearray(len(text))
    for start, end in spans:
        protected[start:end] = b"\x01" * (end - start)

    out: list[str] = []
    in_comment = False
    for index, char in enumerate(text):
        if char == "\n":
            in_comment = False
        elif in_comment:
            char = " "
        elif (
            char == "#"
            and not protected[index]
            and (index == 0 or text[index - 1] in " \t\n")
        ):
            in_comment = True
            char = " "
        out.append(char)
    return "".join(out)


def opted_out(text: str, token: str) -> bool:
    """True only when the opt-out TOKEN appears inside an actual comment on some
    line of TEXT, not anywhere in the byte stream — a `group: "<token>"` string
    value must not silently disable a lint (that would be a fail-open). Shared by
    the concurrency lints, each of which passes its own token.

    Delegates to ``annotation_re`` rather than testing containment: a bare
    substring is open at BOTH ends, so `# no-<token>-here` — or a neighbouring
    lint's longer slug that happens to contain this one — would suppress. These
    tokens carry no reason by contract, hence ``require_reason=False``; the
    stand-alone-token guarantee is the same one every other annotation gets.

    TEXT is a workflow, and the scan reads ``yaml_comment_view`` rather than
    the raw lines. ``annotation_re`` anchors on a `#`, and a `#` inside a quoted
    scalar is content: `name: "# <token>"` opted every caller out until this
    read the comments instead of the bytes. Every caller passes whole-workflow
    text, so the YAML view is right for all of them.
    """
    marker = annotation_re(token, require_reason=False)
    return any(marker.search(line) for line in yaml_comment_view(text))


def yaml_comment_view(text: str) -> list[str]:
    """TEXT's lines with everything that is not a YAML COMMENT blanked out.

    An opt-out is a comment by contract, and a raw line scan cannot hold that
    line: `name: "# some-check-ok: example"` is a string VALUE, and honouring it
    would let any step turn a check off by naming it. The comment spans come from
    PyYAML's own scanner (`strip_yaml_comments`), so what counts as a comment
    here is what GitHub parses as one. Line boundaries and column offsets
    survive, so a caller's line numbers still index this view, and a matcher
    anchored on the end of a line still reads the end of that line.

    This is the text EVERY annotation reader on a workflow must search. The
    pack's marker matchers — `annotation_re`, and the per-check
    `# <token>: <reason>` readers — are comment-scoped by TEXT alone: they
    anchor on a `#`. Reading this view first removes that fail-open as a class,
    rather than one instance of it.

    Errs CLOSED. A text PyYAML cannot tokenize comes back from the strip
    unchanged, so every character matches and the view is blank: a suppression
    is lost, and the finding is reported.

    Takes a whole file or one indented block. PyYAML's scanner reads a
    fragment, and a `#` inside a `run: |` body stays content either way.

    Splits on every line boundary Python knows, like ``str.splitlines``. A
    caller that numbers its own lines with ``text.split("\\n")`` must take
    ``yaml_comment_text`` instead and split it the same way, or a `\\v` in the
    file slides every later line number apart between the two lists.
    """
    return yaml_comment_text(text).splitlines()


def yaml_comment_text(text: str) -> str:
    """``yaml_comment_view``'s result before it is split into lines.

    One string, the same length as TEXT, with every line boundary kept where it
    was. A caller splits it the way it splits TEXT, so the two lists index
    alike. See ``yaml_comment_view`` for what the view is and why.
    """
    blanked = strip_yaml_comments(text)
    view = [
        original if original != stripped or original in _LINE_BOUNDARY else " "
        for original, stripped in zip(text, blanked)
    ]
    for start, end in _block_header_comments(text):
        view[start:end] = text[start:end]
    return "".join(view)


def _block_header_comments(text: str) -> list[tuple[int, int]]:
    """(start, end) offsets of every real comment on a BLOCK SCALAR's header.

    PyYAML's scalar token opens at the `|` or `>` indicator, so its span
    swallows a comment written after it — `description: | # <token>: why`. That
    comment is a real YAML comment, but ``strip_yaml_comments`` protects the
    whole token, so the inversion above blanks it. Re-expose it.

    Exact, because the grammar allows only the indicator, then chomping and
    indentation indicators, then blanks, then a comment to end of line. So the
    first `#` on the header line opens a comment and nothing else can.
    """
    found: list[tuple[int, int]] = []
    for start, end in yaml_block_scalar_spans(text):
        header_end = text.find("\n", start, end)
        if header_end < 0:
            continue
        hash_at = text.find("#", start, header_end)
        if hash_at >= 0:
            found.append((hash_at, header_end))
    return found


# PyYAML's `ScalarToken.style` for each way of writing a scalar. Membership is
# tested against a SET, never against the string "|>": a plain scalar's style is
# the empty string, and `"" in "|>"` is True, so the substring test counts every
# plain value as a block one.
_BLOCK_STYLES = frozenset("|>")
_QUOTE_STYLES = frozenset("'\"")


def yaml_block_scalar_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) character offsets of every BLOCK scalar in TEXT.

    Only ``_block_header_comments`` wants these: a block scalar is the one
    style whose token span reaches back over a real comment. Which scalar holds
    a SCRIPT is a different question, and the key answers that one — see
    ``yaml_run_scalars``.
    """
    try:
        return [
            (token.start_mark.index, token.end_mark.index)
            for token in scan(text)
            if isinstance(token, yaml.tokens.ScalarToken)
            and token.style in _BLOCK_STYLES
        ]
    except yaml.YAMLError:
        return []


def yaml_scannable(text: str) -> bool:
    """True when PyYAML's scanner reaches the end of TEXT.

    Every view above errs CLOSED on a text it cannot scan, and that is right for
    a SUPPRESSION: a lost marker leaves the finding standing. A caller that reads
    comments to FIND something needs the opposite answer, because an all-blank
    view reports a clean file. Ask this first and pick the safe direction for
    what you are reading — ``_cts_comments.yaml_comments`` does.
    """
    try:
        for _ in scan(text):
            pass
    except yaml.YAMLError:
        return False
    return True


# The key whose value GitHub hands to a shell. A `#` inside that value opens the
# script's own comment; a `#` in any other value is content the author wrote.
_SCRIPT_KEY = "run"


class RunScalar(NamedTuple):
    """One `run:` value: where it sits, how it is written, and what runs it."""

    start: int
    end: int
    style: str | None
    # The 1-based line of the mapping that holds the `run:` key — the step.
    line: int
    # The script as YAML decodes it, which is what GitHub writes to disk.
    value: str
    # The `shell:` that applies, at whichever scope sets it, or GitHub's
    # runner default `bash` when none does.
    shell: str

    @property
    def is_bash(self) -> bool:
        """True when the bash grammar reads this script as its own language.

        A `pwsh`, `python` or `cmd` step is another language, and a `${{ }}`
        shell hides which one, so neither is bash. A check that reads such a
        script as bash invents findings, and one that reads a `#` in it as a
        marker suppresses them.
        """
        return shell_program(self.shell) in READABLE_SHELLS


def _scalar_value(node: object) -> str | None:
    return node.value if isinstance(node, yaml.ScalarNode) else None


def _mapping_get(node: yaml.MappingNode, key: str) -> object:
    return next((v for k, v in node.value if _scalar_value(k) == key), None)


def _defaults_shell(node: yaml.MappingNode) -> str | None:
    """The `defaults.run.shell` NODE sets, or None."""
    defaults = _mapping_get(node, "defaults")
    run = (
        _mapping_get(defaults, "run")
        if isinstance(defaults, yaml.MappingNode)
        else None
    )
    return (
        _scalar_value(_mapping_get(run, "shell"))
        if isinstance(run, yaml.MappingNode)
        else None
    )


def yaml_run_scalars(text: str) -> list[RunScalar]:
    """Every `run:` VALUE in TEXT, in the order it is written.

    PROBLEM CLASS — two answers to "which scripts does this workflow hand to
    bash". Each shell check that read workflows held its own walk over
    `jobs.*.steps`, swallowed a YAML error into "no scripts", and read every
    `run:` as bash whatever `shell:` said. This is the one walk.

    The question is which scalar GitHub hands to a shell, and the KEY answers
    it. Scalar STYLE does not: `run: 'git diff  # <token>: why'` is a script
    written as a quoted scalar, and `description: |` is prose written as a
    block scalar. A `defaults.run:` holds a MAPPING, so it has no scalar value
    and needs no special case. The shell resolves as GitHub resolves it: the
    step's own `shell:`, then the nearest enclosing `defaults.run.shell`.

    A span covers the whole value TOKEN, so it holds the YAML that writes the
    scalar as well as the script: a block scalar opens at the `|` or `>`
    indicator, and a quoted scalar carries its quotes. ``yaml_run_script``
    hands a caller the same span with that YAML blanked out.

    Only the places GitHub executes are read: `jobs.<id>.steps[*].run` in a
    workflow and `runs.steps[*].run` in a composite action. A `run` key
    anywhere else (an `env:` entry, a `with:` input) is data. A step reached
    through a YAML alias is judged once per job that holds it, with that job's
    shell, so the same node can appear twice under two shells.

    Takes a whole file or one indented fragment of one: a job block (a mapping
    of job id to job), one job body, a list of steps, or a single step. Raises
    ``yaml.YAMLError`` on a text PyYAML cannot compose; each caller picks the
    safe direction for what it reads.
    """
    found: list[RunScalar] = []

    def steps(job: object, shell: str) -> None:
        if not isinstance(job, yaml.MappingNode):
            return
        shell = _defaults_shell(job) or shell
        listed = _mapping_get(job, "steps")
        for step in listed.value if isinstance(listed, yaml.SequenceNode) else ():
            one_step(step, shell)

    def one_step(step: object, shell: str) -> None:
        run = (
            _mapping_get(step, _SCRIPT_KEY)
            if isinstance(step, yaml.MappingNode)
            else None
        )
        if isinstance(run, yaml.ScalarNode):
            found.append(
                RunScalar(
                    run.start_mark.index,
                    run.end_mark.index,
                    run.style,
                    step.start_mark.line + 1,
                    run.value,
                    _scalar_value(_mapping_get(step, "shell")) or shell,
                )
            )

    def jobs(mapping: object, shell: str) -> None:
        for _key, job in mapping.value if isinstance(mapping, yaml.MappingNode) else ():
            steps(job, shell)

    root = compose(text)
    if isinstance(root, yaml.SequenceNode):  # a fragment: a list of steps
        for step in root.value:
            one_step(step, "bash")
    elif isinstance(root, yaml.MappingNode):
        shell = _defaults_shell(root) or "bash"
        if _mapping_get(root, "jobs") is not None:  # a workflow
            jobs(_mapping_get(root, "jobs"), shell)
        elif _mapping_get(root, "runs") is not None:  # a composite action
            steps(_mapping_get(root, "runs"), shell)
        elif _mapping_get(root, "steps") is not None:  # a fragment: one job body
            steps(root, "bash")
        elif _mapping_get(root, _SCRIPT_KEY) is not None:  # a fragment: one step
            one_step(root, shell)
        else:  # a fragment: a job block, job id to job
            jobs(root, shell)
    return sorted(found, key=lambda scalar: (scalar.start, scalar.shell))


def bash_run_scripts(text: str) -> list[RunScalar]:
    """The `run:` values in TEXT that GitHub hands to bash (``RunScalar.is_bash``).

    Raises ``yaml.YAMLError`` like ``yaml_run_scalars``. A shell check over a
    workflow reports that as a refusal: a file it could not read is not clean.
    """
    return [scalar for scalar in yaml_run_scalars(text) if scalar.is_bash]


def yaml_run_script(text: str, scalar: RunScalar) -> str:
    """SCALAR's span with the YAML that writes it blanked, so bash may parse it.

    Every byte keeps its offset, so a line number counted in the result is the
    line number in TEXT. Two kinds of byte are not shell and go to a space:

      * a block scalar's header — the `|` or `>` and the chomping and
        indentation indicators after it, up to the first newline;
      * a quoted scalar's opening and closing quote.

    Leave them in and the bash grammar reads the whole script as ONE STRING, so
    `run: 'git diff  # why'` reports no comment at all. That is the same
    fail-closed the block-style proxy used to cause, one layer down.
    """
    body = text[scalar.start : scalar.end]
    if scalar.style in _BLOCK_STYLES:
        header = body.split("\n", 1)[0]
        return " " * len(header) + body[len(header) :]
    if scalar.style in _QUOTE_STYLES:
        return " " + body[1:-1] + " " if len(body) >= 2 else " " * len(body)
    return body


def yaml_script_view(text: str) -> list[str]:
    """TEXT's lines holding every place a workflow may carry an opt-out marker.

    See ``_yaml_script_text``, which builds the view before it is split.
    """
    return _yaml_script_text(text).splitlines()


def _yaml_script_text(text: str, scripts: "list[RunScalar] | None" = None) -> str:
    """``yaml_script_view``'s result before it is split into lines.

    Two places, because a workflow holds two languages:

      * a real YAML comment, which ``yaml_comment_view`` finds. A `#` inside any
        other value is content the workflow's author writes, so it is blanked;
      * a real SHELL comment inside a `run:` value that GitHub hands to bash.
        The bash grammar decides where each comment starts and ends, so an
        author writes the marker beside the line it is about.

    Only the comment bytes come back from a `run:` value, never its code. A
    script prints and greps marker text all day — `echo "annotate with #
    <token>: <reason>"` — and that string is a value a command handles. Reading
    it as a marker let the advice a step prints switch the check off. A step
    whose `shell:` is not bash gives back nothing: the bash grammar cannot say
    where its comments are.

    Column offsets and line numbers survive, like ``yaml_comment_view``'s. Errs
    CLOSED like it too: a text PyYAML cannot compose keeps its YAML comments
    and loses every script comment, and so does a script whose source text and
    decoded value hold different comments. A suppression is lost, never
    invented.

    This view says which SURFACES may carry a marker. It says nothing about
    which findings that marker clears — that scope is each check's own contract,
    and the check enforces it by the slice of text it passes in. Do not reach
    for the comment view to narrow a scope: a real YAML comment at the top of a
    file is exactly as wide as a script comment in it.
    """
    # Imported here for the reason `unparseable_shell_reason` gives: most
    # checks that load this module never read a workflow script.
    from _cts_bash_ast import comment_spans  # pylint: disable=import-outside-toplevel

    out = list(yaml_comment_text(text))
    if scripts is None:
        try:
            scripts = bash_run_scripts(text)
        except yaml.YAMLError:
            scripts = []
    for scalar in scripts:
        script = yaml_run_script(text, scalar)
        spans = comment_spans(script)
        # The source spans are exact only when the source text holds the same
        # comments as the value YAML decodes, which is what bash runs. An escape
        # (`"a\n# x"`) or a folded line makes the two differ, and no exact map
        # back to source exists, so that script gives back nothing: a marker is
        # lost, never invented.
        decoded = [scalar.value[a:b].strip() for a, b in comment_spans(scalar.value)]
        if [script[a:b].strip() for a, b in spans] != decoded:
            continue
        for start, end in spans:
            out[scalar.start + start : scalar.start + end] = script[start:end]
    return "".join(out)


def yaml_marker_comments(
    text: str, scripts: "list[RunScalar] | None" = None
) -> CommentMap:
    """1-based line -> the marker surface on that line of a workflow TEXT.

    ``yaml_script_view`` as the mapping ``annotated_near`` reads, numbered by
    `\\n` as a parser numbers lines. A blank line carries nothing, so it is
    left out.

    SCRIPTS names the `run:` values whose comments count, and defaults to the
    bash steps. A check that reports findings in some other set of scripts
    passes that same list, so every step it can flag is a step that can carry
    its opt-out. OPENS comes from ``yaml_opening_lines``, plus each bash
    script's own ``opening_lines`` at its offset in TEXT.
    """
    if scripts is None:
        try:
            scripts = bash_run_scripts(text)
        except yaml.YAMLError:
            scripts = []
    return CommentMap(
        (
            (n, line)
            for n, line in enumerate(_yaml_script_text(text, scripts).split("\n"), 1)
            if line.strip()
        ),
        workflow_opening_lines(text, scripts),
    )


def workflow_opening_lines(text: str, scripts: "list[RunScalar]") -> frozenset[int]:
    """``yaml_opening_lines`` of TEXT, plus the bash ``opening_lines`` of each
    script in SCRIPTS at its own line offset in TEXT.

    A workflow holds two languages, and a line of a `run:` value opens a
    construct only as the bash grammar reads it.
    """
    # Imported here for the reason `unparseable_shell_reason` gives: most
    # checks that load this module never read a workflow script.
    from _cts_bash_ast import (  # pylint: disable=import-outside-toplevel
        opening_lines,
        parse,
    )

    opens = set(yaml_opening_lines(text))
    for scalar in scripts:
        offset = text.count("\n", 0, scalar.start)
        opens |= {
            offset + n for n in opening_lines(parse(yaml_run_script(text, scalar)))
        }
    return frozenset(opens)


# The YAML tokens that hold no source text: the scanner emits them at the
# position of a neighbouring token, so none is ever the last token of a line.
_SYNTHETIC_YAML_TOKENS = (
    yaml.StreamStartToken,
    yaml.StreamEndToken,
    yaml.BlockMappingStartToken,
    yaml.BlockSequenceStartToken,
    yaml.BlockEndToken,
    yaml.KeyToken,
)


def _last_content_line(text: str, end: int) -> int:
    """The 1-based line of the last non-blank character before offset END.

    A block node's end mark often sits at the start of the next line, which
    no content of the node reaches.
    """
    index = end - 1
    while index >= 0 and text[index] in " \t\r\n":
        index -= 1
    return text.count("\n", 0, max(index, 0)) + 1


def yaml_opening_lines(text: str) -> frozenset[int]:
    """The 1-based lines of TEXT whose last token opens a construct that
    continues onto the next line (see ``CommentMap``).

    The construct a token belongs to is the smallest node, or key-value pair,
    whose span holds it. `key:` ends in the pair's `:`, whose value may start
    below. `- macos-latest` ends in a scalar that ends on its own line. A `,`
    in a flow collection separates siblings. An alias (`*x`) ends where it is
    written: its node's marks point at the anchor, so no span here holds it. A text PyYAML cannot read opens
    nothing, so the window stays narrow.
    """
    try:
        root = compose(text)
        tokens = [t for t in scan(text) if not isinstance(t, _SYNTHETIC_YAML_TOKENS)]
    except yaml.YAMLError:
        return frozenset()
    spans: list[tuple[int, int]] = []
    seen: set[int] = set()
    stack = [root] if root is not None else []
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        spans.append((node.start_mark.index, node.end_mark.index))
        if isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                spans.append(
                    (
                        key.start_mark.index,
                        max(key.end_mark.index, value.end_mark.index),
                    )
                )
                stack.extend((key, value))
    last: dict[int, yaml.Token] = {}
    for token in tokens:
        last[token.start_mark.line + 1] = token
    # One sweep in source order. ACTIVE holds the spans that start at or
    # before the token; a span that ended before it drops out. The spans nest,
    # so ACTIVE is as deep as the tree, never as long as the file.
    spans.sort()
    active: list[tuple[int, int]] = []
    following = iter(spans)
    upcoming = next(following, None)
    opens: set[int] = set()
    for line, token in sorted(last.items(), key=lambda item: item[1].start_mark.index):
        at = token.start_mark.index
        while upcoming is not None and upcoming[0] <= at:
            active.append(upcoming)
            upcoming = next(following, None)
        active = [span for span in active if span[1] > at]
        if isinstance(token, (yaml.FlowEntryToken, yaml.AliasToken)) or not active:
            continue
        smallest = min(active, key=lambda span: span[1] - span[0])
        if _last_content_line(text, smallest[1]) > line:
            opens.add(line)
    return frozenset(opens)


_SHELL_EXPRESSION = re.compile(r"\$\{\{")


def shell_program(shell: str) -> str | None:
    """The lower-case basename of the program SHELL starts, or None when a
    `${{ }}` expression hides it.

    Windows separators count, because a `cmd` template on a Windows runner spells
    its path with backslashes. One definition, for the reason `default_run_shell`
    above gives: three lints ask this question.
    """
    words = shell.strip().split()
    if not words or _SHELL_EXPRESSION.search(words[0]):
        return None
    name = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe")
