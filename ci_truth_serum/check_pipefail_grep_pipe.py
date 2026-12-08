#!/usr/bin/env python3
"""Ban a TESTED pipeline that ends in a reader which answers before its input ends.

``grep -q``, ``head -5`` and ``sed 1q`` exit early. A writer with more than the
64 KiB pipe buffer then dies of ``SIGPIPE``, and ``pipefail`` turns a real MATCH
into exit 141. The check flags a pipeline when all of these hold:

* pipefail is in effect there;
* an ``if``, ``&&``, ``||`` or ``!`` reads its status, with no ``|| true``;
* the LAST stage is a reader in ``_EARLY_EXIT_READERS``;
* the stage before it is not ``echo``/``printf``/``:`` with literal arguments.

Fix it with ``reader <<<"$payload"``, or read ``${PIPESTATUS[1]}``. Opt out with
``# pipefail-grep-ok: <reason>`` when the payload is well below the buffer. A
heredoc body that starts with a shell shebang is scanned as a script.
"""

import re
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    code_children,
    command_words,
    in_condition,
    iter_nodes,
    node_text,
    parse,
    status_carrier,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

# A sourced bash library with no shebang inherits pipefail from its strict-mode callers.
_SHELLCHECK_BASH = re.compile(r"#\s*shellcheck\s+shell=bash\b")

# A heredoc body is a shell script when its FIRST line is a shell shebang.
_SHELL_SHEBANG = re.compile(r"^#!.*\b(?:ba)?sh\b")

# Builtins that write once, when every argument is a literal.
_BOUNDED_PRODUCERS = frozenset({"echo", "printf", ":"})

# Node types whose value the shell computes at run time.
_EXPANDING_TYPES = (
    "simple_expansion",
    "expansion",
    "command_substitution",
    "process_substitution",
    "arithmetic_expansion",
)

_ALLOW = "pipefail-grep-ok"

_PIPE_TOKENS = frozenset({"|", "|&"})

# The `||` right-hand sides that DISCARD the left side's status.
_STATUS_DISCARD_WORDS = frozenset({"true", ":"})

# The grep options that answer early. `-L` and `-c` read everything, so case matters.
_GREP_COMMANDS = frozenset({"grep", "egrep", "fgrep", "ggrep", "rg"})
_GREP_EARLY_LETTERS = frozenset("qlm")
_GREP_EARLY_LONG = frozenset(
    {"--quiet", "--silent", "--max-count", "--files-with-matches"}
)

# `head`'s count options. A NEGATIVE count (`head -n -5`) reads to end of input.
_HEAD_COUNT_OPTS = frozenset({"-n", "-c", "--lines", "--bytes"})

# One sed address: a line number, `$`, or a `/…/` regex.
_SED_ADDRESS = r"(?:[0-9$]+|/(?:\\.|[^/])*/)"

# A `q`/`Q` where a sed COMMAND goes, behind an optional address (`1q`, `$!q`).
# sed is not shell, and no tree-sitter-sed exists, so a regex reads the script.
_SED_QUIT = re.compile(
    rf"""(?:^|[;{{}}\n])\s*                            # script start, or after a separator
        (?:{_SED_ADDRESS}(?:,{_SED_ADDRESS})?!?\s*)?  # optional address, range or negation
        [qQ](?:\s*[0-9]+)?\s*                         # the quit command, optional exit code
        (?:[;}}\n]|$)""",
    re.VERBOSE,
)


def _enables_pipefail(node) -> bool:
    """True when NODE is a `set` command that turns pipefail ON.

    It needs a short-flag cluster that ends in `o` (`-euo`), then `pipefail`."""
    if _command_name(node) != "set":
        return False
    words = [unquote(w) for w in command_words(node)[1:]]
    return any(
        word.startswith("-")
        and not word.startswith("--")
        and word.endswith("o")
        and words[index + 1] == "pipefail"
        for index, word in enumerate(words[:-1])
    )


def _command_name(node) -> str | None:
    """The basename of NODE's command word, or None when NODE is not a simple
    command or its name holds a `$`."""
    while node.type == "negated_command" and node.children:
        node = node.children[-1]
    if node.type != "command":
        return None
    for child in node.children:
        if child.type == "command_name":
            raw = node_text(child)
            return None if "$" in raw else unquote(raw).rsplit("/", 1)[-1]
    return None


def _argument_words(node) -> list[str]:
    """NODE's argument text, one entry per argument, after quote removal."""
    while node.type == "negated_command" and node.children:
        node = node.children[-1]
    return [
        unquote(node_text(child))
        for child in node.children
        if child.type in ARGUMENT_TYPES
    ]


def _short_cluster_letters(word: str) -> str:
    """The option letters of a short flag cluster (`-qiF` -> `qiF`), or `""`."""
    if not word.startswith("-") or word.startswith("--") or len(word) < 2:
        return ""
    return "" if word[1].isdigit() else word[1:]


def _grep_exits_early(words: list[str]) -> bool:
    """True when this grep invocation answers before end of input."""
    for word in words:
        if word == "--":
            return False
        if word.split("=", 1)[0] in _GREP_EARLY_LONG:
            return True
        if _GREP_EARLY_LETTERS & set(_short_cluster_letters(word)):
            return True
    return False


def _head_exits_early(words: list[str]) -> bool:
    """True unless this head invocation carries a NEGATIVE count."""
    for index, word in enumerate(words):
        if word in _HEAD_COUNT_OPTS:
            value = words[index + 1] if index + 1 < len(words) else ""
        elif word.split("=", 1)[0] in _HEAD_COUNT_OPTS and "=" in word:
            value = word.split("=", 1)[1]
        else:
            continue
        if value.startswith("-"):
            return False
    return True


def _sed_exits_early(words: list[str]) -> bool:
    """True when this sed invocation's script carries a `q`/`Q` quit command."""
    return any(_SED_QUIT.search(word) for word in words)


_EARLY_EXIT_READERS: dict[str, Callable[[list[str]], bool]] = {
    **dict.fromkeys(_GREP_COMMANDS, _grep_exits_early),
    "head": _head_exits_early,
    "sed": _sed_exits_early,
}


def _exits_before_draining(node) -> bool:
    """True when NODE runs a program that can answer before its input ends."""
    check = _EARLY_EXIT_READERS.get(_command_name(node) or "")
    return check is not None and check(_argument_words(node))


def _is_literal(node) -> bool:
    """True when NODE's text is fixed at parse time — no expansion, no substitution."""
    return not any(True for _ in iter_nodes(node, *_EXPANDING_TYPES))


def _producer_is_bounded(node) -> bool:
    """True when the stage feeding the reader writes a single bounded chunk."""
    while node.type == "negated_command" and node.children:
        node = node.children[-1]
    if _command_name(node) not in _BOUNDED_PRODUCERS:
        return False
    return all(
        _is_literal(child) for child in node.children if child.type in ARGUMENT_TYPES
    )


def _status_discarded(node) -> bool:
    """True when NODE is the left operand of a `|| true` / `|| :`."""
    parent = node.parent
    if parent is None or parent.type != "list":
        return False
    children = code_children(parent)
    index = next(i for i, child in enumerate(children) if child.id == node.id)
    if index + 2 >= len(children) or children[index + 1].type != "||":
        return False
    return _command_name(children[index + 2]) in _STATUS_DISCARD_WORDS


def _status_read(pipeline, negated: bool) -> bool:
    """True when PIPELINE's exit status changes what runs next.

    A status that only reaches `set -e` does not count, because whether `-e` is in
    force there is a run-time fact.
    """
    carrier = status_carrier(pipeline)
    if _status_discarded(carrier):
        return False
    parent = carrier.parent
    return (
        negated
        or in_condition(carrier)
        or (parent is not None and parent.type in ("list", "negated_command"))
    )


def _pipefail_start(text: str, root) -> int | None:
    """The byte offset from which pipefail is in effect, or None when it never is.

    A sourced bash library starts at byte 0."""
    physical = source_lines(text)
    no_shebang = not (physical and physical[0].startswith("#!"))
    if no_shebang and any(_SHELLCHECK_BASH.search(raw) for raw in physical[:5]):
        return 0
    starts = [
        node.start_byte
        for node in iter_nodes(root, "command")
        if _enables_pipefail(node)
    ]
    return min(starts) if starts else None


def _in_function(node) -> bool:
    """True when NODE sits inside a function body."""
    current = node.parent
    while current is not None:
        if current.type == "function_definition":
            return True
        current = current.parent
    return False


def _scan(text: str, root) -> list[int]:
    """1-based violating lines in ONE shell source, ignoring any heredoc scripts."""
    start = _pipefail_start(text, root)
    if start is None:
        return []
    physical = source_lines(text)
    said = shell_comments(text)
    hits: set[int] = set()
    for pipeline in iter_nodes(root, "pipeline"):
        # A function body runs at call time, after a later `set -o pipefail`.
        if pipeline.start_byte < start and not _in_function(pipeline):
            continue
        stages = [c for c in pipeline.children if c.type not in _PIPE_TOKENS]
        if len(stages) < 2:
            continue
        negated = stages[0].type == "negated_command"
        if not _status_read(pipeline, negated):
            continue
        # Only the LAST stage decides the pipeline's answer.
        reader = stages[-1]
        if not _exits_before_draining(reader) or _producer_is_bounded(stages[-2]):
            continue
        if annotated_near(
            physical,
            pipeline.start_point[0] + 1,
            _ALLOW,
            span_end=pipeline.end_point[0] + 1,
            comments=said,
        ):
            continue
        hits.add(reader.start_point[0] + 1)
    return sorted(hits)


def heredoc_scripts(root) -> list[tuple[int, str]]:
    """Every heredoc body under ROOT that is itself a shell script, as
    `(1-based line of the body's first line, body source)`."""
    found = []
    for body in iter_nodes(root, "heredoc_body"):
        source = node_text(body)
        first = source.splitlines()[:1]
        if first and _SHELL_SHEBANG.match(first[0]):
            found.append((body.start_point[0] + 1, source))
    return found


def violations(text: str) -> list[int]:
    """1-based line numbers of TEXT's tested pipelines that end in an early-exit reader
    under pipefail, without a ``# pipefail-grep-ok:`` annotation.

    A heredoc script is scanned as its own file, and its hits use the enclosing
    file's line numbers."""
    root = parse(text)
    hits = _scan(text, root)
    for body_line, source in heredoc_scripts(root):
        hits += [body_line + inner - 1 for inner in _scan(source, parse(source))]
    return sorted(set(hits))


def main(argv: list[str]) -> int:
    return run_line_checks(
        argv,
        violations,
        "tested pipeline ending in a reader that stops early under `set -o pipefail`: "
        "the reader's early exit SIGPIPEs the still-writing producer, and pipefail "
        "surfaces exit 141 so a MATCH reads as NO-MATCH. Feed the reader a here-string "
        '(`reader PAT <<<"$out"`) so there is no writer to signal, read '
        "`${PIPESTATUS[N]}` for the reader's own status, or annotate "
        "`# pipefail-grep-ok: <reason>` when the input has a size bound below the "
        "64 KiB pipe buffer.",
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
