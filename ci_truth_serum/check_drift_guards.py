#!/usr/bin/env python3
"""Require a justification marker on drift-guard tests.

A drift guard is a test that asserts two duplicated sources agree. With a true
single source of truth, nothing can drift. So a guard must state why that source
is infeasible: ``@pytest.mark.drift_guard("why a true SSOT is infeasible")``.
The check finds a Python guard on four routes:
  1. the test's name or docstring says "drift guard" or "must stay in sync";
  1a. the module docstring says so, and only a module ``pytestmark`` justifies it;
  1b. a body comment calls a value authoritative and also says that it is a copy;
  2. the test compares a hand-kept copy with a value that descends from a source read.

On route 2, an extraction such as ``findall`` keeps the descent, and every other
call ends it. A module binding, a same-file fixture, or a one-line read accessor
carries a read. A ``parametrize`` value list that is a hand-kept copy counts.
``# not-a-drift-guard: <why>`` clears route 2 only. ``# drift-guard-ok: <why>``
clears every route, in the body, on a decorator, or in the comment block above.

A JS, TS, or shell test line that says drift-guard intent needs
``drift-guard-ok: <why>`` on it or on the line above. The check is a heuristic.
A hand-rolled loop, a set difference, or a fixture in ``conftest.py`` passes.
"""

import ast
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import opening_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    comment_lines,
    python_comments,
    text_comments,
)
from _cts_annotations import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    CommentMap,
    annotated_near,
    annotation_re,
    annotation_window,
)
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_test_path  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import parse_whole, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position

# Phrases that say two sources cannot diverge. The bare word "drift" also names
# drift-detection tooling, and "mirror" or "parity" recur in unrelated tests.
_GUARD_PATTERNS = (
    r"drift[- ]guard",
    r"anti[- ]?drift",
    r"(?:can't|cannot|never|won't) (?:drift|diverge)",
    r"must (?:stay|remain) in sync",
    r"in lockstep",
    r"kept in (?:sync|step)",
)
_GUARD_RE = re.compile("|".join(_GUARD_PATTERNS), re.IGNORECASE)

_MARKER = "drift_guard"

# The name that a file-wide finding carries in place of a test's name.
_MODULE = "<module>"

# Which route found a guard. The route decides the remedy that the message states.
_PHRASE_ROUTE = "phrase"
_STRUCTURAL_ROUTE = "structural"
_MODULE_ROUTE = "module"


class DriftFinding(NamedTuple):
    """One unjustified guard: the line that DECLARES it, the test's name, and the
    route that found it."""

    line: int
    name: str
    route: str


# The justification for any route.
_ALLOW_TOKEN = "drift-guard-ok"
_ALLOW_MARKER = annotation_re(_ALLOW_TOKEN)

# The Python structural opt-out, which clears a STRUCTURAL hit only.
_OPTOUT_RE = annotation_re("not-a-drift-guard")

# The LAUNDERED form: a comment that calls a value authoritative and says it is a
# copy. Each half alone is honest, so only the two together fire.
_AUTHORITY_RE = re.compile(
    r"\bSSOT\b|\bsingle source of truth\b|\bcanonical\b", re.IGNORECASE
)
_COPY_RE = re.compile(
    r"\bmirror(?:s|ed|ing)?\b|\bcop(?:y|ies|ied)\b|\bduplicat(?:e|es|ed|ion)\b"
    r"|\brestat(?:e|es|ed|ing)\b|\bhand-(?:maintained|kept|copied)\b|\bin step with\b",
    re.IGNORECASE,
)
# A denial of the copy word in the same sentence, as in "not restated here".
_NEGATED_RE = re.compile(
    r"\b(?:not|never|no|without|rather than|instead of)\b[^.]*$", re.IGNORECASE
)
# How far back, in words, a denial may sit.
_DENIAL_WINDOW_WORDS = 4


def _launders(body: str) -> str | None:
    """The matched authority word when comment BODY claims a value is
    authoritative while admitting it is a copy — else None."""
    authority = _AUTHORITY_RE.search(body)
    if not authority:
        return None
    copied = _COPY_RE.search(body)
    if not copied:
        return None
    preceding = " ".join(body[: copied.start()].split()[-_DENIAL_WINDOW_WORDS:])
    return None if _NEGATED_RE.search(preceding) else authority.group(0)


def _source_span(node: ast.FunctionDef | ast.AsyncFunctionDef) -> range:
    """Every line NODE occupies, counting its DECORATORS."""
    start = min(
        (decorator.lineno for decorator in node.decorator_list), default=node.lineno
    )
    return range(start, (node.end_lineno or node.lineno) + 1)


def _laundering_line(
    node: ast.FunctionDef | ast.AsyncFunctionDef, comments: dict[int, str]
) -> int | None:
    """The FIRST line in NODE's span whose comment launders a copy as authoritative.

    An annotation comment is skipped, because its reason can spell these words.
    """
    span = _source_span(node)
    return min(
        (
            line
            for line, body in comments.items()
            if line in span
            and not _OPTOUT_RE.search(body)
            and not _ALLOW_MARKER.search(body)
            and _launders(body)
        ),
        default=None,
    )


# Callables that construct/return a collection, and the collection-view methods.
_COLLECTION_CTORS = frozenset({"set", "frozenset", "sorted", "list", "tuple", "dict"})
_COLLECTION_METHODS = frozenset({"keys", "values", "items"})

# unittest asserts that compare two collections for equality.
_COLLECTION_ASSERTS = frozenset(
    {
        "assertEqual",
        "assertCountEqual",
        "assertSetEqual",
        "assertListEqual",
        "assertDictEqual",
    }
)

# Calls that read an external source into the test.
_SOURCE_READS = frozenset(
    {"read_text", "read_bytes", "read", "load", "loads", "safe_load", "open"}
)

# Methods that pull a subset OUT of a value, as in `_REV.findall(readme)`. Any
# other call, such as `normalize(live)`, belongs to the code under test.
_EXTRACTIONS = frozenset(
    {"findall", "finditer", "split", "rsplit", "splitlines", "readlines", "group"}
)


def _is_drift_guard(name: str, docstring: str) -> bool:
    """A test reads as a drift guard if its name (underscores read as spaces) or
    its docstring uses guard-intent phrasing."""
    return bool(_GUARD_RE.search(name.replace("_", " ")) or _GUARD_RE.search(docstring))


def _docstring_phrase_line(
    node: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str]
) -> int:
    """The line of NODE's docstring that carries the guard phrase, else its first line."""
    literal = node.body[0].value
    span = range(literal.lineno, (literal.end_lineno or literal.lineno) + 1)
    return next(
        (line for line in span if _GUARD_RE.search(lines[line - 1])), span.start
    )


def _phrase_line(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    comments: dict[int, str],
) -> int | None:
    """The line on which NODE declares itself a drift guard, or None."""
    if _is_drift_guard(node.name, ""):
        return node.lineno
    if _is_drift_guard("", ast.get_docstring(node) or ""):
        return _docstring_phrase_line(node, lines)
    return _laundering_line(node, comments)


def _is_collection_shaped(node: ast.expr) -> bool:
    """True when NODE is a collection literal, a collection constructor, or a view call."""
    if isinstance(node, (ast.Set, ast.List, ast.Dict, ast.Tuple)):
        return True
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in _COLLECTION_CTORS:
            return True
        if isinstance(func, ast.Attribute) and func.attr in _COLLECTION_METHODS:
            return True
    return False


def _is_maintained_copy(node: ast.expr) -> bool:
    """True when NODE is a HAND-MAINTAINED collection: a literal, an UPPER_CASE
    constant or its view, or a constructor around one of those."""
    if isinstance(node, (ast.Set, ast.List, ast.Dict, ast.Tuple)):
        return True
    if isinstance(node, ast.Name):
        return node.id.isupper()
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in _COLLECTION_CTORS and node.args:
            return _is_maintained_copy(node.args[0])
        if isinstance(func, ast.Attribute) and func.attr in _COLLECTION_METHODS:
            return isinstance(func.value, ast.Name) and func.value.id.isupper()
    return False


def _is_read_call(node: ast.AST) -> bool:
    """True when NODE is a call that reads an external source."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr in _SOURCE_READS
    return isinstance(func, ast.Name) and func.id == "open"


@dataclass(frozen=True)
class _Sources:
    """Which spellings in one module denote a source-derived value.

    `names` are bound to one, `readers` are read accessors, and `fixtures` hand
    one back to a test that takes them as a PARAMETER.
    """

    names: frozenset[str]
    readers: frozenset[str]
    fixtures: frozenset[str]


_NO_SOURCES = _Sources(frozenset(), frozenset(), frozenset())


def _source_derived(node: ast.expr, sources: _Sources) -> bool:
    """True when NODE's value descends from a source read.

    The descent survives a name binding, a collection constructor or view, a
    subscript, an attribute, and an `_EXTRACTIONS` method. Every OTHER call ends
    it, so `collect(data)` belongs to the code under test.
    """
    if isinstance(node, ast.Name):
        return node.id in sources.names
    if isinstance(node, (ast.Subscript, ast.Attribute)):
        return _source_derived(node.value, sources)
    if not isinstance(node, ast.Call):
        return False
    if _is_read_call(node):
        return True
    func = node.func
    if isinstance(func, ast.Name):
        if func.id in sources.readers:
            return True
        return (
            func.id in _COLLECTION_CTORS
            and bool(node.args)
            and _source_derived(node.args[0], sources)
        )
    if isinstance(func, ast.Attribute):
        if func.attr in _COLLECTION_METHODS:
            return _source_derived(func.value, sources)
        return func.attr in _EXTRACTIONS and any(
            _source_derived(operand, sources) for operand in (func.value, *node.args)
        )
    return False


def _reads_a_hoisted_source(node: ast.expr, outer: _Sources) -> bool:
    """True when NODE's value reaches the test ALREADY read, from outside its body.

    A file that the test reads after the code ran holds that code's OUTPUT.
    """
    return _source_derived(node, outer) and not _source_derived(node, _NO_SOURCES)


def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when NODE carries a `@pytest.fixture` decorator, called or bare."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "fixture":
            return True
        if isinstance(target, ast.Name) and target.id == "fixture":
            return True
    return False


def _yields_a_source(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the value that NODE hands back is source-derived."""
    scope = _bind_assignments(_NO_SOURCES, node.body)
    return any(
        isinstance(child, (ast.Return, ast.Yield))
        and child.value is not None
        and _source_derived(child.value, scope)
        for child in ast.walk(node)
    )


def _is_read_accessor(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when NODE's body is a single `return` of a source-derived value.

    A helper that reads and then transforms is not an accessor.
    """
    body = [
        stmt
        for stmt in node.body
        if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
    ]
    if len(body) != 1 or not isinstance(body[0], ast.Return) or body[0].value is None:
        return False
    return _source_derived(body[0].value, _NO_SOURCES)


def _assignments(statements: list[ast.stmt]) -> list[ast.Assign | ast.AnnAssign]:
    """Every assignment STATEMENTS makes in its OWN scope, in source order."""
    found: list[ast.Assign | ast.AnnAssign] = []
    pending = list(statements)
    while pending:
        node = pending.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            found.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return sorted(found, key=lambda node: (node.lineno, node.col_offset))


def _bind_assignments(sources: _Sources, statements: list[ast.stmt]) -> _Sources:
    """SOURCES plus every name STATEMENTS binds to a source-derived value."""
    names = set(sources.names)
    for node in _assignments(statements):
        current = _Sources(frozenset(names), sources.readers, sources.fixtures)
        if node.value is None or not _source_derived(node.value, current):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names.update(t.id for t in targets if isinstance(t, ast.Name))
    return _Sources(frozenset(names), sources.readers, sources.fixtures)


def _module_sources(tree: ast.Module) -> _Sources:
    """The source-derived spellings a whole module offers its tests."""
    defs = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    seed = _Sources(
        frozenset(),
        frozenset(node.name for node in defs if _is_read_accessor(node)),
        frozenset(
            node.name for node in defs if _is_fixture(node) and _yields_a_source(node)
        ),
    )
    return _bind_assignments(seed, tree.body)


def _outer_sources(
    node: ast.FunctionDef | ast.AsyncFunctionDef, sources: _Sources
) -> _Sources:
    """What reaches NODE already read: the module's names and NODE's fixture
    parameters that read. NODE's locals are excluded."""
    params = {arg.arg for arg in (*node.args.args, *node.args.kwonlyargs)}
    return _Sources(
        sources.names | (params & sources.fixtures),
        sources.readers,
        sources.fixtures,
    )


class EqualityPair(NamedTuple):
    """One equality an assert makes: its two sides, and whether both sides
    construct a collection."""

    left: ast.expr
    right: ast.expr
    collection_shaped: bool


def _equality_pairs(node: ast.AST) -> list[EqualityPair]:
    """(left, right, collection_shaped) for every equality NODE asserts."""
    pairs: list[EqualityPair] = []
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Assert)
            and isinstance(child.test, ast.Compare)
            and len(child.test.ops) == 1
            and isinstance(child.test.ops[0], ast.Eq)
        ):
            left, right = child.test.left, child.test.comparators[0]
            shaped = _is_collection_shaped(left) and _is_collection_shaped(right)
            pairs.append(EqualityPair(left, right, shaped))
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr in _COLLECTION_ASSERTS
            and len(child.args) >= 2
        ):
            pairs.append(EqualityPair(child.args[0], child.args[1], True))
    return pairs


def _asserts_maintained_copy_equals(node: ast.AST, sources: _Sources) -> bool:
    """True when NODE asserts a COLLECTION equality between a hand-maintained
    copy and a source-derived value.

    `LIVE = json.load(...)` is both, so `assert sorted(A_LIVE) == sorted(B_LIVE)`
    stays flagged.
    """
    return any(
        shaped
        and (
            (_is_maintained_copy(left) and _source_derived(right, sources))
            or (_is_maintained_copy(right) and _source_derived(left, sources))
        )
        for left, right, shaped in _equality_pairs(node)
    )


def _argnames(node: ast.expr) -> list[str]:
    """The parameter names that a `parametrize` argnames argument binds, in either form."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [name.strip() for name in node.value.split(",") if name.strip()]
    if isinstance(node, (ast.List, ast.Tuple)):
        return [
            element.value.strip()
            for element in node.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        ]
    return []


def _fanned_out_copy_params(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """The parameters NODE binds from a `@pytest.mark.parametrize` whose value
    list is a hand-maintained copy.

    `parametrize("name", sorted(live_config))` fans out over the LIVE side and
    yields nothing.
    """
    params: set[str] = set()
    for decorator in node.decorator_list:
        if not (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "parametrize"
            and len(decorator.args) >= 2
            and _is_maintained_copy(decorator.args[1])
        ):
            continue
        params.update(_argnames(decorator.args[0]))
    return params


def _fans_out_a_maintained_copy(
    node: ast.FunctionDef | ast.AsyncFunctionDef, sources: _Sources
) -> bool:
    """True when NODE spreads a copies-agree equality across parametrize cases."""
    params = _fanned_out_copy_params(node)
    if not params:
        return False

    def bound(expr: ast.expr) -> bool:
        return isinstance(expr, ast.Name) and expr.id in params

    return any(
        (bound(left) and _reads_a_hoisted_source(right, sources))
        or (bound(right) and _reads_a_hoisted_source(left, sources))
        for left, right, _ in _equality_pairs(node)
    )


def _is_structural_guard(
    node: ast.FunctionDef | ast.AsyncFunctionDef, sources: _Sources
) -> bool:
    """The copies-agree signature, as one collection equality or fanned out over parametrize."""
    outer = _outer_sources(node, sources)
    return _asserts_maintained_copy_equals(
        node, _bind_assignments(outer, node.body)
    ) or _fans_out_a_maintained_copy(node, outer)


def _annotated(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    comments: CommentMap,
    lines: list[str],
    marker: "re.Pattern[str]",
) -> bool:
    """True when a comment matching MARKER annotates NODE.

    The marker must sit in a real comment, so a string literal cannot disarm the test.
    """
    span = _source_span(node)
    return any(
        line in comments and marker.search(comments[line])
        for line in annotation_window(lines, span.start, span.stop - 1, comments.opens)
    )


def _justification(decorator: ast.expr) -> str | None:
    """The non-empty justification string of a @pytest.mark.drift_guard(...) call,
    or None if this decorator is not that marker / carries no string reason."""
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if not (isinstance(func, ast.Attribute) and func.attr == _MARKER):
        return None
    if not decorator.args:
        return None
    arg = decorator.args[0]
    if (
        isinstance(arg, ast.Constant)
        and isinstance(arg.value, str)
        and arg.value.strip()
    ):
        return arg.value
    return None


def _module_justification(tree: ast.Module) -> bool:
    """True when a module-level `pytestmark` carries a justified
    `@pytest.mark.drift_guard(...)`.

    Only the LAST module-level binding counts, because pytest collects that one.
    """
    bindings = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name) and target.id == "pytestmark"
    ]
    if not bindings or bindings[-1].value is None:
        return False
    value = bindings[-1].value
    marks = list(value.elts) if isinstance(value, (ast.List, ast.Tuple)) else [value]
    return any(_justification(mark) for mark in marks)


def _module_declaration(tree: ast.Module) -> int | None:
    """The line of a MODULE docstring that declares the file a drift guard, or None.

    A file with no `test_*` function is not judged, because a lint that detects
    drift describes it in its own docstring.
    """
    if not _is_drift_guard("", ast.get_docstring(tree) or ""):
        return None
    if not any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
        for node in walk(tree)
    ):
        return None
    return tree.body[0].lineno


def violations(source: str) -> list[DriftFinding]:
    """A DriftFinding for every unjustified drift guard in SOURCE, on the line that
    declares it.

    A file that does not parse as Python has no findings, because other tools own
    syntax errors."""
    try:
        tree = parse_whole(source)
        comments = CommentMap(python_comments(source).items(), opening_lines(source))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return []

    sources = _module_sources(tree)
    lines = source.split("\n")
    hits: list[DriftFinding] = []
    # A justified module `pytestmark` also answers for every test in the file.
    justified_file = _module_justification(tree)
    declared = _module_declaration(tree)
    if declared is not None and not justified_file:
        hits.append(DriftFinding(declared, _MODULE, _MODULE_ROUTE))
    for node in walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if not node.name.startswith("test_"):
            continue
        declaring = _phrase_line(node, lines, comments)
        structural = _is_structural_guard(node, sources)
        if declaring is None and not structural:
            continue
        if justified_file or any(_justification(dec) for dec in node.decorator_list):
            continue
        if _annotated(node, comments, lines, _ALLOW_MARKER):
            continue
        if declaring is None and _annotated(node, comments, lines, _OPTOUT_RE):
            continue
        route = _STRUCTURAL_ROUTE if declaring is None else _PHRASE_ROUTE
        anchor = node.lineno if declaring is None else declaring
        hits.append(DriftFinding(anchor, node.name, route))
    return hits


def text_violations(
    text: str, comments: dict[int, str] | None = None
) -> list[tuple[int, str]]:
    """(1-based line, matched phrase) for every unannotated line of TEXT that says
    drift-guard intent, for a JS, TS, or shell test.

    The PHRASE scan reads the whole line, so a test name in a string counts. The
    laundering scan reads only the line's comment in COMMENTS.
    """
    lines = text.split("\n")
    if comments is None:
        comments = text_comments(text)
    hits: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        if annotated_near(lines, i + 1, _ALLOW_TOKEN, comments=comments):
            continue
        body = comments.get(i + 1)
        match = _GUARD_RE.search(line)
        phrase = match.group(0) if match else body and _launders(body)
        if not phrase:
            continue
        hits.append((i + 1, phrase))
    return hits


_PREFER = "prefer removing the duplication (make one source authoritative)"


def _remedy(finding: DriftFinding) -> str:
    """The message FINDING prints, with the hatch that its own route accepts."""
    if finding.route == _MODULE_ROUTE:
        return (
            "this module's docstring declares a drift guard over every test in "
            f"the file, and states no reason — {_PREFER}, add pytestmark = "
            f'pytest.mark.{_MARKER}("why a true SSOT is infeasible"), or reword a '
            "docstring that does not mean it."
        )
    hatch = (
        "or a `# drift-guard-ok: <reason>` comment"
        if finding.route == _PHRASE_ROUTE
        else "or — for a genuine non-guard collection-equality — a "
        "`# not-a-drift-guard: <reason>` comment"
    )
    return (
        f"drift guard {finding.name!r} lacks a justification — {_PREFER}, add "
        f'@pytest.mark.{_MARKER}("why a true SSOT is infeasible"), {hatch}.'
    )


def main(argv: list[str]) -> int:
    status = 0
    for path in argv:
        source = read_text_or_none(path)
        if source is None:
            continue
        if path.endswith(".py"):
            for finding in violations(source):
                print(f"{path}:{finding.line}: {_remedy(finding)}", file=sys.stderr)
                status = 1
            continue
        # A drift guard is a TEST, and a sync script's own comments say "in sync".
        if not is_test_path(path):
            continue
        for lineno, phrase in text_violations(source, comment_lines(source, path)):
            print(
                f"{path}:{lineno}: drift-guard intent ({phrase!r}) lacks a "
                "justification — prefer removing the duplication (make one source "
                "authoritative), or annotate "
                "`drift-guard-ok: <why a true SSOT is infeasible>`.",
                file=sys.stderr,
            )
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
