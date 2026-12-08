#!/usr/bin/env python3
"""Ban a fail-open idiom: a structured-data producer feeding a shell loop through a
construct that DISCARDS the producer's exit status.

``done < <(jq …)`` and ``jq … | while read`` discard the exit code of ``jq`` or
``yq``. When it fails, the loop runs zero times and still returns 0. Capture the
output first: ``out="$(jq …)" || die``. Opt out with
``# allow-substitution-exit: <reason>`` on the construct's lines or above.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    code_children,
    command_words,
    iter_nodes,
    parse,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-substitution-exit"

MESSAGE = (
    "jq/yq exit status is discarded by this construct — capture then iterate "
    '(`out="$(jq …)" || die …; while read; do …; done <<<"$out"`) so the '
    "producer's failure is not silently swallowed, or annotate "
    f"`# {OPT_OUT}: <reason>`"
)

_PRODUCERS = frozenset({"jq", "yq"})

# Prefixes that run the following word as the command.
_PREFIXES = frozenset({"command", "env", "exec", "nice", "sudo", "doas"})

# The consumers that report their own status, not the producer's.
_CONSUMER_STATEMENTS = frozenset({"while_statement", "until_statement"})
_CONSUMER_COMMANDS = frozenset({"read", "mapfile", "readarray"})

# The operator tokens between a `pipeline`'s stages.
_OPERATORS = frozenset({"||", "&&", "|", "|&", ";", ";;", "&", "\n"})


def _program(command) -> str:
    """The program COMMAND runs, as a bare name without prefixes or a path."""
    words = command_words(command)
    while len(words) > 1 and words[0].rsplit("/", 1)[-1] in _PREFIXES:
        words = words[1:]
    return words[0].rsplit("/", 1)[-1] if words else ""


def _operands(node) -> list:
    """NODE's branches, with the operator tokens between them dropped."""
    return [child for child in code_children(node) if child.type not in _OPERATORS]


def _producer(node):
    """The producer command NODE runs, or None. A `pipeline`'s first stage
    counts."""
    while node.type == "pipeline" and _operands(node):
        node = _operands(node)[0]
    if node.type != "command":
        return None
    return node if _program(node) in _PRODUCERS else None


def _is_consumer(node) -> bool:
    """True when NODE is a loop or read stage."""
    if node.type in _CONSUMER_STATEMENTS:
        return True
    return node.type == "command" and _program(node) in _CONSUMER_COMMANDS


def _redirect_producers(root) -> list:
    """Every producer feeding a consumer through an INPUT redirect from a process
    substitution (`done < <(jq …)`)."""
    found = []
    for redirect in iter_nodes(root, "file_redirect"):
        if not any(child.type == "<" for child in redirect.children):
            continue
        for substitution in redirect.children:
            if substitution.type != "process_substitution":
                continue
            producer = next(
                (p for child in substitution.children if (p := _producer(child))), None
            )
            if producer is not None:
                found.append(producer)
    return found


def _pipe_producers(root) -> list:
    """Every producer piped DIRECTLY into a consumer stage (`jq … | while read`)."""
    found = []
    for pipeline in iter_nodes(root, "pipeline"):
        stages = _operands(pipeline)
        for producer, consumer in zip(stages, stages[1:]):
            if _is_consumer(consumer) and (found_producer := _producer(producer)):
                found.append(found_producer)
    return found


def violations(text: str) -> list[int]:
    """1-based lines in TEXT of each producer whose status a loop construct
    discards."""
    lines = source_lines(text)
    said = shell_comments(text)
    root = parse(text)
    hits = set()
    for producer in _redirect_producers(root) + _pipe_producers(root):
        start = producer.start_point[0] + 1
        end = producer.end_point[0] + 1
        if not annotated_near(lines, start, OPT_OUT, span_end=end, comments=said):
            hits.add(start)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Run the detector over ARGV, refusing by name a file it cannot read."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
