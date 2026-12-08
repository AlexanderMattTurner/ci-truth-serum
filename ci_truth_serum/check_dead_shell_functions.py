#!/usr/bin/env python3
"""Flag a shell function this tree defines but nothing calls.

A function that no code calls rots, and it tells a reader that a code path exists.

The check reads definitions only from the production shell files on argv. A
caller can sit in a workflow `run:` block, so it finds references in every
tracked file under `--repo-root` except tests and docs. A function is DEAD
when its name appears nowhere else as a whole word. The bash grammar finds the
definitions and strips the comments, so prose and heredoc text define and call
nothing. A runtime name such as `ck_${name//-/_}` counts as a reference to every
function with the `ck_` prefix.

A copy of the definition in a file outside argv reads as a reference. So the
check can miss a dead function, but it never invents one.

`--always-live NAME` (repeatable) adds to the built-in names that the shell
itself calls. The check keeps no baseline: every dead function fails the run.
"""

import argparse
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    iter_nodes,
    node_text,
    parse,
    strip_comments,
)
from _cts_linecheck import refuse_unparseable, run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_shell_source, is_test_path  # noqa: E402,I001  # pylint: disable=wrong-import-position

# Names that the shell itself calls, so an absent textual caller never means dead.
ALWAYS_LIVE = frozenset(
    {
        "main",  # conventional top-level entrypoint, invoked as `main "$@"`
        "command_not_found_handle",  # bash's special not-found dispatch hook
        "command_not_found_handler",  # zsh's special not-found dispatch hook
    }
)

_DOC_SUFFIXES = frozenset({".md", ".markdown", ".rst", ".txt"})

_TOKEN_RE = re.compile(r"[\w.:-]+")


def extract_defs(text: str) -> list[tuple[str, int]]:
    """(name, 1-based lineno) for every `function_definition` node in TEXT, in either form."""
    defs: list[tuple[str, int]] = []
    for node in iter_nodes(parse(text), "function_definition"):
        name_node = next((c for c in node.children if c.type == "word"), None)
        if name_node is not None:
            defs.append((node_text(name_node), node.start_point[0] + 1))
    return defs


def _dispatch_markers(name: str) -> list[str]:
    """Constructed-name markers for NAME: each prefix that ends in `_`, followed by `${`.

    The marker `ck_${` finds `ck_cli_help`. A prefix needs a letter or digit,
    because a bare `_${` matches every `word_${var}` expansion."""
    return [
        name[: i + 1] + "${"
        for i, ch in enumerate(name)
        if ch == "_" and i + 1 < len(name) and any(c.isalnum() for c in name[:i])
    ]


def _is_doc(rel: str) -> bool:
    """A documentation file, where a function name is a mention, not a call."""
    path = Path(rel)
    return path.suffix in _DOC_SUFFIXES or "docs" in path.parts


def tracked_reference_files(repo_root: Path) -> list[str]:
    """Every tracked path under REPO_ROOT that is not a test or a doc.

    The index can list a path that a rename removed."""
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    return [
        rel for rel in tracked if rel and not is_test_path(rel) and not _is_doc(rel)
    ]


def reference_text(repo_root: Path, rel: str) -> str | None:
    """REL's text with shell comments stripped, or None when it cannot be read."""
    try:
        text = (repo_root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if is_shell_source(rel, text.split("\n", 1)[0]):
        return strip_comments(text)
    return text


def reference_counts(repo_root: Path) -> tuple[Counter[str], str]:
    """(token counts, whole scanned text) across every REPO_ROOT reference file."""
    total: Counter[str] = Counter()
    joined: list[str] = []
    for rel in tracked_reference_files(repo_root):
        text = reference_text(repo_root, rel)
        if text is None:
            continue
        total.update(_TOKEN_RE.findall(text))
        joined.append(text)
    return total, "\n".join(joined)


class DeadFn(NamedTuple):
    """A function with no caller: its file, name, and definition line."""

    rel: str
    name: str
    lineno: int


def find_dead(
    paths: list[str],
    repo_root: Path,
    always_live: frozenset[str] = frozenset(),
) -> list[DeadFn]:
    """Every function that a production shell file in PATHS defines and REPO_ROOT
    never references, apart from ALWAYS_LIVE and the built-in names."""
    live = ALWAYS_LIVE | always_live
    total, corpus = reference_counts(repo_root)
    dead: list[DeadFn] = []
    for path in paths:
        if is_test_path(path):
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not is_shell_source(path, text.split("\n", 1)[0]):
            continue
        stripped = strip_comments(text)
        lines = stripped.splitlines()
        file_defs = extract_defs(stripped)
        own: Counter[str] = Counter()
        for name, lineno in file_defs:
            own[name] += _TOKEN_RE.findall(lines[lineno - 1]).count(name)
        for name, lineno in file_defs:
            if name in live:
                continue
            if total[name] - own[name] > 0:
                continue
            if any(marker in corpus for marker in _dispatch_markers(name)):
                continue
            dead.append(DeadFn(path, name, lineno))
    return sorted(dead)


def _default_repo_root() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            "check_dead_shell_functions: not inside a git repository — pass "
            "--repo-root explicitly."
        )
    return result.stdout.strip()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        default=None,
        metavar="DIR",
        help="root of the reference sweep (default: `git rev-parse --show-toplevel`)",
    )
    parser.add_argument(
        "--always-live",
        action="append",
        default=[],
        metavar="NAME",
        help="a function name that is never dead — extends the built-in "
        "entrypoint/dispatch-hook allowlist (repeatable)",
    )
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    if not args.files:
        print(
            "check_dead_shell_functions: no files to scan. This check reads "
            "only the paths you give it, so an empty run would report a clean "
            "pass over nothing.",
            file=sys.stderr,
        )
        print(
            "  to scan the whole tree: git ls-files -z | xargs -0 python -m "
            "ci_truth_serum.check_dead_shell_functions",
            file=sys.stderr,
        )
        return 2
    repo_root = Path(args.repo_root) if args.repo_root else Path(_default_repo_root())
    refused = refuse_unparseable(args.files)
    readable = [path for path in args.files if path not in refused]
    dead = find_dead(readable, repo_root, frozenset(args.always_live))
    if not dead:
        return 1 if refused else 0
    for rel, name, lineno in dead:
        print(
            f"{rel}:{lineno}: `{name}` is referenced only from its own "
            "definition line — no production code calls it. Remove it, or "
            f"pass `--always-live {name}` when the shell itself dispatches it "
            "by a name the text never spells out.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
