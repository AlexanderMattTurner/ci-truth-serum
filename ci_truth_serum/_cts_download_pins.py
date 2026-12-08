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
# before a value flag in one word: in `-Ttool.tgz` the letters after `-T`
# are its value, so the word holds no `-o`.
_CURL_BARE = "fsSLkqvIiOjJgN46l0123nRpZ#GBaMV:"
_WGET_BARE = "qvcNrkKmpbxSdF46EHLV"
# curl's and wget's flags that name the file the download writes. A short flag
# closes a cluster (`-fsSLo FILE`) or carries its value (`-o/tmp/t`, `-qO-`).
_OUTPUT_FLAGS = {
    "curl": (re.compile(rf"^-[{_CURL_BARE}]*o(?P<value>.*)$"), "--output"),
    "wget": (re.compile(rf"^-[{_WGET_BARE}]*O(?P<value>.*)$"), "--output-document"),
}

# The bash nodes whose value a command computes.
_COMPUTED_WORDS = frozenset(
    {"command_substitution", "process_substitution", "arithmetic_expansion"}
)


class Fetch(NamedTuple):
    """One download a step causes.

    WHAT names it for the message. PINS are the words a cache key may carry to
    name it: variable names, versions, digests. SOURCES are the repo-relative
    files a `hashFiles()` key may hash to name it. OUTPUTS are the paths the
    bytes land at, as far as the text fixes them. OUTPUT_NAMES are the
    relative paths the bytes land at in a directory the text does not fix.
    INSTALLER is the package manager that makes the fetch, empty for a
    download. MOVING is True for an install from a moving index, which has
    no pin."""

    what: str
    pins: frozenset[str]
    sources: frozenset[str]
    outputs: frozenset[str]
    output_names: frozenset[str] = frozenset()
    installer: str = ""
    moving: bool = False


def _callees(namespace: Namespace) -> dict[str, frozenset[str]]:
    """Each function the namespace defines, mapped to the functions its body
    may call."""
    defined = namespace.functions.keys()
    return {
        name: frozenset().union(*(_body_words(body) & defined for body, _ in bodies))
        for name, bodies in namespace.functions.items()
    }


@functools.cache
def _body_words(body: Node) -> frozenset[str]:
    """The words the commands a function BODY runs may call a function by,
    read once per body: a shared file's functions sit in many namespaces."""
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
    """The functions with a body that RUNS accepts, directly or through
    another such function. With `_body_downloads`,
    `pinned_curl() { curl … "$url"; }` is one."""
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
    """Whether a command the function BODY runs names a checksum tool, and
    the commands whose program is an expansion, which only a namespace can
    read. Read once per body."""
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
    """True when COMMAND runs curl or wget, or calls a function DOWNLOADERS
    names."""
    return _runs_downloader(command) or not downloaders.isdisjoint(
        callable_words(command)
    )


@functools.lru_cache(maxsize=65536)
def _runs_downloader(command: Node) -> bool:
    """True when COMMAND holds a curl or wget word at any position, so a
    leading wrapper (`sudo curl …`, `retry wget …`) does not hide it."""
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
    """True when the variable NAME holds a pin: its name says so, or VALUE, its
    fixed value, carries a version or digest."""
    return bool(_PIN_NAME.search(name)) or bool(value and _literals(value))


def _followed(nodes: list[Node], namespace: Namespace) -> set[str]:
    """The variables NODES expand, and each variable an assignment of one of
    them expands, to a fixed point."""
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
    """The words a cache key may carry to name what NODES pin: each version or
    digest written in them, and each pin variable they expand. A variable
    assigned from another one adds that one too, so `version="${TOOL_VERSION#v}"`
    lets a key name `TOOL_VERSION`."""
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
    """Each command in VALUE with the words that may name a file it reads, its
    arguments and its `<` targets. A `$(<f)` runs no command, so it pairs
    None with its target."""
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
    """The programs a command word that expands one array may name:
    `"${SHA_ARGV[@]}"` names `sha256sum` when each assignment of `SHA_ARGV` is
    an array that starts with it. A `+=` only appends options, so it names no
    program. None when the word is anything else."""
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
    """A `_BodyTest`: True when the function body runs a checksum tool, read
    as `_runs_digest_tool` reads a command in NAMESPACE."""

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
    """True when COMMAND runs a checksum tool: by name, or through an array
    that holds the tool and its options."""
    if _names_digest_tool(command):
        return True
    args = command_arguments(command)
    if not args:
        return False
    programs = _array_programs(args[0], namespace)
    return bool(programs) and all(_DIGEST_TOOLS.fullmatch(p) for p in programs)


class _Floats:
    """Asks whether a value comes from a download. A digest that the run
    downloads (`want="$(curl …/latest/t.sha256)"`, `$(cat t.sha256)` after a
    curl writes that file, or `$(gh api …)`) changes with the bytes it vouches
    for, so a check against it pins nothing. A digest read from a committed
    file (`want="$(pinned_sha256 kata)"`) is fixed by the tree, and stays a
    pin. A variable is followed through each assignment it takes its value
    from, so `sha="${line%% *}"` floats when `line` does. A variable that is
    only an argument inside a substitution (`$(pinned_sha256 "$tool")`) is
    no part of the value, so it is not followed."""

    def __init__(self, namespace: Namespace, downloaders: frozenset[str]):
        self.namespace = namespace
        self.downloaders = downloaders
        # A command no walk runs (in a function nothing calls) reads nothing.
        self.units = {command.id: unit for command, unit in namespace.executed}
        # Only curl and wget count: an argument of a downloader function
        # (`fetch_verified kata …`) names a tool as often as a file. A name
        # only the run decides matches by the variable that holds it
        # (`-o "$sums"` and `grep x "$sums"`), and a positional parameter
        # matches nothing, since `$2` in two functions is two values.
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
        """True when SUBSTITUTION reads a download: through a command it runs,
        or as `$(<f)`, which runs none and reads F."""
        files = _substituted_files(substitution)
        return self._names_a_download(files, unit) or any(
            self._reads_a_download(command, owner)
            for command in iter_nodes(substitution, "command")
            if (owner := self.units.get(command.id)) is not None
        )

    def _reads_a_download(self, command: Node, unit: Unit) -> bool:
        """True when COMMAND downloads, asks a remote, or reads a file a
        download writes."""
        if _downloads(command, self.downloaders) or _asks_a_remote(command):
            return True
        return self._names_a_download(_file_words(command, ("<",), "0"), unit)

    def _names_a_download(self, nodes: list[Node], unit: Unit) -> bool:
        """True when one of NODES names a file a download writes. A URL names
        no file on disk, though its last segment may match one."""
        files = [
            node
            for node in nodes
            if not _URL.match(_spelled(node, self.namespace, unit))
        ]
        names = _base_names(files, self.namespace, unit) | _held_variables(files)
        return bool(names & self.downloaded)

    def feeds(self, checker: Node, scope: Node, unit: Unit) -> bool:
        """True when the digests the `sha256sum -c` CHECKER reads come from a
        download. SCOPE is the pipeline or redirected statement around it.
        They do when the checksum file it names is one a download writes,
        when a command that pipes into it reads a download, or when a printed
        line or a here-string carries a value that floats. A printed line
        names the file it checks too, so only its values are followed."""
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
    """COMMAND's argument words and the targets of its redirects with one of
    OPERATORS on DESCRIPTOR: the words that may name a file it touches."""
    return command_arguments(command)[1:] + _redirect_targets(
        command, operators, descriptor
    )


def _output_words(command: Node) -> list[Node]:
    """The words that name the file the curl or wget COMMAND writes: the value
    after a separate output flag (`-o "$sums"`), and each stdout redirect
    target. A value attached to its flag is never one whole variable."""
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
    """The variables NODE expands outside every command substitution in it:
    the ones its value is made of."""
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
    """`$NAME` for each of NODES that is one whole named variable (`"$sums"`,
    `${sums}`). Positional and special parameters are left out."""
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
    """True when COMMAND reads a remote: every `gh` subcommand asks GitHub,
    and `git ls-remote` asks a remote which commit a ref names now."""
    words = _launched(tokens(command))
    name = program_name(words[0] or "") if words else ""
    return name == "gh" or (name == "git" and "ls-remote" in words[1:])


def _against_a_value(expression: Node, hashed: _NodeTest, floats: _NodeTest) -> bool:
    """True when EXPRESSION compares, with `==`, `=` or `!=`, a side that
    HASHED accepts against a fixed value. `!= ""` accepts every file a
    checksum tool prints a line for, and a value that FLOATS changes with
    the download, so neither is a digest check."""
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
    """True when the `[[ ]]` or `[ ]` TEST compares the variable NAME with a
    fixed value."""
    return any(
        _against_a_value(expression, lambda side: name in _expanded_names(side), floats)
        for expression in iter_nodes(test, "binary_expression")
    )


def _comparison_scopes(command: Node, unit: Unit, floats: _NodeTest) -> list[Node]:
    """The nodes that compare what the hashing COMMAND prints, with the node
    that names its input file first. Two shapes count:
    `[[ "$(sha256sum <f)" == "$want" ]]` comes back as its test, and
    `got="$(sha256sum f)"` comes back as that assignment and each test that
    compares `$got` and runs where the assignment runs: in the same function
    body, or at the top level of the same file."""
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
    """The digest checks the namespace runs, each as the nodes that hold its
    digest and its file name:
      * a `sha256sum -c` style command, as the pipeline or redirected statement
        around it, since the digest and the file name usually arrive on stdin;
      * a comparison of what a checksum tool, or a function HASHERS names,
        prints for a file with a value that does not FLOAT
        (`_comparison_scopes` lists the two shapes)."""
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
    """The base names of the files the digest checks name, as far as the text
    fixes them, from argument words, here-strings and stdin redirects:
    `echo "$SHA  tool" | sha256sum -c -` names `tool`,
    `sha256sum -c tool.tgz.sha256` names `tool.tgz` through its checksum file,
    and `[[ "$(sha256sum <tool)" == "$SHA" ]]` names `tool`."""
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
    """NODE's value when the text fixes it. Otherwise its text after quote
    removal. A variable with one assignment spells that assignment, so
    `D="$HOME/bin"` makes `$D/tool` read `$HOME/bin/tool`. A loop variable
    whose every item is a URL spells its first item. Any other expansion
    is spelled `$NAME`, so one variable reads the same in an output flag and
    in a here-string, or UNKNOWN when it is set. FOLLOWING holds the names
    being spelled, to stop a cycle."""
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
    """The parts of the default in `${X:-default}` or `${X-default}`, or None
    for any other expansion. The shell uses the default when no file assigns X
    and the step environment does not set it."""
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
    """The files COMMAND's redirects name, for each redirect with one of
    OPERATORS on the stream DESCRIPTOR names (that number, or none written):
    `<f` reads stdin ("0") and `>f` writes stdout ("1")."""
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
    """What a namespace knows that every command in it shares: the functions
    each function calls, its downloader functions, the functions whose own
    body downloads a file and checks its digest, those functions with every
    function that calls them, the pins its digest checks read (all of them,
    and by the function whose body holds the check), and the base names of
    the files those checks name."""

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
    """The base names of the files the downloads among COMMANDS may write:
    each argument word of a command that runs curl or wget or calls a
    function DOWNLOADERS names, and each file its stdout goes to. They are
    spelled as `_checked_names` spells a check's files, so the two compare."""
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
    # The check names a file that a download in the same body writes, so a
    # check of some other file, in that body or a sibling, pins nothing. Every
    # caller of such a function also downloads, so the closure stays inside
    # DOWNLOADERS.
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
    """True when the namespace checks a digest that can be this download's: the
    URL is an http(s) address, and a check names the file the download writes.
    A download with no output the text can read (`curl … | jq`, or a call to a
    downloader function that writes where its body decides) pins nothing."""
    if not _URL.match(url):
        return False
    names = {posixpath.basename(output) for output in outputs}
    return bool(names & shell.checked_names)


class _CheckedCall(NamedTuple):
    """A command that calls a downloader function that checks a digest: the
    checking functions it CALLS, the PINS its arguments carry, and the
    function whose body holds it (None at the top level)."""

    command: Node
    unit: Unit
    called: frozenset[str]
    pins: frozenset[str]
    enclosing: str | None


class _CallChains:
    """The checked calls of one namespace, indexed by each function they call
    and by the function whose body holds them. CHECKING names the downloader
    functions that check a digest."""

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
        """True when a call of the checking function NAME, or of a checking
        function that holds such a call, carries a pin."""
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
        """True when CALL names the pin of each download under it: it carries
        a pin itself, or the functions it calls hold checked calls and every
        one of them is covered."""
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
        """True when CALL is the site that reports its download: no call above
        it names a pin, and it carries a pin itself, or it is the outermost
        call and some download under it has no call that names a pin."""
        if self.pinned_above(call.enclosing):
            return False
        if call.pins:
            return True
        return call.enclosing not in self.checking and not self.covered(call)
