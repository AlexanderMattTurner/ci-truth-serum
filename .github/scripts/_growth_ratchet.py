"""A per-file growth ratchet, judged against the commit that a change diverged from.

A ratchet counts SITES in each file that a change touched: one site for each unit
past a cap. The check refuses a file that holds more sites than at the diff base.
An old site stays legal until somebody removes it. Thus a tree with existing
violations can adopt a cap without a baseline file. A site that moves inside its
file costs nothing. A site that moves to another file passes when the change as a
whole adds none.

This is the ratchet that agent-glovebox's `_treecheck.py` defines, cut to what
`comment-block-length.py` uses.
"""

import functools
import os
import subprocess
import sys
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

DIFF_BASE_ENV = "CTS_DIFF_BASE"


def _git(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        # cwd-git-ok: the working directory is the scan root, as every path here is relative to it.
        ["git", *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


def _default_branch() -> str:
    """Origin's default branch as `origin/<name>`, or `origin/main` when origin/HEAD is unset."""
    found = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return found.stdout.strip() if found.returncode == 0 else "origin/main"


def diff_base() -> str:
    """The commit this change diverged from: `$CTS_DIFF_BASE`, else the merge-base
    with origin's default branch, else with the local branch of that name.

    A base that resolves to nothing raises, because a base that silently became
    HEAD would report every change clean.
    """
    base = os.environ.get(DIFF_BASE_ENV)
    if base:
        return base
    remote = _default_branch()
    refs = (remote, remote.removeprefix("origin/"))
    for ref in refs:
        found = subprocess.run(
            ["git", "merge-base", ref, "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if found.returncode == 0 and found.stdout.strip():
            return found.stdout.strip()
    raise SystemExit(
        f"no merge-base with {' or '.join(refs)}: set {DIFF_BASE_ENV} to the "
        "commit that this change diverged from"
    )


def merge_parents() -> list[str]:
    """Every `MERGE_HEAD` revision, or an empty list when no merge is in progress."""
    found = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return found.stdout.split()


def changed_paths(base: str, *, staged: bool) -> tuple[list[str], list[str]]:
    """The paths changed since BASE, as (head side, base side). Rename detection is
    off, so a rename names both paths. The head side is read from the worktree, or
    from the index under STAGED."""

    def diff(diff_filter: str) -> list[str]:
        where = ["--cached"] if staged else []
        out = _git(
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            f"--diff-filter={diff_filter}",
            *where,
            base,
        )
        return sorted(path for path in out.split("\0") if path)

    return diff("AMT"), diff("DMT")


def renamed_from(base: str, *, staged: bool) -> dict[str, str]:
    """{path now: path at BASE} for each file that git's rename detection pairs."""
    out = _git(
        "diff",
        *(["--staged"] if staged else []),
        "--name-status",
        "--diff-filter=R",
        "-M",
        "-z",
        base,
    ).split("\0")
    return dict(zip(out[2::3], out[1::3], strict=True))


def blobs_present(revision: str, paths: Sequence[str]) -> list[str]:
    """The PATHS that REVISION carries as a file."""
    if not paths:
        return []
    out = _git(
        "cat-file",
        "--batch-check=%(objecttype)",
        stdin="".join(f"{revision}:{rel}\n" for rel in paths),
    ).splitlines()
    return [rel for rel, kind in zip(paths, out, strict=True) if kind == "blob"]


def blobs_at(revision: str, paths: Sequence[str]) -> dict[str, str]:
    """The text of each of PATHS as REVISION holds it. An empty REVISION names the index.

    A path that REVISION does not carry raises: a missing file must never read as an empty one.
    """
    if not paths:
        return {}
    argv = ["git", "cat-file", "--batch"]
    names = "".join(f"{revision}:{rel}\n" for rel in paths)
    out = subprocess.run(
        argv, input=names.encode(), capture_output=True, check=True
    ).stdout
    blobs, at = {}, 0
    for rel in paths:
        end = out.index(b"\n", at)
        size = out[at:end].rpartition(b" ")[2]
        if not size.isdigit():
            raise subprocess.CalledProcessError(1, argv, output=out[at:end])
        at = end + 1 + int(size) + 1
        blobs[rel] = out[end + 1 : at - 1].decode("utf-8", errors="replace")
    return blobs


def tracked_files() -> list[str]:
    """Every tracked path. An empty listing raises, because each caller would then pass a tree it never read."""
    paths = [path for path in _git("ls-files", "-z").split("\0") if path]
    if not paths:
        raise SystemExit(
            "git ls-files named no file, so no ratchet can judge this tree"
        )
    return paths


def listed_texts(
    paths: Sequence[str], tracked: frozenset[str], *, staged: bool
) -> dict[str, str]:
    """{path: text} for each tracked path of PATHS, from the index under STAGED,
    else from the worktree."""
    rels = [rel for rel in (os.path.relpath(path) for path in paths) if rel in tracked]
    if staged:
        return blobs_at("", rels)
    return {
        rel: Path(rel).read_text(encoding="utf-8", errors="replace")
        for rel in rels
        if Path(rel).is_file()
    }


@dataclass(frozen=True, slots=True)
class RatchetSpec:
    """A ratchet's label and the three phrases that its verdict splices in."""

    label: str
    noun: str
    why: str
    remedy: str

    def __post_init__(self) -> None:
        for name in ("noun", "why", "remedy"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must be a non-empty sentence")


class SiteMeasure(Protocol):
    """One entry per counted site in TEXT, the content of path REL."""

    def __call__(self, rel: str, text: str) -> Sequence[Hashable]: ...


@dataclass(frozen=True, kw_only=True, slots=True)
class GrowthRatchet:
    """A site measure and, optionally, a second total that must grow for a finding."""

    measure: SiteMeasure
    spec: RatchetSpec
    refuses: bool = True
    total: Callable[[str, str], int] | None = None

    def count(self, rel: str, text: str) -> int:
        return len(self.measure(rel, text))


@dataclass(frozen=True, kw_only=True, slots=True)
class _Change:
    """The files changed since one base revision: their texts now, and at that base."""

    now: Mapping[str, str]
    then: Mapping[str, str]

    def net(self, count: Callable[[str, str], int]) -> int:
        return sum(count(rel, text) for rel, text in self.now.items()) - sum(
            count(rel, text) for rel, text in self.then.items()
        )


def _grown(
    now: Mapping[str, Sequence[Hashable]],
    measure: SiteMeasure,
    bases: Sequence[str],
    renamed: Mapping[str, str],
) -> dict[str, int]:
    """Each file of NOW that holds more sites than at every one of BASES, with its
    highest count there. A renamed file keeps its old name's count."""
    names = {rel: sorted({rel, renamed.get(rel, rel)}) for rel in now}
    wanted = sorted({name for group in names.values() for name in group})

    def counts(revision: str) -> dict[str, int]:
        blobs = blobs_at(revision, blobs_present(revision, wanted))
        return {
            rel: max(
                [0, *(len(measure(n, blobs[n])) for n in names[rel] if n in blobs)]
            )
            for rel in now
        }

    before = dict.fromkeys(now, 0)
    for revision in bases:
        at = counts(revision)
        before = {rel: max(before[rel], at[rel]) for rel in now}
    return {rel: before[rel] for rel, sites in now.items() if len(sites) > before[rel]}


def _word_sites(total: Callable[[str, str], int], rel: str, text: str) -> list[None]:
    """One placeholder site per word that TOTAL counts, so `_grown` can compare words."""
    return [None] * total(rel, text)


def _charged(
    over: Mapping[str, tuple[int, int]], gained: Mapping[str, int], allowance: int
) -> dict[str, int]:
    """Each file of OVER, a map to its (sites now, sites before), with its charge.

    A file pays only for words that it GAINED itself. All files together pay only
    for ALLOWANCE, which is the change's net word growth. A moved word costs nothing."""
    charged: dict[str, int] = {}
    for rel, (now, before) in sorted(over.items()):
        charge = max(0, min(now - before, gained[rel], allowance))
        allowance -= charge
        if charge:
            charged[rel] = now - charge
    return charged


def run_growth_ratchets(
    paths: Sequence[str],
    ratchets: Sequence[GrowthRatchet],
    *,
    staged: bool = False,
    growth_status: int = 1,
) -> None:
    """Report each file of PATHS that holds more of a ratchet's sites than at
    `diff_base()`. A ratchet with a `total` is charged only for the words that the
    change adds. Growth in a ratchet that refuses exits GROWTH_STATUS."""
    tracked = frozenset(tracked_files())
    named = listed_texts(paths, tracked, staged=staged)
    texts = dict(named)

    @functools.cache
    def bases() -> list[str]:
        return [diff_base(), *merge_parents()]

    @functools.cache
    def renamed() -> dict[str, str]:
        return renamed_from(bases()[0], staged=staged)

    @functools.cache
    def change(revision: str) -> _Change:
        head_side, base_side = changed_paths(revision, staged=staged)
        texts.update(
            listed_texts(
                [rel for rel in head_side if rel not in texts], tracked, staged=staged
            )
        )
        return _Change(
            now={rel: texts[rel] for rel in head_side if rel in texts},
            then=blobs_at(revision, base_side),
        )

    def word_charges(
        total: Callable[[str, str], int],
        grown: Mapping[str, int],
        now: Mapping[str, Sequence[Hashable]],
    ) -> dict[str, int]:
        words = {rel: _word_sites(total, rel, named[rel]) for rel in grown}
        kept = _grown(words, functools.partial(_word_sites, total), bases(), renamed())
        return _charged(
            {rel: (len(now[rel]), before) for rel, before in grown.items()},
            {rel: len(w) - kept.get(rel, len(w)) for rel, w in words.items()},
            min(change(rev).net(total) for rev in bases()),
        )

    refused = False
    for ratchet in ratchets:
        measure, spec = ratchet.measure, ratchet.spec
        now = {
            rel: sites for rel, text in named.items() if (sites := measure(rel, text))
        }
        if not now:
            continue
        grown = _grown(now, measure, bases(), renamed())
        if not grown or any(change(rev).net(ratchet.count) <= 0 for rev in bases()):
            continue
        if ratchet.total is not None:
            grown = word_charges(ratchet.total, grown, now)
        if not grown:
            continue
        violations = [
            f"{rel}: {len(now[rel])} {spec.noun}, up from {before} at the diff base "
            f"({', '.join(f'{rel}:{site}' for site in dict.fromkeys(now[rel]))}). "
            f"{spec.why}; {spec.remedy}."
            for rel, before in sorted(grown.items())
        ]
        print(
            f"{spec.label} violations against the diff base {bases()[0]}:\n  "
            + "\n  ".join(violations),
            file=sys.stderr,
        )
        refused = refused or ratchet.refuses
    if refused:
        raise SystemExit(growth_status)
