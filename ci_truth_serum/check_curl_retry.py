#!/usr/bin/env python3
"""Require curl's own widened retry on a file-writing ``curl`` download.

A single-shot ``curl … -o <file>`` fails the whole step on one dropped packet.
Use curl's own retry, not a caller-side wrapper.

Plain ``--retry`` covers only a timeout and the 408, 429 and 5xx replies.

A proxy that kills the CONNECT ends the transfer with exit 56, and only a
widening flag retries it. The check flags:
- a file-writing ``curl`` with no ``--retry``, or a literal ``--retry 0``;
- a file-writing ``curl`` with ``--retry`` but no ``--retry-all-errors`` or ``--retry-connrefused``.

A flag in a variable counts when its literal assignment starts before the call
and the expansion is the whole argument. A ``-o -`` or ``-o /dev/null``
destination holds no file, so it owes no retry.

Opt out with ``# curl-retry-ok`` on the command's lines or the comment block
above them. A reason is welcome but not required.
"""

import argparse
import sys
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    is_lookup,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated_near,
    run_file_cli,
    run_message_checks,
    source_lines,
)
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "curl-retry-ok"

# The two shapes this check reports, each with its own message below.
ARM_MISSING = "missing"
ARM_NARROW = "narrow"

# Destinations that cannot hold a partial download: stdout and the null device.
_NO_FILE_DESTINATIONS = frozenset({"-", "/dev/null"})

# Command words that PRINT their arguments, so a `curl` among them is prose.
_MESSAGE_COMMANDS = frozenset({"echo", "printf", "warn", "status", "die", "log", ":"})

# The flags that make curl retry a refused or aborted connection (exit 56) too.
_WIDENING_FLAGS = frozenset({"--retry-all-errors", "--retry-connrefused"})

# The `--no-` spelling that turns each widening flag back off.
_WIDENING_NEGATIONS = {f"--no-{flag[2:]}": flag for flag in _WIDENING_FLAGS}

# curl starts a separate operation, with its own flags, at each of these.
_OPERATION_SEPARATORS = frozenset({"--next", "-:"})

# The node types that make an assignment's value COMPUTED, so it credits nothing.
_COMPUTED_VALUE_TYPES = frozenset(
    {"command_substitution", "process_substitution", "arithmetic_expansion"}
)


def _is_message(name: str) -> bool:
    return name in _MESSAGE_COMMANDS


def _output_flag(word: str) -> bool:
    """True when WORD is curl's ``-o``/``--output`` flag, also at the end of a cluster (`-fsSLo`)."""
    if word == "--output":
        return True
    return (
        word.startswith("-")
        and not word.startswith("--")
        and word[1:].isalpha()
        and word.endswith("o")
    )


def _writes_a_file(words: list[str]) -> bool:
    """True when WORDS carry an ``-o``/``--output`` whose value names a file."""
    for index, word in enumerate(words):
        if word.startswith("--output="):
            if word.removeprefix("--output=") not in _NO_FILE_DESTINATIONS:
                return True
        elif _output_flag(word):
            destination = words[index + 1] if index + 1 < len(words) else ""
            if destination not in _NO_FILE_DESTINATIONS:
                return True
    return False


def _is_retry_flag(word: str) -> bool:
    """True for curl's ``--retry N`` or ``--retry=N``.

    ``--retry-delay`` and ``--retry-max-time`` retry nothing on their own."""
    return word == "--retry" or word.startswith("--retry=")


def _is_zero(count: str) -> bool:
    """True when COUNT is a literal zero. A count that the check cannot read is not zero."""
    return count.isdigit() and int(count) == 0


def _starts_a_retry(tokens: list["Token"]) -> bool:
    """True when TOKENS ask curl for at least one more attempt.

    Only a literal ``--retry 0`` at the call site asks for none.
    """
    for index, token in enumerate(tokens):
        if token.text == "--retry":
            count = tokens[index + 1] if index + 1 < len(tokens) else _EMPTY_TOKEN
            if not (count.literal and _is_zero(count.text)):
                return True
        elif token.text.startswith("--retry="):
            if not (token.literal and _is_zero(token.text.removeprefix("--retry="))):
                return True
    return False


def _widened(tokens: list["Token"]) -> bool:
    """True when TOKENS leave a widening flag ON.

    The last spelling of each boolean flag wins.
    """
    state = dict.fromkeys(_WIDENING_FLAGS, False)
    for token in tokens:
        if token.text in state:
            state[token.text] = True
        elif token.text in _WIDENING_NEGATIONS:
            state[_WIDENING_NEGATIONS[token.text]] = False
    return any(state.values())


def _literal_tokens(value: Node) -> list[str] | None:
    """The literal words under VALUE, an assignment's right-hand side, in
    source order. ``None`` says VALUE is COMPUTED, so its words are unknown.

    The check word-splits each literal piece as the shell does.
    """
    if next(iter_nodes(value, *_COMPUTED_VALUE_TYPES), None) is not None:
        return None
    tokens: list[str] = []
    for node in iter_nodes(value, "word", "number", "raw_string", "string_content"):
        tokens.extend(unquote(token) for token in node_text(node).split())
    return tokens


class Token(NamedTuple):
    """One word of a curl operation. ``literal`` is false for a word from a variable,
    so its ``0`` is not a known count."""

    text: str
    literal: bool


_EMPTY_TOKEN = Token("", literal=True)


class Carrier(NamedTuple):
    """One assignment that puts curl retry flags into a variable. ``tokens``
    holds the literal words of its value, in order."""

    start_byte: int
    name: str
    tokens: tuple[str, ...]


def _flag_carrying_assignments(root: Node) -> list[Carrier]:
    """Every assignment in ROOT whose value holds literal words, with the byte
    offset where the assignment starts.
    """
    carriers: list[Carrier] = []
    for node in iter_nodes(root, "variable_assignment"):
        name = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if name is None or value is None:
            continue
        tokens = _literal_tokens(value)
        if tokens is None:
            continue
        carriers.append(Carrier(node.start_byte, node_text(name), tuple(tokens)))
    return carriers


def _standalone_expansion_name(node: Node) -> str | None:
    """The variable name NODE expands when NODE is only that expansion, else ``None``.

    In `curl "https://example/$retry" -o f` the name sits inside a URL, so curl
    gets no flag.
    """
    if node.type == "string":
        inner = [child for child in node.children if child.type != '"']
        return _standalone_expansion_name(inner[0]) if len(inner) == 1 else None
    if node.type not in ("expansion", "simple_expansion"):
        return None
    names = [node_text(n) for n in iter_nodes(node, "variable_name")]
    return names[0] if len(names) == 1 else None


def _word_nodes(command: Node) -> list[Node]:
    """COMMAND's name node and its argument nodes, in source order."""
    return [
        child
        for child in command.children
        if child.type == "command_name" or child.type in ARGUMENT_TYPES
    ]


def _operations(nodes: list[Node]) -> list[list[Node]]:
    """NODES split at each `--next` (short spelling `-:`)."""
    parts: list[list[Node]] = [[]]
    for node in nodes:
        if unquote(node_text(node)) in _OPERATION_SEPARATORS:
            parts.append([])
        else:
            parts[-1].append(node)
    return parts


def _operation_tokens(
    nodes: list[Node], carriers: list[Carrier], before_byte: int
) -> list[Token]:
    """One operation's words, in the order curl reads them, with a variable
    that carries flags replaced by the words it carries.

    Only an assignment that starts before BEFORE_BYTE counts, and the latest one
    wins. Source order credits less than dominance analysis would, so it never
    fails open.
    """
    tokens: list[Token] = []
    for node in nodes:
        name = _standalone_expansion_name(node)
        reaching = [
            carrier
            for carrier in carriers
            if carrier.name == name and carrier.start_byte < before_byte
        ]
        if reaching:
            carried = max(reaching, key=lambda c: c.start_byte).tokens
            tokens.extend(Token(word, literal=False) for word in carried)
        else:
            tokens.append(Token(unquote(node_text(node)), literal=True))
    return tokens


def _operation_arm(
    nodes: list[Node], carriers: list[Carrier], before_byte: int
) -> str | None:
    """The shape one curl operation is in, or ``None`` when it is clean."""
    if not _writes_a_file([node_text(node) for node in nodes]):
        return None
    tokens = _operation_tokens(nodes, carriers, before_byte)
    if not _starts_a_retry(tokens):
        return ARM_MISSING
    return None if _widened(tokens) else ARM_NARROW


def _download_arm(command: Node, carriers: list[Carrier]) -> str | None:
    """The shape COMMAND is in, or ``None`` when it is clean.

    A wrapper can stand in front of curl, as in `timeout 30 curl -o f url`."""
    nodes = _word_nodes(command)
    words = [node_text(node) for node in nodes]
    if not words:
        return None
    if is_lookup(words) or _is_message(words[0]):
        return None
    if "curl" not in words:
        return None
    for operation in _operations(nodes):
        arm = _operation_arm(operation, carriers, command.start_byte)
        if arm is not None:
            return arm
    return None


def findings(text: str) -> list[tuple[int, str]]:
    """The (1-based line, arm) pairs for the unexempted file-writing ``curl`` commands in TEXT."""
    physical = source_lines(text)
    said = shell_comments(text)
    root = parse(text)
    carriers = _flag_carrying_assignments(root)
    hits: dict[int, str] = {}
    for node in iter_nodes(root, "command"):
        arm = _download_arm(node, carriers)
        if arm is None:
            continue
        start = node.start_point[0] + 1
        end = node.end_point[0] + 1
        if annotated_near(
            physical, start, OPT_OUT, require_reason=False, span_end=end, comments=said
        ):
            continue
        hits.setdefault(start, arm)
    return list(hits.items())


def violations(text: str, arm: str | None = None) -> list[int]:
    """1-based line numbers of the reported downloads in TEXT. ARM selects one
    shape; the default reports both."""
    return [line for line, found in findings(text) if arm in (None, found)]


def _remedy(arm: str) -> str:
    """The one sentence that says how to make ARM green."""
    if arm == ARM_MISSING:
        return (
            "Add `--retry 3 --retry-all-errors --retry-delay 2` to the curl "
            f"call itself, or annotate `# {OPT_OUT}: <reason>`."
        )
    return (
        "Add `--retry-all-errors`, or `--retry-connrefused` for the narrower "
        f"case, or annotate `# {OPT_OUT}: <reason>`."
    )


MESSAGES = {
    ARM_MISSING: (
        "single-shot `curl … -o` download with no `--retry` — one dropped "
        "packet fails the install. A caller-side retry wrapper does not count. "
        "It restarts the whole command on a sleep ladder somebody picked by "
        "hand, and the two windows multiply. " + _remedy(ARM_MISSING)
    ),
    ARM_NARROW: (
        "`curl … -o` download whose `--retry` is too narrow — it covers only "
        "curl's default transient replies. A refused or aborted connection is "
        "curl exit 56, and plain `--retry` does not retry it. " + _remedy(ARM_NARROW)
    ),
}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--retry-wrapper",
        action="append",
        default=[],
        metavar="NAME",
        help="retired and ignored: a caller-side wrapper no longer exempts a "
        "download. Accepted so an existing config keeps running (repeatable)",
    )
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    if not args.files:
        print(
            "check_curl_retry: no files to scan. This check reads only the "
            "paths you give it, so an empty run would report a clean pass "
            "over nothing.",
            file=sys.stderr,
        )
        print(
            "  to scan the whole tree: git ls-files -z | xargs -0 python -m "
            "ci_truth_serum.check_curl_retry",
            file=sys.stderr,
        )
        return 2
    if args.retry_wrapper:
        names = ", ".join(sorted(set(args.retry_wrapper)))
        print(
            f"check_curl_retry: --retry-wrapper is retired and ignored ({names}). "
            "curl must carry its own `--retry`. Drop the flag from your config.",
            file=sys.stderr,
        )
    # Look up the message per hit, so an arm missing from MESSAGES raises.
    return run_message_checks(
        args.files,
        lambda text, _path: [(line, MESSAGES[arm]) for line, arm in findings(text)],
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
