#!/usr/bin/env python3
"""Ban the ``gh api --slurp`` flag combinations that can never succeed.

``gh`` rejects two ``--slurp`` combinations before it sends a request:

- ``--slurp`` with ``--jq`` or ``--template``, long or short;
- ``--slurp`` without ``--paginate``.

Such a call exits 1 on every run. Capture the output of
``gh api … --paginate --slurp``, and filter it in a separate ``jq`` command.

The check parses the bash grammar, so a pipe stage or a message is not part of the
call. A ``$GH`` call counts when each assignment of ``GH`` is the literal ``gh``.
Opt out with ``# allow-gh-slurp-jq: <reason>`` on the same line or the line above.
For a workflow or action YAML path, the check reads each inline ``run:`` block.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_arguments,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    MESSAGE_PREFIX,
    per_run_script,
    run_file_cli,
    run_message_checks,
)
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-gh-slurp-jq"

MESSAGE = (
    "`gh api --slurp` is rejected at argument validation with `--jq`/"
    '`--template` ("the `--slurp` option is not supported with `--jq` or '
    '`--template`") and requires `--paginate` ("`--paginate` required when '
    'passing `--slurp`"), so this call can NEVER succeed — capture '
    "`gh api … --paginate --slurp` output and apply the filter in a SEPARATE "
    f"`jq` invocation, or annotate `# {OPT_OUT}: <reason>`."
)

# The subcommand, found at any token, so a wrapper can come first.
_GH_API = ("gh", "api")

_SLURP = "--slurp"
_PAGINATE = "--paginate"
# The filter flags: the long names, and a short cluster that ends in `q` or `t`.
_LONG_FILTERS = frozenset({"--jq", "--template"})
_SHORT_FILTER = re.compile(r"-(?!-)[A-Za-z]*[qt]")


# A whole token that only reads one variable, `$GH` or `${GH}`.
_EXPANSION = re.compile(r"\$\{?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}?")


def _literal_value(node) -> str | None:
    """The literal text of an assignment value, or None when it is not fixed."""
    raw = node_text(node)
    if node.type == "word":
        return None if "$" in raw or "\\" in raw else raw
    if node.type == "raw_string":
        return raw[1:-1]
    if node.type == "string":
        content = [child for child in node.children if child.type != '"']
        if len(content) == 1 and content[0].type == "string_content":
            body = node_text(content[0])
            return None if "\\" in body else body
        return "" if not content else None
    return None


def _gh_aliases(root) -> set[str]:
    """Variable names whose every assignment is the `gh` binary, such as `GH=gh`."""
    all_gh: dict[str, bool] = {}
    for assign in iter_nodes(root, "variable_assignment"):
        name = assign.child_by_field_name("name")
        value = assign.child_by_field_name("value")
        if name is None:
            continue
        literal = None if value is None else _literal_value(value)
        is_gh = literal is not None and literal.rsplit("/", 1)[-1] == "gh"
        key = node_text(name)
        all_gh[key] = all_gh.get(key, True) and is_gh
    return {name for name, is_gh in all_gh.items() if is_gh}


def _resolve(token: str, aliases: set[str]) -> str:
    """TOKEN with a read of a `gh` alias replaced by `gh`."""
    match = _EXPANSION.fullmatch(token)
    return "gh" if match and match.group("name") in aliases else token


def _flag_names(tokens: list[str]) -> set[str]:
    """The flag names among TOKENS, without a `=value` part."""
    return {
        token.split("=", 1)[0]
        for token in tokens
        if token.startswith("-") and token not in ("-", "--")
    }


def _is_filter(flag: str) -> bool:
    """True when FLAG is one of gh api's jq/template filters."""
    return flag in _LONG_FILTERS or bool(_SHORT_FILTER.fullmatch(flag))


def _rejects(tokens: list[str]) -> bool:
    """True when TOKENS spell a ``gh api`` call with a refused ``--slurp`` set."""
    for index in range(len(tokens) - 1):
        if (tokens[index], tokens[index + 1]) != _GH_API:
            continue
        flags = _flag_names(tokens[index + 2 :])
        if _SLURP not in flags:
            continue
        if any(_is_filter(flag) for flag in flags) or _PAGINATE not in flags:
            return True
    return False


def violations(text: str) -> list[int]:
    """1-based lines of ``gh api`` calls with a refused ``--slurp`` set, without
    an opt-out.

    A call that spans lines is reported at its first line. The opt-out can sit on
    any of its lines, or on the line above it."""
    raw = source_lines(text)
    said = shell_comments(text)
    # One finding per line, with the widest span that starts there.
    widest: dict[int, int] = {}
    root = parse(text)
    aliases = _gh_aliases(root)
    for command in iter_nodes(root, "command"):
        tokens = [
            _resolve(unquote(node_text(node)), aliases)
            for node in command_arguments(command)
        ]
        if tokens and MESSAGE_PREFIX.match(tokens[0]):
            continue  # a command that only prints; its arguments are text
        if not _rejects(tokens):
            continue
        start, end = command.start_point[0] + 1, command.end_point[0] + 1
        widest[start] = max(widest.get(start, end), end)
    return [
        start
        for start, end in sorted(widest.items())
        if not annotated_near(raw, start, OPT_OUT, span_end=end, comments=said)
    ]


def main(argv: list[str]) -> int:
    return run_message_checks(
        argv,
        per_run_script(lambda text, _path: [(n, MESSAGE) for n in violations(text)]),
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
