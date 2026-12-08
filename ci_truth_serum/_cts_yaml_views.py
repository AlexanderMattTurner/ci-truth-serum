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
    """The comment view of each `KEY:` line and of that key's direct-child lines.

    The scope keeps a marker in an unrelated part of the file from counting.
    Indentation picks the lines, and `yaml_comment_view` gives their comments,
    so `name: "# <token>"` marks nothing. Column offsets stay.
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


# The shells that the bash grammar reads correctly.
READABLE_SHELLS = ("bash", "sh")


def strip_yaml_comments(text: str) -> str:
    """TEXT with every YAML `#` comment blanked to spaces, offsets kept.

    A pattern that a comment only mentions is not content. PyYAML's scanner
    finds the scalars, so a `#` in `title: "#general"` or a `run: |` body stays.
    A text that PyYAML cannot tokenize comes back unchanged, so no finding hides.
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
    """True when the opt-out TOKEN stands alone in a real YAML comment of TEXT.

    A `group: "<token>"` value does not count. ``annotation_re`` matches the
    whole token, so a longer slug that contains it does not count either. These
    tokens carry no reason, so ``require_reason=False``.
    """
    marker = annotation_re(token, require_reason=False)
    return any(marker.search(line) for line in yaml_comment_view(text))


def yaml_comment_view(text: str) -> list[str]:
    """TEXT's lines with all but the real YAML comments blanked, offsets kept.

    Every annotation reader on a workflow searches this view, so a value such as
    `name: "# x-ok: y"` turns no check off. It errs closed: unscannable text
    gives a blank view. It splits like ``str.splitlines``; a caller that splits
    on `\\n` takes ``yaml_comment_text`` instead.
    """
    return yaml_comment_text(text).splitlines()


def yaml_comment_text(text: str) -> str:
    """``yaml_comment_view`` as one string, the same length as TEXT."""
    blanked = strip_yaml_comments(text)
    view = [
        original if original != stripped or original in _LINE_BOUNDARY else " "
        for original, stripped in zip(text, blanked)
    ]
    for start, end in _block_header_comments(text):
        view[start:end] = text[start:end]
    return "".join(view)


def _block_header_comments(text: str) -> list[tuple[int, int]]:
    """(start, end) of each real comment on a block scalar's header line.

    The token span starts at `|` or `>`, so it covers `description: | # why`.
    The grammar allows only indicators and blanks before it, so the first `#`
    on that line opens the comment.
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


# Sets, not the string "|>": a plain style is "", and `"" in "|>"` is True.
_BLOCK_STYLES = frozenset("|>")
_QUOTE_STYLES = frozenset("'\"")


def yaml_block_scalar_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) of every block scalar in TEXT. Style does not mark a script."""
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

    The views err closed, which suits a suppression. A caller that reads
    comments to FIND something asks this first, as a blank view reads as clean.
    """
    try:
        for _ in scan(text):
            pass
    except yaml.YAMLError:
        return False
    return True


# The key whose value GitHub hands to a shell.
_SCRIPT_KEY = "run"


class RunScalar(NamedTuple):
    """One `run:` value: where it sits, how it is written, and what runs it."""

    start: int
    end: int
    style: str | None
    # The 1-based line of the step.
    line: int
    # The decoded script, which GitHub runs.
    value: str
    # The `shell:` that applies, else `bash`.
    shell: str

    @property
    def is_bash(self) -> bool:
        """True when the script is bash, so the bash grammar reads it correctly.

        A `${{ }}` shell hides its language, so it is not bash.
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
    """Every executed `run:` value in TEXT, in source order, with its shell.

    PROBLEM CLASS — which scripts go to bash?
    The key marks a script, not the style. The shell is the step's, then the
    nearest `defaults.run.shell`. An aliased step appears once per job. TEXT is
    a file, job block, job, step list or step. Bad YAML raises.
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
    """The `run:` values in TEXT that GitHub hands to bash. Bad YAML raises."""
    return [scalar for scalar in yaml_run_scalars(text) if scalar.is_bash]


def yaml_run_script(text: str, scalar: RunScalar) -> str:
    """SCALAR's span with its block header or quotes blanked, offsets kept.

    With the quotes left in, bash reads `run: 'git diff  # why'` as one string.
    """
    body = text[scalar.start : scalar.end]
    if scalar.style in _BLOCK_STYLES:
        header = body.split("\n", 1)[0]
        return " " * len(header) + body[len(header) :]
    if scalar.style in _QUOTE_STYLES:
        return " " + body[1:-1] + " " if len(body) >= 2 else " " * len(body)
    return body


def yaml_script_view(text: str) -> list[str]:
    """TEXT's lines, blank except where a workflow may carry an opt-out marker."""
    return _yaml_script_text(text).splitlines()


def _yaml_script_text(text: str, scripts: "list[RunScalar] | None" = None) -> str:
    """The real YAML comments plus the shell comments of the bash SCRIPTS.

    A `run:` value gives only its comments, so `echo "# x-ok: y"` marks nothing.
    Unreadable YAML gives no script comments, so a marker is lost, never added.
    The check sets a marker's scope by the slice of text it passes in.
    """
    # Lazy: most checks that load this module read no script.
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
        # An escape or a folded line makes the source and decoded comments
        # differ, with no exact map back, so that script gives nothing.
        decoded = [scalar.value[a:b].strip() for a, b in comment_spans(scalar.value)]
        if [script[a:b].strip() for a, b in spans] != decoded:
            continue
        for start, end in spans:
            out[scalar.start + start : scalar.start + end] = script[start:end]
    return "".join(out)


def yaml_marker_comments(
    text: str, scripts: "list[RunScalar] | None" = None
) -> CommentMap:
    """``yaml_script_view`` as the 1-based CommentMap that ``annotated_near`` reads.

    SCRIPTS defaults to the bash steps. A check that flags other scripts passes
    them, so each step it can flag can carry its opt-out.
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
    """``yaml_opening_lines`` of TEXT, plus the bash ``opening_lines`` of SCRIPTS."""
    # Lazy: most checks that load this module read no script.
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


# The YAML tokens that hold no source text, so none ends a line.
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

    A block node's end mark often sits at the start of the next line.
    """
    index = end - 1
    while index >= 0 and text[index] in " \t\r\n":
        index -= 1
    return text.count("\n", 0, max(index, 0)) + 1


def yaml_opening_lines(text: str) -> frozenset[int]:
    """The 1-based lines of TEXT whose last token opens a multi-line construct.

    The construct is the smallest node or key-value pair that holds the token.
    A `,` or an alias (`*x`) opens nothing. Unreadable text opens nothing.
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
    # One sweep in source order. ACTIVE holds the spans open at the token; they
    # nest, so ACTIVE is as deep as the tree.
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
    """The lower-case basename of the program SHELL starts, or None for `${{ }}`.

    A Windows `cmd` path uses backslashes, so they count as separators.
    """
    words = shell.strip().split()
    if not words or _SHELL_EXPRESSION.search(words[0]):
        return None
    name = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe")
