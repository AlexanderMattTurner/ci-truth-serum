#!/usr/bin/env python3
"""Print every in-repo file that executes when pytest COLLECTS the given tests.

A decide-gated workflow states its inputs as a `paths-regex`, a second spelling of the
facts that the test imports already state. When the two disagree, the work job skips and
report-job-result counts the skip as a pass. This module is the one definition of "what a
pytest target depends on", so callers read it instead of retyping it.

Collection-time only. Module-level imports and class bodies run when pytest imports the
module. An import inside a function body runs only on a call, so it is not a dependency.
pytest also imports every conftest.py from each target's directory up to the repo root.

Resolution is repo-relative and first-party only: a third-party import resolves to nothing.

Stdlib only, and it parses the code without IMPORTING it, because the decide job runs on a
bare runner. Run as `python3 .github/scripts/pytest-import-closure.py <test>...`.

An unreadable target or a file that will not parse exits non-zero, because a short closure
is the failure the caller prevents.
"""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def module_level_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    """The import statements that run when the module is imported.

    Descends into `if`/`try`/`with`/`for` blocks and class bodies, which all
    execute at import. Stops at a function or lambda body, which does not.
    """
    found: list[ast.Import | ast.ImportFrom] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                found.append(child)
            elif not isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
            ):
                stack.append(child)
    return found


def candidate_modules(
    node: ast.Import | ast.ImportFrom, path: Path, repo_root: Path
) -> list[str]:
    """Dotted module names an import statement in `path` can name.

    `from pkg import name` can name an attribute of `pkg` or a SUBMODULE `pkg.name`.
    Both spellings are emitted, and the caller keeps the one that resolves to a file.
    A relative import is anchored against the package of `path`, so it resolves too.
    """
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    prefix: tuple[str, ...] = ()
    if node.level:
        # A module's package is its directory, and so is an __init__.py's package.
        package = path.relative_to(repo_root).parts[:-1]
        depth = len(package) - (node.level - 1)
        if depth < 0:
            raise SystemExit(
                f"pytest-import-closure: relative import in {path} reaches above the repo"
            )
        prefix = package[:depth]
    if node.module:
        prefix += tuple(node.module.split("."))
    names = [".".join((*prefix, alias.name)) for alias in node.names]
    # `from . import x` in a repo-root module has no enclosing package to resolve.
    return [*names, ".".join(prefix)] if prefix else names


def resolve_modname(module: str, root: Path) -> list[Path]:
    """The in-repo files a dotted module name executes, or [] when it is not ours.

    Importing a submodule runs each ancestor `__init__.py` first, so every ancestor joins.
    `root` is a parameter, because the decide job's selector can analyze another checkout.
    """
    parts = module.split(".")
    found = []
    for depth in range(1, len(parts) + 1):
        base = root / Path(*parts[:depth])
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                found.append(candidate)
                break
    return found


def conftests_above(target: Path, root: Path) -> list[Path]:
    """Every conftest.py pytest imports for `target`, nearest directory first."""
    found = []
    directory = target.resolve().parent
    # resolve() follows symlinks. A target outside the tree would walk to `/`, where
    # Path('/').parent is itself, and the loop would hang the decide job.
    if not directory.is_relative_to(root):
        raise SystemExit(f"pytest-import-closure: {target} resolves outside the repo")
    while True:
        conftest = directory / "conftest.py"
        if conftest.is_file():
            found.append(conftest)
        if directory == root:
            return found
        directory = directory.parent


def closure(targets: list[Path]) -> set[Path]:
    """Every in-repo file that runs when pytest collects `targets`."""
    seen: set[Path] = set()
    queue = [t.resolve() for t in targets]
    for target in list(queue):
        queue.extend(conftests_above(target, REPO_ROOT))
        # pytest imports a target as a dotted module, so each ancestor __init__.py runs
        # first. Queue the ancestors here, so that the closure always watches them.
        queue.extend(
            resolve_modname(
                ".".join(target.relative_to(REPO_ROOT).with_suffix("").parts), REPO_ROOT
            )
        )
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            raise SystemExit(
                f"pytest-import-closure: cannot parse {path}: {exc}"
            ) from exc
        for node in module_level_imports(tree):
            for module in candidate_modules(node, path, REPO_ROOT):
                queue.extend(resolve_modname(module, REPO_ROOT))
    return seen


def main(argv: list[str]) -> None:
    if not argv:
        raise SystemExit("usage: pytest-import-closure.py <test-path>...")
    targets = []
    for arg in argv:
        path = REPO_ROOT / arg
        if not path.is_file():
            raise SystemExit(f"pytest-import-closure: no such test file: {arg}")
        targets.append(path)
    for path in sorted(closure(targets)):
        print(path.relative_to(REPO_ROOT))


if __name__ == "__main__":
    main(sys.argv[1:])
