"""Read a Python file for the downloads it makes and for the digest checks that pin them."""

import ast
import functools
import posixpath
import re
import shlex
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    iter_nodes,
    node_text,
    parse,
)
from _cts_download_pins import _DOWNLOADERS  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import name_of  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_imports import _fold_path  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_step_reach import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _SHELL_INTERPRETER,
    tokens,
)


_PY_HASH_METHODS = frozenset({"hexdigest", "digest"})
_PY_DIGEST_COMPARES = frozenset({"hmac.compare_digest", "secrets.compare_digest"})


def _aliases(nodes: list[ast.AST]) -> dict[str, str]:
    """Each local name an import among NODES binds, mapped to the dotted name
    it means."""
    found: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    found[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    found[head] = head
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                found[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return found


def _qualified(func: ast.expr, aliases: dict[str, str]) -> str | None:
    dotted = name_of(func)
    if dotted is None:
        return None
    head, _, rest = dotted.partition(".")
    base = aliases.get(head, head)
    return f"{base}.{rest}" if rest else base


def _constants(tree: ast.Module) -> dict[str, ast.expr]:
    """Module-level `NAME = <expr>` bindings, for a URL held in a constant."""
    found: dict[str, ast.expr] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            if isinstance(target, ast.Name):
                found[target.id] = statement.value
    return found


def _py_text(
    node: ast.expr | None, constants: dict[str, ast.expr], depth: int = 0
) -> str:
    """NODE as text a URL pattern can read: a literal as written, an f-string
    with each `{name}` as `${name}`, and a constant through its binding."""
    if node is None or depth > 3:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            _py_text(part, constants, depth)
            if isinstance(part, ast.Constant)
            else "${" + (name_of(part.value) or "") + "}"
            for part in node.values
            if isinstance(part, (ast.Constant, ast.FormattedValue))
        )
    if isinstance(node, ast.Name) and node.id in constants:
        return _py_text(constants[node.id], constants, depth + 1)
    return ""


def _is_digest_method(node: ast.AST) -> bool:
    """True when NODE is a `.hexdigest()` or `.digest()` call."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _PY_HASH_METHODS
    )


def _is_hash_call(node: ast.AST, hashers: set[str]) -> bool:
    if _is_digest_method(node):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in hashers
    )


def _compares_hash(scope: ast.AST, hashers: set[str], aliases: dict[str, str]) -> bool:
    """True when SCOPE compares a hash: an `==`/`!=` with a hash call on one
    side, or a `compare_digest` fed one."""
    for node in ast.walk(scope):
        if isinstance(node, ast.Compare) and all(
            isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops
        ):
            operands = [node.left, *node.comparators]
        elif (
            isinstance(node, ast.Call)
            and _qualified(node.func, aliases) in _PY_DIGEST_COMPARES
        ):
            operands = list(node.args)
        else:
            continue
        if any(
            _is_hash_call(sub, hashers)
            for operand in operands
            for sub in ast.walk(operand)
        ):
            return True
    return False


def _called(scope: ast.AST, functions: dict[str, ast.AST]) -> set[str]:
    return {
        node.func.id
        for node in ast.walk(scope)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in functions
    }


def _checks_digest(
    scope: ast.AST,
    functions: dict[str, ast.AST],
    hashers: set[str],
    aliases: dict[str, str],
) -> bool:
    """True when SCOPE, or a module function it calls at any depth, compares a hash."""
    pending, seen = [scope], set()
    while pending:
        current = pending.pop()
        if _compares_hash(current, hashers, aliases):
            return True
        for name in _called(current, functions) - seen:
            seen.add(name)
            pending.append(functions[name])
    return False


_PY_SUBPROCESS = frozenset(
    f"subprocess.{name}"
    for name in ("run", "Popen", "call", "check_call", "check_output")
)
# A word bash reads as computed, for a Python value the text does not fix.
_UNKNOWN_WORD = '"$(:)"'
_SHELL_COMMAND_FLAG = re.compile(r"^-[A-Za-z]*c$")
_MAX_ARGV_VARIANTS = 8


class _PyScope(NamedTuple):
    """The context of one Python function. It holds the module's CONSTANTS,
    the names that the module binds to PATHS, the LOCAL assignments of the
    function, and FILE, the module itself."""

    constants: dict[str, ast.expr]
    paths: dict[str, Path]
    local: dict[str, list[ast.expr]]
    file: Path


def _bindings(scope: ast.AST) -> dict[str, list[ast.expr]]:
    """Each value SCOPE assigns to each plain name, in source order."""
    found: dict[str, list[ast.expr]] = {}
    for node in ast.walk(scope):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(target := node.targets[0], ast.Name)
        ):
            found.setdefault(target.id, []).append(node.value)
    return found


def _argv_variants(
    node: ast.expr, scope: _PyScope, depth: int = 0
) -> list[list[ast.expr | None]]:
    """The element lists the argv NODE can be: a list literal, a name the
    function binds to one, or each arm of a conditional. A `*name` element
    splices each list the name can be, and None when the text does not fix it."""
    if depth > 3:
        return []
    if isinstance(node, ast.Name):
        values = scope.local.get(node.id) or [scope.constants.get(node.id)]
        return [
            v
            for value in values
            if value
            for v in _argv_variants(value, scope, depth + 1)
        ]
    if isinstance(node, ast.IfExp):
        return _argv_variants(node.body, scope, depth + 1) + _argv_variants(
            node.orelse, scope, depth + 1
        )
    if not isinstance(node, (ast.List, ast.Tuple)):
        return []
    variants: list[list[ast.expr | None]] = [[]]
    for element in node.elts:
        options: list[list[ast.expr | None]] = [[element]]
        if isinstance(element, ast.Starred):
            options = _argv_variants(element.value, scope, depth + 1) or [[None]]
        variants = [v + o for v in variants for o in options][:_MAX_ARGV_VARIANTS]
    return variants


def _shell_text(node: ast.expr | None, scope: _PyScope, depth: int = 0) -> str | None:
    """NODE as bash reads it between double quotes, or None when the text does
    not fix it. A name reads the function's own assignment before the
    module's. A name neither binds is `${name}`, so a pin name in a URL stays
    a pin name."""
    if node is None or depth > 3:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return re.sub(r'["\\`]', lambda m: "\\" + m[0], node.value)
    if isinstance(node, ast.Name):
        local = scope.local.get(node.id, [])
        if len(local) > 1:
            return None  # two assignments: the text does not fix which one runs
        bound = local[0] if local else scope.constants.get(node.id)
        return _shell_text(bound, scope, depth + 1) if bound else f"${{{node.id}}}"
    if not isinstance(node, ast.JoinedStr):
        return None
    pieces = [
        _shell_text(
            part.value if isinstance(part, ast.FormattedValue) else part,
            scope,
            depth + 1,
        )
        for part in node.values
    ]
    return "".join("$(:)" if piece is None else piece for piece in pieces)


def _shell_word(node: ast.expr | None, scope: _PyScope) -> str:
    """NODE as one bash word: a path the fold reads, else its text quoted."""
    folded = _fold_path(node, scope.paths, scope.file) if node else None
    if folded is not None:
        return shlex.quote(str(folded))
    text = _shell_text(node, scope)
    return _UNKNOWN_WORD if text is None else f'"{text}"'


def _bound_script(script: str, positionals: list[str]) -> str:
    """SCRIPT with each `$N` and `"$@"` replaced by the words `bash -c SCRIPT`
    receives, POSITIONALS[0] being `$0`. A `shift` written before an
    expansion drops one word from it, in source order."""
    root = parse(script)
    shifts = [
        c.start_byte for c in iter_nodes(root, "command") if tokens(c) == ["shift"]
    ]
    edits = []
    for node in iter_nodes(root, "simple_expansion", "expansion"):
        name = node_text(node).strip("${}")
        dropped = sum(start < node.start_byte for start in shifts)
        if name == "@":
            words = positionals[1 + dropped :]
        elif name.isdigit():
            index = int(name) + (dropped if name != "0" else 0)
            words = positionals[index : index + 1] or ['""']
        else:
            continue
        if edits and node.start_byte < edits[-1][1]:
            continue  # inside an expansion this already replaces
        parent = node.parent
        whole = parent.type == "string" and len(parent.named_children) == 1
        target = parent if whole else node
        edits.append((target.start_byte, target.end_byte, " ".join(words)))
    raw = script.encode()
    for start, end, text in sorted(edits, reverse=True):
        raw = raw[:start] + text.encode() + raw[end:]
    return raw.decode()


def _subprocess_scripts(call: ast.Call, scope: _PyScope) -> list[str]:
    """The shell text that each argv of the subprocess CALL makes. It is the
    command line of a curl or wget, or the `-c` script that a shell runs with
    its positional parameters bound."""
    argv = call.args[0] if call.args else None
    argv = argv or next((k.value for k in call.keywords if k.arg == "args"), None)
    scripts = []
    for elements in _argv_variants(argv, scope) if argv else []:
        texts = [_py_text(element, scope.constants) for element in elements[:3]]
        program, flag, script = [*texts, "", "", ""][:3]
        program = posixpath.basename(program)
        words = [_shell_word(element, scope) for element in elements]
        if program in _DOWNLOADERS:
            scripts.append(" ".join(words))
        elif _SHELL_INTERPRETER.fullmatch(program) and _SHELL_COMMAND_FLAG.match(flag):
            scripts.append(_bound_script(script, words[3:]))
    return scripts


# A cheap shortlist ahead of the parse: a module that spells no fetcher's name
# holds no fetch call. The `ast` walk below is what decides.
_PY_FETCHER_SPELLING = re.compile(
    r"\b(?:urlopen|urlretrieve|requests|httpx|subprocess)\b"
)


@functools.cache
def _source(path: Path) -> str:
    """PATH's text. A followed file that is not UTF-8 raises, as a followed
    shell file does: the lint cannot judge bytes it cannot read."""
    return path.read_text(encoding="utf-8")


@functools.cache
def _parsed(path: Path) -> ast.Module | None:
    """PATH's tree, or None when it does not read as Python."""
    try:
        return ast.parse(_source(path))
    except (SyntaxError, ValueError):
        return None


@functools.cache
def _py_nodes(path: Path) -> tuple[ast.AST, ...]:
    """Every node of PATH's tree in `ast.walk` order, walked once per file."""
    tree = _parsed(path)
    return tuple(ast.walk(tree)) if tree is not None else ()


class _PyNames(NamedTuple):
    """What one Python file takes from other modules. IMPORTS holds its
    import statements. ATTRIBUTES maps each dotted name to the attributes read
    from it (`m.x` gives `m` -> `x`)."""

    imports: tuple[ast.Import | ast.ImportFrom, ...]
    attributes: dict[str | None, frozenset[str]]


@functools.cache
def _py_names(path: Path) -> _PyNames:
    """PATH's `_PyNames`, read once per file."""
    nodes = _py_nodes(path)
    attributes: dict[str | None, set[str]] = {}
    for node in nodes:
        if isinstance(node, ast.Attribute):
            attributes.setdefault(name_of(node.value), set()).add(node.attr)
    return _PyNames(
        tuple(n for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom))),
        {name: frozenset(attrs) for name, attrs in attributes.items()},
    )


class _PyCalls(NamedTuple):
    """The call graph of one Python file. FUNCTIONS names its module-level
    functions, CALLS the module-level functions each one calls, and
    TOP_CALLS those that its import-time code calls. NESTED names every
    other function it defines."""

    functions: frozenset[str]
    calls: dict[str, frozenset[str]]
    top_calls: frozenset[str]
    nested: frozenset[str]


@functools.cache
def _py_calls(path: Path) -> _PyCalls:
    """PATH's `_PyCalls`, read once per file. A file that does not read as
    Python calls nothing."""
    tree = _parsed(path) or ast.Module(body=[], type_ignores=[])
    functions: dict[str, ast.AST] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # A definition runs no body on import, and neither does the main guard.
    top = [
        n
        for n in tree.body
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not (isinstance(n, ast.If) and "__main__" in ast.unparse(n.test))
    ]
    return _PyCalls(
        frozenset(functions),
        {name: frozenset(_called(node, functions)) for name, node in functions.items()},
        frozenset(_called(ast.Module(body=top, type_ignores=[]), functions)),
        frozenset(
            node.name
            for node in _py_nodes(path)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name not in functions
        ),
    )


def _names_used(path: Path, stems: set[str]) -> set[str]:
    """The names that the file PATH takes from a module named in STEMS. They
    are `from STEM import x`, and `m.x` for each name `m` that an import binds
    to a STEM."""
    index = _py_names(path)
    names, bound = set(), set()
    for node in index.imports:
        module = node.module if isinstance(node, ast.ImportFrom) else None
        if (module or "").rsplit(".", 1)[-1] in stems:
            names |= {alias.name for alias in node.names}
        bound |= {
            alias.asname or alias.name
            for alias in node.names
            if alias.name.rsplit(".", 1)[-1] in stems
        }
    return names.union(*(index.attributes.get(name, ()) for name in bound))


def _reached(module: Path, named: set[str]) -> set[str]:
    """NAMED, with every module-level function of MODULE that a NAMED function
    calls at any depth. Code at module level runs on import, so it and each
    function it calls count. A method or a nested function is reached by calls
    this graph cannot follow, so it counts too. A `*` import names every
    function."""
    index = _py_calls(module)
    functions = index.functions
    named = named | (functions if "*" in named else set())
    reached = named | {"<module>"} | index.nested
    pending = list((named | index.top_calls) & functions)
    reached |= set(pending)
    while pending:
        new = index.calls[pending.pop()] - reached
        reached |= new
        pending += new
    return reached


def _literal_tail(node: ast.expr) -> tuple[ast.expr, tuple[str, ...]]:
    """NODE, read through `str()`, as the base of its `/` chain and the
    literal parts after that base."""
    if isinstance(node, ast.Call) and name_of(node.func) == "str" and node.args:
        return _literal_tail(node.args[0])
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and isinstance(node.right.value, str)
    ):
        base, parts = _literal_tail(node.left)
        return base, (*parts, node.right.value)
    return node, ()
