"""Run a line-oriented check over the paths on argv, and share the shell-line helpers.

A line-oriented check reads each path on argv as UTF-8 and runs its own detector
over the text. For each hit, the runner prints ``<path>:<lineno>: <message>`` to
stderr and exits 1. Only the detector and the message differ between checks, so
the read loop, the print loop and the exit status are here once. The runner skips
a path that it cannot read, and it reports a file that it read but cannot parse.

The checks run as ``python3 ci_truth_serum/check_*.py`` or as
``python -m ci_truth_serum.check_*``. Each check puts its own directory on
``sys.path`` before it imports this module as a sibling. The tests load each check
by its path.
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

# Lines whose first word only prints text — a command quoted inside them is an
# example or hint, not executed code. Shared by the stderr- and download-pinning
# checks; check_exit_suppression extends it (it also excuses status helpers).
MESSAGE_PREFIX = re.compile(r"^(?:echo|printf|warn|status|die|log|:)\b")


# A line that ends in a backslash, a pipe, or a boolean operator is continued on
# the next line by the shell — join them so a command (and its `$(…)` / redirects)
# spanning lines is analyzed whole, not mis-split mid-capture.
_CONTINUES = re.compile(r"(?:\\|\||&&)\s*$")

# The only tokens that affect substitution nesting: an escaped char (`\x`, inert —
# so `\`` is a literal backtick and `\$` never opens `$(`), an opening `$(` / `<(`,
# a closing `)`, or a bare backtick. Walking these instead of indexing characters
# keeps `inside_substitution` a plain fold with no manual offset bookkeeping.
_SUBST_TOKEN = re.compile(r"\\.|\$\(|<\(|`|\)")


def inside_substitution(prefix: str) -> bool:
    """True if PREFIX has an unclosed ``$(`` / ``<(`` / backtick — i.e. text after
    it is still inside a command substitution (so the line continues, or a
    ``|| true`` after it is a value capture)."""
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
    """Join continued lines into one logical line, tagged with the 1-based
    physical line number where it STARTS.

    A line continues when it ends in ``\\`` / ``|`` / ``&&`` (shell line
    continuation) OR when a command substitution it opened (``$(`` / ``<(`` /
    backtick) is still unclosed. This is the ONE joiner every line-oriented shell
    lint in this package scans through, so a construct wrapped across physical
    lines cannot evade any of them; the meta-test in
    tests/cts/test_shell_hook_traversal.py holds each shell lint to it (or to the
    full ``_cts_bash_ast`` grammar)."""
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
    """The comment text of LINE, or None when LINE carries no comment.

    A full-line ``#`` / ``//`` / ``/*`` / ``*`` comment returns the whole
    stripped line; a trailing ``code  # ...`` / ``code  // ...`` comment returns
    the text from the delimiter on. A bare ``#`` / ``//`` inside code
    (``${#arr}``, ``https://``) is not a comment delimiter — the trailing form
    requires the surrounding whitespace a real inline comment has.

    Shared by every lint that reads narration rather than code: a string literal
    is a value the program builds, not a claim about the tree, so scanning only
    comment bodies is what keeps those lints off test fixtures and user copy.
    """
    stripped = line.lstrip()
    if stripped.startswith(("#", "//", "/*", "*")):
        return stripped
    starts = [i for i in (line.find(" # "), line.find(" // ")) if i != -1]
    return line[min(starts) + 1 :] if starts else None


def run_file_cli(check_main: Callable[[list[str]], int]) -> int:
    """The `__main__` body of every check that reads only the files on argv.

    PROBLEM CLASS — a check that scans a list of paths reports a clean pass when
    it got no paths. Its loop runs zero times and it returns 0, which is the
    exit code of a real pass, so a caller that forgot the file list reads it as
    "this repository is clean". That false green is what this pack refuses.

    An empty argv here is never a legitimate run: a content check has nothing to
    scan without files, unlike a workflow check, which finds its own. So this
    refuses, with exit code 2 to separate a usage error from the 1 that means
    violations found, and names the command that scans the whole tree.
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
    """``run_source_checks`` for a detector that needs only the text. Most
    line-oriented lints do; a lint that must pick a parser (see ``_cts_comments``)
    needs the path and calls the two-argument form directly."""
    return run_source_checks(argv, lambda text, _path: find_violations(text), message)


def unparseable_shell_reason(path: str, text: str) -> str | None:
    """The refusal message when PATH names shell the grammar cannot read, else None.

    The bash grammar is imported HERE rather than at module scope, and only once
    the path is known to be shell. Around fifty checks import this module, and
    most of them read YAML or Python and are handed no shell at all; a module-
    scope import would put `tree_sitter_bash` in every one of their pre-commit
    environments. A check that IS handed shell still gets the loud ImportError
    `_cts_bash_ast` raises, so the deferral costs no fail-closed behaviour.
    """
    if not is_shell_source(path, text.split("\n", 1)[0]):
        return None
    # Imported here, not at module scope: around fifty checks load this module
    # and most of them are handed no shell at all, so a module-scope import
    # would put `tree_sitter_bash` in every one of their environments. The
    # import finds its sibling through the path entry this module adds when it
    # loads. Re-adding that entry here would grow `sys.path` by one entry per
    # file scanned, and this runs once per file.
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
    """The refusal message when PATH names Python this interpreter cannot parse,
    else None.

    A detector that reads the tree never saw the constructs it matches on, so its
    empty result is not a pass — the same reasoning as the shell refusal above.
    The usual cause is an interpreter OLDER than the tree: a PEP 701 f-string
    (nested quotes) is a syntax error before Python 3.12, and a scope-dependent
    lint then reads a function-local statement as a module-level one. Naming the
    running version is what points the reader at their hook environment.
    """
    if not is_python_source(path):
        return None
    # Through `_cts_py_ast`, not a bare `ast.parse`, so this parse and the
    # detector's own parse of the same file are ONE parse. Both normalize line
    # endings the same way, which is what makes them one cache key. The sibling
    # import resolves through the directory this module puts on `sys.path` when
    # it loads, so it needs no prelude of its own — the same entry that lets the
    # four inserts this change removes go.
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
    """Drive a line-oriented lint over ARGV.

    For each readable path, FIND_VIOLATIONS(text, path) returns the 1-based line
    numbers that violate. Each hit prints ``<path>:<lineno>: <message>`` to
    stderr. Returns 1 if any path produced a hit or a refusal, else 0.
    ``run_message_checks`` owns the read loop and its reasoning.
    """
    return run_message_checks(
        argv,
        lambda text, path: [(n, message) for n in find_violations(text, path)],
    )


def _refusals() -> tuple[type[BaseException], ...]:
    """The errors that say a file could not be READ, so its result is no pass.

    Two kinds, and both mean the detector never saw the constructs it matches
    on:

      * ``yaml.YAMLError`` — a workflow PyYAML cannot compose, so no `run:`
        script in it was checked;
      * ``_cts_bash_ast.PathologicalInputError`` — a shell input the grammar
        refuses to parse, because parsing it could exhaust memory.

    The bash module is looked up, never imported: a check that never loaded it
    cannot have raised its error, and an import here would put
    `tree_sitter_bash` in every check's environment. Python evaluates an
    `except` clause's expression only when an error reaches it, so the lookup
    sees the module the detector loaded.
    """
    bash = sys.modules.get("_cts_bash_ast")
    if bash is None:
        return (yaml.YAMLError,)
    return (yaml.YAMLError, bash.PathologicalInputError)


def _refusal_message(err: BaseException) -> str:
    """The line a refusal prints for ERR (see ``_refusals``)."""
    if isinstance(err, yaml.YAMLError):
        first = str(err).partition("\n")[0]
        return (
            f"could not read this file as YAML ({first}), so no `run:` script "
            "in it was checked. Fix the YAML syntax and run the check again."
        )
    return str(err)


def unreadable_reason(path: str, text: str) -> str | None:
    """The refusal message when PATH's TEXT cannot be parsed, else None.

    Every kind a refusal takes, in one place: shell the bash grammar cannot
    read, Python this interpreter cannot parse, and the errors ``_refusals``
    names, which the bash grammar raises on a pathological input.
    """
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

    PROBLEM CLASS — a hand-written read loop per check. Each one re-decided
    which read failures to skip, and most of them forgot the refusal an
    unreadable file earns, so a file the grammar could not parse reported as
    clean. This is the one loop; ``run_source_checks`` and ``run_line_checks``
    are its single-message forms.

    FIND_VIOLATIONS(text, path) returns (1-based line, message) pairs. Each one
    prints ``<path>:<lineno>: <message>``. Returns 1 if any path produced a hit
    or a refusal, else 0.

    An unreadable path (OSError / UnicodeDecodeError) is skipped. That is a
    deliberate, narrow recovery action: ARGV is pre-commit's own file list,
    already filtered to committed files of the right type, so a read failure
    means the path vanished (a rename/delete race) or was mis-tagged as text.

    A file that WAS read but could not be PARSED is the opposite case, and it
    is refused rather than skipped: `unparseable_shell_reason`,
    `unparseable_python_reason` and ``_refusals`` each say the detector never
    saw the constructs it matches on, so its empty result is not a pass. A
    refusal names the path and exits 1, and every other path is still checked.

    A caller with several messages must use THIS, not one `run_source_checks`
    pass per message: a pass per message reports nothing at all for a defect
    kind the caller forgot to give a pass.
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

    ``run_message_checks`` refuses an unparseable file per path. A lint that
    reads several files to reach ONE verdict (a definition here, a reference
    there) cannot use that loop, so it asks this first and leaves the refused
    paths out: a file the grammar could not read contributes no definitions
    and no references, and the verdict built without it is not a pass.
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

    A workflow PATH is read as its bash scripts (``bash_run_scripts``), and each
    hit is reported at the line of the step that holds the script, once per
    message. Any other YAML file holds no shell, so it yields nothing. Every
    other path goes to FIND_VIOLATIONS whole. A workflow that will not compose
    raises ``yaml.YAMLError``, which the drivers above report as a refusal.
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
