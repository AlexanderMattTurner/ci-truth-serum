#!/usr/bin/env python3
"""A script run from a secondary checkout must not import a package nobody installed.

A job can check out a second tree with `actions/checkout` and `with.path:`, then
run a Node script from it. That tree has no `node_modules`. So a bare import
(`import { parse } from "smol-toml"`) fails with `ERR_MODULE_NOT_FOUND`, and it
fails only on the runner.

The check reads a job that checks out a tree with a literal `with.path:` and
installs no Node dependencies. Each JavaScript or TypeScript file that the job
runs from that tree must import only what the runtime resolves alone. That is a
path, a `node:` builtin, a `#subpath`, deno's `npm:`, `jsr:` and URLs, or bun's
`bun:`. The check follows:

- `node`, `bun` or `tsx` on a file, or the file run directly;
- one shell hop (`bash`, `sh`, `source`, `.`), which it parses in turn;
- the tracked siblings that each file relative-imports, one level down.

It skips an expansion in a path, a checkout of another repository, and a step
with `if: false`. Opt out with `# allow-secondary-checkout-import: <reason>` on
or above the step or its checkout step. The check ignores the passed file list.
"""

import argparse
import posixpath
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    PathologicalInputError,
    UnparseableShellError,
    assert_parseable,
    command_words,
    iter_nodes,
    parse as parse_bash,
    unquote,
)
from _cts_js_ast import is_js_source  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import LINE_KEY, LineLoader, is_checkout_step  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position
from check_relative_imports import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    require_specifiers,
    runtime_specifiers,
)
from check_sparse_checkout_closure import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _git_repo_root,
    tracked_files,
)

JsonObject = dict[str, Any]

OPT_OUT = "allow-secondary-checkout-import"

# The actions and commands that give a job's Node scripts their dependencies.
# A job carrying any of these has decided its own dependencies and is out of
# scope, whether or not the install reached the secondary tree.
_INSTALLER_ACTIONS = ("actions/setup-node", "pnpm/action-setup", "oven-sh/setup-bun")
_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
_INSTALL_VERBS = frozenset({"ci", "install", "i", "add"})
# Package-manager options that consume the word after them. The install verb is
# the first operand, and an option's value is not an operand: `npm --prefix _ci
# ci` installs.
_VALUE_OPTIONS = frozenset(
    {
        "--prefix",
        "-C",
        "--dir",
        "--cwd",
        "--filter",
        "-F",
        "--workspace",
        "-w",
        "--registry",
        "--loglevel",
        "--config",
        "--userconfig",
        "--cache",
    }
)

# Words that run the command after them in the same argv position, each mapped
# to its own options that take a value. That value is not the program the
# wrapper runs.
_WRAPPER_VALUE_OPTIONS = {
    "exec": ("-a",),
    "command": (),
    "env": ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"),
    "corepack": (),
    "nice": ("-n", "--adjustment"),
    "time": ("-o", "--output", "-f", "--format"),
}
_WRAPPERS = frozenset(_WRAPPER_VALUE_OPTIONS)
_JS_RUNNERS = frozenset({"node", "bun", "tsx", "ts-node", "deno"})
_SHELL_RUNNERS = frozenset({"bash", "sh", "zsh", "source", "."})
_JS_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
_SHELL_SUFFIXES = (".sh", ".bash")
# The runtime of a file the step runs with no runner word in front of it.
_DEFAULT_JS_RUNNER = "node"
_DEFAULT_SHELL_RUNNER = "bash"
# Characters whose presence in a path segment means the shell computes it.
_EXPANSION_CHARS = frozenset("$`(){}*?")

# Node's own module names, as `require('module').builtinModules` lists them on
# Node 22. A specifier in this set, with or without the `node:` prefix, needs
# no package and never fails to resolve.
NODE_BUILTINS = frozenset(
    """
    assert assert/strict async_hooks buffer child_process cluster console
    constants crypto dgram diagnostics_channel dns dns/promises domain events fs
    fs/promises http http2 https inspector inspector/promises module net os path
    path/posix path/win32 perf_hooks process punycode querystring readline
    readline/promises repl stream stream/consumers stream/promises stream/web
    string_decoder sys timers timers/promises tls trace_events tty url util
    util/types v8 vm wasi worker_threads zlib
    """.split()
)

# A specifier opening with one of these resolves without a package, whatever
# runs the file.
_NOT_BARE_PREFIXES = ("./", "../", "/", "node:", "#", "data:", "file:")
# What each runner resolves by itself, beyond the prefixes above. Deno fetches
# `npm:`, `jsr:` and a URL into its own global cache; Bun serves `bun:`.
_RUNNER_PREFIXES = {
    "deno": ("npm:", "jsr:", "http:", "https:"),
    "bun": ("bun:",),
}


@dataclass(frozen=True)
class Execution:
    """One file a job runs out of a secondary checkout. DIRECTORY is the
    checkout's `with.path:`, and PATH is relative to that tree. LINE is the
    step's 1-based line, and CHECKOUT_LINE is the checkout step's."""

    job: str
    directory: str
    path: str
    runner: str
    line: int
    checkout_line: int


def is_bare(specifier: str, runner: str = _DEFAULT_JS_RUNNER) -> bool:
    """True when SPECIFIER resolves through `node_modules` and nowhere else.
    RUNNER decides it: deno and bun resolve schemes node cannot."""
    prefixes = _NOT_BARE_PREFIXES + _RUNNER_PREFIXES.get(runner, ())
    if specifier in (".", "..") or specifier.startswith(prefixes):
        return False
    name = specifier.split("?", 1)[0]
    return name not in NODE_BUILTINS


def _plain_words(command) -> list[str]:
    """COMMAND's words without quotes, wrappers and wrapper options, so the head
    is the program that runs. An empty list means it runs no program."""
    words = [unquote(word) for word in command_words(command)]
    while words and words[0].rsplit("/", 1)[-1] in _WRAPPERS:
        wrapper = words.pop(0).rsplit("/", 1)[-1]
        value_options = _WRAPPER_VALUE_OPTIONS[wrapper]
        while words and (
            words[0].startswith("-") or (wrapper == "env" and "=" in words[0])
        ):
            option = words.pop(0)
            # `command -v` / `-V` prints where a program lives and runs nothing.
            if wrapper == "command" and not option.startswith("--"):
                if set(option[1:]) & set("vV"):
                    return []
            if option in value_options and words:
                words.pop(0)
    return words


def _operand(words: list[str]) -> str:
    """The first word after the program that is neither a flag nor `run`."""
    return next((w for w in words[1:] if not w.startswith("-") and w != "run"), "")


def _package_operands(words: list[str]) -> list[str]:
    """WORDS with every option, and the value an option takes, removed. What is
    left starts with the subcommand: `--prefix _ci ci` gives `["ci"]`."""
    operands: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if not word.startswith("-"):
            operands.append(word)
        elif word in _VALUE_OPTIONS:
            index += 1
    return operands


def _never_runs(step: JsonObject) -> bool:
    """True when STEP's `if:` is the constant false. GitHub never runs the step,
    so it neither executes a script nor installs a dependency."""
    condition = step.get("if")
    if isinstance(condition, bool):
        return not condition
    if not isinstance(condition, str):
        return False
    text = condition.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return text.lower() == "false"


def _installs_dependencies(steps: list[JsonObject]) -> bool:
    """True when any step in the job installs Node dependencies."""
    for step in steps:
        uses = str(step.get("uses") or "")
        if uses.split("@", 1)[0] in _INSTALLER_ACTIONS:
            return True
        run = step.get("run")
        if not isinstance(run, str):
            continue
        for command in iter_nodes(parse_bash(run), "command"):
            words = _plain_words(command)
            if not words:
                continue
            program = words[0].rsplit("/", 1)[-1]
            if program not in _PACKAGE_MANAGERS:
                continue
            operands = _package_operands(words[1:])
            verb = operands[0] if operands else ""
            if verb in _INSTALL_VERBS or (program == "yarn" and not verb):
                return True
    return False


def _secondary_checkouts(steps: list[JsonObject]) -> list[tuple[str, int]]:
    """Each (with.path, step line) of a checkout of THIS repository into a
    literal directory. An expression or another repository is skipped."""
    found = []
    for step in steps:
        if not is_checkout_step(step):
            continue
        with_inputs = step.get("with") or {}
        path = with_inputs.get("path")
        if not isinstance(path, str) or "${{" in path:
            continue
        # `path: .` is the workspace itself, a full checkout by another name.
        if path.strip().strip("/") in ("", "."):
            continue
        if not _is_this_repository(with_inputs.get("repository")):
            continue
        found.append((path.strip().strip("/"), step.get(LINE_KEY, 1)))
    return found


def _is_this_repository(repository: Any) -> bool:
    """True when a checkout's `repository:` input names the repository under
    test. An absent input and `${{ github.repository }}` both name it; any other
    value serves files this tree does not hold."""
    if not repository:
        return True
    text = str(repository).strip()
    if text.startswith("${{") and text.endswith("}}"):
        return text[3:-2].strip() == "github.repository"
    return False


def _under(word: str, directory: str) -> str | None:
    """WORD's tree-relative path when WORD names a file under DIRECTORY, else
    None. A word the shell computes is not a path this can read."""
    if _EXPANSION_CHARS & set(word):
        return None
    for prefix in (f"{directory}/", f"./{directory}/"):
        if word.startswith(prefix):
            return word[len(prefix) :]
    return None


def _at(word: str, working_directory: str) -> str:
    """WORD as a workspace-relative path when the step runs in
    WORKING_DIRECTORY. An absolute path and a word the shell computes stay as
    written."""
    if not working_directory or word.startswith("/") or _EXPANSION_CHARS & set(word):
        return word
    return posixpath.normpath(f"{working_directory}/{word}")


def _executed(
    run: str, directory: str, working_directory: str = ""
) -> list[tuple[str, str]]:
    """Each (tree-relative path, runner) RUN executes out of DIRECTORY, as a
    JavaScript file or a shell script. A relative operand starts at
    WORKING_DIRECTORY."""
    found: list[tuple[str, str]] = []
    for command in iter_nodes(parse_bash(run), "command"):
        words = _plain_words(command)
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1]
        named_runner = program in _JS_RUNNERS or program in _SHELL_RUNNERS
        candidate = _operand(words) if named_runner else words[0]
        path = _under(_at(candidate, working_directory), directory)
        if path is None:
            continue
        if path.endswith(_JS_SUFFIXES):
            found.append((path, program if named_runner else _DEFAULT_JS_RUNNER))
        elif path.endswith(_SHELL_SUFFIXES):
            found.append((path, program if named_runner else _DEFAULT_SHELL_RUNNER))
    return found


def _defaults_working_directory(holder: JsonObject) -> str | None:
    """The `defaults.run.working-directory` HOLDER sets, else None."""
    defaults = holder.get("defaults")
    run = defaults.get("run") if isinstance(defaults, dict) else None
    value = run.get("working-directory") if isinstance(run, dict) else None
    return value if isinstance(value, str) else None


def _working_directory(
    doc: JsonObject, job: JsonObject, step: JsonObject
) -> str | None:
    """Where STEP's `run:` body executes, relative to the workspace: the step's
    own `working-directory`, else the job's `defaults.run`, else the workflow's.
    None means an expression decides it, so no path in the body can be read."""
    own = step.get("working-directory")
    candidates = [
        own if isinstance(own, str) else None,
        _defaults_working_directory(job),
        _defaults_working_directory(doc),
    ]
    value = next((c for c in candidates if c is not None), "")
    return None if "${{" in value else value.strip().strip("/")


def executions(text: str, workflow: Path) -> list[Execution] | None:
    """Every file a job in WORKFLOW's TEXT runs out of a secondary checkout
    while it installs no Node dependencies. None means PyYAML cannot read the
    text, and the caller reports it."""
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError:
        return None
    if not isinstance(doc, dict):
        return []
    found: list[Execution] = []
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        raw_steps = job.get("steps")
        if not isinstance(raw_steps, list):
            continue
        steps = [s for s in raw_steps if isinstance(s, dict) and not _never_runs(s)]
        checkouts = _secondary_checkouts(steps)
        if not checkouts or _installs_dependencies(steps):
            continue
        for step in steps:
            run = step.get("run")
            if not isinstance(run, str):
                continue
            working_directory = _working_directory(doc, job, step)
            if working_directory is None:
                continue
            line = step.get(LINE_KEY, 1)
            for directory, checkout_line in checkouts:
                found += [
                    Execution(
                        str(job_name), directory, path, runner, line, checkout_line
                    )
                    for path, runner in _executed(run, directory, working_directory)
                ]
    return found


def _literal_tail(word: str) -> str:
    """The trailing path segments of WORD that the shell does not compute:
    `"$SCRIPTS/checks/x.mjs"` gives `checks/x.mjs`."""
    segments = unquote(word).split("/")
    tail: list[str] = []
    for segment in reversed(segments):
        if _EXPANSION_CHARS & set(segment):
            break
        tail.insert(0, segment)
    return "/".join(tail)


def _resolve_tail(tail: str, script: str, files: frozenset[str]) -> str | None:
    """The tracked file TAIL names when SCRIPT runs it, or None. The lookup tries
    SCRIPT's directory and each ancestor, then a unique suffix match."""
    if not tail:
        return None
    directory = script.rsplit("/", 1)[0] if "/" in script else ""
    while True:
        candidate = posixpath.normpath(f"{directory}/{tail}" if directory else tail)
        if candidate in files:
            return candidate
        if not directory:
            break
        directory = directory.rsplit("/", 1)[0] if "/" in directory else ""
    matches = [f for f in files if f == tail or f.endswith(f"/{tail}")]
    return matches[0] if len(matches) == 1 else None


def scripts_run_by_shell(
    text: str, script: str, files: frozenset[str]
) -> list[tuple[str, str]]:
    """Each (tracked JavaScript file, runner) the shell SCRIPT with TEXT hands to
    a runner. An unreadable script raises `UnparseableShellError`."""
    assert_parseable(text)
    found: list[tuple[str, str]] = []
    for command in iter_nodes(parse_bash(text), "command"):
        words = _plain_words(command)
        if not words:
            continue
        runner = words[0].rsplit("/", 1)[-1]
        if runner not in _JS_RUNNERS:
            continue
        operand = _operand(words)
        if not operand.endswith(_JS_SUFFIXES):
            continue
        resolved = _resolve_tail(_literal_tail(operand), script, files)
        if resolved is not None and (resolved, runner) not in found:
            found.append((resolved, runner))
    return found


def _relative_target(specifier: str, importer: str) -> str | None:
    """The tree-relative file SPECIFIER names when IMPORTER loads it, or None
    when the specifier names a package rather than a path."""
    if not specifier.startswith("."):
        return None
    bare = specifier.split("?", 1)[0].split("#", 1)[0]
    return posixpath.normpath(posixpath.join(posixpath.dirname(importer), bare))


def _relative_closure(
    entries: list[tuple[str, str]], root: Path, files: frozenset[str]
) -> list[tuple[str, str]]:
    """The tracked files ENTRIES relative-import, one level down, each with the
    runner of the file that imports it. The runtime loads a sibling while it
    loads the entrypoint, so a bare import there fails the same way."""
    found: list[tuple[str, str]] = []
    seen = {path for path, _runner in entries}
    for path, runner in entries:
        source = (root / path).read_text(encoding="utf-8", errors="replace")
        imported = runtime_specifiers(source, path) + require_specifiers(source, path)
        for _line, specifier in imported:
            target = _relative_target(specifier, path)
            if target is None or target in seen or target not in files:
                continue
            if not is_js_source(target):
                continue
            seen.add(target)
            found.append((target, runner))
    return found


def javascript_files(
    execution: Execution, root: Path, files: frozenset[str]
) -> list[tuple[str, str]]:
    """Each (tracked JavaScript file, runner) EXECUTION reaches, with the
    siblings that each one relative-imports."""
    path = execution.path
    if path not in files:
        return []
    if is_js_source(path):
        entries = [(path, execution.runner)]
    else:
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        entries = scripts_run_by_shell(text, path, files)
    return entries + _relative_closure(entries, root, files)


def bare_imports(
    source: str, path: str, runner: str = _DEFAULT_JS_RUNNER
) -> list[tuple[int, str]]:
    """Every (1-based line, specifier) in SOURCE that needs a package RUNNER
    cannot resolve by itself. A `require()` counts, and a type-only import
    does not."""
    imported = runtime_specifiers(source, path) + require_specifiers(source, path)
    return sorted((line, spec) for line, spec in imported if is_bare(spec, runner))


def _excused(lines: list[str], said: dict[int, str], execution: Execution) -> bool:
    return any(
        annotated_near(lines, lineno, OPT_OUT, comments=said)
        for lineno in (execution.line, execution.checkout_line)
        if lineno <= len(lines)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="the repository root to scan (default: `git rev-parse --show-toplevel`)",
    )
    args = parser.parse_args(argv)
    root = args.repo_root or _git_repo_root()
    files = tracked_files(root)

    total = 0
    for workflow in workflow_files(root / ".github" / "workflows"):
        text = workflow.read_text(encoding="utf-8")
        rel = workflow.relative_to(root)
        try:
            found = executions(text, workflow)
        except PathologicalInputError as err:
            print(f"::error file={rel}::{err}")
            total += 1
            continue
        if found is None:
            print(
                f"::error file={rel}::could not parse as YAML; cannot verify "
                "that each script run from a secondary checkout imports only "
                "what is installed — fix the syntax (or run actionlint) and "
                "re-check."
            )
            total += 1
            continue
        lines = source_lines(text)
        said = yaml_marker_comments(text)
        for execution in found:
            if _excused(lines, said, execution):
                continue
            # A script that the grammar refuses on the shell hop is a finding.
            try:
                scripts = javascript_files(execution, root, files)
            except (PathologicalInputError, UnparseableShellError) as err:
                print(
                    f"::error file={rel},line={execution.line}::{execution.path}: {err}"
                )
                total += 1
                continue
            for script, runner in scripts:
                source = (root / script).read_text(encoding="utf-8", errors="replace")
                for line, specifier in bare_imports(source, script, runner):
                    print(
                        f"::error file={rel},line={execution.line}::job "
                        f"{execution.job}: `{script}:{line}` imports "
                        f'"{specifier}", but this step runs it out of the '
                        f"`{execution.directory}` checkout and the job installs "
                        "no Node dependencies, so the import is "
                        "ERR_MODULE_NOT_FOUND the moment Node loads it. Install "
                        "the dependencies in this job, run the script from the "
                        "main checkout, or drop the import — or annotate "
                        f"`# {OPT_OUT}: <reason>` on the step."
                    )
                    total += 1
    if total:
        print(f"\nERROR: {total} secondary-checkout-import violation(s) found.")
        print(
            "A tree checked out with `path:` has no node_modules of its own; the "
            "script fails only on the runner, where nobody is watching for it."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
