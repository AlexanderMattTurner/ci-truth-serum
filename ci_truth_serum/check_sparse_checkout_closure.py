#!/usr/bin/env python3
"""Every sparse-checkout job's list must cover the files its own steps execute.

Sparse checkout marks an omitted file SKIP_WORKTREE, so `git ls-files` still
sees it. A job that then runs that file dies with "No such file or directory".

For each sparse-checkout step, the check reads the steps that run on its tree.
These are the job's dependencies:

- a path token under a `--dep-dir` in a `run:` text;
- the directory of a local composite action, and the action's own steps;
- the local imports of each Python file that a step runs or the list names;
- each script that a shell file sources or runs;
- each path that an executed file declares in a real comment with
  `sparse-checkout-needs: <path> [<path>…]`, for a file it opens at run time.

A declared path must be a tracked file or directory, and the whole line after
the colon is paths. The check skips a `${{ }}` value or a wildcard pattern. It
reads a literal pattern as `git sparse-checkout` does in cone and non-cone mode.

Opt out with `# sparse-checkout-ok: <dep> <reason>` anywhere in the workflow.
The reason is mandatory. The check ignores the passed file list.
"""

import argparse
import posixpath
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    PathologicalInputError,
    command_arguments,
    command_name,
    iter_nodes,
    node_text,
    parse as parse_bash,
    unquote,
)
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    comment_lines,
)
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LineLoader,
    workflow_files,
    yaml_script_view,
    is_checkout_step,
)
from _cts_py_imports import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    interpreter_scripts,
    walk_imports,
)

# One decoded JSON/YAML object whose keys this module does not model.
JsonObject = dict[str, Any]

OPT_OUT = "sparse-checkout-ok"
# A consumer with more source directories adds them with `--dep-dir`.
DEFAULT_DEP_DIRS = (".github/scripts",)

# A wildcard or a negation that this reader does not model. The job is skipped.
_UNMODELLED = ("*", "?", "[", "!")

_OPT_OUT_RE = re.compile(
    rf"#\s*{OPT_OUT}:\s*(?P<dep>\S+)[ \t]*(?P<reason>[^\n]*)", re.MULTILINE
)

NEEDS = "sparse-checkout-needs"

# The NEEDS marker and its paths. A comment here that spells the marker with its
# colon is itself a declaration. The left edge is a token boundary, as a
# JavaScript comment opens with `//`.
_NEEDS_RE = re.compile(rf"(?<![\w-]){re.escape(NEEDS)}:(?P<paths>[^\n]*)")

# The `*/` that ends a one-line JavaScript block comment, which is no path.
_BLOCK_END = re.compile(r"\s*\*/\s*$")


@dataclass(frozen=True)
class Checkout:
    """One job's sparse-checkout step, and the WINDOW of steps that run on its
    tree, up to the next checkout that REPLACES the tree."""

    workflow: Path
    job_name: str
    line: int
    window: tuple[JsonObject, ...]
    patterns: tuple[str, ...]
    cone: bool

    @property
    def where(self) -> str:
        return f"{self.workflow.name}:{self.job_name}"


def _window(steps: list[JsonObject], start: int) -> tuple[JsonObject, ...]:
    """The steps that run on a checkout's tree, from START onward. A `path:`
    checkout does not end the window. A conditional checkout does not end it
    either, but later steps with the same `if:` text are left out."""
    window: list[JsonObject] = []
    excluded_ifs: set[str] = set()
    for step in steps[start:]:
        condition = str(step.get("if") or "")
        if condition in excluded_ifs:
            continue
        if is_checkout_step(step) and not (step.get("with") or {}).get("path"):
            if not condition:
                break
            excluded_ifs.add(condition)
            continue
        window.append(step)
    return tuple(window)


def checkouts(text: str, workflow: Path) -> list[Checkout] | None:
    """Every job in WORKFLOW's TEXT that checks out sparsely with a literal
    pattern list. None means PyYAML cannot read the text, and the caller
    reports it."""
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError:
        return None
    if not isinstance(doc, dict):
        return []
    found = []
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
        for index, step in enumerate(steps):
            if not is_checkout_step(step):
                continue
            with_inputs = step.get("with") or {}
            raw = with_inputs.get("sparse-checkout")
            if not isinstance(raw, str) or not raw.strip() or "${{" in raw:
                continue
            if any(ch in raw for ch in _UNMODELLED):
                continue
            cone = (
                str(with_inputs.get("sparse-checkout-cone-mode", True)).lower()
                != "false"
            )
            window = _window(steps, index + 1)
            line = step.get("__line__", 1)
            found.append(
                Checkout(workflow, job_name, line, window, tuple(raw.split()), cone)
            )
    return found


def _cone_covers(patterns: tuple[str, ...], path: str, files: frozenset[str]) -> bool:
    """Cone mode's real pattern set: the listed directories, the root files,
    and the files directly in each ancestor of a listed DIRECTORY. A listed
    tracked FILE gives its siblings nothing, so FILES tells the two apart.
    """
    directory = path.rpartition("/")[0]
    if not directory:
        return True
    listed = [pattern.rstrip("/") for pattern in patterns]
    return any(
        path == pattern
        or path.startswith(f"{pattern}/")
        or (pattern.startswith(f"{directory}/") and pattern not in files)
        for pattern in listed
    )


def _noncone_covers(patterns: tuple[str, ...], path: str) -> bool:
    """Non-cone mode's gitignore rules for a literal pattern. A pattern with a
    `/` is anchored, and one without it matches any path SEGMENT."""
    segments = path.split("/")
    for pattern in patterns:
        trimmed = pattern.rstrip("/")
        if "/" in trimmed:
            if path == trimmed or path.startswith(f"{trimmed}/"):
                return True
        elif trimmed in segments:
            return True
    return False


def covers(checkout: Checkout, path: str, files: frozenset[str]) -> bool:
    """Whether CHECKOUT's own sparse-checkout list includes PATH."""
    if checkout.cone:
        return _cone_covers(checkout.patterns, path, files)
    return _noncone_covers(checkout.patterns, path)


def _path_token_re(dep_dirs: tuple[str, ...]) -> "re.Pattern[str]":
    """A repo-relative path token rooted at one of DEP_DIRS."""
    if not dep_dirs:
        return re.compile(r"(?!)")
    dirs = "|".join(re.escape(d.rstrip("/")) for d in dep_dirs)
    return re.compile(rf"(?<![\w./])(?:{dirs})(?:/[\w.-]+)+")


def _composite_dirs(window: tuple[JsonObject, ...]) -> set[str]:
    """The directory of each local composite action a step uses (`uses: ./dir`).
    The job runs these files, so a declaration inside them binds the job."""
    dirs: set[str] = set()
    for step in window:
        uses = step.get("uses")
        if isinstance(uses, str) and uses.startswith("./"):
            dirs.add(uses[2:].split("@", 1)[0].rstrip("/"))
    return dirs


class UnreadableActionError(Exception):
    """A local composite action that a job uses has an `action.yml` that is not
    valid YAML. The job runs that action, so the check cannot judge the job."""


def _action_steps(action_dir: str, root: Path) -> list[JsonObject]:
    """The steps of the composite action in ACTION_DIR, or [] with no action
    file. A file that is not valid YAML raises `UnreadableActionError`."""
    for name in ("action.yml", "action.yaml"):
        try:
            text = (root / action_dir / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as err:
            raise UnreadableActionError(
                f"{action_dir}/{name} is not valid YAML: {err}"
            ) from err
        runs = doc.get("runs") if isinstance(doc, dict) else None
        steps = runs.get("steps") if isinstance(runs, dict) else None
        return [s for s in steps or [] if isinstance(s, dict)]
    return []


# The key `_job_steps` adds to each step of a local composite action. Its value
# is the action's directory, which `$GITHUB_ACTION_PATH` names on the runner.
ACTION_DIR = "__action_dir__"


def _replaces_tree(step: JsonObject) -> bool:
    """Whether STEP always replaces the job's tree: a checkout with no `path:`
    and no `if:`. `_window` ends at the first such step."""
    return (
        is_checkout_step(step)
        and not (step.get("with") or {}).get("path")
        and not step.get("if")
    )


def _expand(
    window: Iterable[JsonObject], root: Path, callers: frozenset[str]
) -> tuple[list[JsonObject], bool]:
    """(WINDOW with each local composite's steps after the step that uses it,
    whether a composite replaced the tree for good). The `_window` rule applies
    inside a composite. CALLERS stops an action that uses itself.
    """
    steps: list[JsonObject] = []
    for step in window:
        steps.append(step)
        action_dir = next(iter(_composite_dirs((step,))), None)
        if action_dir is None or action_dir in callers:
            continue
        own = _action_steps(action_dir, root)
        tagged = [{**s, ACTION_DIR: action_dir} for s in _window(own, 0)]
        inner, replaced = _expand(tagged, root, callers | {action_dir})
        steps += inner
        if (replaced or any(map(_replaces_tree, own))) and not step.get("if"):
            return steps, True
    return steps, False


def _job_steps(window: tuple[JsonObject, ...], root: Path) -> tuple[JsonObject, ...]:
    """WINDOW plus the steps of every local composite action it uses, nested
    actions included. Each added step carries its directory under `ACTION_DIR`."""
    steps, _ = _expand(window, root, frozenset())
    return tuple(steps)


# The two spellings of the variable that holds a composite action's directory.
# A `${GITHUB_ACTION_PATH:-x}` holds other text, so it does not match.
_ACTION_PATH_VARS = frozenset({"$GITHUB_ACTION_PATH", "${GITHUB_ACTION_PATH}"})
# The runner replaces the expression form in the text, so this does too.
_ACTION_PATH_EXPR = re.compile(r"\$\{\{\s*github\.action_path\s*\}\}")


def _word_nodes(command: Node) -> list[Node]:
    """COMMAND's name node, then its argument nodes: the nodes behind
    `command_words`."""
    return [
        child
        for child in command.children
        if child.type == "command_name" or child.type in ARGUMENT_TYPES
    ]


def _word_path(word: Node, action_dir: str | None) -> str:
    """WORD with one layer of quotes removed, as the path it names. In a
    composite action, `$GITHUB_ACTION_PATH` becomes ACTION_DIR and `..` folds.
    """
    if action_dir is None:
        return unquote(node_text(word))
    raw = word.text
    spans = [
        node
        for node in iter_nodes(word, "simple_expansion", "expansion")
        if node_text(node) in _ACTION_PATH_VARS
    ]
    for node in reversed(spans):
        raw = (
            raw[: node.start_byte - word.start_byte]
            + action_dir.encode()
            + raw[node.end_byte - word.start_byte :]
        )
    text = unquote(raw.decode("utf-8", "replace"))
    return posixpath.normpath(text) if text.startswith(f"{action_dir}/") else text


def _step_commands(step: JsonObject) -> list[list[str]]:
    """The words of each command in STEP's `run:` text, through `_word_path`."""
    run = step.get("run")
    if not isinstance(run, str):
        return []
    action_dir = step.get(ACTION_DIR)
    if action_dir is not None:
        run = _ACTION_PATH_EXPR.sub(lambda _: action_dir, run)
    return [
        [_word_path(word, action_dir) for word in _word_nodes(node)]
        for node in iter_nodes(parse_bash(run), "command")
    ]


def _run_python(words: list[str]) -> list[str]:
    """The `.py` files a command's WORDS run, through an interpreter or as the
    command word."""
    found = interpreter_scripts(words)
    if words and words[0].endswith(".py"):
        found.append(words[0])
    return found


def _dependencies(
    window: tuple[JsonObject, ...], path_token_re: "re.Pattern[str]"
) -> set[str]:
    """The paths WINDOW's steps name: each local composite's directory, and
    each `--dep-dir` path token, read after `_word_path` in a composite."""
    deps: set[str] = _composite_dirs(window)
    for step in window:
        run = step.get("run")
        if isinstance(run, str):
            deps |= set(path_token_re.findall(run))
        if step.get(ACTION_DIR) is not None:
            for words in _step_commands(step):
                for word in words:
                    deps |= set(path_token_re.findall(word))
    return deps


def _entrypoints(
    checkout: Checkout, steps: tuple[JsonObject, ...], files: frozenset[str]
) -> list[str]:
    """The tracked Python files this job runs: those a command runs, and the
    list's own entries, as `python3 "$DIR/x.py"` names no readable path."""
    found = {pattern.rstrip("/") for pattern in checkout.patterns}
    for step in steps:
        for words in _step_commands(step):
            found |= {_normalize(script) for script in _run_python(words)}
    return sorted(dep for dep in found if dep.endswith(".py") and dep in files)


def _imported(entrypoints: list[str], root: Path, files: frozenset[str]) -> set[str]:
    """Every tracked file ENTRYPOINTS import, transitively."""
    _, visited = walk_imports([root / entry for entry in entrypoints])
    return {
        str(path.relative_to(root)) for path in visited if path.is_relative_to(root)
    } & files


# A `# shellcheck source=<path>` directive.
_SHELLCHECK_SOURCE = re.compile(r"#\s*shellcheck[^\n]*?\bsource=(?P<path>\S+)")

_SHELL_INTERPRETER = re.compile(r"(?:ba|z|k)?sh")
_SHELL_SUFFIX = re.compile(r"\.(?:sh|bash)$")


def _run_shell_script(words: list[str]) -> str | None:
    """The shell script a command's unquoted WORDS run, or None: the command
    word, or the first `.sh` word before any `-c` after a shell."""
    if not words:
        return None
    name = words[0]
    if _SHELL_SUFFIX.search(name):
        return name
    if not _SHELL_INTERPRETER.fullmatch(name.rsplit("/", 1)[-1]):
        return None
    for candidate in words[1:]:
        if candidate == "-c":
            return None
        if _SHELL_SUFFIX.search(candidate):
            return candidate
    return None


def _shell_entrypoints(
    checkout: Checkout, steps: tuple[JsonObject, ...], files: frozenset[str]
) -> list[str]:
    """The tracked shell files this job runs, from its commands and the list."""
    found = {pattern.rstrip("/") for pattern in checkout.patterns}
    for step in steps:
        for words in _step_commands(step):
            script = _run_shell_script(words)
            if script is not None:
                found.add(_normalize(script))
    return sorted(dep for dep in found if _SHELL_SUFFIX.search(dep) and dep in files)


def _shell_targets(text: str) -> tuple[set[str], set[str]]:
    """(shell files, Python files) the shell script TEXT sources or runs, each
    path as written. `_resolve_source` decides which path names a real file.
    """
    shell = {match.group("path") for match in _SHELLCHECK_SOURCE.finditer(text)}
    python: set[str] = set()
    for node in iter_nodes(parse_bash(text), "command"):
        if command_name(node) in ("source", "."):
            # `command_arguments` yields the command NAME first.
            arguments = command_arguments(node)[1:]
            if arguments:
                shell.add(unquote(node_text(arguments[0])))
            continue
        words = [_word_path(word, None) for word in _word_nodes(node)]
        script = _run_shell_script(words)
        if script is not None:
            shell.add(script)
        python |= set(_run_python(words))
    return shell, python


def _resolve_source(target: str, importer: str, files: frozenset[str]) -> str | None:
    """The tracked file TARGET names when IMPORTER sources it, else None. The
    lookup tries the root, IMPORTER's directory, then the last segment there."""
    directory = importer.rsplit("/", 1)[0] if "/" in importer else ""
    tail = target.rsplit("/", 1)[-1]
    candidates = [
        _normalize(target),
        _normalize(f"{directory}/{target}" if directory else target),
        _normalize(f"{directory}/{tail}" if directory else tail),
    ]
    return next((c for c in candidates if c in files), None)


def _shell_closure(
    entrypoints: list[str], root: Path, files: frozenset[str]
) -> tuple[set[str], set[str]]:
    """(shell files, Python files) ENTRYPOINTS source or run, transitively.
    The shell set leaves out the entry points themselves.
    """
    seen: set[str] = set()
    python: set[str] = set()
    pending = list(entrypoints)
    while pending:
        importer = pending.pop()
        try:
            text = (root / importer).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        shell_targets, python_targets = _shell_targets(text)
        python |= {
            resolved
            for target in python_targets
            if (resolved := _resolve_source(target, importer, files)) is not None
        }
        for target in shell_targets:
            resolved = _resolve_source(target, importer, files)
            if resolved is None or resolved in seen or resolved in entrypoints:
                continue
            seen.add(resolved)
            pending.append(resolved)
    return seen, python


@dataclass(frozen=True)
class Need:
    """One `sparse-checkout-needs:` declaration: a repo-relative PATH a file in
    the closure opens at run time, and the comment that declares it."""

    path: str
    declarer: str
    line: int


def declared_needs(reached: Iterable[str], root: Path) -> list[Need]:
    """Every `sparse-checkout-needs:` path the REACHED files declare in a real
    comment. A declaration with no path yields a `Need` with an empty path.
    """
    found: list[Need] = []
    for rel in sorted(reached):
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line, comment in sorted(comment_lines(text, rel).items()):
            for match in _NEEDS_RE.finditer(comment):
                declared = _BLOCK_END.sub("", match.group("paths"))
                found += [
                    Need(_normalize(path), rel, line)
                    for path in declared.split() or [""]
                ]
    return found


def _scan_targets(paths: Iterable[str], files: frozenset[str]) -> set[str]:
    """The tracked FILES that PATHS name, with every tracked file under a
    directory path, so each one is judged where it sits."""
    targets: set[str] = set()
    for path in paths:
        if path in files:
            targets.add(path)
            continue
        targets |= {rel for rel in files if rel.startswith(f"{path}/")}
    return targets


def _tracked(dep: str, files: frozenset[str]) -> bool:
    """A dependency exists when it is a tracked file or a tracked directory."""
    return dep in files or any(rel.startswith(f"{dep}/") for rel in files)


def _normalize(dep: str) -> str:
    return dep.removeprefix("./").rstrip("/")


def suppressions(text: str) -> tuple[dict[str, str], list[str]]:
    """(dep -> reason, deps suppressed without a reason) from
    `# sparse-checkout-ok:` markers in the workflow's `yaml_script_view`.
    """
    with_reason: dict[str, str] = {}
    reasonless: list[str] = []
    for match in _OPT_OUT_RE.finditer("\n".join(yaml_script_view(text))):
        dep = _normalize(match.group("dep"))
        reason = match.group("reason").strip()
        if reason:
            with_reason[dep] = reason
        else:
            reasonless.append(dep)
    return with_reason, reasonless


def uncovered(
    checkout: Checkout,
    files: frozenset[str],
    exempt: dict[str, str],
    root: Path,
    path_token_re: "re.Pattern[str]",
) -> tuple[list[str], list[Need]]:
    """(files the sparse-checkout list misses, declarations that name nothing)."""
    steps = _job_steps(checkout.window, root)
    shell_entrypoints = _shell_entrypoints(checkout, steps, files)
    sourced, shell_run_python = _shell_closure(shell_entrypoints, root, files)
    entrypoints = sorted(set(_entrypoints(checkout, steps, files)) | shell_run_python)
    imported = _imported(entrypoints, root, files)
    deps = _dependencies(steps, path_token_re) | imported | sourced | shell_run_python
    # Only the files this job EXECUTES are scanned for declarations, as
    # `ruff check x.py` runs nothing. A declared file can declare in turn, so
    # the scan repeats until it adds nothing new.
    executed = (
        set(entrypoints)
        | set(shell_entrypoints)
        | imported
        | sourced
        | _composite_dirs(steps)
    )
    needs: list[Need] = []
    scanned: set[str] = set()
    pending = _scan_targets(executed, files)
    while pending:
        scanned |= pending
        found = declared_needs(sorted(pending), root)
        needs += found
        declared = _scan_targets({need.path for need in found}, files)
        deps |= declared
        pending = declared - scanned
    missing = sorted(
        dep
        for dep in deps
        if _tracked(dep, files)
        and dep not in exempt
        and not covers(checkout, dep, files)
    )
    return missing, [need for need in needs if not _tracked(need.path, files)]


def tracked_files(root: Path) -> frozenset[str]:
    """Every tracked path under ROOT, or none outside a repository."""
    proc = subprocess.run(
        ["git", "ls-files"], cwd=root, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        return frozenset()
    return frozenset(line for line in proc.stdout.splitlines() if line)


def _git_repo_root() -> Path:
    """The repository the run reads, or the working directory outside one."""
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return Path.cwd()
    return Path(proc.stdout.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="the repository root to scan (default: `git rev-parse --show-toplevel`)",
    )
    parser.add_argument(
        "--dep-dir",
        action="append",
        default=list(DEFAULT_DEP_DIRS),
        metavar="DIR",
        help="a repo-relative top-level directory a run: step's dependency "
        "path may start with (repeatable); extends the default "
        f"({DEFAULT_DEP_DIRS[0]}) rather than replacing it",
    )
    args = parser.parse_args(argv)
    root = args.repo_root or _git_repo_root()
    path_token_re = _path_token_re(tuple(args.dep_dir))
    files = tracked_files(root)

    total = 0
    # Many jobs can reach one broken declaration. Report it once.
    said: set[Need] = set()
    for workflow in workflow_files(root / ".github" / "workflows"):
        text = workflow.read_text(encoding="utf-8")
        found = checkouts(text, workflow)
        rel = workflow.relative_to(root)
        if found is None:
            print(
                f"::error file={rel}::could not parse as YAML; cannot verify "
                "that each sparse-checkout list covers what its job reads — fix "
                "the syntax (or run actionlint) and re-check."
            )
            total += 1
            continue
        if not found:
            continue
        exempt, reasonless = suppressions(text)
        for dep in reasonless:
            print(
                f"::error file={rel}::`# {OPT_OUT}: {dep}` has no reason — a "
                "suppression must say why the dependency is safe to leave out "
                f"of the sparse-checkout list (`# {OPT_OUT}: {dep} <reason>`)."
            )
            total += 1
        for checkout in found:
            # An oversized `run:` block or an unreadable action is a finding.
            try:
                missing, strays = uncovered(
                    checkout, files, exempt, root, path_token_re
                )
            except (PathologicalInputError, UnreadableActionError) as err:
                print(
                    f"::error file={rel},line={checkout.line}::job "
                    f"{checkout.job_name}: {err}"
                )
                total += 1
                continue
            for need in strays:
                if need in said:
                    continue
                said.add(need)
                fault = (
                    f"`{NEEDS}: {need.path}` names no tracked file"
                    if need.path
                    else f"`{NEEDS}:` names no path"
                )
                print(
                    f"::error file={need.declarer},line={need.line}::{fault}. A "
                    "sparse-checkout list serves tracked files alone, so this "
                    "declaration widens nothing. Write each path relative to "
                    "the repository root, or drop the declaration."
                )
                total += 1
            for dep in missing:
                print(
                    f"::error file={rel},line={checkout.line}::job "
                    f"{checkout.job_name}: sparse-checkout list misses `{dep}`, "
                    "which this job's own steps reach — a step that sources, "
                    'invokes or opens it dies with "No such file or directory" '
                    "the first time that code path runs. Widen the sparse-checkout "
                    f"list, or annotate `# {OPT_OUT}: {dep} <reason>`."
                )
                total += 1
    if total:
        print(f"\nERROR: {total} sparse-checkout-closure violation(s) found.")
        print(
            "sparse-checkout sets SKIP_WORKTREE rather than removing an "
            "excluded entry, so every other check still sees a complete tree "
            "— only the runner disagrees, at the moment a step reaches it."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
