"""Shared tree-sitter parsing for the JavaScript/TypeScript-reading lints.

A text scan reads `"https://x/y"` as a comment, so it can find an opt-out in a
string. A missing grammar raises ImportError. The bash input guards are not
needed: deep nesting and astral codepoints parse normally here.
"""

from functools import lru_cache

import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

# `.tsx` needs its own grammar: TS reads `<T>` as a type assertion.
_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".jsx"})
_TS_SUFFIXES = frozenset({".ts", ".mts", ".cts"})
_TSX_SUFFIXES = frozenset({".tsx"})

_GRAMMARS = {
    **dict.fromkeys(_JS_SUFFIXES, tree_sitter_javascript.language),
    **dict.fromkeys(_TS_SUFFIXES, tree_sitter_typescript.language_typescript),
    **dict.fromkeys(_TSX_SUFFIXES, tree_sitter_typescript.language_tsx),
}


# One parser per grammar; `cache_clear` drops them.
@lru_cache(maxsize=len(_GRAMMARS))
def _parser_for(grammar) -> Parser:
    return Parser(Language(grammar()))


def _suffix(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name[name.rindex(".") :].lower() if "." in name else ""


def is_js_source(path: str) -> bool:
    """True when PATH names JavaScript or TypeScript."""
    return _suffix(path) in _GRAMMARS


def _parser(path: str) -> Parser:
    """The parser for PATH's grammar. Other paths raise: no default is safe."""
    suffix = _suffix(path)
    if suffix not in _GRAMMARS:
        raise ValueError(f"{path!r} is not a JavaScript/TypeScript path")
    return _parser_for(_GRAMMARS[suffix])


def parse(source: str, path: str) -> Node:
    """SOURCE's root node. A syntax error becomes ``ERROR`` nodes."""
    return _parser(path).parse(source.encode("utf-8")).root_node
