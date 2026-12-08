"""Shared helpers used by multiple test modules.

Lives in a regular module (not `conftest.py`) so it can be imported directly
without manipulating `sys.path` or relying on the conftest plugin loader.
"""

import ast
import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import yaml

REPO_ROOT = Path(
    subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=Path(__file__).resolve().parent,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
)
HOOKS_DIR = REPO_ROOT / "ci_truth_serum"


def dogfood_extras_exclude() -> "re.Pattern[str]":
    """The dogfood check-extras hook's exclude regex from .pre-commit-config.yaml —
    the one authoritative definition of what the extras aggregate skips in this
    repo, so tree-clean tests scan exactly the set the hook enforces."""
    config = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    for repo in config["repos"]:
        for hook in repo.get("hooks", []):
            if hook.get("id") == "check-extras":
                return re.compile(hook["exclude"])
    raise AssertionError("check-extras dogfood hook not in .pre-commit-config.yaml")


def load_hook(filename: str, modname: str) -> ModuleType:
    """Load a ci-truth-serum hook script by path and drive its functions directly.

    The hooks live in ``ci_truth_serum/`` outside any importable package layout the tests
    share, so each is loaded from its file. ``modname`` is the (arbitrary) module
    name to register the loaded module under.
    """
    src = HOOKS_DIR / filename
    spec = importlib.util.spec_from_file_location(modname, src)
    assert spec and spec.loader, src
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GIT_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def git_env() -> dict[str, str]:
    """Environment for running git in test sandboxes."""
    return {**os.environ, **GIT_IDENTITY_ENV}


def init_test_repo(path: Path) -> None:
    """Init a throwaway repo with signing/hooks disabled so fixtures can commit
    in any environment (including CI runners with enforced commit signing)."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    for k, v in [
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
        ("user.name", "t"),
        ("user.email", "t@t"),
        ("core.hooksPath", "/dev/null"),
    ]:
        subprocess.run(["git", "config", "--local", k, v], cwd=path, check=True)


def commit_all(repo: Path, message: str = "fixture") -> str:
    """Stage everything and create a commit; returns the resulting SHA."""
    env = git_env()
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", message],
        cwd=repo,
        env=env,
        check=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return sha.stdout.strip()


_SCRIPT_DIRS = [
    REPO_ROOT / "ci_truth_serum",
    REPO_ROOT / ".github" / "scripts",
    REPO_ROOT / ".claude" / "hooks",
    REPO_ROOT / ".hooks",
]


def copy_script_to(script_name: str, dest_dir: Path) -> Path:
    """Copy a repo script into `dest_dir`, preserving the executable bit."""
    for src_dir in _SCRIPT_DIRS:
        src = src_dir / script_name
        if src.exists():
            dest = dest_dir / script_name
            shutil.copy2(src, dest)
            dest.chmod(0o755)
            return dest
    raise FileNotFoundError(f"Could not find {script_name} in any known location")


def local_import_closure(script: Path) -> list[Path]:
    """SCRIPT plus every sibling module it imports, directly or through another.

    A script under ``.github/scripts/`` reaches its helpers with a plain
    ``import name`` after a ``sys.path`` insert. A test that copies the script
    into a temporary tree must copy those helpers too, and a hand-written list of
    them goes stale the day a script gains an import.
    """
    found: dict[str, Path] = {}
    pending = [script]
    while pending:
        current = pending.pop()
        if current.name in found:
            continue
        found[current.name] = current
        if current.suffix != ".py":
            continue
        for node in ast.walk(ast.parse(current.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                sibling = current.with_name(name.split(".")[0] + ".py")
                if sibling.is_file():
                    pending.append(sibling)
    return list(found.values())


def copy_script_with_imports(script: Path, dest_dir: Path) -> None:
    """Copy SCRIPT and its sibling imports into DEST_DIR, keeping file modes."""
    for source in local_import_closure(script):
        shutil.copy2(source, dest_dir / source.name)


def unscanned_note(err: str) -> str:
    """Just the `did not run` note out of ERR.

    A caller asking whether a member is named AS UNSCANNED must read the note,
    not all of stderr. Searching the whole stream answered the same question
    only while the note was the only thing in it: `run_tier` and
    `run_selection` also print a start marker naming every member they run, so
    a member that RAN appears in stderr too.
    """
    lines = err.split("\n")
    start = next(i for i, line in enumerate(lines) if "did not run" in line)
    return "\n".join(lines[start:])


# ── trace-ci end-to-end fixtures ──────────────────────────────────────────
# The end-to-end cases of four trace-ci suites under tests/cts/ share these.

# The character that starts each recipe line of a makefile.
TAB = "\t"


def write_test_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """A git repository at TMP_PATH that tracks FILES, a map of path to text."""
    init_test_repo(tmp_path)
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


# A CircleCI config whose one job installs uv on line 9 and runs `make check`.
MAKE_CHECK_CONFIG = """\
version: 2.1
jobs:
  test:
    docker:
    - image: cimg/base@sha256:0000000000000000000000000000000000000000000000000000000000000000
    steps:
    - checkout
    - run: |
        pip install uv
        make check
"""

# A makefile with three defects: a `$(shell …)` call whose failure make
# hides, an ignored error, and a pipe that loses a status.
VACUOUS_MAKEFILE = f"""\
FILES := $(shell git ls-files '*.txt')
check:
{TAB}@echo linting $(FILES)
{TAB}-false
{TAB}producer | consumer
"""


def circleci_config(command: str, job: str = "") -> str:
    """A CircleCI config whose one job runs COMMAND on line 8, plus the lines
    of JOB, which go before `docker:`."""
    image = "cimg/base@sha256:" + "0" * 64
    return (
        f"version: 2.1\njobs:\n  test:\n{job}    docker:\n    - image: {image}\n"
        f"    steps:\n    - checkout\n    - run: {command}\n"
    )
