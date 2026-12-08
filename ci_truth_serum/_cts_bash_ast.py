"""Shared tree-sitter-bash parsing for the shell lints.

The real grammar shows each lint what bash runs, such as a pipe in a heredoc or
a nested `$()`. A missing binding raises ImportError.
"""

import re
from collections.abc import Sequence
from functools import lru_cache
from typing import NamedTuple

import tree_sitter_bash
from tree_sitter import Language, Node, Parser


class PathologicalInputError(ValueError):
    """Raised for input that makes tree-sitter allocate quadratically. A skip
    would pass input that an adversary controls."""


class UnparseableShellError(ValueError):
    """Raised when the grammar cannot parse a file. Fixes for tree-sitter-bash 0.25.1:
    * `${x%]*}` / `${x%%]*}` — write `${x%"]"*}`.
    * `$((10#$x))`, `((8#$m & 8#77))` — use a variable, or drop the base.
    * `[^]]` in `[[ =~ ]]` — hold the regex in a variable.
    """


# Chained pipeline stages cost quadratic memory (20k stages: about 3.3 GB), and
# then the C parser segfaults. Real scripts hold a few dozen `|` bytes.
_MAX_PIPE_BYTES = 2_000

# The 0.25 C scanner can segfault on a codepoint at or above U+10000. The fold to
# U+FFFD replaces one character with one, so character indices and lines hold.
# Bash reads U+FFFD as a word character too, so the fold moves no verdict.
_REPLACEMENT = "\ufffd"
_SUPPLEMENTARY = re.compile("[\U00010000-\U0010ffff]")


def _neutralize_supplementary(script: str) -> str:
    """SCRIPT with each codepoint at or above U+10000 replaced by U+FFFD, one for one."""
    if _SUPPLEMENTARY.search(script) is None:
        return script
    return _SUPPLEMENTARY.sub(lambda _: _REPLACEMENT, script)


# `lru_cache` gives a caller `cache_clear`.
@lru_cache(maxsize=1)
def _parser() -> Parser:
    return Parser(Language(tree_sitter_bash.language()))


# The cache keeps the file tree while a lint parses fragments such as `bash -c`.
@lru_cache(maxsize=32)
def parse(script: str) -> Node:
    """The root node of SCRIPT as bash, shared by every lint, so never mutate it.
    Too many pipes or nested negations raise ``PathologicalInputError``."""
    if script.count("|") > _MAX_PIPE_BYTES:
        raise PathologicalInputError(
            f"input carries more than {_MAX_PIPE_BYTES} pipe bytes; "
            "tree-sitter-bash allocates quadratically on chained pipelines, so "
            "parsing it could exhaust memory. Split the file or reduce the "
            "pipeline chain to lint it."
        )
    source = bytearray(_neutralize_supplementary(script).encode("utf-8"))
    return _hold_negations(source, _parser().parse(bytes(source)).root_node)


# A nested `! {` shows only once its parent's `!` is blanked: one parse per level.
_MAX_NEGATION_ROUNDS = 32

_COMPOUND_OPENERS = frozenset({"{", "if", "while", "until", "for", "select", "case"})


def _hold_negations(source: bytearray, root: Node) -> Node:
    """ROOT, or SOURCE reparsed so each `!` on a compound command gets its real
    tree. Offsets stay. `! { a; }` becomes `! ( a; )`, and other such `!` become
    blanks. ROOT stands when the rewrite adds an error."""
    found, probe, tree = [], bytearray(source), root
    for _ in range(_MAX_NEGATION_ROUNDS + 1):
        unheld = _unheld_negations(tree, probe)
        if not unheld:
            break
        found += unheld
        for bang, _ in unheld:
            probe[bang] = ord(" ")
        tree = _parser().parse(bytes(probe)).root_node
    else:
        raise PathologicalInputError(
            f"input nests more than {_MAX_NEGATION_ROUNDS} negated compound "
            "commands (`! { ! {`); each level costs one more parse. Flatten the "
            "nesting to lint it."
        )
    if not found:
        return root
    closers = {
        g.start_byte: g.end_byte - 1 for g in iter_nodes(tree, "compound_statement")
    }
    for bang, opener in found:
        closer = closers.get(opener) if source[opener] == ord("{") else None
        if closer is None or probe[closer] != ord("}"):
            source[bang] = ord(" ")
        else:
            source[opener], source[closer] = ord("("), ord(")")
    held = _parser().parse(bytes(source)).root_node
    return root if held.has_error and not root.has_error else held


def _unheld_negations(root: Node, probe: bytearray) -> list[tuple[int, int]]:
    """(`!` offset, operand offset) for each `!` under ROOT on a compound command
    that the grammar read as a plain command."""
    found = []
    for negation in iter_nodes(root, "negated_command"):
        operands = negation.named_children
        if not operands or operands[0].type != "command":
            continue
        name = next((c for c in operands[0].children if c.type == "command_name"), None)
        bang = negation.start_byte
        # Only a lone `!` negates (`!{` is a word). The loop blanks only a `!`,
        # so this test also keeps it finite.
        if probe[bang : bang + 2] not in (b"! ", b"!\t") or name is None:
            continue
        if (node_text(name).split() or [""])[0] in _COMPOUND_OPENERS:
            found.append((bang, name.start_byte))
    return found


def assert_parseable(script: str) -> None:
    r"""Raise `UnparseableShellError` when the grammar cannot read SCRIPT.

    Use it only for a whole FILE: fragments and `${{ … }}` blocks do not parse.
    """
    root = parse(script)
    if root.has_error:
        line, byte_offset = _first_error_location(root, script)
        raise UnparseableShellError(
            f"the bash grammar could not parse this file (first unparsed "
            f"construct near line {line}, byte offset {byte_offset}). Fix the "
            "syntax (see UnparseableShellError for known triggers and their "
            "behaviour-identical rewrites), or add this file to the shell "
            "checks' exclude: pattern in .pre-commit-config.yaml if it is not "
            "real bash."
        )


def _first_error_location(root: Node, script: str) -> tuple[int, int]:
    """1-based line and SCRIPT byte offset of the first ERROR or missing node.
    ROOT indexes the folded text, so the map goes through the character index."""
    candidates = [
        (node.start_point[0] + 1, node.start_byte)
        for node in iter_nodes(root, "ERROR")
        if node.type == "ERROR"
    ]
    candidates += [
        (node.start_point[0] + 1, node.start_byte) for node in _walk_missing(root)
    ]
    line, safe_byte_offset = min(candidates, default=(1, 0))
    safe = _neutralize_supplementary(script)
    char_index = _char_index_at_byte(safe, safe_byte_offset)
    return line, len(script[:char_index].encode("utf-8"))


def _char_index_at_byte(safe: str, byte_offset: int) -> int:
    """The character index in SAFE whose UTF-8 encoding starts at BYTE_OFFSET."""
    total = 0
    for index, char in enumerate(safe):
        if total >= byte_offset:
            return index
        total += len(char.encode("utf-8"))
    return len(safe)


def _walk_missing(node: Node):
    """Every `is_missing` descendant: tree-sitter marks an omitted token so."""
    stack = [node]
    while stack:
        current = stack.pop()
        if current.is_missing:
            yield current
        stack.extend(current.children)


def code_children(node: Node) -> list[Node]:
    """NODE's children without comments, which can sit between `||` and its operand."""
    return [child for child in node.children if child.type != "comment"]


def iter_all_nodes(node: Node):
    """Every descendant of NODE (inclusive), in source pre-order."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        # Reversed, so children pop left to right.
        stack.extend(reversed(current.children))


def iter_nodes(node: Node, *types: str):
    """Each descendant of NODE (inclusive) whose ``type`` is in TYPES, in order."""
    want = set(types)
    return (current for current in iter_all_nodes(node) if current.type in want)


def is_arithmetic_command(node: Node) -> bool:
    """True for `(( … ))`, which fails with 1. A brace group has its node type."""
    return (
        node.type == "compound_statement"
        and bool(node.children)
        and node.children[0].type == "(("
    )


# `command` child types that carry an argument VALUE: not `>&2`, not a bare
# `$(pwd)`. An addition changes verdicts.
ARGUMENT_TYPES = frozenset(
    {
        "word",
        "string",
        "raw_string",
        "concatenation",
        "number",
        "simple_expansion",
        "expansion",
    }
)


# Leaf types that separate list items. A trailing comment speaks for the item it ends.
SEPARATORS = frozenset({";", "&", ";;", ","})


def opening_lines(root: Node) -> frozenset[int]:
    """The 1-based lines whose last token opens a construct that continues onto
    the next line. The JS grammar uses it too."""
    last: dict[int, Node] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "comment":
            continue
        if node.child_count == 0:
            row = node.start_point[0]
            if row not in last or node.start_byte > last[row].start_byte:
                last[row] = node
        stack.extend(node.children)
    return frozenset(
        row + 1
        for row, leaf in last.items()
        if leaf.type not in SEPARATORS
        and leaf.parent is not None
        and leaf.parent.end_point[0] > row
    )


def node_text(node: Node) -> str:
    """NODE's source text, decoded from the bytes tree-sitter indexes."""
    return node.text.decode("utf-8", "replace")


def unquote(raw: str) -> str:
    """RAW after bash's quote removal: `/dev/"null"` reads `/dev/null`, and
    `"$HOME"` reads `$HOME`. RAW that is not one word loses one pair of quotes."""
    if not any(char in raw for char in "\"'\\"):
        return raw
    word = _word(raw)
    if word is not None:
        return _quote_removed(word)
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


# Not `parse`'s cache: one entry per word would evict the shared file trees.
@lru_cache(maxsize=4096)
def _word(raw: str) -> Node | None:
    """RAW's node when the grammar reads it as one argument of `:`, else None.
    Input that `parse` refuses or that crashes the C parser gives None."""
    if _SUPPLEMENTARY.search(raw) is not None or raw.count("|") > _MAX_PIPE_BYTES:
        return None
    root = _parser().parse(f": {raw}".encode("utf-8")).root_node
    if root.has_error or root.named_child_count != 1:
        return None
    command = root.named_children[0]
    if command.type != "command" or command.child_count != 2:
        return None
    argument = command.children[1]
    if (argument.start_byte, argument.end_byte) != (2, 2 + len(raw.encode("utf-8"))):
        return None
    return argument


# Outside quotes a backslash keeps the next character, and `\<newline>` is
# removed. Inside double quotes it does so only before these characters.
_BACKSLASH = re.compile(r"\\(?P<char>.)", re.DOTALL)
_DOUBLE_QUOTED_BACKSLASH = re.compile(r'\\(?P<char>[$`"\\\n])')


def _kept(match: re.Match[str]) -> str:
    return "" if match["char"] == "\n" else match["char"]


def _quote_removed(node: Node) -> str:
    """The word NODE after quote removal. An expansion part keeps its text."""
    text = node_text(node)
    if node.type == "word":
        return _BACKSLASH.sub(_kept, text)
    if node.type == "raw_string":
        return text[1:-1]
    # `$'…'` escapes are not decoded, so such a word keeps its text.
    if node.type == "ansi_c_string" and "\\" not in text:
        return text[2:-1]
    if node.type == "string":
        return _string_removed(node)
    if node.type == "concatenation":
        return "".join(map(_quote_removed, node.children))
    return text


def _string_removed(node: Node) -> str:
    """The `"…"` NODE after quote removal, read from the gaps between expansions:
    no child holds a newline or a lone `$`."""
    raw = node.text or b""
    base = node.start_byte
    pieces = []
    start = 1
    for child in node.named_children:
        if child.type != "string_content":
            pieces.append(_literal(raw[start : child.start_byte - base]))
            pieces.append(node_text(child))
            start = child.end_byte - base
    pieces.append(_literal(raw[start:-1]))
    return "".join(pieces)


def _literal(text: bytes) -> str:
    """TEXT, a run of double-quoted literal text, after quote removal."""
    return _DOUBLE_QUOTED_BACKSLASH.sub(_kept, text.decode("utf-8", "replace"))


class RedirectParts(NamedTuple):
    """A `file_redirect`'s pieces. The descriptor is None for the default. The
    destination is unquoted, or "" when absent."""

    descriptor: "str | None"
    operator: str
    destination: str


# `{name}>file` makes bash pick a free descriptor and store its number in NAME.
_BRACE_DESCRIPTOR = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


def _argument_descriptor(redirect: Node) -> "str | None":
    """The `{name}` or `0` that the grammar reads as the command's last argument
    when no space precedes the redirect."""
    before = redirect.prev_sibling
    if before is not None and before.type == "command" and before.children:
        before = before.children[-1]
    if before is None or before.end_byte != redirect.start_byte:
        return None
    text = node_text(before)
    if _BRACE_DESCRIPTOR.fullmatch(text) or (before.type == "number" and text == "0"):
        return text
    return None


def redirect_parts(redirect: Node) -> RedirectParts:
    """(descriptor, operator, destination) of a ``file_redirect``.

    The destination is the token right AFTER the operator: the node of
    `foo >/dev/null "a;b"` also holds the string."""
    children = redirect.children
    index = next((i for i, c in enumerate(children) if not c.is_named), None)
    descriptor = next(
        (node_text(c) for c in children if c.type == "file_descriptor"), None
    ) or _argument_descriptor(redirect)
    if index is None:
        return RedirectParts(descriptor, "", "")
    after = children[index + 1] if index + 1 < len(children) else None
    destination = "" if after is None else unquote(node_text(after))
    return RedirectParts(descriptor, children[index].type, destination)


def own_redirects(node: Node) -> list[Node]:
    """NODE's `file_redirect` children, plus those inside a `heredoc_redirect`
    child (`cat <<EOF >f`). A deeper redirect belongs to another command."""
    found = []
    for child in node.children:
        if child.type == "file_redirect":
            found.append(child)
        elif child.type == "heredoc_redirect":
            found += [c for c in child.children if c.type == "file_redirect"]
    return found


def apply_redirect(streams: dict[str, str], redirect: RedirectParts) -> None:
    """Point STREAMS where bash points them after REDIRECT; replay in source order.
    "" is inherited, "-" is closed. `>&` with no descriptor or number acts as `&>`."""
    descriptor, operator, destination = redirect
    duplicate = operator in (">&", "<&") and destination.isdigit()
    default = "0" if operator.startswith("<") else "1"
    if operator in ("&>", "&>>") or (
        operator == ">&" and not (descriptor or duplicate)
    ):
        streams["1"] = streams["2"] = destination
    elif operator in (">", ">>", ">|"):
        streams[descriptor or "1"] = destination
    elif duplicate:
        streams[descriptor or default] = streams.get(destination, "")
    elif operator in (">&-", "<&-"):
        streams[descriptor or default] = "-"


def program_name(word: str) -> str:
    """WORD unquoted and without directories: `/usr/bin/timeout` reads `timeout`."""
    return unquote(word).rsplit("/", 1)[-1]


# Programs that only name the command after them (`which docker`).
_LOOKUP_PROGRAMS = frozenset({"type", "which", "hash", "whereis"})
# The builtins of bash 5.2, from `compgen -b`. `builtin` runs only these.
BASH_BUILTINS = frozenset(
    {".", ":", "[", "alias", "bg", "bind", "break", "builtin", "caller", "cd"}
    | {"command", "compgen", "complete", "compopt", "continue", "declare"}
    | {"dirs", "disown", "echo", "enable", "eval", "exec", "exit", "export"}
    | {"false", "fc", "fg", "getopts", "hash", "help", "history", "jobs"}
    | {"kill", "let", "local", "logout", "mapfile", "popd", "printf", "pushd"}
    | {"pwd", "read", "readarray", "readonly", "return", "set", "shift"}
    | {"shopt", "source", "suspend", "test", "times", "trap", "true", "type"}
    | {"typeset", "ulimit", "umask", "unalias", "unset", "wait"}
)


def _prefix_options(words: Sequence[str]) -> tuple[list[str], list[str]]:
    """The options after WORDS[0], and the words after them. `--` ends the
    options, and a lone `-` is no option."""
    options: list[str] = []
    rest = list(words[1:])
    while rest and unquote(rest[0]).startswith("-") and unquote(rest[0]) != "-":
        option = unquote(rest.pop(0))
        if option == "--":
            break
        options.append(option)
    return options, rest


def is_lookup(words: Sequence[str]) -> bool:
    """Whether WORDS[0] names the words after it without running them. A
    `command` is a lookup when an option before its command holds `v` or `V`
    (`command -pv docker`). `command -p docker` still RUNS docker."""
    if not words:
        return False
    name = program_name(words[0])
    if name in _LOOKUP_PROGRAMS:
        return True
    options = _prefix_options(words)[0] if name == "command" else []
    return any({"v", "V"} & set(option[1:]) for option in options)


def unprefixed(words: Sequence[str]) -> list[str]:
    """The words WORDS runs past each `command` or `builtin`, or [] for
    `command -v`, an unknown option, or `builtin make`. Shell words only."""
    rest = list(words)
    while rest and unquote(rest[0]) in ("command", "builtin"):
        name = unquote(rest[0])
        options, rest = _prefix_options(rest)
        if any(name == "builtin" or set(o[1:]) - {"p"} for o in options):
            return []
        if name == "builtin" and rest and unquote(rest[0]) not in BASH_BUILTINS:
            return []
    return rest


def command_name(node: Node) -> str | None:
    """NODE's command word, None for no `command`, or `""` for `FOO=1 >out`."""
    if node.type != "command":
        return None
    for child in node.children:
        if child.type == "command_name":
            return node_text(child)
    return None


def command_arguments(command: Node) -> list[Node]:
    """A `command` node's name CHILDREN and argument nodes, in order, without
    redirects or assignments."""
    args: list[Node] = []
    for child in command.children:
        if child.type == "command_name":
            args.extend(child.children)
        elif child.type in ARGUMENT_TYPES:
            args.append(child)
    return args


def command_words(command: Node) -> list[str]:
    """COMMAND's name, as ONE word, and argument words, as written."""
    return [node_text(child) for child in word_nodes(command)]


def word_nodes(command: Node) -> list[Node]:
    """COMMAND's name node followed by its argument nodes, in source order."""
    return [
        child
        for child in command.children
        if child.type == "command_name" or child.type in ARGUMENT_TYPES
    ]


# Statements that branch on a condition. `until` parses as a `while_statement`.
CONDITION_STATEMENTS = frozenset({"if_statement", "elif_clause", "while_statement"})
# A condition ends at `then` (`if`, `elif`) or at a `do_group` (loops).
_CONDITION_END_TYPES = frozenset({"then", "do_group"})


def condition_parts(statement: Node) -> list[Node]:
    """The statements in STATEMENT's condition, by position: `elif_clause` has
    no `condition` field."""
    if statement.type not in CONDITION_STATEMENTS:
        return []
    parts: list[Node] = []
    for child in statement.children:
        if child.type in _CONDITION_END_TYPES:
            break
        if child.is_named:
            parts.append(child)
    return parts


def in_condition(node: Node) -> bool:
    """Whether NODE is a statement in its parent's condition."""
    parent = node.parent
    return parent is not None and any(
        part.id == node.id for part in condition_parts(parent)
    )


_GROUPS = frozenset({"compound_statement", "subshell"})


def status_carrier(node: Node) -> Node:
    """NODE, or the outermost statement whose exit status is NODE's: a group's
    last statement unless backgrounded, or a redirected statement's body."""
    while (parent := node.parent) is not None:
        if parent.type == "redirected_statement":
            body = parent.child_by_field_name("body")
            if body is None or body.id != node.id:
                break
        elif parent.type in _GROUPS:
            statements = [c for c in parent.named_children if c.type != "comment"]
            after = node.next_sibling
            if statements[-1].id != node.id or (
                after is not None and after.type == "&"
            ):
                break
        else:
            break
        node = parent
    return node


def condition_commands(root: Node, statements: frozenset[str]) -> list[Node]:
    """Each `command` at any depth in the condition of a STATEMENTS statement
    under ROOT, except in a function that the condition defines."""
    commands: list[Node] = []
    for statement in iter_nodes(root, *statements):
        for part in condition_parts(statement):
            commands.extend(
                command
                for command in iter_nodes(part, "command")
                if not _inside_definition(command, part)
            )
    return commands


def _inside_definition(node: Node, top: Node) -> bool:
    """Whether a `function_definition` sits between NODE and TOP (included)."""
    current: Node | None = node
    while current is not None and current.id != top.id:
        current = current.parent
        if current is not None and current.type == "function_definition":
            return True
    return False


# Every character `str.splitlines()` splits on. A bash comment can hold all but
# `\n`, and blanking keeps them, so line numbers agree.
_LINE_BOUNDARIES = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
_NOT_LINE_BOUNDARY = re.compile(
    "[^" + re.escape("".join(sorted(_LINE_BOUNDARIES))) + "]"
)


def comment_spans(script: str) -> list[tuple[int, int]]:
    """(start, end) CHARACTER offsets in SCRIPT of each bash ``comment`` node."""
    # The fold keeps character indices. Comments never nest, so one forward pass
    # decodes each byte gap once.
    safe = _neutralize_supplementary(script)
    encoded = safe.encode("utf-8")
    spans: list[tuple[int, int]] = []
    byte = char = 0
    for start_byte, end_byte in sorted(
        (n.start_byte, n.end_byte) for n in iter_nodes(parse(safe), "comment")
    ):
        start = char + len(encoded[byte:start_byte].decode("utf-8"))
        end = start + len(encoded[start_byte:end_byte].decode("utf-8"))
        spans.append((start, end))
        byte, char = end_byte, end
    return spans


def strip_comments(script: str) -> str:
    """SCRIPT with each bash ``comment`` blanked to spaces, lines kept."""
    pieces: list[str] = []
    char = 0
    for start, end in comment_spans(script):
        pieces.append(script[char:start])
        pieces.append(_NOT_LINE_BOUNDARY.sub(" ", script[start:end]))
        char = end
    pieces.append(script[char:])
    return "".join(pieces)
