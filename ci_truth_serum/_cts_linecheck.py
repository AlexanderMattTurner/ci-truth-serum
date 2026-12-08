"""Run a line-oriented check over the paths on argv, and share the shell-line helpers.

For each hit, the runner prints ``<path>:<lineno>: <message>`` to stderr and
exits 1. It skips a path that it cannot read, and it refuses a file that it read
but cannot parse.
"""

import re
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import _SCRIPT_LINES  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    is_python_source,
    is_shell_source,
    is_workflow_path,
    is_yaml_source,
)
from _cts_yaml_views import _last_content_line, bash_run_scripts  # noqa: E402,I001  # pylint: disable=wrong-import-position

# A line whose first word only prints text, so a command in it does not run.
MESSAGE_PREFIX = re.compile(r"^(?:echo|printf|warn|status|die|log|:)\b")


# Join a line that ends in `\`, `|` or `&&` to the next, as the shell does.
_CONTINUES = re.compile(r"(?:\\|\||&&)\s*$")

# The tokens that change substitution depth; an escaped character is inert.
_SUBST_TOKEN = re.compile(r"\\.|\$\(|<\(|`|\)")


def inside_substitution(prefix: str) -> bool:
    """True if PREFIX leaves a ``$(``, ``<(`` or backtick open."""
    depth = 0
    backtick = False
    for token in _SUBST_TOKEN.finditer(prefix):
        tok = token.group()
        if tok[0] == "\\":
            continue  # escaped character — inert
        if tok in ("$(", "<("):
            depth += 1
        elif tok == ")" and depth:
            depth -= 1
        elif tok == "`":
            backtick = not backtick
    return depth > 0 or backtick


def logical_lines(text: str) -> list[tuple[int, str]]:
    """Join continued lines, and tag each with the 1-based line where it starts.

    A line continues after a joiner, or while a substitution is open. This is the ONE
    joiner every line-oriented shell lint here scans through, so a construct wrapped
    across lines cannot evade any of them. The meta-test in
    tests/cts/test_shell_hook_traversal.py holds each shell lint to it, or to the full
    ``_cts_bash_ast`` grammar.
    """
    out: list[tuple[int, str]] = []
    pending = ""
    start = 0
    for lineno, raw in enumerate(text.splitlines(), 1):
        if not pending:
            start = lineno
        joined = raw[:-1] if raw.endswith("\\") else raw
        if _CONTINUES.search(raw) or inside_substitution(pending + joined):
            pending += joined + " "
            continue
        out.append((start, pending + raw))
        pending = ""
    if pending:
        out.append((start, pending))
    return out


def comment_body(line: str) -> str | None:
    """The comment text of LINE, or None when LINE has no comment.

    A trailing comment needs a space before its ``#`` or ``//``, so ``${#arr}``
    and ``https://`` stay code.
    """
    stripped = line.lstrip()
    if stripped.startswith(("#", "//", "/*", "*")):
        return stripped
    starts = [i for i in (line.find(" # "), line.find(" // ")) if i != -1]
    return line[min(starts) + 1 :] if starts else None


def run_file_cli(check_main: Callable[[list[str]], int]) -> int:
    """The `__main__` body of every check that reads only the files on argv.

    PROBLEM CLASS — a check that got no paths loops zero times and exits 0, a
    false clean pass. So an empty argv exits 2, apart from the 1 for violations.
    """
    argv = sys.argv[1:]
    if not argv:
        module = Path(sys.argv[0]).stem
        print(
            f"{module}: no files to scan. This check reads only the paths you "
            "give it, so an empty run would report a clean pass over nothing.",
            file=sys.stderr,
        )
        print(
            f"  to scan the whole tree: git ls-files -z | xargs -0 python -m "
            f"ci_truth_serum.{module}",
            file=sys.stderr,
        )
        return 2
    return check_main(argv)


def run_line_checks(
    argv: list[str],
    find_violations: Callable[[str], list[int]],
    message: str,
) -> int:
    """``run_source_checks`` for a detector that needs only the text."""
    return run_source_checks(argv, lambda text, _path: find_violations(text), message)


def unparseable_shell_reason(path: str, text: str) -> str | None:
    """The refusal message when PATH names shell the grammar cannot read, else None."""
    if not is_shell_source(path, text.split("\n", 1)[0]):
        return None
    # A local import: most checks get no shell and need no `tree_sitter_bash`.
    # A missing grammar still fails loudly. Re-adding the sibling's path entry
    # here would grow `sys.path` once per file scanned.
    from _cts_bash_ast import (  # pylint: disable=import-outside-toplevel
        UnparseableShellError,
        assert_parseable,
    )

    try:
        assert_parseable(text)
    except UnparseableShellError as err:
        return str(err)
    return None


def unparseable_python_reason(path: str, text: str) -> str | None:
    """The refusal message when this interpreter cannot parse PATH, else None.

    The usual cause is an older interpreter, such as Python 3.11 on a PEP 701
    f-string.
    """
    if not is_python_source(path):
        return None
    # `_cts_py_ast` normalizes line endings as the detector does, so the two
    # parses share one cache entry.
    from _cts_py_ast import (  # pylint: disable=import-outside-toplevel
        LINE_ENDING,
        parse_whole,
    )

    try:
        parse_whole(LINE_ENDING.sub("\n", text))
    except (SyntaxError, ValueError) as err:
        version = ".".join(str(n) for n in sys.version_info[:3])
        return (
            f"Python {version} cannot parse this file ({err}), so this check "
            f"never read it. Its result here is not a pass. Run the hook on the "
            f"interpreter the tree targets — pre-commit takes it from "
            f"`default_language_version:`."
        )
    return None


def run_source_checks(
    argv: list[str],
    find_violations: Callable[[str, str], list[int]],
    message: str,
) -> int:
    """Drive a lint with one MESSAGE for every hit; see ``run_message_checks``."""
    return run_message_checks(
        argv,
        lambda text, path: [(n, message) for n in find_violations(text, path)],
    )


def _refusals() -> tuple[type[BaseException], ...]:
    """The errors that say a file could not be READ, so its result is no pass.

      * ``yaml.YAMLError``: PyYAML cannot compose the workflow.
      * ``_cts_bash_ast.PathologicalInputError``: the shell could exhaust memory.

    The bash module is looked up, never imported. A check that never loaded it
    cannot have raised its error. An import here would put `tree_sitter_bash` in
    every check's environment. Python evaluates an `except` clause's expression only
    when an error reaches it, so the lookup sees the module the detector loaded.
    """
    bash = sys.modules.get("_cts_bash_ast")
    if bash is None:
        return (yaml.YAMLError,)
    return (yaml.YAMLError, bash.PathologicalInputError)


def _refusal_message(err: BaseException) -> str:
    """The line a refusal prints for ERR."""
    if isinstance(err, yaml.YAMLError):
        first = str(err).partition("\n")[0]
        return (
            f"could not read this file as YAML ({first}), so no `run:` script "
            "in it was checked. Fix the YAML syntax and run the check again."
        )
    return str(err)


def unreadable_reason(path: str, text: str) -> str | None:
    """The refusal message when PATH's TEXT cannot be parsed, else None."""
    try:
        return unparseable_shell_reason(path, text) or unparseable_python_reason(
            path, text
        )
    except _refusals() as err:
        return _refusal_message(err)


def run_message_checks(
    argv: list[str],
    find_violations: Callable[[str, str], list[tuple[int, str]]],
) -> int:
    """Drive a lint that gives each hit its OWN message over ARGV.

    PROBLEM CLASS — one hand-written read loop per check.
    Skip an unreadable path: pre-commit lists only committed text files, so it
    vanished. Use this, not one ``run_source_checks`` pass per message, which
    reports nothing for a defect kind the caller forgot.
    """
    status = 0
    for path in argv:
        text = read_text_or_none(path)
        if text is None:
            continue
        reason = unreadable_reason(path, text)
        if reason is None:
            try:
                found = find_violations(text, path)
            except _refusals() as err:
                reason = _refusal_message(err)
        if reason is not None:
            print(f"{path}: {reason}", file=sys.stderr)
            status = 1
            continue
        for lineno, message in found:
            print(f"{path}:{lineno}: {message}", file=sys.stderr)
            status = 1
    return status


def refuse_unparseable(paths: Iterable[str]) -> set[str]:
    """The PATHS a cross-file lint must not read, each refusal printed.

    A lint that reads several files for ONE verdict leaves these out: an
    unparseable file gives no definitions and no references.
    """
    refused: set[str] = set()
    for path in paths:
        text = read_text_or_none(path)
        if text is None:
            continue
        reason = unreadable_reason(path, text)
        if reason is not None:
            print(f"{path}: {reason}", file=sys.stderr)
            refused.add(path)
    return refused


def per_run_script(
    find_violations: Callable[[str, str], list[tuple[int, str]]],
) -> Callable[[str, str], list[tuple[int, str]]]:
    """Adapt a SHELL detector so it also reads a workflow's bash `run:` scripts.

    A workflow hit reports at the line of its step. Other YAML holds no
    shell and yields nothing. Every other path goes to FIND_VIOLATIONS whole.
    """

    def detect(text: str, path: str) -> list[tuple[int, str]]:
        if is_workflow_path(path):
            found = set()
            for scalar in bash_run_scripts(text):
                first = text.count("\n", 0, scalar.start) + 1
                last = _last_content_line(text, scalar.end)
                judging = _SCRIPT_LINES.set(range(first, last + 1))
                try:
                    hits = find_violations(scalar.value, path)
                finally:
                    _SCRIPT_LINES.reset(judging)
                found.update((scalar.line, message) for _line, message in hits)
            return sorted(found)
        if is_yaml_source(path):
            return []
        return find_violations(text, path)

    return detect
