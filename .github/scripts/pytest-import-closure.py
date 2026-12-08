#!/usr/bin/env python3
"""Print every in-repo file that executes when pytest COLLECTS the given tests.

A decide-gated workflow can watch these files instead of a `paths-regex` that
repeats the test imports. A regex that disagrees skips the job, which reports a pass.

Collection-time only: module-level imports, class bodies, and each conftest.py
up to the repo root. An import in a function body is not a dependency. A
third-party import resolves to nothing.

Stdlib only, with no import of the code, because the decide job runs on a bare
runner. Run as `python3 .github/scripts/pytest-import-closure.py <test>...`.
An unreadable or unparsable file exits non-zero: a short closure is the failure.
"""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def module_level_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    """The import statements that run when the module is imported.

    It stops at a function or lambda body, which import does not run.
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

    `from pkg import name` gives both `pkg` and `pkg.name`; the caller keeps what resolves.
    """
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    prefix: tuple[str, ...] = ()
    if node.level:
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
    """The in-repo files a dotted module name executes, each ancestor included.

    `root` is a parameter, because the decide job can analyze another checkout.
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
    # A target outside the tree would loop forever at `/`.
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
        # pytest imports a target as a dotted module, so its ancestor packages run too.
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
