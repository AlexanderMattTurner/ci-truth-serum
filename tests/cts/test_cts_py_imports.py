"""Example-based tests for ci_truth_serum/_cts_py_imports.py, which walks the local
imports of a Python entry point as the plain interpreter does.

- The walk finds a script that is reachable only through the entry point's own
  `sys.path` insert.
- A stdlib name is never unresolved, and a third-party name is never a local file.
"""

from pathlib import Path

import pytest

from tests._helpers import load_hook

py_imports = load_hook("_cts_py_imports.py", "check_py_imports")


def write(root: Path, rel: str, body: str) -> Path:
    """Write BODY to ROOT/REL, creating parent directories, and return the path."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


# ── interpreter_scripts ──────────────────────────────────────────────────
@pytest.mark.parametrize(
    "words, expected",
    [
        (["python3", "script.py"], ["script.py"]),
        (["/usr/bin/python3.12", "script.py"], ["script.py"]),
        # An option before the script does not end the search for one.
        (["python3", "-I", "script.py"], ["script.py"]),
        # `-m` names a MODULE; the `.py` after it is that module's own argument.
        (["python3", "-m", "pytest", "tests/x.py"], []),
        # `-c` runs the string after it; a later `.py` is only `sys.argv`.
        (["python3", "-c", "print(1)", "helper.py"], []),
        # A word that an expansion decides reads as None and ends the search.
        (["python3", None, "script.py"], []),
        (["bash", "script.py"], []),
    ],
)
def test_interpreter_scripts(words, expected) -> None:
    assert py_imports.interpreter_scripts(words) == expected


# ── local_files ──────────────────────────────────────────────────────────
def test_local_files_resolves_a_sibling_module(tmp_path: Path) -> None:
    mod = write(tmp_path, "sibling.py", "x = 1\n")
    assert py_imports.local_files("sibling", (tmp_path,)) == [mod]


def test_local_files_resolves_every_module_under_a_package(tmp_path: Path) -> None:
    write(tmp_path, "pkg/__init__.py", "")
    a = write(tmp_path, "pkg/a.py", "")
    b = write(tmp_path, "pkg/b.py", "")
    init = tmp_path / "pkg" / "__init__.py"
    assert py_imports.local_files("pkg", (tmp_path,)) == sorted([init, a, b])


def test_local_files_returns_nothing_for_a_name_absent_from_every_root(
    tmp_path: Path,
) -> None:
    assert py_imports.local_files("nope", (tmp_path,)) == []


# ── walk_imports: resolvable local imports ────────────────────────────────
def test_a_plain_sibling_import_is_resolved_and_visited(tmp_path: Path) -> None:
    entry = write(tmp_path, "entry.py", "import sibling\n")
    sibling = write(tmp_path, "sibling.py", "x = 1\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == set()
    assert visited == {entry, sibling}


def test_a_relative_import_resolves_the_sibling_it_names(tmp_path: Path) -> None:
    entry = write(tmp_path, "entry.py", "from . import helper\n")
    helper = write(tmp_path, "helper.py", "x = 1\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == set()
    assert visited == {entry, helper}


def test_from_a_package_import_walks_every_file_the_package_holds(
    tmp_path: Path,
) -> None:
    """`from mypkg import thing` names only the MODULE `mypkg`. `thing` is an attribute,
    so the walk must not demand a file for it."""
    entry = write(tmp_path, "entry.py", "from mypkg import thing\n")
    init = write(tmp_path, "mypkg/__init__.py", "")
    sub = write(tmp_path, "mypkg/sub.py", "y = 2\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == set()
    assert visited == {entry, init, sub}


def test_an_import_reached_only_through_a_sys_path_insert_is_still_found(
    tmp_path: Path,
) -> None:
    """`sys.path.insert(0, …)` can name a directory OUTSIDE the script's own tree, and
    the walk must still search it."""
    entry = write(
        tmp_path,
        "app/entry.py",
        "import sys\n"
        "from pathlib import Path\n"
        'sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "libs"))\n'
        "import helper2\n",
    )
    helper2 = write(tmp_path, "libs/helper2.py", "z = 3\n")
    unresolved, visited = py_imports.walk_imports([entry])
    # `sys` and `pathlib` are stdlib, so neither is a missing dependency.
    assert unresolved == set()
    assert visited == {entry, helper2}


def test_an_os_path_join_dirname_insert_is_folded_too(tmp_path: Path) -> None:
    """The `os.path` form of the same insert takes a separate fold path."""
    entry = write(
        tmp_path,
        "entry.py",
        "import os\n"
        "import sys\n"
        'sys.path.insert(0, os.path.join(os.path.dirname(__file__), "shared"))\n'
        "import util\n",
    )
    util = write(tmp_path, "shared/util.py", "a = 1\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == set()
    assert visited == {entry, util}


def test_a_parents_index_insert_is_folded(tmp_path: Path) -> None:
    """`.parents[N]` is a separate fold, and must not raise when N is out of range."""
    entry = write(
        tmp_path,
        "a/b/entry.py",
        "from pathlib import Path\n"
        "import sys\n"
        'sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared2"))\n'
        "import mod\n",
    )
    mod_file = write(tmp_path, "a/shared2/mod.py", "b = 2\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == set()
    assert visited == {entry, mod_file}


# ── walk_imports: names that stay unresolved ──────────────────────────────
def test_a_missing_module_stays_unresolved_and_unvisited(tmp_path: Path) -> None:
    entry = write(tmp_path, "entry.py", "import totally_not_a_real_package_xyz\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == {"totally_not_a_real_package_xyz"}
    assert visited == {entry}


def test_an_entrypoint_with_no_imports_visits_only_itself(tmp_path: Path) -> None:
    entry = write(tmp_path, "entry.py", "x = 1\n")
    unresolved, visited = py_imports.walk_imports([entry])
    assert unresolved == set()
    assert visited == {entry}


# ── walk_imports: unreadable / unparseable input ──────────────────────────
def test_a_missing_entrypoint_is_silently_skipped(tmp_path: Path) -> None:
    """`check_sparse_checkout_closure` may pass an entry point that is not on disk."""
    unresolved, visited = py_imports.walk_imports([tmp_path / "missing.py"])
    assert unresolved == set()
    assert visited == set()


def test_an_unparseable_entrypoint_raises(tmp_path: Path) -> None:
    """A half-written file crashes the walk; it never gives a silent empty one."""
    entry = write(tmp_path, "entry.py", "def broken(:\n")
    with pytest.raises(SyntaxError):
        py_imports.walk_imports([entry])
