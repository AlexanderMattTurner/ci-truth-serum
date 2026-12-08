#!/usr/bin/env python3
"""Ban an all-shaped verdict over one unpaged page of a GitHub listing.

A listing endpoint answers with an envelope such as
``{"total_count": 137, "jobs": [ … ]}``, and one page holds at most 100 rows.
"Did EVERY job pass?" over that page reads a failure on page two as a pass. A
decide step once took a commit as verified from 100 of its 137 jobs.

The check fires on a FILE that holds all four of these:

  1. a GitHub API read (``api.github.com``, ``/repos/…``, ``gh api``,
     ``octokit``, ``github_request``) in code;
  2. a read of a listing envelope key (``jobs``, ``check_runs``, …);
  3. an all-shaped verdict: ``all(…)``, ``not any(…)``, ``.every(…)``,
     ``!….some(…)``;
  4. no paging evidence: ``total_count``, ``--paginate``, a ``page`` walk, a
     ``link`` header, a ``paginate`` or ``pages`` call, or a ``while`` loop.

The signals need not share a function, so the check can flag two unrelated
lists. Python and JavaScript are read through their grammars, and shell is not
scanned. Opt out with ``# allow-unpaged-all: <reason>`` (``//`` in JavaScript)
on the line or the line above.
"""

import ast
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
# `iter_nodes` walks any tree-sitter tree, whichever grammar built it.
from _cts_bash_ast import iter_nodes  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_js_ast import is_js_source, parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import annotated_near, is_python_source, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_source_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import name_of, trees, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-unpaged-all"

MESSAGE = (
    "reduces a GitHub listing with an all-shaped verdict and never pages; "
    "one page holds 100 rows, so a longer listing reads as a pass — page to "
    f"`total_count`, or annotate `# {OPT_OUT}: <reason>`"
)

# The keys of a `total_count` envelope's array, which one page truncates.
ENVELOPE_KEYS = frozenset(
    {
        "artifacts",
        "check_runs",
        "check_suites",
        "jobs",
        "workflow_runs",
        "workflows",
    }
)

# Words that show the author knows the answer arrives in pages. `per_page` only
# sets the page size.
PAGING_EVIDENCE = (
    "total_count",
    "paged",
    "paginate",
    "pagination",
    "next_page",
    "has_next",
    "page_count",
    "last_page",
    "all_pages",
    "pages",
    "link",
)

# The words of a GitHub API read. A workflow document also has a `jobs` key.
API_EVIDENCE = (
    "api.github.com",
    "repos/",
    "actions/runs",
    "gh api",
    "octokit",
    "github_request",
    "gh_json",
    "graphql",
)

_PY_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)
# Only a `while` counts as a pager's loop. A `for` walks the page it holds.
_PY_LOOPS = (ast.While,)
_JS_FUNCTIONS = frozenset(
    {
        "arrow_function",
        "function_declaration",
        "function_expression",
        "generator_function",
        "generator_function_declaration",
        "method_definition",
        "program",
    }
)
_JS_LOOPS = frozenset({"do_statement", "while_statement"})
_JS_WORDS = frozenset(
    {"identifier", "property_identifier", "string", "string_fragment"}
)


def _pages(words: set[str], has_loop: bool) -> bool:
    """True when WORDS or a loop shows the scope walks more than one page."""
    if has_loop:
        return True
    return _mentions(words, PAGING_EVIDENCE)


def _mentions(words: set[str], evidence: tuple[str, ...]) -> bool:
    """True when any word in WORDS carries one of the EVIDENCE substrings."""
    return any(token in word for word in words for token in evidence)


# ── Python ───────────────────────────────────────────────────────────────


def _py_reduction(node: ast.AST, constants: frozenset[str]) -> bool:
    """True when NODE is `all` or `any` over a list that is not a literal."""
    if not (isinstance(node, ast.Call) and name_of(node.func) in ("all", "any")):
        return False
    return not (node.args and _py_walks_literals(node.args[0], constants))


def _py_literal(node: ast.AST, constants: frozenset[str]) -> bool:
    """True when NODE is a tuple, list or set of constants, or a module name
    CONSTANTS says is bound to one."""
    if isinstance(node, ast.Name):
        return node.id in constants
    return isinstance(node, (ast.Tuple, ast.List, ast.Set)) and all(
        isinstance(element, ast.Constant) for element in node.elts
    )


def _py_walked(node: ast.AST) -> list[ast.AST]:
    """What the argument NODE of `all`/`any` iterates."""
    if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        return [each.iter for each in node.generators]
    return [node]


def _py_walks_literals(node: ast.AST, constants: frozenset[str]) -> bool:
    """True when the argument NODE of `all`/`any` iterates literal collections only."""
    return all(_py_literal(each, constants) for each in _py_walked(node))


def _py_constants(tree: ast.Module) -> frozenset[str]:
    """The names a top-level assignment binds to a literal collection, which
    only an `all`/`any` mentions elsewhere."""
    walked = {
        id(each)
        for node in walk(tree)
        if isinstance(node, ast.Call) and name_of(node.func) in ("all", "any")
        for each in (_py_walked(node.args[0]) if node.args else [])
    }
    mentions = Counter(
        node.id if isinstance(node, ast.Name) else node.arg
        for node in walk(tree)
        if isinstance(node, (ast.Name, ast.arg)) and id(node) not in walked
    )
    return frozenset(
        statement.targets[0].id
        for statement in tree.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and mentions[statement.targets[0].id] == 1
        and _py_literal(statement.value, frozenset())
    )


def _py_reads_envelope(node: ast.AST) -> bool:
    """True when NODE reads a listing envelope's array out of a response."""
    if isinstance(node, ast.Subscript):
        key = node.slice
        return isinstance(key, ast.Constant) and key.value in ENVELOPE_KEYS
    if isinstance(node, ast.Attribute):
        return node.attr in ENVELOPE_KEYS
    if isinstance(node, ast.Call) and (name_of(node.func) or "").endswith(".get"):
        first = node.args[0] if node.args else None
        return isinstance(first, ast.Constant) and first.value in ENVELOPE_KEYS
    return False


class PyWords(NamedTuple):
    """Every name, attribute, keyword and string literal a module holds, split
    by whether it lives in code or a docstring, plus whether it loops."""

    code: set[str]
    prose: set[str]
    has_loop: bool


def _py_words(tree: ast.Module) -> PyWords:
    """Every name, attribute, keyword and string literal in TREE, plus whether
    TREE holds a `while` loop, as (code words, docstring words, loop). An API
    read counts only in code, and paging evidence counts in both."""
    code: set[str] = set()
    prose: set[str] = set()
    has_loop = False
    docstrings = {
        id(node.value)
        for node in walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in walk(tree):
        has_loop = has_loop or isinstance(node, _PY_LOOPS)
        if isinstance(node, ast.Name):
            code.add(node.id.lower())
        elif isinstance(node, ast.Attribute):
            code.add(node.attr.lower())
        elif isinstance(node, ast.keyword) and node.arg:
            code.add(node.arg.lower())
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            (prose if id(node) in docstrings else code).add(node.value.lower())
    return PyWords(code, prose, has_loop)


def _py_violations(source: str) -> list[int]:
    """1-based lines in SOURCE that reduce an unpaged listing."""
    hits = []
    for tree in trees(source):
        nodes = list(walk(tree))
        if not any(_py_reads_envelope(node) for node in nodes):
            continue
        code, prose, has_loop = _py_words(tree)
        if not _mentions(code, API_EVIDENCE) or _pages(code | prose, has_loop):
            continue
        constants = _py_constants(tree)
        hits += [node.lineno for node in nodes if _py_reduction(node, constants)]
    return hits


# ── JavaScript ───────────────────────────────────────────────────────────


def _text(node) -> str:
    return node.text.decode("utf-8", "replace")


def _walk(node):
    """Every descendant of NODE (inclusive)."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _js_method(node) -> str | None:
    """The method name a call invokes, or None when it calls something else."""
    if node.type != "call_expression":
        return None
    function = node.child_by_field_name("function")
    if function is None or function.type != "member_expression":
        return None
    method = function.child_by_field_name("property")
    return _text(method) if method is not None else None


_JS_LITERALS = frozenset({"false", "null", "number", "string", "true"})


def _js_literal(node, constants: frozenset[str]) -> bool:
    """True when NODE is an array of literals, or a name CONSTANTS binds to one."""
    if node.type == "identifier":
        return _text(node) in constants
    return node.type == "array" and all(
        child.type in _JS_LITERALS for child in node.named_children
    )


_JS_NAMES = frozenset({"identifier", "shorthand_property_identifier"})


def _js_receiver(node):
    """The object a `.every`/`.some` call NODE reduces, or None for another call."""
    if _js_method(node) not in ("every", "some"):
        return None
    return node.child_by_field_name("function").child_by_field_name("object")


def _js_constants(root) -> frozenset[str]:
    """The names a top-level `const` binds to a literal array, which only a
    `.every`/`.some` receiver mentions elsewhere."""
    walked = {
        receiver.id
        for node in iter_nodes(root, "call_expression")
        if (receiver := _js_receiver(node)) is not None
    }
    mentions = Counter(
        _text(node)
        for node in _walk(root)
        if node.type in _JS_NAMES and node.id not in walked
    )
    found = set()
    for statement in root.named_children:
        if statement.type != "lexical_declaration" or _text(statement)[:5] != "const":
            continue
        for declarator in statement.named_children:
            name = declarator.child_by_field_name("name")
            value = declarator.child_by_field_name("value")
            if (
                name is not None
                and value is not None
                and _js_literal(value, frozenset())
            ):
                found.add(_text(name))
    return frozenset(name for name in found if mentions[name] == 1)


def _js_reduction(node, constants: frozenset[str]) -> bool:
    """True when NODE calls `.every` or `.some` on anything but a literal array."""
    if _js_method(node) not in ("every", "some"):
        return False
    receiver = _js_receiver(node)
    return receiver is None or not _js_literal(receiver, constants)


def _js_reads_envelope(node) -> bool:
    """True when NODE reads a listing envelope's array out of a response."""
    if node.type == "member_expression":
        member = node.child_by_field_name("property")
        return member is not None and _text(member) in ENVELOPE_KEYS
    if node.type == "subscript_expression":
        index = node.child_by_field_name("index")
        return index is not None and _text(index).strip("'\"`") in ENVELOPE_KEYS
    return False


def _js_words(root) -> tuple[set[str], bool]:
    """Every identifier, property and string in ROOT, plus whether ROOT holds a
    `while` loop."""
    words: set[str] = set()
    has_loop = False
    for node in _walk(root):
        if node.type in _JS_LOOPS:
            has_loop = True
        elif node.type in _JS_WORDS:
            words.add(_text(node).strip("'\"`").lower())
    return words, has_loop


def _js_violations(source: str, path: str) -> list[int]:
    """1-based lines in SOURCE that reduce an unpaged listing."""
    root = parse(source, path)
    if not any(_js_reads_envelope(node) for node in _walk(root)):
        return []
    words, has_loop = _js_words(root)
    if not _mentions(words, API_EVIDENCE) or _pages(words, has_loop):
        return []
    constants = _js_constants(root)
    return [
        node.start_point[0] + 1
        for node in iter_nodes(root, "call_expression")
        if _js_reduction(node, constants)
    ]


def violations(text: str, path: str) -> list[int]:
    """1-based lines in TEXT that reduce an unpaged GitHub listing, without an
    opt-out. PATH picks the grammar, and each grammar numbers lines its own way."""
    if is_js_source(path):
        hits = _js_violations(text, path)
    elif is_python_source(path):
        hits = _py_violations(text)
    else:
        return []
    physical = source_lines(text, path)
    said = marker_comments(text, path)
    return sorted(
        lineno
        for lineno in set(hits)
        if lineno <= len(physical)
        and not annotated_near(physical, lineno, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    return run_source_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
