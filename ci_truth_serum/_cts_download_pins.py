"""Find each download in a shell namespace, and the pins and digest checks that fix its bytes."""

import functools
import posixpath
import re
import sys
from pathlib import Path
from typing import NamedTuple, Protocol

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_arguments,
    _inside_definition,
    iter_nodes,
    node_text,
    program_name,
    redirect_parts,
    unquote,
)
from _cts_cache_scope import PIN_NAME as _PIN_NAME  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import MESSAGE_PREFIX  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_step_reach import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    body_start,
    callable_words,
    _executed,
    _launched,
    Namespace,
    tokens,
    Unit,
)


_DOWNLOADERS = frozenset({"curl", "wget"})
_URL = re.compile(r"^https?://")
_VERSION_LITERAL = re.compile(r"(?<![\w.])v?(?P<version>\d+\.\d+(?:\.\d+)*)(?![\w])")
_DIGEST_LITERAL = re.compile(r"\b[0-9a-f]{64}(?:[0-9a-f]{64})?\b")
_RUNNER_VARIABLE = re.compile(r"^(?:GITHUB|RUNNER)_")
# The suffix a checksum file adds to the name of the file it vouches for.
_CHECKSUM_SUFFIX = re.compile(r"\.(?:sha(?:1|224|256|384|512)(?:sums?)?|b2|asc)$")

# The checksum tools whose `-c` mode refuses any bytes but the pinned ones.
_DIGEST_TOOLS = re.compile(r"sha(?:1|224|256|384|512)sum|shasum|b2sum")
_CHECK_FLAG = re.compile(r"^(?:--check|-[A-Za-z]*c[A-Za-z]*)$")
# The nodes around a checksum command that carry its stdin.
_CHECK_SCOPES = frozenset({"pipeline", "redirected_statement"})
# The nodes a checksum command's output passes through on its way to a
# comparison or an assignment, and the operators that compare it.
_HASH_OUTPUT_PATH = frozenset(
    {
        "redirected_statement",
        "pipeline",
        "command_substitution",
        "string",
        "concatenation",
    }
)
_COMPARE_OPERATORS = frozenset({"==", "=", "!="})

# The short flags of curl and wget that take no value. Only these may come
# before a value flag in one word. In `-Ttool.tgz`, `tool.tgz` is the value.
_CURL_BARE = "fsSLkqvIiOjJgN46l0123nRpZ#GBaMV:"
_WGET_BARE = "qvcNrkKmpbxSdF46EHLV"
# The flags that name the output file: `-fsSLo FILE`, `-o/tmp/t`, `-qO-`.
_OUTPUT_FLAGS = {
    "curl": (re.compile(rf"^-[{_CURL_BARE}]*o(?P<value>.*)$"), "--output"),
    "wget": (re.compile(rf"^-[{_WGET_BARE}]*O(?P<value>.*)$"), "--output-document"),
}

# The bash nodes whose value a command computes.
_COMPUTED_WORDS = frozenset(
    {"command_substitution", "process_substitution", "arithmetic_expansion"}
)


class Fetch(NamedTuple):
    """One download. PINS: the words a cache key may carry to name it.
    SOURCES: the files a `hashFiles()` key may hash. OUTPUTS: the fixed paths of
    the bytes. OUTPUT_NAMES: relative paths in a directory that is not fixed.
    INSTALLER: the package manager, or empty. MOVING: an install with no pin."""

    what: str
    pins: frozenset[str]
    sources: frozenset[str]
    outputs: frozenset[str]
    output_names: frozenset[str] = frozenset()
    installer: str = ""
    moving: bool = False


def _callees(namespace: Namespace) -> dict[str, frozenset[str]]:
    """Each function, mapped to the functions that its body may call."""
    defined = namespace.functions.keys()
    return {
        name: frozenset().union(*(_body_words(body) & defined for body, _ in bodies))
        for name, bodies in namespace.functions.items()
    }


@functools.cache
def _body_words(body: Node) -> frozenset[str]:
    """The words that may call a function in BODY. The cache serves shared files."""
    return frozenset(
        word for command in _executed(body) for word in callable_words(command)
    )


def _callers_of(
    found: set[str] | frozenset[str], callees: dict[str, frozenset[str]]
) -> frozenset[str]:
    """FOUND, and each function that calls one of them at any depth."""
    found = set(found)
    changed = True
    while changed:
        before = len(found)
        found |= {name for name, called in callees.items() if called & found}
        changed = len(found) != before
    return frozenset(found)


class _NodeTest(Protocol):
    """A question about one syntax node."""

    def __call__(self, node: Node, /) -> bool: ...


class _BodyTest(Protocol):
    """A question about one function body."""

    def __call__(self, body: Node, /) -> bool: ...


def _functions_running(
    namespace: Namespace, callees: dict[str, frozenset[str]], runs: _BodyTest
) -> frozenset[str]:
    """The functions with a body that RUNS accepts, directly or through a call."""
    seeds = {
        name
        for name, bodies in namespace.functions.items()
        if any(runs(body) for body, _ in bodies)
    }
    return _callers_of(seeds, callees)


@functools.cache
def _body_downloads(body: Node) -> bool:
    """True when a command the function BODY runs runs curl or wget."""
    return any(_runs_downloader(command) for command in _executed(body))


@functools.cache
def _body_hashing(body: Node) -> tuple[bool, tuple[Node, ...]]:
    """Whether BODY names a checksum tool, and its commands with an expanded program."""
    named, expanded = False, []
    for command in _executed(body):
        args = command_arguments(command)
        if _names_digest_tool(command):
            named = True
        elif args and _expansion_word(args[0]) is not None:
            expanded.append(command)
    return named, tuple(expanded)


def _ancestor(node: Node, kind: str) -> Node | None:
    """The innermost node of type KIND above NODE, if any."""
    scope = node.parent
    while scope is not None and scope.type != kind:
        scope = scope.parent
    return scope


def _enclosing_function(node: Node) -> str | None:
    """The name of the innermost function whose body holds NODE, if any."""
    scope = _ancestor(node, "function_definition")
    name = scope.child_by_field_name("name") if scope is not None else None
    return node_text(name) if name is not None else None


def _downloads(command: Node, downloaders: frozenset[str]) -> bool:
    """True when COMMAND runs curl or wget, or calls one of DOWNLOADERS."""
    return _runs_downloader(command) or not downloaders.isdisjoint(
        callable_words(command)
    )


@functools.lru_cache(maxsize=65536)
def _runs_downloader(command: Node) -> bool:
    """True when COMMAND holds curl or wget anywhere, so `sudo curl` counts."""
    return any(program_name(word) in _DOWNLOADERS for word in tokens(command))


def _expanded_names(node: Node) -> set[str]:
    """The variables NODE expands, minus the runner's own context variables."""
    names = set()
    for expansion in iter_nodes(node, "simple_expansion", "expansion"):
        for name in iter_nodes(expansion, "variable_name"):
            text = node_text(name)
            if not _RUNNER_VARIABLE.match(text) and not text.isdigit():
                names.add(text)
    return names


def _literals(text: str) -> set[str]:
    """The versions and digests written in TEXT."""
    return set(_VERSION_LITERAL.findall(text)) | set(_DIGEST_LITERAL.findall(text))


def _is_pin_name(name: str, value: str | None) -> bool:
    """True when NAME says pin, or its fixed VALUE holds a version or digest."""
    return bool(_PIN_NAME.search(name)) or bool(value and _literals(value))


def _followed(nodes: list[Node], namespace: Namespace) -> set[str]:
    """The variables NODES expand, followed through their assignments."""
    names: set[str] = set()
    pending = [name for node in nodes for name in _expanded_names(node)]
    while pending:
        name = pending.pop()
        if name in names:
            continue
        names.add(name)
        for assignment, _ in namespace.assignments.get(name, []):
            pending += _expanded_names(assignment)
    return names


def _pins_of(nodes: list[Node], namespace: Namespace, unit: Unit) -> set[str]:
    """The versions, digests and pin variables in NODES that a cache key may carry.
    `version="${TOOL_VERSION#v}"` also lets a key name `TOOL_VERSION`."""
    names = _followed(nodes, namespace)
    values = {name: namespace.variable(name, unit) for name in names}
    pins = {name for name, value in values.items() if _is_pin_name(name, value)}
    texts = [node_text(node) for node in nodes]
    texts += [namespace.value(node, unit) or "" for node in nodes]
    texts += [value or "" for value in values.values()]
    for text in texts:
        pins |= _literals(text)
    return pins


def _reads(value: Node | None) -> list[tuple[Node | None, list[Node]]]:
    """Each command in VALUE with its arguments and `<` targets. `$(<f)` pairs None."""
    if value is None:
        return []
    found: list[tuple[Node | None, list[Node]]] = [
        (command, _file_words(command, ("<",), "0"))
        for command in iter_nodes(value, "command")
    ]
    for substitution in iter_nodes(value, "command_substitution"):
        if targets := _substituted_files(substitution):
            found.append((None, targets))
    return found


def _substituted_files(substitution: Node) -> list[Node]:
    """The file a `$(<f)` SUBSTITUTION reads, which runs no command."""
    return [
        target
        for child in substitution.named_children
        if child.type == "file_redirect"
        and (target := child.child_by_field_name("destination")) is not None
    ]


def _expansion_word(word: Node) -> Node | None:
    """The expansion WORD is, alone or as the one part of a string."""
    if word.type == "string" and len(word.named_children) == 1:
        word = word.named_children[0]
    return word if word.type in ("simple_expansion", "expansion") else None


def _array_programs(word: Node, namespace: Namespace) -> set[str] | None:
    """The programs that an array word such as `"${SHA_ARGV[@]}"` names, or None.
    Each assignment must start with the program. A `+=` only appends options."""
    word = _expansion_word(word)
    if word is None:
        return None
    names = list(iter_nodes(word, "variable_name"))
    assignments = namespace.assignments.get(node_text(names[0]), []) if names else []
    programs = set()
    for assignment, _ in assignments:
        if any(child.type == "+=" for child in assignment.children):
            continue
        value = assignment.child_by_field_name("value")
        if value is None or value.type != "array" or not value.named_children:
            return None
        programs.add(program_name(node_text(value.named_children[0])))
    return programs or None


def _hashes_in(namespace: Namespace) -> _BodyTest:
    """A `_BodyTest`: True when the body runs a checksum tool."""

    def test(body: Node) -> bool:
        named, expanded = _body_hashing(body)
        return named or any(_runs_digest_tool(c, namespace) for c in expanded)

    return test


@functools.cache
def _names_digest_tool(command: Node) -> bool:
    """True when COMMAND's own program word is a checksum tool."""
    words = tokens(command)
    return bool(words) and bool(_DIGEST_TOOLS.fullmatch(program_name(words[0])))


def _runs_digest_tool(command: Node, namespace: Namespace) -> bool:
    """True when COMMAND runs a checksum tool by name or through an array."""
    if _names_digest_tool(command):
        return True
    args = command_arguments(command)
    if not args:
        return False
    programs = _array_programs(args[0], namespace)
    return bool(programs) and all(_DIGEST_TOOLS.fullmatch(p) for p in programs)


class _Floats:
    """Asks whether a value comes from a download, such as `$(curl …/t.sha256)`.
    Such a digest changes with the bytes, so a check against it pins nothing.
    A digest from a committed file stays a pin. Assignments are followed, but
    an argument inside a substitution is no part of the value."""

    def __init__(self, namespace: Namespace, downloaders: frozenset[str]):
        self.namespace = namespace
        self.downloaders = downloaders
        # A command no walk runs (in a function nothing calls) reads nothing.
        self.units = {command.id: unit for command, unit in namespace.executed}
        # Only curl and wget count, because a downloader function's argument
        # often names a tool. A computed name matches by its variable (`"$sums"`).
        # A positional parameter matches nothing: `$2` differs per function.
        self.downloaded = {
            name
            for name in _written_names(namespace.executed, namespace, frozenset())
            if not name.startswith("$")
        } | {
            name
            for command, _ in namespace.executed
            if _runs_downloader(command)
            for name in _held_variables(_output_words(command))
        }

    def __call__(self, node: Node, unit: Unit) -> bool:
        """True when NODE, read in UNIT, holds a value a download gives."""
        values, followed, pending = [(node, unit)], set(), _direct_names(node)
        while pending:
            name = pending.pop()
            followed.add(name)
            for assignment, owner in self.namespace.assignments.get(name, []):
                value = assignment.child_by_field_name("value")
                if value is not None:
                    values.append((value, owner))
                    pending |= _direct_names(value) - followed
        return any(
            self._substitution_reads(substitution, owner)
            for value, owner in values
            for substitution in iter_nodes(value, "command_substitution")
        )

    def _substitution_reads(self, substitution: Node, unit: Unit) -> bool:
        """True when SUBSTITUTION reads a download, by a command or as `$(<f)`."""
        files = _substituted_files(substitution)
        return self._names_a_download(files, unit) or any(
            self._reads_a_download(command, owner)
            for command in iter_nodes(substitution, "command")
            if (owner := self.units.get(command.id)) is not None
        )

    def _reads_a_download(self, command: Node, unit: Unit) -> bool:
        """True when COMMAND downloads, asks a remote, or reads a downloaded file."""
        if _downloads(command, self.downloaders) or _asks_a_remote(command):
            return True
        return self._names_a_download(_file_words(command, ("<",), "0"), unit)

    def _names_a_download(self, nodes: list[Node], unit: Unit) -> bool:
        """True when one of NODES names a downloaded file. A URL names no file."""
        files = [
            node
            for node in nodes
            if not _URL.match(_spelled(node, self.namespace, unit))
        ]
        names = _base_names(files, self.namespace, unit) | _held_variables(files)
        return bool(names & self.downloaded)

    def feeds(self, checker: Node, scope: Node, unit: Unit) -> bool:
        """True when the digests that the `sha256sum -c` CHECKER reads in SCOPE float.
        The checksum file, a command that pipes in, a printed line or a here-string
        can carry them. Only the values of a printed line are followed."""
        if self._names_a_download(_file_words(checker, ("<",), "0"), unit):
            return True
        for command in iter_nodes(scope, "command"):
            words = tokens(command)
            if command.id == checker.id or not words:
                continue
            if MESSAGE_PREFIX.match(words[0]):
                if any(self(arg, unit) for arg in command_arguments(command)[1:]):
                    return True
            elif self._reads_a_download(command, unit):
                return True
        return any(
            self(child, unit)
            for here in iter_nodes(scope, "herestring_redirect")
            for child in here.named_children
        )


def _file_words(
    command: Node, operators: tuple[str, ...], descriptor: str
) -> list[Node]:
    """The arguments and redirect targets of COMMAND that may name a file."""
    return command_arguments(command)[1:] + _redirect_targets(
        command, operators, descriptor
    )


def _output_words(command: Node) -> list[Node]:
    """The words after a separate output flag of COMMAND, and its stdout targets.
    A value attached to its flag is never one whole variable."""
    words = tokens(command)
    program = next((p for w in words if (p := program_name(w)) in _OUTPUT_FLAGS), "")
    if not program:
        return []
    short, long = _OUTPUT_FLAGS[program]
    args = command_arguments(command)
    found = [
        node
        for flag, node in zip(words, args[1:])
        if flag == long or ((match := short.match(flag)) and not match["value"])
    ]
    return found + _redirect_targets(command, _WRITE_OPERATORS, "1")


def _direct_names(node: Node) -> set[str]:
    """The variables NODE expands outside every command substitution."""
    names = set()
    for expansion in iter_nodes(node, "simple_expansion", "expansion"):
        between, parent = [], expansion.parent
        while parent is not None and parent.id != node.id:
            between.append(parent.type)
            parent = parent.parent
        if "command_substitution" not in [*between, node.type]:
            names |= _expanded_names(expansion)
    return names


def _held_variables(nodes: list[Node]) -> set[str]:
    """`$NAME` for each of NODES that is one whole named variable."""
    held = set()
    for node in nodes:
        if node.type == "string" and len(node.named_children) == 1:
            node = node.named_children[0]
        names = list(iter_nodes(node, "variable_name"))
        plain = node.type in ("simple_expansion", "expansion") and len(names) == 1
        if plain and node_text(node) in (
            f"${node_text(names[0])}",
            f"${{{node_text(names[0])}}}",
        ):
            held.add(f"${node_text(names[0])}")
    return held


def _asks_a_remote(command: Node) -> bool:
    """True when COMMAND reads a remote: any `gh` command, or `git ls-remote`."""
    words = _launched(tokens(command))
    name = program_name(words[0] or "") if words else ""
    return name == "gh" or (name == "git" and "ls-remote" in words[1:])


def _against_a_value(expression: Node, hashed: _NodeTest, floats: _NodeTest) -> bool:
    """True when EXPRESSION compares a HASHED side with a fixed value.
    Neither `!= ""` nor a value that FLOATS is a digest check."""
    operator = expression.child_by_field_name("operator")
    if operator is None or operator.type not in _COMPARE_OPERATORS:
        return False
    left = expression.child_by_field_name("left")
    right = expression.child_by_field_name("right")
    if left is None or right is None:
        return False
    return any(
        hashed(side) and unquote(node_text(other)) != "" and not floats(other)
        for side, other in ((left, right), (right, left))
    )


def _compares(test: Node, name: str, floats: _NodeTest) -> bool:
    """True when TEST compares the variable NAME with a fixed value."""
    return any(
        _against_a_value(expression, lambda side: name in _expanded_names(side), floats)
        for expression in iter_nodes(test, "binary_expression")
    )


def _comparison_scopes(command: Node, unit: Unit, floats: _NodeTest) -> list[Node]:
    """The nodes that compare the output of COMMAND, the input file's node first.
    `[[ "$(sha256sum <f)" == "$want" ]]` gives its test. `got="$(sha256sum f)"`
    gives the assignment, then each test of `$got` in the same body or file."""
    node, substituted = command, False
    while node.parent is not None and node.parent.type in _HASH_OUTPUT_PATH:
        node = node.parent
        substituted |= node.type == "command_substitution"
    parent = node.parent
    if not substituted or parent is None:
        return []
    if parent.type == "binary_expression":
        test = _ancestor(node, "test_command")
        compared = _against_a_value(parent, lambda side: side.id == node.id, floats)
        return [test] if test is not None and compared else []
    if parent.type != "variable_assignment":
        return []
    name = node_text(parent.child_by_field_name("name"))
    region = _ancestor(parent, "function_definition")
    scope = region.child_by_field_name("body") if region is not None else unit.root
    tests = [
        test
        for test in iter_nodes(scope, "test_command")
        if not _inside_definition(test, scope) and _compares(test, name, floats)
    ]
    return [parent, *tests] if tests else []


def _digest_checks(
    namespace: Namespace, hashers: frozenset[str], floats: _Floats
) -> list[tuple[Node, Unit]]:
    """The digest checks, each as the nodes that hold its digest and file name.
    A `sha256sum -c` check is its pipeline, because stdin carries both. A
    comparison of a hash from a tool or HASHERS needs a value that does not FLOAT."""
    found = []
    for command, unit in namespace.executed:
        words = tokens(command)
        if not words:
            continue
        tool = _runs_digest_tool(command, namespace)
        if tool and any(_CHECK_FLAG.match(word) for word in words[1:]):
            scope = command
            while scope.parent is not None and scope.parent.type in _CHECK_SCOPES:
                scope = scope.parent
            if not floats.feeds(command, scope, unit):
                found.append((scope, unit))
        elif tool or words[0] in hashers:
            floats_here = functools.partial(floats, unit=unit)
            found += [
                (scope, unit)
                for scope in _comparison_scopes(command, unit, floats_here)
            ]
    return found


def _checked_names(checks: list[tuple[Node, Unit]], namespace: Namespace) -> set[str]:
    """The base names of the files the checks name, in arguments, here-strings and
    stdin. `sha256sum -c tool.tgz.sha256` names `tool.tgz` too."""
    names = set()
    for scope, unit in checks:
        nodes = [
            node
            for command in iter_nodes(scope, "command")
            for node in command_arguments(command)[1:]
        ]
        nodes += [
            child
            for here in iter_nodes(scope, "herestring_redirect")
            for child in here.named_children
        ]
        nodes += [
            destination
            for redirect in iter_nodes(scope, "file_redirect")
            if redirect_parts(redirect).operator == "<"
            and (destination := redirect.child_by_field_name("destination"))
        ]
        names |= {
            name
            for base in _base_names(nodes, namespace, unit)
            for name in (base, _CHECKSUM_SUFFIX.sub("", base))
        }
    return names


def _base_names(nodes: list[Node], namespace: Namespace, unit: Unit) -> set[str]:
    """The base names of the words NODES spell, minus options and stdin."""
    return {
        posixpath.basename(word)
        for node in nodes
        for word in _spelled(node, namespace, unit).split()
        if not word.startswith("-")
    }


def _spelled(
    node: Node,
    namespace: Namespace,
    unit: Unit,
    following: frozenset[str] = frozenset(),
    unknown: str | None = None,
) -> str:
    """NODE's fixed value, else its unquoted text. A variable with one assignment
    spells it. A loop over URLs spells its first item. Any other expansion is
    `$NAME`, or UNKNOWN when it is set. FOLLOWING stops a cycle."""
    value = namespace.value(node, unit)
    if value is not None:
        return value
    if node.type in ("simple_expansion", "expansion"):
        name_node = next(iter_nodes(node, "variable_name"), None)
        if name_node is None:
            return node_text(node) if unknown is None else unknown
        name = node_text(name_node)
        assignments = namespace.assignments_at(name, node)
        default = _unset_default(node)
        if default is not None and not namespace.sets(name):
            return "".join(
                _spelled(part, namespace, unit, following, unknown) for part in default
            )
        plain = node_text(node).strip() in (f"${name}", f"${{{name}}}")
        if plain and name not in following and len(assignments) == 1:
            assignment, owner = assignments[0]
            assigned = assignment.child_by_field_name("value")
            if assigned is not None:
                return _spelled(assigned, namespace, owner, following | {name}, unknown)
        items = namespace.loop_items(name, node) if plain and not assignments else None
        if items and all(_URL.match(item) for item in items):
            return items[0]  # a loop over hosts: one stands for every pass
        return f"${name}" if unknown is None else unknown
    if unknown is not None and node.type in _COMPUTED_WORDS:
        return unknown
    if node.type not in ("string", "concatenation"):
        return unquote(node_text(node))
    raw, base = node.text or b"", node.start_byte
    start = 1 if node.type == "string" else 0
    end = len(raw) - start
    pieces = []
    for child in node.named_children:
        if child.type == "string_content":
            continue
        pieces += [raw[start : body_start(child) - base].decode()]
        pieces += [_spelled(child, namespace, unit, following, unknown)]
        start = child.end_byte - base
    pieces.append(raw[start:end].decode())
    return "".join(pieces)


def _unset_default(expansion: Node) -> list[Node] | None:
    """The parts of the default in `${X:-default}` or `${X-default}`, or None."""
    inner = expansion.children[1:-1]
    if (
        len(inner) < 2
        or inner[0].type != "variable_name"
        or node_text(inner[1]) not in (":-", "-")
    ):
        return None
    return inner[2:]


_WRITE_OPERATORS = (">", ">>", ">|")


def _redirect_targets(
    command: Node, operators: tuple[str, ...], descriptor: str
) -> list[Node]:
    """The targets of the redirects of COMMAND with OPERATORS on DESCRIPTOR.
    A redirect with no number written counts too."""
    parent = command.parent
    if parent is None or parent.type != "redirected_statement":
        return []
    return [
        target
        for child in parent.children
        if child.type == "file_redirect"
        and (parts := redirect_parts(child)).operator in operators
        and parts.descriptor in (None, descriptor)
        and (target := child.child_by_field_name("destination")) is not None
    ]


def _stdout_redirects(command: Node) -> set[str]:
    """The files COMMAND's `>`/`>>` redirects write its stdout to."""
    found = {
        unquote(node_text(target))
        for target in _redirect_targets(command, _WRITE_OPERATORS, "1")
    }
    return found - {""}


class _Shell(NamedTuple):
    """The facts that every command in a namespace shares. VERIFIERS download and
    check a digest in one body, and CHECKED_DOWNLOADERS adds their callers."""

    namespace: Namespace
    callees: dict[str, frozenset[str]]
    downloaders: frozenset[str]
    verifiers: frozenset[str]
    checked_downloaders: frozenset[str]
    digest_pins: frozenset[str]
    function_digest_pins: dict[str, frozenset[str]]
    checked_names: frozenset[str]


def _written_names(
    commands: list[tuple[Node, Unit]], namespace: Namespace, downloaders: frozenset[str]
) -> set[str]:
    """The base names that the downloads in COMMANDS may write, in arguments or
    stdout. They are spelled as `_checked_names` spells them, so the two compare."""
    return {
        name
        for command, unit in commands
        if _downloads(command, downloaders)
        for name in _base_names(
            command_arguments(command)[1:]
            + _redirect_targets(command, _WRITE_OPERATORS, "1"),
            namespace,
            unit,
        )
    }


def _shell_context(namespace: Namespace) -> _Shell:
    callees = _callees(namespace)
    downloaders = _functions_running(namespace, callees, _body_downloads)
    hashers = _functions_running(namespace, callees, _hashes_in(namespace))
    checks = _digest_checks(namespace, hashers, _Floats(namespace, downloaders))
    pins: set[str] = set()
    by_function: dict[str, frozenset[str]] = {}
    checked: dict[str, set[str]] = {}
    for node, unit in checks:
        found = _pins_of([node], namespace, unit)
        pins |= found
        name = _enclosing_function(node)
        if name is None:
            continue
        by_function[name] = by_function.get(name, frozenset()) | found
        if name in downloaders:
            checked.setdefault(name, set()).update(
                _checked_names([(node, unit)], namespace)
            )
    # The check must name a file that a download in the same body writes.
    # Every caller also downloads, so the closure stays inside DOWNLOADERS.
    verifiers = frozenset(
        name
        for name, names in checked.items()
        if names
        & _written_names(namespace.function_commands(name), namespace, downloaders)
    )
    return _Shell(
        namespace,
        callees,
        downloaders,
        verifiers,
        _callers_of(verifiers, callees),
        frozenset(pins),
        by_function,
        frozenset(_checked_names(checks, namespace)),
    )


def _digest_pinned(url: str, outputs: frozenset[str], shell: _Shell) -> bool:
    """True when URL is http(s) and a digest check names the download's file.
    A download with no readable output, such as `curl … | jq`, pins nothing."""
    if not _URL.match(url):
        return False
    names = {posixpath.basename(output) for output in outputs}
    return bool(names & shell.checked_names)


class _CheckedCall(NamedTuple):
    """A call of a checking downloader function. ENCLOSING is None at top level."""

    command: Node
    unit: Unit
    called: frozenset[str]
    pins: frozenset[str]
    enclosing: str | None


class _CallChains:
    """The checked calls, indexed by callee and by holder. CHECKING: the checkers."""

    def __init__(self, calls: list[_CheckedCall], checking: frozenset[str]):
        self.checking = checking
        self.by_callee: dict[str, list[_CheckedCall]] = {}
        self.by_holder: dict[str | None, list[_CheckedCall]] = {}
        for call in calls:
            self.by_holder.setdefault(call.enclosing, []).append(call)
            for name in call.called:
                self.by_callee.setdefault(name, []).append(call)
        self._above: dict[str, bool] = {}
        self._covered: dict[frozenset[str], bool] = {}

    def pinned_above(self, name: str | None) -> bool:
        """True when a call of NAME, or of a checker above it, carries a pin."""
        if name not in self.checking:
            return False
        if name not in self._above:
            self._above[name] = False  # a call cycle adds no pin
            self._above[name] = any(
                call.pins or self.pinned_above(call.enclosing)
                for call in self.by_callee.get(name, [])
            )
        return self._above[name]

    def covered(self, call: _CheckedCall) -> bool:
        """True when CALL carries a pin, or each checked call under it is covered."""
        if call.pins:
            return True
        if call.called not in self._covered:
            self._covered[call.called] = False  # a call cycle covers nothing
            inner = [c for name in call.called for c in self.by_holder.get(name, [])]
            self._covered[call.called] = bool(inner) and all(
                self.covered(c) for c in inner
            )
        return self._covered[call.called]

    def reports(self, call: _CheckedCall) -> bool:
        """True when CALL reports its download. No call above it carries a pin. It
        carries one, or it is outermost and a download under it lacks a pin."""
        if self.pinned_above(call.enclosing):
            return False
        if call.pins:
            return True
        return call.enclosing not in self.checking and not self.covered(call)
