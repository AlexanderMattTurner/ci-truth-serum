"""Read where a shell download writes its bytes, and which packages an install command takes."""

import functools
import posixpath
import re
import sys
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_arguments,
    iter_nodes,
    node_text,
    program_name,
)
from _cts_cache_scope import home  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_download_pins import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _CURL_BARE,
    _OUTPUT_FLAGS,
    _runs_downloader,
    _spelled,
    _stdout_redirects,
    _URL,
    _WGET_BARE,
)
from _cts_step_reach import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _launched,
    Namespace,
    tokens,
)
from check_versionless_install import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _APT_PROGRAMS,
    _find_install,
    NODE,
    _PIP_ALIAS,
    spec_scan,
    writes_outside_the_lockfile,
)


# The home directories a GitHub job runs in: the hosted runner's user, root,
# and the home a container job gets.
_HOMES = ("~", "/home/runner", "/root", "/github/home")

# A version that is not a version: the registry still resolves it fresh, so the
# download has no stable cache key and this lint must leave it alone.
_FLOATING = re.compile(r"[=@](?:latest|next|stable|\*|main|master)$", re.IGNORECASE)
# The nodes whose body runs only on some runs: a `list` is `a && b` or `a || b`.
_CONDITIONAL_NODES = frozenset(
    {
        "if_statement",
        "elif_clause",
        "else_clause",
        "case_item",
        "while_statement",
        "for_statement",
        "c_style_for_statement",
    }
)
# The commands that copy a file's bytes to another path.
_COPIERS = frozenset({"cp", "install", "mv"})
# curl's `-O` writes the URL's last path segment. The letters after it do
# not matter: `-OH x` still writes that file.
_REMOTE_NAME = re.compile(rf"^(?:-[{_CURL_BARE}]*O|--remote-name$)")
# curl's and wget's flags that name the directory the file lands in.
_DIRECTORY_FLAGS = {
    "curl": (None, "--output-dir"),
    "wget": (re.compile(rf"^-[{_WGET_BARE}]*P(?P<value>.*)$"), "--directory-prefix"),
}


def _flag_values(words: list[str], spelled: list[str], short, long: str) -> list[str]:
    """The values WORDS give the flag spelled SHORT (a pattern with a `value`
    group, or None) or LONG, in order: `-o FILE`, `-o/tmp/t`, `--output FILE`
    and `--output=FILE`. Each value comes from SPELLED, the words' values."""
    found = []
    for index, (word, value) in enumerate(zip(words, spelled)):
        after = spelled[index + 1] if index + 1 < len(words) else None
        match = short.match(word) if short is not None else None
        if word == long or (match and not match["value"]):
            if after is not None:
                found.append(after)
        elif word.startswith(long + "=") or match:
            prefix = word[: match.start("value")] if match else long + "="
            found.append(value.removeprefix(prefix))
    return found


def _outputs(command: Node, words: list[str], spelled: list[str]) -> set[str]:
    """The files a curl or wget COMMAND writes: from its output flag, from the
    URL's last segment (curl's `-O`, wget with no `-O`), in the directory its
    directory flag names, or from a stdout redirect."""
    program = next((p for w in words if (p := program_name(w)) in _OUTPUT_FLAGS), "")
    if program not in _OUTPUT_FLAGS:
        return set()
    named = set(_flag_values(words, spelled, *_OUTPUT_FLAGS[program]))
    remote = (
        any(_REMOTE_NAME.match(w) for w in words) if program == "curl" else not named
    )
    if remote:
        named |= {posixpath.basename(url) for url in spelled if _URL.match(url)}
    # Both tools honour the last directory flag only.
    directories = _flag_values(words, spelled, *_DIRECTORY_FLAGS[program])
    if directories:
        named = {
            name if name.startswith("/") or name == "-" else f"{directories[-1]}/{name}"
            for name in named
        }
    return named | _stdout_redirects(command)


def _placed(
    outputs: set[str], root_path: Path, directory: Path | None
) -> tuple[frozenset[str], frozenset[str]]:
    """OUTPUTS as paths a cache `path:` can name: absolute, under `~`, or
    relative to the workspace ROOT_PATH. A relative output lands in DIRECTORY.
    The second set holds each relative output whose directory the text does
    not fix: DIRECTORY is None, or the path is a variable only the run knows."""
    placed, names = set(), set()
    root = str(root_path)
    for output in outputs:
        out = posixpath.normpath(home(output))
        if out == root or out.startswith(root + "/"):
            placed.add(posixpath.relpath(out, root))
        elif out.startswith(("/", "~")):
            placed.add(out)
        elif directory is None or out.startswith("$"):
            names.add(out)
        else:
            cwd = posixpath.normpath(str(directory))
            if cwd == root or cwd.startswith(root + "/"):
                cwd = posixpath.relpath(cwd, root)
            placed.add(posixpath.normpath(posixpath.join(cwd, out)))
    return frozenset(placed), frozenset(names)


# The install flags that move an installer's store: pip's and uv's
# `--cache-dir`, and npm's `--cache`.
_STORE_FLAGS = ("--cache-dir", "--cache")


def _store_flag(words: list[str]) -> str:
    """The store that a flag in WORDS names, when the text fixes it, else the
    empty string."""
    for at, word in enumerate(words):
        flag, equals, value = word.partition("=")
        if flag in _STORE_FLAGS:
            value = value if equals else (words[at + 1] if at + 1 < len(words) else "")
            return "" if value.startswith("$") else value
    return ""


def _at_each_home(store: str) -> set[str]:
    """STORE at each of _HOMES when it lies under `~`, else STORE alone."""
    if not store.startswith("~/"):
        return {store} if store else set()
    return {home + store[1:] for home in _HOMES}


def _held_paths(command: Node, spelled: list[str]) -> set[str]:
    """Where a call to a downloader function may leave its bytes: each
    absolute path among its arguments (`pinned_fetch /tmp/c/t.tgz URL`). Its
    body decides where it writes, and a path it is handed is where a cache
    can find them. A curl or wget command says where it writes in its flags."""
    if _runs_downloader(command):
        return set()
    return {word for word in spelled[1:] if word.startswith(("/", "~", "$HOME/"))}


def _copies(paths: set[str], namespace: Namespace) -> set[str]:
    """PATHS plus each path a `cp`, `install` or `mv` in NAMESPACE copies one
    of them to, followed to a fixed point. `curl -o "$work/t" …` and then
    `install "$work/t" "$cache/t"` leave the bytes where a cache of `$cache`
    holds them."""
    copies = _copy_commands(namespace)
    found, pending = set(paths), True
    while pending:
        pending = False
        for sources, target in copies:
            copied = sources & found
            if copied and target not in found:
                found.add(target)
                found |= {posixpath.join(target, posixpath.basename(s)) for s in copied}
                pending = True
    return found


@functools.cache
def _copy_commands(namespace: Namespace) -> list[tuple[frozenset[str], str]]:
    """(sources, target) of each copy NAMESPACE runs, read once per namespace:
    every download in it asks."""
    copies = []
    for command, unit in namespace.executed:
        words = tokens(command)
        launched = _launched(words)
        if not launched or program_name(launched[0] or "") not in _COPIERS:
            continue
        nodes = command_arguments(command)[len(words) - len(launched) + 1 :]
        named = [_spelled(node, namespace, unit) for node in nodes]
        named = [word for word in named if not word.startswith("-")]
        if len(named) >= 2:
            copies.append((frozenset(named[:-1]), named[-1]))
    return copies


@functools.cache
def _command_install(command: Node) -> "_Install":
    """`_install_specs` of COMMAND's own words, read once per command: a
    shared file's commands run in many namespaces."""
    return _install_specs(tokens(command), command_arguments(command))


class _Install(NamedTuple):
    """The INSTALLER of one install command, its PINNED specs, and its MOVING
    specs."""

    installer: str
    pinned: list[str]
    moving: list[str]


def _install_specs(words: list[str], args: list) -> _Install:
    """The installer of the install invocation in WORDS, its pinned package
    specs, and the specs that take a moving index: a spec with no version,
    or with a version that is not one (`pkg@latest`). An install with a
    moving spec gets different bytes on a later run, so it has no pinned
    specs."""
    invocation = _find_install(words)
    if not invocation:
        return _Install("", [], [])
    family, index = invocation
    if family == NODE and not writes_outside_the_lockfile(words, index):
        # A local install is covered by the lockfile and setup-node's cache.
        return _Install("", [], [])
    pinned, unpinned = spec_scan(args[index:], family)
    # A spec that opens with an expansion (`"$@"`, `${ARGS[@]}`) names no
    # package the text fixes, so it is no download this lint can name.
    fixed = [spec for spec in pinned if not spec.startswith("$")]
    moving = unpinned + [spec for spec in fixed if _FLOATING.search(spec)]
    if moving:
        return _Install(_installer(words, index), [], moving)
    return _Install(_installer(words, index), fixed, [])


def _with_array_elements(
    args: list[Node], namespace: Namespace
) -> tuple[list[Node], set[int]]:
    """ARGS with each argument that expands a whole array (`"${specs[@]}"`)
    replaced by the elements the array's assignments give it, and the ids of
    the elements only some runs add. Thus `specs+=("ruff==$V")` and then
    `pip install "${specs[@]}"` installs `ruff==$V`. An array that one
    assignment sets to anything but a list stays as written. An assignment
    under a condition or in a loop adds its elements only on some runs:
    `case "$tool" in pre-commit) specs+=(…)` adds its element only on the
    runs that pass `pre-commit`, so the text does not fix that the install
    fetches it. Such an element that names no version still makes the
    install float."""
    expanded, sometimes = [], set()
    for node in args:
        elements = _array_elements(node, namespace)
        if elements is None:
            expanded.append(node)
            continue
        for element, conditional in elements:
            expanded.append(element)
            if conditional:
                sometimes.add(element.id)
    return expanded, sometimes


def _whole_array(word: Node) -> str | None:
    """The array WORD expands whole (`"${NAME[@]}"`, `${NAME[*]}`), or None."""
    if word.type == "string" and len(word.named_children) == 1:
        word = word.named_children[0]
    names = list(iter_nodes(word, "variable_name")) if word.type == "expansion" else []
    name = node_text(names[0]) if names else ""
    if not name or node_text(word) not in (f"${{{name}[@]}}", f"${{{name}[*]}}"):
        return None
    return name


@functools.cache
def _expands_an_array(command: Node) -> bool:
    """True when an argument of COMMAND expands a whole array, so only the
    namespace knows its words."""
    return any(_whole_array(word) is not None for word in command_arguments(command))


def _array_elements(word: Node, namespace: Namespace) -> list[tuple[Node, bool]] | None:
    """The elements of the array WORD expands whole, across every assignment
    of it, each with whether its assignment is conditional. None when WORD is
    not such an expansion."""
    name = _whole_array(word)
    if name is None:
        return None
    elements = []
    for assignment, _ in namespace.assignments.get(name, []):
        value = assignment.child_by_field_name("value")
        if value is None or value.type != "array":
            return None
        conditional = _conditional(assignment)
        elements += [(element, conditional) for element in value.named_children]
    return elements


def _conditional(node: Node) -> bool:
    """True when NODE runs only on some runs of the body that holds it: under
    an `if`, a `case` item, a loop, or after `&&` or `||`. The command before
    the operator always runs."""
    child, parent = node, node.parent
    while parent is not None and parent.type not in ("function_definition", "program"):
        if parent.type in _CONDITIONAL_NODES:
            return True
        if parent.type == "list" and parent.named_children[0].id != child.id:
            return True
        child, parent = parent, parent.parent
    return False


def _installer(words: list[str], index: int) -> str:
    """The package manager of an install whose command words end at INDEX:
    `uv` for `uv pip install` and `uv tool install`, `yarn` for `yarn global
    add`, and `pip` for `pip3 install` or `python -m pip install`."""
    first = words[index - 3] if index >= 3 else ""
    if first in ("uv", "yarn"):
        return first
    # apt options may stand between the program and its verb.
    apt = [word for word in words[: index - 1] if word in _APT_PROGRAMS]
    if apt:
        return apt[-1]
    second = program_name(words[index - 2])
    return "pip" if _PIP_ALIAS.match(second) else second
