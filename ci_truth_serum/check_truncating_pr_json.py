#!/usr/bin/env python3
"""Refuse a `gh pr view`/`gh pr list` call that reads a TRUNCATING `--json` field.

`gh` asks for a `--json` connection field as `<field>(first: 100)`, with no
cursor. Past 100 entries, `gh` exits 0 with a short list.

SECURITY/CORRECTNESS INVARIANT: this refusal is what stops a consumer
re-introducing a read that is silently short.

The check fires when a literal `--json` value names `files`, `commits`,
`comments`, `reviews`, or a `--field NAME` (repeatable). It skips an expansion
(`--json "$fields"`). It reads shell files, a workflow's `run:` blocks, and a
Python `subprocess.run` argv list or `shell=True` string.

Opt out with `# truncating-pr-json-ok: <reason>` on the command's lines or the
line above.
"""

import argparse
import ast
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
from _cts_sources import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    is_python_source,
    is_shell_source,
    is_workflow_path,
    source_lines,
)
from _cts_py_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    lines as py_lines,
    name_of,
    trees,
    walk,
)
from _cts_comments import py_comments, shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "truncating-pr-json-ok"

# Connection fields with no natural bound below 100.
_TRUNCATING = frozenset({"files", "commits", "comments", "reviews"})


def _requested_fields(words: list[str]) -> set[str]:
    """The field names a literal `--json` asks for, across both spellings."""
    fields: set[str] = set()
    for i, word in enumerate(words):
        if word.startswith("--json="):
            raw = word.removeprefix("--json=")
        elif word == "--json":
            raw = words[i + 1] if i + 1 < len(words) else ""
        else:
            continue
        raw = unquote(raw)
        if "$" in raw or "`" in raw:
            continue
        fields |= {name.strip() for name in raw.split(",")}
    return fields


def _truncating_read(words: list[str], truncating: frozenset[str]) -> bool:
    """True when WORDS spell a `gh pr view`/`gh pr list` call asking for a
    field TRUNCATING names. A wrapper in front does not matter."""
    if "gh" not in words or "pr" not in words or not ({"view", "list"} & set(words)):
        return False
    return bool(_requested_fields(words) & truncating)


def _shell_hits(text: str, truncating: frozenset[str]) -> dict[int, int]:
    """{command start line: widest end line} for every truncating read the
    bash grammar finds in TEXT, before the opt-out applies."""
    widest: dict[int, int] = {}
    root = parse(text)
    for command in iter_nodes(root, "command"):
        tokens = [unquote(node_text(node)) for node in command_arguments(command)]
        if tokens and MESSAGE_PREFIX.match(tokens[0]):
            continue  # a command that only prints; its arguments are text
        if not _truncating_read(tokens, truncating):
            continue
        start, end = command.start_point[0] + 1, command.end_point[0] + 1
        widest[start] = max(widest.get(start, end), end)
    return widest


def violations(text: str, *, truncating: frozenset[str] = _TRUNCATING) -> list[int]:
    """1-based line numbers of `gh pr view`/`gh pr list` calls in shell TEXT
    reading a connection field TRUNCATING names, without an opt-out."""
    raw = source_lines(text)
    said = shell_comments(text)
    return [
        start
        for start, end in sorted(_shell_hits(text, truncating).items())
        if not annotated_near(raw, start, OPT_OUT, span_end=end, comments=said)
    ]


# ── Python: subprocess.run(["gh", "pr", …]) and its shell=True string form ──


def _is_subprocess_run(func: ast.expr) -> bool:
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "run"
        and (name_of(func.value) == "subprocess")
    )


def _argv_arg(call: ast.Call) -> "ast.expr | None":
    """The argv a `subprocess.run` call passes, positionally or as `args=`."""
    return (
        call.args[0]
        if call.args
        else next((kw.value for kw in call.keywords if kw.arg == "args"), None)
    )


def _argv_words(call: ast.Call) -> "list[str | None] | None":
    """Each argv element a `subprocess.run` call passes, or `None` where it is
    not a string literal. `None` overall without a list or tuple literal."""
    argv = _argv_arg(call)
    if not isinstance(argv, (ast.List, ast.Tuple)):
        return None
    return [
        elt.value
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        else None
        for elt in argv.elts
    ]


def _shell_string_truncating_read(call: ast.Call, truncating: frozenset[str]) -> bool:
    """True when CALL passes one string literal that the shell scanner flags."""
    argv = _argv_arg(call)
    if not isinstance(argv, ast.Constant) or not isinstance(argv.value, str):
        return False
    return bool(_shell_hits(argv.value, truncating))


def _python_truncating_read(
    words: "list[str | None]", truncating: frozenset[str]
) -> bool:
    """True when WORDS is a `gh pr view`/`gh pr list` argv asking for a literal
    `--json` field TRUNCATING names."""
    if words[:1] != ["gh"] or "pr" not in words or not ({"view", "list"} & set(words)):
        return False
    for i, word in enumerate(words):
        if word == "--json" and i + 1 < len(words):
            value = words[i + 1]
        elif isinstance(word, str) and word.startswith("--json="):
            value = word.removeprefix("--json=")
        else:
            continue
        if value is not None and set(value.split(",")) & truncating:
            return True
    return False


def _python_hits(
    tree: ast.AST, lines_: list[str], said: dict[int, str], truncating: frozenset[str]
) -> list[int]:
    """1-based line numbers of a `subprocess.run(["gh", "pr", …])` call in TREE
    reading a truncating field, absent a `# truncating-pr-json-ok:` annotation."""
    hits = []
    for node in walk(tree):
        if not (isinstance(node, ast.Call) and _is_subprocess_run(node.func)):
            continue
        words = _argv_words(node)
        listed = words is not None and _python_truncating_read(words, truncating)
        if not listed and not _shell_string_truncating_read(node, truncating):
            continue
        end = getattr(node, "end_lineno", node.lineno)
        if annotated_near(lines_, node.lineno, OPT_OUT, span_end=end, comments=said):
            continue
        hits.append(node.lineno)
    return sorted(set(hits))


def python_violations(
    source: str, *, truncating: frozenset[str] = _TRUNCATING
) -> list[int]:
    """1-based line numbers of each `subprocess.run` call in SOURCE that reads a
    truncating `--json` field, without an opt-out."""
    physical = py_lines(source)
    said = py_comments(source)
    hits: list[int] = []
    for tree in trees(source):
        hits += _python_hits(tree, physical, said, truncating)
    return sorted(set(hits))


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--field",
        action="append",
        default=[],
        dest="fields",
        help="an extra `--json` connection field this repo's PRs can exceed "
        "100 of (repeatable)",
    )
    parser.add_argument("files", nargs="*")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    truncating = _TRUNCATING | set(args.fields)
    message = (
        "`gh pr view --json` reads a connection gh caps at 100 with no cursor "
        "— the short list arrives with exit 0 and nothing says it was cut. "
        "Read the paging REST endpoint (`gh api --paginate "
        "repos/{owner}/{repo}/pulls/N/files`), or a single object that needs "
        f"no list at all, or annotate `# {OPT_OUT}: <reason>`. The marker "
        "must sit on a line the command spans, or the line directly above it."
    )

    def find(text: str, path: str) -> list[tuple[int, str]]:
        if is_python_source(path):
            hits = python_violations(text, truncating=truncating)
        elif is_shell_source(path, text.split("\n", 1)[0]) or is_workflow_path(path):
            hits = violations(text, truncating=truncating)
        else:
            hits = []  # neither shell nor Python — e.g. a non-workflow YAML
        return [(n, message) for n in hits]

    return run_message_checks(args.files, per_run_script(find))


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
