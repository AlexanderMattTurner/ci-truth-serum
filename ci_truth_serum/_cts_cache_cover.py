"""Decide if a cache key can name the pin of a download, and if a cache path can hold its bytes."""

import functools
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    node_text,
    PathologicalInputError,
    unquote,
)
from _cts_cache_scope import CacheScope  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_download_outputs import _HOMES  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_download_pins import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _DIGEST_LITERAL,
    Fetch,
)
from _cts_step_reach import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    definitions,
    load_shell,
)
from check_path_gate_deps import glob_to_regex  # noqa: E402,I001  # pylint: disable=wrong-import-position


_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


@functools.lru_cache(maxsize=4096)
def _pin_in_key(pin: str) -> re.Pattern[str]:
    """PIN as it can appear in a cache key. A version or digest is a literal
    token (`tool-2.7.0`). A variable name is a reference to a value the job
    sets: `env.TOOL_VERSION`, `vars.…`, `matrix.…` or `inputs.…`. A bare word
    in a key is text, so `version` in `deps-version-1` names no variable."""
    if _IDENTIFIER.fullmatch(pin) and not _DIGEST_LITERAL.fullmatch(pin):
        return re.compile(rf"\b(?:env|vars|matrix|inputs)\.{re.escape(pin)}(?!\w)")
    return re.compile(rf"(?<![\w.])v?{re.escape(pin)}(?!\w|\.\w)")


@functools.lru_cache(maxsize=4)
def _shell_files(root: Path) -> tuple[str, ...]:
    """The repo-relative path of every `.sh` and `.bash` file under ROOT."""
    return tuple(
        sorted(
            path.relative_to(root).as_posix()
            for suffix in (".sh", ".bash")
            for path in root.rglob(f"*{suffix}")
            if path.is_file()
        )
    )


@functools.lru_cache(maxsize=1024)
def _hashed_assignments(root: Path, pattern: str) -> frozenset[str]:
    """The variables the shell files a `hashFiles()` PATTERN matches assign. A
    key that hashes the file that sets a pin names that pin, even when the
    walk cannot tell which file a call like `source_pins "$1"` reads."""
    names: set[str] = set()
    if not pattern or pattern.startswith(("/", "!")):
        return frozenset()
    matcher = glob_to_regex(pattern)
    for rel in _shell_files(root):
        if not matcher.match(rel):
            continue
        try:
            tree = load_shell(root / rel)[1]
        except UnicodeDecodeError:
            continue  # bytes no shell step reads as a script set no pin
        names |= {name for name, _ in definitions(tree)[1]}
    return frozenset(names)


@functools.lru_cache(maxsize=1024)
def _assigned_literals(root: Path, name: str, files: frozenset[str]) -> frozenset[str]:
    """The literal values that FILES, repo-relative shell files, assign NAME: the
    assigned text, where it holds no expansion. FILES are the ones the fetch reads,
    so only the value the download uses counts. A generated file such as
    `tool-versions.sh` carries the value its source file holds, which is how a key
    that hashes the source (`config/tool-pins/k3s.json`) names the pin.

    A file the parser refuses gives no value, which leaves the fetch uncovered:
    the safe direction."""
    values: set[str] = set()
    for rel in sorted(files):
        try:
            tree = load_shell(root / rel)[1]
        except (OSError, UnicodeDecodeError, PathologicalInputError):
            continue
        for assigned, node in definitions(tree)[1]:
            value = node.child_by_field_name("value")
            text = unquote(node_text(value)) if assigned == name and value else ""
            if text and not any(char in text for char in "$`"):
                values.add(text)
    return frozenset(values)


@functools.lru_cache(maxsize=4)
def _repo_files(root: Path) -> tuple[tuple[str, Path], ...]:
    """(repo-relative path, path) of every file under ROOT, `.git` left out."""
    found = []
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = sorted(d for d in subdirectories if d != ".git")
        base = Path(directory)
        prefix = base.relative_to(root).as_posix() + "/" if base != root else ""
        found += [(prefix + name, base / name) for name in sorted(names)]
    return tuple(found)


@functools.lru_cache(maxsize=1024)
def _hashed_text(root: Path, pattern: str) -> str:
    """The text of every file under ROOT that a `hashFiles()` PATTERN matches."""
    if not pattern or pattern.startswith(("/", "!")):
        return ""
    matcher = glob_to_regex(pattern)
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for rel, path in _repo_files(root)
        if matcher.match(rel)
    )


# A path part the text does not fix: a variable, or a glob a cache path holds.
_UNFIXED_PART = re.compile(r"[$*?\[{]")


def _fixed_head(path: str) -> tuple[list[str], bool]:
    """The leading parts of PATH that the text fixes, with `~` for each of
    _HOMES, and True when the text fixes the whole path."""
    for spelling in _HOMES[1:]:
        if path == spelling or path.startswith(spelling + "/"):
            path = "~" + path[len(spelling) :]
    head: list[str] = []
    for part in path.split("/"):
        if _UNFIXED_PART.search(part):
            return head, False
        head.append(part)
    return head, True


def _may_hold(scope: CacheScope, fetch: Fetch) -> bool:
    """True when a path of SCOPE can hold an output of FETCH. A computed part
    can take any value, so only the leading parts the text fixes compare. An
    installer writes where its own settings say, which the text does not show.
    So an installer fetch, a fetch with no output the text can read, and a
    cache with no path the text fixes compare as able to hold it."""
    if fetch.installer or fetch.output_names or not fetch.outputs or not scope.paths:
        return True
    for out in fetch.outputs:
        out_head, out_fixed = _fixed_head(out)
        for path in scope.paths:
            path_head, _ = _fixed_head(path)
            if out_fixed and len(path_head) > len(out_head):
                continue  # the cache holds a directory below the output
            common = min(len(out_head), len(path_head))
            if out_head[:common] == path_head[:common]:
                return True
    return False


def _holds(scope: CacheScope, fetch: Fetch) -> bool:
    """True when a path of SCOPE holds an output of FETCH."""
    for out in fetch.outputs:
        for path in scope.paths:
            if path == "." and not out.startswith(("/", "~")):
                return True  # the workspace holds every relative output
            if glob_to_regex(path).match(out) or glob_to_regex(
                path.rstrip("/") + "/**"
            ).match(out):
                return True
    # A relative output in a directory the text does not fix: a cache path
    # that ends in it, or in one of its leading directories, can hold it.
    # `bin/tool` after a `cd` is held by `sub/bin`, but not by a bare `bin` or
    # `bin/tool`, which name the directory the shell left.
    return any(
        path.endswith("/" + head)
        for name in fetch.output_names
        for head in (name.rsplit("/", n)[0] for n in range(name.count("/") + 1))
        for path in scope.paths
    )
