#!/usr/bin/env python3
"""
Catch a half-finished environment-variable rename: a prefixed env var that is
WRITTEN somewhere but never READ, or READ somewhere but never WRITTEN.

A reader of a renamed variable sees an unset value and takes its default branch
in silence. The check asks that each var under ``--prefix`` (required), such as
``GLOVEBOX_``, has both a write site and a read site:

  WRITE  ``export X=…`` or ``X=… cmd``; a YAML ``X: …`` key; ``os.environ["X"] =``.
  READ   ``$X`` or ``${X…``; ``os.environ``, ``os.getenv``; ``process.env.X``.

A composed name such as ``${prefix}${suffix}`` is never matched. A var that the
CI environment supplies or a templating layer reads opts out with
``# env-symmetry-ok: <VARNAME> <reason>`` anywhere in the tree. The reason is
required. The check reads every file that ``git ls-files`` lists and ignores the
file list from pre-commit.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_yaml_source  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_script_view  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()

# A `# env-symmetry-ok: NAME <reason>` opt-out with a non-empty reason.
_OPT_OUT = re.compile(r"#\s*env-symmetry-ok:\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s+\S")


def _name_pattern(prefix: str) -> str:
    """A regex fragment that matches a whole ``<PREFIX><UPPER…>`` variable token."""
    return rf"{re.escape(prefix)}[A-Z0-9_]+(?![a-z])"


def find_writes(text: str, prefix: str, is_yaml: bool) -> set[str]:
    """Var names WRITTEN in TEXT, with a scalar key counted only for YAML."""
    name = _name_pattern(prefix)
    writes: set[str] = set()
    # Shell assignment. A `$` or `{` before the name is a read, and `==` compares.
    for m in re.finditer(rf"(?<![A-Za-z0-9_${{}}])(?P<n>{name})=(?!=)", text):
        writes.add(m.group("n"))
    # Python `os.environ["X"] = …` (subscript assignment).
    for m in re.finditer(
        rf"os\.environ\[\s*['\"](?P<n>{name})['\"]\s*\]\s*=(?!=)", text
    ):
        writes.add(m.group("n"))
    if is_yaml:
        # A YAML `X: value` entry, anchored to the line start.
        for m in re.finditer(rf"(?m)^\s*(?P<n>{name}):\s*\S", text):
            writes.add(m.group("n"))
    return writes


def find_reads(text: str, prefix: str) -> set[str]:
    """Var names READ in TEXT."""
    name = _name_pattern(prefix)
    reads: set[str] = set()
    # Shell expansion `$X` or `${X…}` (the `{` form may carry `:-default` etc.).
    for m in re.finditer(rf"\$\{{?(?P<n>{name})\b", text):
        reads.add(m.group("n"))
    # Python `os.environ["X"]`, `os.environ.get("X"`, `os.getenv("X"`.
    for m in re.finditer(
        rf"os\.(?:environ\[|environ\.get\(|getenv\()\s*['\"](?P<n>{name})['\"]", text
    ):
        reads.add(m.group("n"))
    # JS/TS `process.env.X` or `process.env["X"]`.
    for m in re.finditer(
        rf"process\.env(?:\.(?P<n1>{name})\b|\[\s*['\"](?P<n2>{name})['\"])", text
    ):
        reads.add(m.group("n1") or m.group("n2"))
    return reads


def collect_optouts(text: str, path: str) -> set[str]:
    """Var names opted out via a reason-bearing ``# env-symmetry-ok: NAME …``.

    PATH picks the dialect. A workflow is read through ``yaml_script_view``, so a
    `#` inside a quoted scalar opts nothing out. One marker exempts a name across
    the whole tree.
    """
    scanned = "\n".join(yaml_script_view(text)) if is_yaml_source(path) else text
    return {m.group("name") for m in _OPT_OUT.finditer(scanned)}


class Imbalance(NamedTuple):
    """One prefixed env var missing a half: its name, its kind, and the files that
    hold the present half."""

    name: str
    kind: str
    files: list[str]


def analyze(sources: dict[str, str], prefix: str) -> list[Imbalance]:
    """Given a map of path→text, return (name, kind, files) for each prefixed var
    that is write-only or read-only.

    ``kind`` is ``"write-only"`` or ``"read-only"``, and ``files`` is sorted.
    """
    writes: dict[str, set[str]] = {}
    reads: dict[str, set[str]] = {}
    optouts: set[str] = set()
    for path, text in sources.items():
        is_yaml = is_yaml_source(path)
        for n in find_writes(text, prefix, is_yaml):
            writes.setdefault(n, set()).add(path)
        for n in find_reads(text, prefix):
            reads.setdefault(n, set()).add(path)
        optouts |= collect_optouts(text, path)

    results: list[Imbalance] = []
    for name in sorted(set(writes) | set(reads)):
        if name in optouts:
            continue
        if name in writes and name not in reads:
            results.append(Imbalance(name, "write-only", sorted(writes[name])))
        elif name in reads and name not in writes:
            results.append(Imbalance(name, "read-only", sorted(reads[name])))
    return results


def _tracked_sources(root: Path) -> dict[str, str]:
    """Every tracked text file, keyed by repo-relative path.

    The root CHANGELOG.md is history prose: a past `FOO=1` in it names a variable,
    and sets nothing, so it never counts as a write."""
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    sources: dict[str, str] = {}
    for rel in listing.split("\0"):
        if not rel or rel == "CHANGELOG.md":
            continue
        text = read_text_or_none(root / rel)
        if text is not None:
            sources[rel] = text
    return sources


def _message(name: str, kind: str, files: list[str]) -> str:
    where = ", ".join(files)
    if kind == "write-only":
        return (
            f"{name} is WRITTEN ({where}) but never read anywhere in the tree — a "
            "reader still referencing the old name silently sees an unset value. "
            "Add the read site (or fix the reader's name), or annotate "
            f"'# env-symmetry-ok: {name} <reason>' if it is consumed out of band."
        )
    return (
        f"{name} is READ ({where}) but never written anywhere in the tree — the "
        "reader gets an unset value because the writer uses a different name. Add "
        f"the write site (or fix the writer's name), or annotate "
        f"'# env-symmetry-ok: {name} <reason>' if it is supplied externally."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="env-var write/read symmetry check")
    parser.add_argument(
        "--prefix", required=True, help="only vars named <PREFIX>… are checked"
    )
    parser.add_argument(
        "files", nargs="*", help="ignored — the tree is self-discovered"
    )
    args = parser.parse_args(argv)

    sources = _tracked_sources(REPO_ROOT)
    results = analyze(sources, args.prefix)
    for name, kind, files in results:
        print(f"::error::{_message(name, kind, files)}")
    if results:
        print(f"\nERROR: {len(results)} env-var symmetry violation(s) found.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
