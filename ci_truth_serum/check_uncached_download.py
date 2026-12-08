#!/usr/bin/env python3
"""Demand a cache in any job that downloads fixed bytes or installs from a moving index.

The check reports two defects in a job. Each one is a fetch that no earlier
cache step can serve:

  * a download of pinned bytes: a fixed release in the URL or spec, a `*VERSION*`
    variable, or a digest check of the file in the same shell process;
  * an install from a moving index (no version, or `pkg@latest`), with no cache of
    the store of the installer that can both restore and refresh.

It follows the repo scripts and the Python files that a step runs, and it reads the
installs in an image, a Lima guest or a `docker run` container that the job starts.
The scope is frozen: fix a wrong verdict on a shape that the check reads now, and add
no new shape. The README section "How `check-uncached-download` decides" gives the
full rules, the misses and the known false findings.

A job that must download every time opts out with a `# cache-exempt: <reason>`
comment, in the `run:` body or anywhere in the job's block. The reason is REQUIRED.
This lint is opinionated (Tier 2).
"""

import ast
import functools
import gc
import os
import posixpath
import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml
from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: I001  # pylint: disable=wrong-import-position
    PathologicalInputError,
    command_arguments,
    is_lookup,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unquote,
)
from _cts_annotations import annotated  # pylint: disable=wrong-import-position
from _cts_files import workflow_files  # pylint: disable=wrong-import-position
from _cts_linecheck import MESSAGE_PREFIX  # pylint: disable=wrong-import-position
from _cts_workflow import LINE_KEY, LineLoader, _job_blocks, action_path, step_mappings  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_script_view  # pylint: disable=wrong-import-position
from _cts_py_imports import (  # pylint: disable=wrong-import-position
    _fold_path,
    _is_sys_path_call,
    local_files,
    path_bindings,
    sys_path_roots,
)
from _cts_cache_scope import (  # pylint: disable=wrong-import-position
    ANY_INSTALLER,
    CacheScope,
    Context,
    Text,
    cache_scope,
    env_of,
    rendered,
)
from _cts_step_reach import (  # pylint: disable=wrong-import-position
    Namespace,
    Unit,
    callable_words,
    reach,
    tokens,
)
from check_path_gate_deps import glob_to_regex  # pylint: disable=wrong-import-position
from _cts_cache_cover import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _assigned_literals,
    _hashed_assignments,
    _hashed_text,
    _holds,
    _IDENTIFIER,
    _may_hold,
    _pin_in_key,
)
from _cts_download_outputs import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _at_each_home,
    _command_install,
    _copies,
    _expands_an_array,
    _held_paths,
    _install_specs,
    _outputs,
    _placed,
    _store_flag,
    _whole_array,
    _with_array_elements,
)
from _cts_download_pins import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _CallChains,
    _callers_of,
    _CheckedCall,
    _DIGEST_LITERAL,
    _digest_pinned,
    _enclosing_function,
    Fetch,
    _followed,
    _is_pin_name,
    _literals,
    _pins_of,
    _reads,
    _runs_downloader,
    _Shell,
    _shell_context,
    _spelled,
    _VERSION_LITERAL,
)
from _cts_machine_installs import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _BOOL_FLAGS,
    _dockerfile_installs,
    _guest_installs,
    _Machine,
    machine_installs,
    _PREFIX_PROGRAMS,
    _SHELL_C,
    _SHELLS,
)
from _cts_python_fetch import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _aliases,
    _bindings,
    _checks_digest,
    _constants,
    _is_digest_method,
    _literal_tail,
    _names_used,
    _parsed,
    _PY_FETCHER_SPELLING,
    _py_names,
    _py_nodes,
    _PY_SUBPROCESS,
    _py_text,
    _PyScope,
    _qualified,
    _reached,
    _source,
    _subprocess_scripts,
)

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
OPT_OUT = "cache-exempt"

MESSAGE = (
    "job '{job}' downloads pinned {what} with {why} — the bytes are identical "
    "on every run, so every push to every pull request pays for the same "
    "fetch, and a slow registry turns that cost into a job timeout that GitHub "
    "reports as 'cancelled'. Add actions/cache keyed on the pin (or on "
    "hashFiles() of the file that sets it), or with a path that holds the "
    "download, and skip the download when the cache restores, or annotate "
    f"'# {OPT_OUT}: <reason>'."
)
MOVING_MESSAGE = (
    "job '{job}' installs {what} from a moving package index with {why} — "
    "every run fetches from the package host, so a slow or dead host turns "
    "the job red for a reason no diff caused. Restore a cache of the "
    "installer's store before the install, keyed on hashFiles() of the file "
    "that lists the packages or on a per-run key with restore-keys, or "
    f"annotate '# {OPT_OUT}: <reason>'. A root-owned store such as "
    "/var/cache/apt/archives needs a step that makes it writable by the "
    "runner user first, because the cache action only warns when it cannot "
    "write there."
)
NO_CACHE = "no cache step anywhere in the job"
NO_COVER = (
    "no cache restored before it that can hold it: a cache must hold its "
    "output path, or be keyed on its pin with a path that can hold its output"
)
MOVING_NO_COVER = (
    "no cache restored before it that holds the installer's store under a key "
    "that can both restore and refresh"
)
# A key part that changes on every run of a workflow.
_PER_RUN_KEY = re.compile(r"\bgithub\.(?:sha|run_id|run_number|run_attempt)\b")

# The install flags that keep an installer from writing its store.
_NO_STORE_FLAGS = frozenset({"--no-cache-dir", "--no-cache"})
# Where each installer keeps the files it downloads. A cache whose path holds
# this directory holds the install's bytes. `~` is the home directory of the
# job, which is one of _HOMES.
_INSTALLER_STORES = {
    "pip": "~/.cache/pip",
    "pipx": "~/.cache/pip",
    "uv": "~/.cache/uv",
    "npm": "~/.npm",
    "pnpm": "~/.local/share/pnpm/store",
    "yarn": "~/.cache/yarn",
    "apt-get": "/var/cache/apt/archives",
    "apt": "/var/cache/apt/archives",
    "aptitude": "/var/cache/apt/archives",
}
# A URL whose path carries a concrete release: a `v1.2.3` style segment, or a
# shell variable whose NAME says it holds one. Without that the fetch resolves to
# whatever the host serves today, which no cache key can track.
#
# GITHUB_* and RUNNER_* are excluded because they are the runner's OWN context
# variables, and the ones whose names end in REF or SHA hold a different value on
# every run — $GITHUB_SHA is this commit, $GITHUB_REF_NAME is this branch. A URL
# built from one changes per run, so a cache keyed on it could never restore, and
# flagging it would contradict the "not a version" exclusion above.
#
# The GitHub API's release-METADATA read is excluded (`$repo` may hold
# `owner/name`): `releases/tags/<tag>` returns a JSON description of the release,
# not an artifact, so no cache holds its bytes. `releases/assets/<id>` stays
# judged, because with `Accept: application/octet-stream` it streams the asset.
_PINNED_URL = re.compile(
    r"^(?!https?://api\.github\.com/repos/[^/]+(?:/[^/]+)?/releases/tags/)"
    r"https?://.*(?:/v?\d+\.\d+[\w.+-]*/"
    r"|\$\{?(?!(?:GITHUB|RUNNER)_)\w*(?:VERSION|RELEASE|TAG|REF|SHA)\w*)",
    re.IGNORECASE,
)
# The source that stands for the workflow or action file a `run:` body is
# written in, until `_script_fetches` knows which file that is.
_RUN_BODY = "<run body>"

# The Python calls that fetch bytes over the network.
_PY_FETCHERS = frozenset(
    {
        "urllib.request.urlopen",
        "urllib.request.urlretrieve",
        "requests.get",
        "httpx.get",
        "httpx.stream",
    }
)


# ── shell: what a namespace downloads ───────────────────────────────────────


def _relative(path: Path | None) -> str | None:
    if path is None or not path.is_relative_to(REPO_ROOT):
        return None
    return path.relative_to(REPO_ROOT).as_posix()


def _sources_of(
    nodes: list[Node], pins: set[str], namespace: Namespace, unit: Unit
) -> set[str]:
    """The files a `hashFiles()` key may hash to name the fetch that NODES
    spell: the file that holds it, each file that assigns one of its PINS, and
    each file a variable it uses is read from. `_RUN_BODY` stands for the
    workflow or action file when that file is one of them."""
    paths = {unit.path} if unit.path else set()
    for pin in pins:
        paths |= namespace.assigned_in(pin)
    sources = {rel for path in paths if (rel := _relative(path))}
    sources |= _read_globs(_followed(nodes, namespace) | pins, namespace)
    in_body = unit.path is None or any(
        owner.path is None
        for pin in pins
        for _, owner in namespace.assignments.get(pin, [])
    )
    return sources | {_RUN_BODY} if in_body else sources


def _read_globs(names: set[str], namespace: Namespace) -> set[str]:
    """The files the values of NAMES are read from, as globs relative to the
    repo root. `v="$(jq -r .version "$dir/$tool.json")"` reads
    `<dir>/*.json`: a part the text does not fix reads as `*`. A word the text
    fixes no part of could be any file, so it is left out, and so is a flag.
    A relative path lands in the reading command's directory, or in any
    directory (`**/`) when the text does not fix that."""
    globs = set()
    for name in names:
        for assignment, owner in namespace.assignments.get(name, []):
            value = assignment.child_by_field_name("value")
            for command, words in _reads(value):
                directory = namespace.directory_at(command, owner) if command else None
                for word in words:
                    spelled = _spelled(word, namespace, owner, unknown="*")
                    if spelled.startswith("-") or not spelled.replace("*", "").strip(
                        "/"
                    ):
                        continue
                    if rel := _read_glob(spelled, directory):
                        globs.add(rel)
    return globs


def _read_glob(spelled: str, directory: Path | None) -> str | None:
    """The repo-relative glob of the file SPELLED names, read from DIRECTORY,
    or None when it lies outside the repo."""
    if spelled.startswith(("/", "~", "$")):
        return _relative(Path(posixpath.normpath(spelled)))
    if directory is None:
        return "**/" + posixpath.normpath(spelled)
    return _relative(Path(posixpath.normpath(posixpath.join(str(directory), spelled))))


def _command_fetches(command: Node, unit: Unit, shell: _Shell) -> list[Fetch]:
    """The pinned downloads COMMAND makes."""
    namespace = shell.namespace
    args = command_arguments(command)
    words = tokens(command)
    if not words or MESSAGE_PREFIX.match(words[0]):
        return []
    fetches = []
    if _expands_an_array(command):
        install_args, sometimes = _with_array_elements(args, namespace)
        install_words = [unquote(node_text(node)) for node in install_args]
        installer, specs, moving = _install_specs(install_words, install_args)
    else:
        install_args, sometimes, install_words = args, set(), words
        installer, specs, moving = _command_install(command)
    where = f" in {rel}" if (rel := _relative(unit.path)) else ""
    if not _NO_STORE_FLAGS.isdisjoint(install_words):
        installer = ""  # the bytes reach no store, so no store cache holds them
    store = _store_flag(install_words) or _INSTALLER_STORES.get(installer, "")
    if moving:
        nodes = [install_args[install_words.index(spec)] for spec in moving]
        # The file that fills an array the install expands lists its packages.
        arrays = {name for node in args if (name := _whole_array(node))}
        fetches.append(
            Fetch(
                " ".join(moving) + where,
                frozenset(),
                frozenset(_sources_of(nodes, arrays, namespace, unit)),
                frozenset(_at_each_home(store)),
                frozenset(),
                installer,
                moving=True,
            )
        )
    for spec in specs:
        node = install_args[install_words.index(spec)]
        if node.id in sometimes:
            continue
        pins = _pins_of([node], namespace, unit) | _literals(spec)
        fetches.append(
            Fetch(
                spec + where,
                frozenset(pins),
                frozenset(_sources_of([node], pins, namespace, unit)),
                frozenset(_at_each_home(store)),
                frozenset(),
                installer,
            )
        )
    if not _runs_downloader(command) and shell.downloaders.isdisjoint(words):
        return fetches
    values = [namespace.value(node, unit) for node in args]
    spelled = [_spelled(node, namespace, unit) for node in args]
    written = _outputs(command, words, spelled)
    directory = namespace.directory_at(command, unit)
    outputs, output_names = _placed(written, namespace.repo_root, directory)
    held, held_names = _placed(
        _copies(written | _held_paths(command, spelled), namespace),
        namespace.repo_root,
        directory,
    )
    for node, token, value in zip(args, words, values):
        # A version the text fixes, read through variables: the URL as the
        # shell spells it, with each value only the run knows as `*`.
        spelling = _spelled(node, namespace, unit, unknown="*")
        if _PINNED_URL.match(token) or (value and _PINNED_URL.match(value)):
            label, extra = token, set()
        elif _PINNED_URL.match(spelling):
            label, extra = spelling, _literals(spelling)
        elif _digest_pinned(value or token, outputs | output_names, shell):
            label, extra = f"{token} (digest-checked)", set(shell.digest_pins)
        else:
            continue
        pins = _pins_of([node], namespace, unit) | extra
        fetches.append(
            Fetch(
                label + where,
                frozenset(pins),
                frozenset(_sources_of([node], pins, namespace, unit)),
                held,
                held_names,
            )
        )
    return fetches


def _subprocess_fetches(
    call: ast.Call, scope: _PyScope, sources: frozenset[str], where: str
) -> list[Fetch]:
    """The pinned downloads the subprocess CALL makes, judged by the shell
    rules on the script it runs. WHERE names the calling function."""
    fetches = []
    for script in _subprocess_scripts(call, scope):
        for namespace in reach(script, REPO_ROOT, None, None).namespaces:
            fetches += [
                fetch._replace(
                    what=f"{fetch.what} (run by {where})",
                    sources=fetch.sources - {_RUN_BODY} | sources,
                )
                for fetch in _namespace_fetches(namespace)
            ]
    return fetches


@functools.cache
def _python_fetches(path: Path) -> list[Fetch]:
    """The pinned downloads the Python file PATH makes, and those of each
    repo-local module it imports, one level down. A download inside a
    function of that module counts only when PATH names the function, or a
    function that calls it."""
    tree = _parsed(path)
    if tree is None:
        return []
    fetches = [fetch for _, fetch in _module_fetches(path, None)]
    for module in _local_imports(path):
        stems = {module.stem}
        if (module.parent / "__init__.py").is_file():
            stems.add(module.parent.name)  # a package re-exports its modules
        reached = _reached(module, _names_used(path, stems))
        fetches += [
            f for holder, f in _module_fetches(module, path) if holder in reached
        ]
    return fetches


def _module_fetches(path: Path, importer: Path | None) -> list[tuple[str, Fetch]]:
    """The pinned downloads written in the Python file PATH itself, each with
    the function that holds it. IMPORTER is the file that imports it, whose
    hash a cache key may also name."""
    held = _relative(importer)
    return [
        (holder, fetch._replace(sources=fetch.sources | {held}) if held else fetch)
        for holder, fetch in _own_module_fetches(path)
    ]


@functools.cache
def _own_module_fetches(path: Path) -> list[tuple[str, Fetch]]:
    """`_module_fetches` of PATH with no importer, read once per file: many
    files import one module."""
    if not _PY_FETCHER_SPELLING.search(_source(path)):
        return []
    tree = _parsed(path)
    if tree is None:
        return []
    nodes = _py_nodes(path)
    aliases = _aliases(nodes)
    calls = [
        node
        for node in nodes
        if isinstance(node, ast.Call) and _qualified(node.func, aliases) in _PY_FETCHERS
    ]
    launches = [
        node
        for node in nodes
        if isinstance(node, ast.Call)
        and _qualified(node.func, aliases) in _PY_SUBPROCESS
    ]
    if not calls and not launches:
        return []
    constants = _constants(tree)
    functions: dict[str, ast.AST] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    hashers = {
        name
        for name, node in functions.items()
        if any(_is_digest_method(sub) for sub in ast.walk(node))
    }
    digests = {
        node.value
        for node in nodes
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _DIGEST_LITERAL.fullmatch(node.value)
    }
    sources = {rel} if (rel := _relative(path)) else set()
    rel = rel or path.name
    # A fetch's scope is its innermost enclosing function. ast.walk is
    # breadth-first, so an inner function overwrites its outer one here. The
    # module scope holds only top-level statements, so a compare inside some
    # function never vouches for a fetch outside it.
    owner: dict[int, ast.AST] = {}
    for fn in nodes:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner.update((id(sub), fn) for sub in ast.walk(fn))
    top = ast.Module(
        body=[
            stmt
            for stmt in tree.body
            if not isinstance(
                stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
        ],
        type_ignores=[],
    )
    fetches = []
    for node in calls:
        scope = owner.get(id(node), top)
        scope_name = getattr(scope, "name", "<module>")
        url_node = (
            node.args[0]
            if node.args
            else next((k.value for k in node.keywords if k.arg == "url"), None)
        )
        url = _py_text(url_node, constants)
        pinned_url = bool(_PINNED_URL.match(url))
        if not pinned_url and not _checks_digest(scope, functions, hashers, aliases):
            continue
        names = set(re.findall(r"\$\{(?P<name>\w+)\}", url))
        values = {n: _py_text(constants[n], constants) for n in names if n in constants}
        pins = {n for n in names if _is_pin_name(n, values.get(n))}
        pins |= set(values.values()) | set(_VERSION_LITERAL.findall(url))
        pins |= set() if pinned_url else digests
        label = f"{url or 'a URL'} (fetched by {rel}:{scope_name}"
        label += ")" if pinned_url else ", digest-checked)"
        fetches.append(
            (
                scope_name,
                Fetch(
                    label,
                    frozenset(p for p in pins if p),
                    frozenset(sources),
                    frozenset(),
                ),
            )
        )
    paths = path_bindings(tree, path)
    for node in launches:
        scope = owner.get(id(node), top)
        scope_name = getattr(scope, "name", "<module>")
        own = _PyScope(constants, paths, _bindings(scope), path)
        fetches += [
            (scope_name, fetch)
            for fetch in _subprocess_fetches(
                node, own, frozenset(sources), f"{rel}:{scope_name}"
            )
        ]
    return fetches


def _local_imports(path: Path) -> list[Path]:
    """The repo files PATH imports, found the way `python3 PATH` finds them."""
    names = set()
    for node in _py_names(path).imports:
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    # `sys.path` is one list per process, so a directory that an imported
    # module inserts serves the imports after it. The walk runs to a fixed
    # point and ignores import order, which can only resolve more names.
    search = [path.parent, *_inserted_roots(path)]
    found: list[Path] = []
    grew = True
    while grew:
        grew = False
        for name in sorted(names):
            for module in local_files(name, tuple(search)):
                if module.is_relative_to(REPO_ROOT) and module not in (path, *found):
                    found.append(module)
                    search += [d for d in _inserted_roots(module) if d not in search]
                    grew = True
    return found


@functools.cache
def _inserted_roots(module: Path) -> tuple[Path, ...]:
    """The directories MODULE puts on `sys.path`. An insert whose base the fold
    cannot read (`repo_root(_HERE) / "bin" / "lib"`) names its literal tail
    under each ancestor of MODULE in the repo that holds that tail. That is a
    guess about the base, so it serves only to find a module by name."""
    tree = _parsed(module)
    inserts = [
        node
        for node in _py_nodes(module)
        if isinstance(node, ast.Call) and _is_sys_path_call(node) and node.args
    ]
    # `sys_path_roots` reads only these calls, and parses the file again.
    if tree is None or not inserts:
        return ()
    roots, bindings = list(sys_path_roots(module)), path_bindings(tree, module)
    for node in inserts:
        base, tail = _literal_tail(node.args[-1])
        if not tail or _fold_path(base, bindings, module):
            continue
        roots += [
            directory / Path(*tail)
            for directory in module.parents
            if directory.is_relative_to(REPO_ROOT)
            and (directory / Path(*tail)).is_dir()
        ]
    return tuple(roots)


def _checked_calls(
    commands: list[tuple[Node, Unit]], shell: _Shell, reported: frozenset[str]
) -> list[Fetch]:
    """The pinned downloads COMMANDS make by calling a downloader function that
    checks a digest. A function that REPORTED names already yields a fetch from
    a command inside it, so a call to it adds none. A lookup
    (`command -v fetch_verified`) runs nothing.

    One chain of calls is one download, so one call reports it: the outermost
    call whose arguments carry a pin, since that call names the tool and its
    version. An argument-less wrapper above it (`provision() { fetch_verified
    kata "$kata_version" …; }`) does not take its place. The outermost call
    reports any download under it that no call names a pin for."""
    namespace = shell.namespace
    calls = []
    for command, unit in commands:
        called = set(callable_words(command)) & shell.checked_downloaders
        if not called or called & reported or is_lookup(tokens(command)):
            continue
        pins = _pins_of(command_arguments(command)[1:], namespace, unit)
        calls.append(
            _CheckedCall(
                command,
                unit,
                frozenset(called),
                frozenset(pins),
                _enclosing_function(command),
            )
        )
    chains = _CallChains(calls, shell.checked_downloaders)
    return [_checked_fetch(call, shell) for call in calls if chains.reports(call)]


def _checked_fetch(call: _CheckedCall, shell: _Shell) -> Fetch:
    """The fetch CALL makes. Its pins are the ones its arguments carry and the
    ones the digest checks in the checking functions it reaches read. A
    `hashFiles()` key may hash the calling file, a file that assigns one of its
    pins, or a file that defines a checking function the call reaches."""
    namespace = shell.namespace
    chain, pending = set(), list(call.called)
    while pending:
        name = pending.pop()
        if name not in chain:
            chain.add(name)
            pending += shell.callees[name] & shell.checked_downloaders
    pins = set(call.pins)
    for name in chain:
        pins |= shell.function_digest_pins.get(name, frozenset())
    sources = _sources_of(
        command_arguments(call.command)[1:], pins, namespace, call.unit
    ) | {
        rel
        for name in chain
        for _, owner in namespace.functions[name]
        if (rel := _relative(owner.path))
    }
    where = f" in {rel}" if (rel := _relative(call.unit.path)) else ""
    label = " ".join(tokens(call.command)) + " (digest-checked)" + where
    return Fetch(label, frozenset(pins), frozenset(sources), frozenset())


@functools.lru_cache(maxsize=1024)
def _namespace_fetches(namespace: Namespace) -> list[Fetch]:
    """Every pinned download NAMESPACE makes, computed once per namespace: a
    shared script is reached from many jobs."""
    shell = _shell_context(namespace)
    found: list[Fetch] = []
    unmatched: list[tuple[Node, Unit]] = []
    # A verifier whose own download already yields a fetch (its URL carries a
    # pin) needs no second fetch from each call of it. Only that case: a
    # wrapper that also runs `pip install x==1` still owes the fetch of the
    # checked download it calls.
    holders = set()
    for command, unit in namespace.executed:
        fetches = _command_fetches(command, unit, shell)
        found += fetches
        if not fetches:
            unmatched.append((command, unit))
        elif _runs_downloader(command) and (
            (name := _enclosing_function(command)) in shell.verifiers
        ):
            holders.add(name)
    reported = _callers_of(holders, shell.callees)
    return found + _checked_calls(unmatched, shell, reported)


def _script_fetches(
    script: str,
    holder: str | None,
    action_dir: str | None,
    working_directory: str | None,
    environment: frozenset[str] = frozenset(),
) -> list[Fetch]:
    """Every pinned download the `run:` body SCRIPT causes, through every repo
    file it reaches. HOLDER is the repo-relative workflow or action file that
    SCRIPT is written in. ENVIRONMENT holds the names the step's `env:` sets."""
    reached = reach(script, REPO_ROOT, action_dir, working_directory, environment)
    fetches: list[Fetch] = []
    for namespace in reached.namespaces:
        fetches += _namespace_fetches(namespace)
    for path in reached.python:
        fetches += _python_fetches(path)
    held = frozenset({holder} if holder else ())
    return [
        fetch._replace(sources=fetch.sources - {_RUN_BODY} | held)
        if _RUN_BODY in fetch.sources
        else fetch
        for fetch in fetches
    ]


def _pin_values(fetch: Fetch) -> set[str]:
    """FETCH's pins as literal values: each version or digest it names, and each
    literal a pin variable is assigned. A value under 4 characters is left out,
    because a hashed file holds it by chance."""
    values = {
        pin
        for pin in fetch.pins
        if not _IDENTIFIER.fullmatch(pin) or _DIGEST_LITERAL.fullmatch(pin)
    }
    shell = frozenset(rel for rel in fetch.sources if rel.endswith((".sh", ".bash")))
    for pin in fetch.pins - values:
        values |= _assigned_literals(REPO_ROOT, pin, shell)
    return {value for value in values if len(value) >= 4}


def _covers(scope: CacheScope, fetch: Fetch) -> bool:
    """True when SCOPE's path holds FETCH's output, it is the store of FETCH's
    installer, or its key names FETCH's pin or a file that sets it and its
    path can hold FETCH's output."""
    if fetch.installer and scope.installers & {fetch.installer, ANY_INSTALLER}:
        return True
    if fetch.moving:
        # A key the lint cannot read may still hit and refresh, but only a
        # path that holds the installer's store can hold the packages.
        return _holds(scope, fetch) and (
            scope.key is None or _hits_and_refreshes(scope, fetch)
        )
    if scope.key is None:
        return True
    return _holds(scope, fetch) or (
        _key_names(scope, fetch) and _may_hold(scope, fetch)
    )


def _key_names(scope: CacheScope, fetch: Fetch) -> bool:
    """True when SCOPE's key names FETCH's pin, or hashes a file that sets it or
    holds its value."""
    if any(_pin_in_key(pin).search(scope.key or "") for pin in fetch.pins):
        return True
    for pattern in scope.hashed:
        pattern = pattern.removeprefix("./")
        if any(
            glob_to_regex(pattern).match(src) or glob_to_regex(src).match(pattern)
            for src in fetch.sources
        ):
            return True
        if fetch.pins & _hashed_assignments(REPO_ROOT, pattern):
            return True
        text = _hashed_text(REPO_ROOT, pattern)
        # `value in text` is a cheap shortlist: the token pattern matches only
        # where VALUE itself is written, and the hashed text can be large.
        if text and any(
            value in text and _pin_in_key(value).search(text)
            for value in _pin_values(fetch)
        ):
            return True
    return False


def _hits_and_refreshes(scope: CacheScope, fetch: Fetch) -> bool:
    """True when SCOPE's key can restore an entry for the moving install FETCH
    and can also save a newer one. No version names a moving install, so two
    keys qualify. A key that hashes a file holding the install changes when
    its package list changes. A per-run key changes on every run, and its
    `restore-keys` restore the newest older entry. A per-run key with no
    `restore-keys` never restores. A key with neither part never changes, so
    its one entry ages while the index moves on."""
    if _PER_RUN_KEY.search(scope.key or ""):
        return scope.restores
    return _key_names(scope, fetch)


def _load(path: Path) -> dict | None:
    """The YAML of PATH with every mapping line-tagged, or None when it is not a
    mapping. A parse failure propagates to check_file, which reports it."""
    doc = yaml.load(path.read_text(encoding="utf-8"), Loader=LineLoader)
    return doc if isinstance(doc, dict) else None


class FlatStep(NamedTuple):
    """One step a job really runs: the step mapping, the workflow line to
    report it at, the composite action file it came from (empty for a step
    written directly in the workflow), and what its expressions can read."""

    step: dict
    line: int
    origin: str
    context: Context


def flatten(
    steps: list[dict], anchor: int, origin: str, seen: frozenset, context: Context
) -> list[FlatStep]:
    """Every step a job really runs, with the workflow line to report it at.

    A `uses: ./…` step is kept AND followed, because the composite action it names
    may hold both the cache and the install. A step that comes from an action keeps
    the ANCHOR line of the workflow step that reached it — the cache a finding asks
    for belongs to the job, which lives in the workflow — and carries ORIGIN, the
    action file, so the message can still say where the install is written. SEEN
    breaks a cycle between two actions that use each other. CONTEXT is what the
    expressions in STEPS can read.
    """
    flat: list[FlatStep] = []
    for step in steps:
        line = step.get(LINE_KEY, anchor) if not origin else anchor
        flat.append(FlatStep(step, line, origin, context))
        uses = step.get("uses")
        if not isinstance(uses, str) or not uses.startswith("./"):
            continue
        target = action_path(uses, REPO_ROOT)
        if target is None or target in seen:
            continue
        doc = _load(target)
        if doc is not None:
            inner = step_mappings(doc.get("runs"))
            flat += flatten(
                inner,
                line,
                uses.rstrip("/"),
                seen | {target},
                _action_context(doc, inner, step, context),
            )
    return flat


def _action_context(
    doc: dict, steps: list[dict], caller: dict, context: Context
) -> Context:
    """The context of a composite action's STEPS when the step CALLER uses it.
    Each input is what CALLER's `with:` passes, read in the caller's CONTEXT,
    or else the input's default. The environment is the caller's."""
    env = {**context.env, **env_of(caller)}
    own = Context(tuple(steps), {}, env)
    declared, passed = doc.get("inputs"), caller.get("with")
    passed = passed if isinstance(passed, dict) else {}
    inputs: dict[str, Text | None] = {}
    for name, spec in declared.items() if isinstance(declared, dict) else []:
        if name == LINE_KEY:
            continue
        if name in passed:
            inputs[name] = rendered(passed[name], caller, context)
            continue
        default = spec.get("default", "") if isinstance(spec, dict) else ""
        inputs[name] = rendered(default, caller, own)
    return own._replace(inputs=inputs)


def check_file(path: Path) -> list[tuple[int, str]]:
    """(line, message) for every pinned download in an uncached job.

    A file this lint cannot parse — the workflow itself, or a composite action one
    of its jobs uses — is reported as a violation rather than passed as clean, so a
    syntax error can never read as "no uncached downloads here"."""
    try:
        return _check_parsed(path)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                1,
                (
                    f"could not parse this workflow or an action it uses as YAML "
                    f"({first_line}); cannot check its jobs for uncached downloads — "
                    "fix the syntax (or run actionlint) and re-check."
                ),
            )
        ]


def _default_directory(doc: dict, job: dict) -> object:
    """The `defaults.run.working-directory` that applies to JOB: the job's own,
    else the workflow's, else the repo root."""
    for container in (job, doc):
        defaults = container.get("defaults")
        run = defaults.get("run") if isinstance(defaults, dict) else None
        if isinstance(run, dict) and "working-directory" in run:
            return run["working-directory"]
    return ""


def _directory(value: object) -> str | None:
    """A `working-directory` value relative to the repo root, or None when the
    text does not fix it (an expression, a non-string)."""
    if not isinstance(value, str) or "${{" in value:
        return None
    return value.removeprefix("./")


def job_steps(doc: dict, job: object, anchor: int, path: Path) -> list[FlatStep]:
    """Every step that JOB in the workflow DOC at PATH really runs, through
    each local composite action. ANCHOR is the line of the job's key."""
    steps = step_mappings(job)
    env = {**env_of(doc), **env_of(job)} if isinstance(job, dict) else env_of(doc)
    return flatten(
        steps, anchor, "", frozenset({path}), Context(tuple(steps), None, env)
    )


class StepRun(NamedTuple):
    """Where a step's `run:` body runs: the composite action directory it
    comes from, its directory relative to the repo root (None when the text
    does not fix it), and the names its environment sets to a value."""

    action_dir: str | None
    directory: str | None
    environment: frozenset[str]


def step_run(flat: FlatStep, doc: dict, job: dict) -> StepRun:
    """The StepRun of FLAT, a step of JOB in the workflow DOC. The job's
    `defaults.run` directory reaches only the workflow's own steps."""
    step, origin = flat.step, flat.origin
    default = "" if origin else _default_directory(doc, job)
    directory = _directory(step.get("working-directory", default))
    # A name set to the empty string reads as unset to `${X:-default}`.
    environment = frozenset(
        name
        for name, value in {**flat.context.env, **env_of(step)}.items()
        if value not in ("", None)
    )
    return StepRun(
        origin.removeprefix("./") if origin else None, directory, environment
    )


# ── installs in another machine: an image, a guest, a container ─────────────

MACHINE_MESSAGE = (
    "job '{job}' runs '{what}' in {machine}, and that install reads a live "
    "package mirror with no store the repo controls in front of it, so a slow "
    "or dead mirror turns the job red. Build an image with a registry cache "
    "(`cache-from`), or install package files the job restored from a cache, "
    f"or annotate '# {OPT_OUT}: <reason>'."
)
TILDE_MESSAGE = (
    "job '{job}' reads ${name}, whose value '{value}' starts with '~'. Bash "
    "does not expand a tilde that comes from a variable, so the step reads a "
    "directory named '~' and the cache of '{value}' never fills. Spell the "
    "value with $HOME."
)


def _repo_machine(
    kind: str, value: object, directory: str | None, stored: bool = False
) -> _Machine | None:
    """The guest or image (KIND) that the repo file VALUE describes, read
    from DIRECTORY when VALUE is relative. None when the text does not fix
    the file."""
    if not isinstance(value, str) or not value:
        return None
    path = (
        Path(value) if value.startswith("/") else REPO_ROOT / (directory or "") / value
    )
    if not path.is_file() or not path.is_relative_to(REPO_ROOT):
        return None
    read = _guest_installs if kind == "guest" else _dockerfile_installs
    return _Machine(f"the {kind} of {_relative(path)}", read(path), stored)


def _started_machine(
    words: list[str], values: list[str | None], directory: str | None
) -> _Machine | None:
    """The machine that a command with WORDS starts: a guest that `limactl
    create` or `start` boots, a container that `docker run … sh -c BODY`
    runs, or an image that `docker build` builds. VALUES are the expanded
    words, None where the text does not fix one."""
    while words and program_name(words[0]) in _PREFIX_PROGRAMS:
        words, values = words[1:], values[1:]
    program = program_name(words[0]) if words else ""
    if program == "limactl" and words[1:2] in (["create"], ["start"]):
        yamls = [v for v in values if v and v.endswith((".yaml", ".yml"))]
        return _repo_machine("guest", yamls[0] if yamls else None, directory)
    # `docker compose` reads a compose file, which this pass does not.
    docker = program == "docker" and words[1:2] != ["compose"]
    verbs = [w for w in words[1:3] if w[:1] != "-"] if docker else []
    if "run" in verbs:
        bodies = [
            words[at + 2]
            for at in range(len(words) - 2)
            if program_name(words[at]) in _SHELLS and _SHELL_C.fullmatch(words[at + 1])
        ]
        installs = machine_installs(bodies[0]) if bodies else []
        return _Machine("a container it starts", installs)
    if "build" not in verbs:
        return None
    at = words.index("build") + 1
    files = [
        values[i + 1] for i in range(at, len(words) - 1) if words[i] in ("-f", "--file")
    ] + [str(v).partition("=")[2] for v in values[at:] if str(v).startswith("--file=")]
    context, skip = ".", False
    for word, value in zip(words[at:], values[at:]):
        if not skip and word[:1] != "-":
            context = value
            break
        skip = (
            not skip and word[:1] == "-" and "=" not in word and word not in _BOOL_FLAGS
        )
    dockerfile = files[0] if files else posixpath.join(context or "", "Dockerfile")
    stored = any(w.startswith("--cache-from") for w in words[at:])
    return _repo_machine("image", dockerfile, directory, stored)


def _step_machines(flat: FlatStep, run: StepRun) -> list[_Machine]:
    """Every machine that the step FLAT starts, through a
    `docker/build-push-action` or every repo file its `run:` body reaches."""
    step, script = flat.step, flat.step.get("run")
    if str(step.get("uses")).startswith("docker/build-push-action@"):
        inputs = step.get("with") if isinstance(step.get("with"), dict) else {}
        default = posixpath.join(str(inputs.get("context", ".")), "Dockerfile")
        machine = _repo_machine(
            "image",
            inputs.get("file", default),
            None,  # `working-directory` applies to a `run:` step alone
            bool(inputs.get("cache-from")),
        )
        return [machine] if machine else []
    if not isinstance(script, str):
        return []
    reached = reach(script, REPO_ROOT, run.action_dir, run.directory, run.environment)
    return [
        machine
        for namespace in reached.namespaces
        for command, unit in namespace.executed
        if (
            machine := _started_machine(
                tokens(command),
                [namespace.value(node, unit) for node in command_arguments(command)],
                run.directory,
            )
        )
    ]


def _machine_findings(name: str, flat: FlatStep, run: StepRun) -> list[tuple[int, str]]:
    """A finding for each machine that the step FLAT of job NAME starts and
    that installs from a live mirror. A guest that installs only local
    package files reads a store, and so makes no finding."""
    findings = {}
    for machine in _step_machines(flat, run):
        live = sorted({text for text, only_local in machine.installs if not only_local})
        if live and not machine.stored:
            message = MACHINE_MESSAGE.format(
                job=name,
                what="', '".join(live[:3]),
                machine=machine.machine,
            )
            findings[flat.line, message] = None
    return list(findings)


def _tilde_findings(name: str, flat: list[FlatStep]) -> list[tuple[int, str]]:
    """A finding for each `run:` step of job NAME that reads `$X`, where the
    `env:` value of X starts with `~/` and a cache `path:` of the job names
    X or its value. The cache action expands that tilde, and bash does not."""
    paths = [
        line.strip()
        for step in flat
        if cache_scope(step.step, step.context)
        and isinstance(step.step.get("with"), dict)
        for line in str(step.step["with"].get("path", "")).splitlines()
    ]
    findings = []
    for step in flat:
        script = step.step.get("run")
        if not isinstance(script, str):
            continue
        read = {
            node_text(node)
            for node in iter_nodes(parse(script), "variable_name")
            if node.parent.type in ("simple_expansion", "expansion")
        }
        for key, value in sorted({**step.context.env, **env_of(step.step)}.items()):
            if (
                key in read
                and str(value).startswith("~/")
                and any(value == p or f"env.{key}" in p for p in paths)
            ):
                findings.append(
                    (step.line, TILDE_MESSAGE.format(job=name, name=key, value=value))
                )
    return findings


def _check_parsed(path: Path) -> list[tuple[int, str]]:
    doc = _load(path)
    jobs = doc.get("jobs") if doc else None
    if not isinstance(jobs, dict):
        return []
    blocks = _job_blocks(path.read_text(encoding="utf-8"))
    violations: list[tuple[int, str]] = []
    for name, job in jobs.items():
        key_line, block = blocks.get(str(name), (1, ""))
        flat = job_steps(doc, job, key_line, path)
        if not flat:
            continue  # a `uses:` job runs another workflow's steps, not its own
        # The job-scoped marker reads the surfaces a `#` may open a comment on:
        # a real YAML comment, and a `run:` value. A `#` inside any other scalar
        # is content. The step-scoped read below keeps the raw script, because
        # `flatten` also returns steps from a composite action in another file,
        # whose text this job's BLOCK does not hold.
        if any(annotated(line, OPT_OUT) for line in yaml_script_view(block)):
            continue
        # Each cache with the index of its step: a cache restored after a
        # download cannot skip it.
        scopes = [
            (index, scope)
            for index, f in enumerate(flat)
            if (scope := cache_scope(f.step, f.context)) is not None
        ]
        violations += _tilde_findings(name, flat)
        for index, flat_step in enumerate(flat):
            step, line, origin = flat_step.step, flat_step.line, flat_step.origin
            script = step.get("run")
            if isinstance(script, str) and any(
                annotated(text, OPT_OUT) for text in script.splitlines()
            ):
                continue
            run = step_run(flat_step, doc, job)
            violations += _machine_findings(name, flat_step, run)
            if not isinstance(script, str):
                continue
            holder = _relative(
                action_path(origin, REPO_ROOT) if origin else REPO_ROOT / path
            )
            earlier = [scope for at, scope in scopes if at < index]
            uncovered = [
                fetch
                for fetch in _script_fetches(
                    script, holder, run.action_dir, run.directory, run.environment
                )
                if not any(_covers(scope, fetch) for scope in earlier)
            ]
            for moving, template, no_cover in (
                (False, MESSAGE, NO_COVER),
                (True, MOVING_MESSAGE, MOVING_NO_COVER),
            ):
                kind = [fetch for fetch in uncovered if fetch.moving == moving]
                if not kind:
                    continue
                what = ", ".join(sorted({fetch.what for fetch in kind})[:3])
                if origin:
                    what += f" (installed by {origin})"
                why = no_cover if scopes else NO_CACHE
                violations.append((line, template.format(job=name, what=what, why=why)))
    return violations


def main() -> int:
    """Check every workflow, with the cyclic garbage collector off.

    The run keeps every parse tree and namespace it builds until it ends, and
    none of them is garbage, so each pass of the collector only re-walks them:
    about a quarter of the run on a large tree. Reference counting still frees
    everything else. The collector comes back on for a caller that runs `main`
    in its own process."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        return _report()
    finally:
        if enabled:
            gc.enable()


def _report() -> int:
    """Print every finding in the repo's workflows. Return 1 when there is
    one, else 0."""
    total = 0
    # Only workflows are entry points: a composite action has no cache scope of its
    # own, so it is judged inside each job that uses it, where `flatten` reaches it.
    # `actions_dir` stays None for that reason. The shared discovery says so on
    # stderr when it finds no workflow, which keeps an unscanned tree apart from a
    # real pass — both exit 0.
    for path in workflow_files(WORKFLOWS_DIR):
        rel = path.relative_to(REPO_ROOT)
        try:
            findings = check_file(path)
        except PathologicalInputError as err:
            # A shape the grammar cannot parse safely fails LOUDLY: skipping it
            # would false-green exactly the input this lint exists to read.
            print(f"::error file={rel}::{err}")
            total += 1
            continue
        for line, message in findings:
            print(f"::error file={rel},line={line}::{message}")
            total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        return 1
    return 0


if __name__ == "__main__":
    status = main()
    # Every tree and namespace the run built is still reachable here. A normal
    # exit frees them one object at a time, which costs seconds on a large
    # tree, and the OS frees the whole heap anyway. `_exit` skips that, so the
    # output is flushed first.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
