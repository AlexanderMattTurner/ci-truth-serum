"""A consumer's own module must not be able to shadow this package's helpers.

PROBLEM CLASS — a bare sibling import reads ``sys.modules`` before ``sys.path``. Every
module here imports its siblings by bare name, so a consumer that imports a module of the
same name FIRST owns the cache entry. The ``sys.path.insert`` prelude cannot prevent that.

The error then blames this package for a name it does define:

    ImportError: cannot import name 'safe_load' from '_fastyaml'

A relative import fails when a check runs as ``python ci_truth_serum/x.py``, so the
``_cts_`` prefix keeps these names off any name a consumer is likely to pick.
"""

import ast
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import ci_truth_serum

PACKAGE_DIR = Path(ci_truth_serum.__file__).resolve().parent
MODULES = sorted(p.stem for p in PACKAGE_DIR.glob("*.py") if p.stem != "__init__")
SIBLINGS = frozenset(MODULES)
PREFIX = "_cts_"
# Names a consumer repository is likely to pick for a module of its own.
OLD_NAMES = ["_fastyaml", "_linecheck", "_bash_ast", "_js_ast", "_registry"]


def _flat_sibling_imports(source: str) -> list[str]:
    """Every sibling module SOURCE imports by bare name."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module in SIBLINGS:
                found.append(node.module)
        elif isinstance(node, ast.Import):
            found.extend(a.name for a in node.names if a.name in SIBLINGS)
    return found


def test_the_package_has_modules_to_check() -> None:
    """Non-vacuity: with no modules, every case below would pass."""
    assert len(MODULES) > 50, f"read only {len(MODULES)} modules from {PACKAGE_DIR}"


@pytest.mark.parametrize("module", MODULES)
def test_a_bare_sibling_import_names_a_prefixed_module(module: str) -> None:
    """Scope is the leading-underscore helpers. A check module that another check imports is
    less exposed, and `sync_required_checks` is a published console script."""
    unprefixed = [
        name
        for name in _flat_sibling_imports(
            (PACKAGE_DIR / f"{module}.py").read_text(encoding="utf-8")
        )
        if name.startswith("_") and not name.startswith(PREFIX)
    ]
    assert not unprefixed, (
        f"ci_truth_serum/{module}.py imports {unprefixed} by bare name. A consumer "
        f"module of that name on sys.path takes the sys.modules entry first and this "
        f"module binds to it. Rename the sibling to {PREFIX}<name> and update its "
        "importers."
    )


def _shadow_dir(where: Path, names: list[str]) -> Path:
    """A directory holding a hostile module for each of NAMES."""
    where.mkdir(parents=True, exist_ok=True)
    for name in names:
        # It must import cleanly: a module that raised would stop the consumer's own import.
        (where / f"{name}.py").write_text(
            "SHADOW = 'a consumer module, not this package'\n", encoding="utf-8"
        )
    return where


def _import_every_module_with(
    shadow: Path, names: list[str]
) -> subprocess.CompletedProcess[str]:
    """Import the whole package in a fresh interpreter whose sys.path holds SHADOW.

    sys.modules in THIS process already holds the real siblings and would hide it."""
    program = textwrap.dedent(f"""
        import sys, importlib, pkgutil
        sys.path.insert(0, {str(shadow)!r})
        for _name in {names!r}:
            importlib.import_module(_name)   # the consumer imports FIRST, as glovebox did
        import ci_truth_serum
        failed = []
        for m in pkgutil.iter_modules(ci_truth_serum.__path__):
            try:
                importlib.import_module("ci_truth_serum." + m.name)
            except Exception as exc:
                failed.append(f"{{m.name}}: {{type(exc).__name__}}: {{exc}}")
        print("\\n".join(failed))
        sys.exit(1 if failed else 0)
    """)
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        check=False,
        cwd=PACKAGE_DIR.parent,
    )


def test_the_package_survives_a_consumer_holding_the_old_names(tmp_path: Path) -> None:
    shadow = _shadow_dir(tmp_path / "consumer", OLD_NAMES)
    done = _import_every_module_with(shadow, OLD_NAMES)
    assert done.returncode == 0, (
        f"a consumer module shadowed a package helper:\n{done.stdout}{done.stderr}"
    )


def test_a_consumer_holding_the_PREFIXED_names_still_breaks_it(tmp_path: Path) -> None:
    """Non-vacuity: the prefix moves the names, and bare imports stay unsafe."""
    shadow = _shadow_dir(tmp_path / "hostile", [f"{PREFIX}fastyaml"])
    done = _import_every_module_with(shadow, [f"{PREFIX}fastyaml"])
    # A broken harness also exits non-zero, so the output must name the shadowed module.
    assert done.returncode != 0 and f"{PREFIX}fastyaml" in done.stdout, (
        "shadowing the prefixed name changed nothing, so these imports no longer "
        f"read sys.path and this file is testing a property the code lost. "
        f"exit={done.returncode} stdout={done.stdout!r} stderr={done.stderr!r}"
    )
