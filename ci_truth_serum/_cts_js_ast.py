"""Shared tree-sitter parsing for the JavaScript/TypeScript-reading lints.

The comment-reading lints ask whether a `//` is a comment or part of a value.
A text scan reads `"https://x/y"` as a comment and misses a `/* … */` after
code. An opt-out inside a string literal would then disarm the lint. This
module gives those lints the real JavaScript and TypeScript grammars.

A missing grammar binding raises ImportError, so no lint passes with no parse.

The two input guards of `_cts_bash_ast` are not needed here. Measured on all
three grammars, 20k-deep nesting and 20k-stage operator chains parse in the
baseline memory. A codepoint at or above U+10000 lexes normally.
"""

from functools import lru_cache

import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

# Suffix -> grammar. The JavaScript grammar includes JSX. `.tsx` needs its own
# grammar, because TS reads `<T>` as a type assertion and TSX reads an element.
_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".jsx"})
_TS_SUFFIXES = frozenset({".ts", ".mts", ".cts"})
_TSX_SUFFIXES = frozenset({".tsx"})

_GRAMMARS = {
    **dict.fromkeys(_JS_SUFFIXES, tree_sitter_javascript.language),
    **dict.fromkeys(_TS_SUFFIXES, tree_sitter_typescript.language_typescript),
    **dict.fromkeys(_TSX_SUFFIXES, tree_sitter_typescript.language_tsx),
}


# One parser per grammar. `lru_cache` gives a caller `cache_clear` to drop them.
@lru_cache(maxsize=len(_GRAMMARS))
def _parser_for(grammar) -> Parser:
    return Parser(Language(grammar()))


def _suffix(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name[name.rindex(".") :].lower() if "." in name else ""


def is_js_source(path: str) -> bool:
    """True when PATH names JavaScript or TypeScript — the file classes this
    module has a grammar for."""
    return _suffix(path) in _GRAMMARS


def _parser(path: str) -> Parser:
    """The parser for PATH's grammar. Any other path raises, because a default
    grammar would read each TypeScript type annotation as an ERROR node."""
    suffix = _suffix(path)
    if suffix not in _GRAMMARS:
        raise ValueError(f"{path!r} is not a JavaScript/TypeScript path")
    return _parser_for(_GRAMMARS[suffix])


def parse(source: str, path: str) -> Node:
    """The root node of SOURCE parsed with the grammar PATH's suffix names.

    A syntax error becomes ``ERROR`` nodes, not an exception."""
    return _parser(path).parse(source.encode("utf-8")).root_node
