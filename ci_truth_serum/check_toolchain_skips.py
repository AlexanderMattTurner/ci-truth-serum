#!/usr/bin/env python3
"""Flag pytest skips gated on binary discovery with no CI environment guard.

`pytest.mark.skipif(shutil.which("node") is None, …)` skips the test on a CI
runner that lacks the tool, and the suite stays green. Make the skip fail in
CI instead::

    shutil.which("node") is None and not os.environ.get("CI")

The check reads ``skipif`` and ``importorskip`` calls in test files through the
Python grammar. It flags a condition that calls ``which`` or ``find_executable``
and reads no ``os.environ``, ``os.getenv`` or ``CI``. A ``reason=`` string does
not count. Opt out with `# toolchain-skip-ok: <reason>` on the call's first
line or the line above.
"""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_test_path  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    lines,
    name_of,
    trees,
    walk,
)
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "toolchain-skip-ok"

MESSAGE = (
    "skipif/importorskip gated on binary discovery with no CI guard — on a "
    "runner missing the tool this silently zeroes the guarded coverage while "
    "the suite stays green. Make it fail in CI: `shutil.which(...) is None "
    'and not os.environ.get("CI")`, or annotate '
    f"`# {OPT_OUT}: <reason>`."
)

# The final component of a call that discovers a binary, in any import spelling.
_DISCOVERY = frozenset({"which", "find_executable"})
# The final component of a name that reads the environment. `CI` counts too.
_ENV_READERS = frozenset({"environ", "getenv"})
_CI = "CI"


def _is_skip_call(node: ast.AST) -> bool:
    """True when NODE is a ``pytest.mark.skipif`` / ``pytest.importorskip`` call,
    by the last one or two name components."""
    if not isinstance(node, ast.Call):
        return False
    parts = (name_of(node.func) or "").split(".")
    return parts[-1] == "importorskip" or parts[-2:] == ["mark", "skipif"]


def _condition(call: ast.Call) -> list[ast.AST]:
    """The expressions a skip's verdict is computed from: ``skipif``'s condition,
    or every argument of an ``importorskip``."""
    if (name_of(call.func) or "").split(".")[-1] == "importorskip":
        return [*call.args, *(kw.value for kw in call.keywords)]
    condition = next(
        (kw.value for kw in call.keywords if kw.arg == "condition"),
        call.args[0] if call.args else None,
    )
    return [condition] if condition is not None else []


def _names(expressions: list[ast.AST]) -> tuple[set[str], set[object]]:
    """(final name components, literal constants) reachable in EXPRESSIONS."""
    components: set[str] = set()
    constants: set[object] = set()
    for expression in expressions:
        for node in ast.walk(expression):
            if isinstance(node, (ast.Name, ast.Attribute)):
                components.add((name_of(node) or "").split(".")[-1])
            elif isinstance(node, ast.Constant):
                constants.add(node.value)
    return components, constants


def _is_unguarded(call: ast.Call) -> bool:
    """True when CALL's verdict turns on binary discovery with no CI guard."""
    components, constants = _names(_condition(call))
    if not components & _DISCOVERY:
        return False
    return not (components & _ENV_READERS or _CI in components or _CI in constants)


def violations(text: str) -> list[int]:
    """1-based line numbers of skipif/importorskip calls whose condition does
    binary discovery without a CI guard."""
    physical = lines(text)
    said = py_comments(text)
    # Each flagged call's own last line, which ends the opt-out window.
    _ends = {
        node.lineno: (node.end_lineno or node.lineno)
        for tree in trees(text)
        for node in walk(tree)
        if _is_skip_call(node) and _is_unguarded(node)
    }
    hits = set(_ends)
    return sorted(
        lineno
        for lineno in hits
        if lineno <= len(physical)
        and not annotated_near(
            physical, lineno, OPT_OUT, span_end=_ends.get(lineno), comments=said
        )
    )


def main(argv: list[str]) -> int:
    status = 0
    for path in argv:
        if not is_test_path(path):
            continue
        text = read_text_or_none(path)
        if text is None:
            continue  # a deleted/renamed path pre-commit may still list
        for lineno in violations(text):
            print(f"{path}:{lineno}: {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
