#!/usr/bin/env python3
"""Render a markdown report of each hand-authored merge-resolution delta in a PR's range.

A merge's tree can hold a change that NEITHER parent has (an "evil merge"). `git show
--remerge-diff` diffs the recorded tree against the mechanical 3-way merge, so it isolates
what the resolver typed. The script prints one
section per merge in BASE_SHA..HEAD_SHA that still needs a human, else nothing. Three
filters retire a file or a hunk:

  * SUPERSEDED: the file at head equals the mechanical merge or a parent, byte for byte.
  * TRACED: each block that the hunk touches is one parent's own edit since the merge-base.
  * UNDONE: a later commit removed every trace of the hunk.

A PROVENANCE block per file tells a branch's removal from a resolver's drop.

Env: BASE_SHA and HEAD_SHA. REMERGE_REPORT_MAX_BYTES caps the body; UNSET MEANS NO CAP.
`--commit SHA` reports one merge, uncapped, as its own head. `--shas-out FILE` writes the
covered merge SHAs, one per line. A merge with more than two parents fails loud, because
--remerge-diff cannot rebuild an octopus merge.
"""

import argparse
import os
import re
import subprocess
from typing import Callable, NamedTuple

MARKER = "<!-- remerge-diff-report -->"

_CONFLICT_MARKER = re.compile(r"(?:<{7}|={7}|>{7}|\|{7})")

_PROVENANCE_MAX_COMMITS = 10
PROVENANCE_OMITTED_NOTICE = "more commit(s) omitted from this side's list"
OMITTED_NOTICE = "omitted from THIS COMMENT to fit GitHub's size limit"

_INTRO = (
    f"{MARKER}\n"
    "## Hand-authored merge-resolution deltas\n\n"
    "Each section below is what a merge commit's resolution changed **on top "
    "of** the mechanical 3-way merge of its parents (`git show --remerge-diff "
    "<sha>`). This is the only place a conflict resolution can introduce "
    "content present in neither parent, so review these hunks as you would "
    "hand-written code — the ordinary PR diff does not isolate them.\n\n"
    "Deltas one parent's own commits explain, and deltas a later commit already "
    "undid, are filtered out. What remains is what no side's intent accounts "
    "for.\n"
)


# Every git call names its repository, so an in-process caller elsewhere never writes
# `merge-tree` objects into its own checkout.
REPO_ROOT = subprocess.run(
    ["git", "rev-parse", "--show-toplevel"],
    capture_output=True,
    text=True,
    check=True,
).stdout.strip()


def _git(*args: str) -> str:
    # cwd-git-ok: names the process's own working directory explicitly.
    # stderr is inherited, so a failed call logs git's own reason.
    return subprocess.run(
        ["git", "-C", REPO_ROOT, *args],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        cwd=os.getcwd(),
    ).stdout


def _fence(text: str) -> str:
    """A backtick fence longer than any run in `text`, so PR content cannot escape it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _side_log(mb: str, tip: str, path: str) -> str:
    """The commits on one side that touched `path` since the merge-base, capped with a marker.

    A silent cut would fake the "no commit explains this hunk" signal. `:(literal)` stops
    a glob character in a filename from matching another path."""
    pathspec = f":(literal){path}"
    log = _git(
        "log",
        f"--max-count={_PROVENANCE_MAX_COMMITS + 1}",
        "--format=%h %s",
        f"{mb}..{tip}",
        "--",
        pathspec,
    ).strip()
    lines = log.split("\n") if log else []
    if len(lines) <= _PROVENANCE_MAX_COMMITS:
        return log
    total = int(_git("rev-list", "--count", f"{mb}..{tip}", "--", pathspec).strip())
    omitted = total - _PROVENANCE_MAX_COMMITS
    return "\n".join(
        [*lines[:_PROVENANCE_MAX_COMMITS], f"(…{omitted} {PROVENANCE_OMITTED_NOTICE})"]
    )


def _provenance(p1: str, p2: str, files: list[str]) -> str:
    """Which side of the merge changed each file that the resolution touched."""
    mb = _git("merge-base", p1, p2).strip()
    rows = []
    for path in sorted(files):
        sides = []
        for label, tip in (("parent 1", p1), ("parent 2", p2)):
            log = _side_log(mb, tip, path)
            # Commit subjects are PR-author text inside a fence.
            body = log.replace("`", "'") if log else "(untouched on this side)"
            sides.append(
                f"  {label}:\n" + "\n".join(f"    {ln}" for ln in body.split("\n"))
            )
        rows.append(f"{path}\n" + "\n".join(sides))
    text = "\n\n".join(rows)
    fence = _fence(text)
    return (
        "\n**Which side changed each file** (commits since the parents' "
        f"merge-base `{mb[:12]}`):\n\n{fence}\n{text}\n{fence}\n"
    )


def _tree_entry(rev: str, path: str) -> str | None:
    """The `ls-tree` entry (mode, type and oid) for `path` at `rev`, or None when absent.

    The mode counts, so an executable-bit flip is a delta. A git failure raises, because
    two failures read as "absent" would compare equal and grant supersession."""
    return _git("ls-tree", rev, "--", f":(literal){path}").strip() or None


def _mechanical_tree(parent1: str, parent2: str) -> str:
    """The mechanical 3-way merge as a tree oid; conflicted paths keep their markers."""
    res = subprocess.run(
        ["git", "-C", REPO_ROOT, "merge-tree", "--write-tree", parent1, parent2],
        capture_output=True,
        text=True,
        check=False,
        cwd=os.getcwd(),
    )
    tree = res.stdout.split("\n", 1)[0]
    # Exit 1 means conflicted but written. Anything else fails loud: a garbage tree
    # would mark every delta superseded.
    if res.returncode not in (0, 1) or not tree:
        raise SystemExit(
            f"git merge-tree --write-tree {parent1} {parent2} failed: "
            f"{res.stderr.strip()}"
        )
    return tree


def _superseded_paths(
    parents: list[str], head: str, paths: list[str]
) -> dict[str, str]:
    """The `paths` whose bytes at `head` equal a trusted reference, mapped to which one.

    A conflicted file never matches the mechanical blob, so only the parent compare can
    supersede a corrected conflict resolution."""
    mech = _mechanical_tree(parents[0], parents[1])
    parent_refs = [
        (parents[0], f"its first parent's ({parents[0][:12]}) exact bytes"),
        (parents[1], f"its second parent's ({parents[1][:12]}) exact bytes"),
    ]
    out: dict[str, str] = {}
    for p in paths:
        at_head = _tree_entry(head, p)
        # Absence matches only the MECHANICAL reference.
        if at_head == _tree_entry(mech, p):
            out[p] = "the mechanical merge's exact bytes"
            continue
        # Against a PARENT, both must be PRESENT, or a resolution that DELETED one
        # parent's file would read as superseded by the other parent.
        if at_head is None:
            continue
        for rev, source in parent_refs:
            if at_head == _tree_entry(rev, p):
                out[p] = source
                break
    return out


def _blob(rev: str, path: str) -> str:
    """The file's text at `rev`, or empty when the path is absent there.

    Empty keeps a lasting deletion under review. A replaced undecodable byte can only
    fail a block match, which keeps the hunk in the report."""
    res = subprocess.run(
        ["git", "-C", REPO_ROOT, "show", f"{rev}:{path}"],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    return res.stdout if res.returncode == 0 else ""


def _line_runs(hunk: str, sign: str) -> list[str]:
    """The hunk's maximal runs of consecutive `sign` lines, each joined into one block.

    A conflict marker ends a run, because a block joined across a marker is in no file."""
    lines = hunk.split("\n")[1:]  # [1:] drops the @@ header itself
    runs: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line.startswith(sign) or _CONFLICT_MARKER.match(line[1:]):
            if current:
                runs.append("\n".join(current))
                current = []
            continue
        current.append(line[1:])
    if current:
        runs.append("\n".join(current))
    return runs


def _count_block(text: str, block: str) -> int:
    """How many times `block` occurs in `text` as whole consecutive lines.

    A COUNT, because a membership test says "still there" after a resolution deletes
    one of two equal lines."""
    lines = text.split("\n")
    needle = block.split("\n")
    return sum(
        1
        for i in range(len(lines) - len(needle) + 1)
        if lines[i : i + len(needle)] == needle
    )


class ParentBlobs(NamedTuple):
    """One file's text at the parents' merge-base and at each parent."""

    base: str
    parent1: str
    parent2: str


def _hunk_traced_to_the_parents(hunk: str, blobs: ParentBlobs) -> bool:
    """Is each block this hunk touches one parent's own edit since the parents' merge-base?

    A removed block must occur fewer times in a parent than in the base, and an added
    block more times. So a guard one parent ADDED and the resolution DELETED stays."""
    return all(
        _count_block(blobs.base, b)
        > min(_count_block(blobs.parent1, b), _count_block(blobs.parent2, b))
        for b in _line_runs(hunk, "-")
    ) and all(
        max(_count_block(blobs.parent1, b), _count_block(blobs.parent2, b))
        > _count_block(blobs.base, b)
        for b in _line_runs(hunk, "+")
    )


def _hunk_undone_at_head(hunk: str, head_text: str, merge_text: str) -> bool:
    """Is every trace of this hunk gone at `head`, so that a follow-up commit corrected it?

    Each added block must occur FEWER times than in `merge_text`, and each removed block
    MORE times. A partly undone hunk stays in the report."""
    added = _line_runs(hunk, "+")
    removed = _line_runs(hunk, "-")
    if not added and not removed:
        return False
    return all(
        _count_block(head_text, b) < _count_block(merge_text, b) for b in added
    ) and all(_count_block(head_text, b) > _count_block(merge_text, b) for b in removed)


def _drop_hunks(file_diff: str, retire: Callable[[str], bool]) -> tuple[str, int]:
    """`file_diff` with every hunk `retire` accepts removed, and how many went.

    A mode change keeps its header, because a content read cannot judge it."""
    starts = [m.start() for m in re.finditer(r"(?m)^@@ .*$", file_diff)]
    if not starts:
        return file_diff, 0
    bounds = [*starts, len(file_diff)]
    hunks = [file_diff[bounds[i] : bounds[i + 1]] for i in range(len(starts))]
    kept = [h for h in hunks if not retire(h)]
    header = file_diff[: starts[0]]
    if not kept and "\nnew mode " not in f"\n{header}":
        return "", len(hunks)
    return header + "".join(kept), len(hunks) - len(kept)


def _split_by_file(diff: str) -> list[tuple[str, str]]:
    """`(path, that file's diff)` for each `diff --git` section.

    The path comes from `+++ b/`, else `--- a/`. With neither, it is empty and stays."""
    starts = [m.start() for m in re.finditer(r"(?m)^diff --git ", diff)]
    if not starts:
        return []
    bounds = [*starts, len(diff)]
    out = []
    for i in range(len(starts)):
        section = diff[bounds[i] : bounds[i + 1]]
        plus = re.search(r"(?m)^\+\+\+ b/(?P<path>.*)$", section)
        minus = re.search(r"(?m)^--- a/(?P<path>.*)$", section)
        path = ""
        if plus and plus.group("path") != "/dev/null":
            path = plus.group("path")
        elif minus and minus.group("path") != "/dev/null":
            path = minus.group("path")
        out.append((path, section))
    return out


def _surviving_diff(sha: str, parents: list[str], at_head: str, diff: str):
    """`(kept, retired)`: the `(path, diff)` parts no filter retires, and how many went."""
    files = _split_by_file(diff)
    superseded = _superseded_paths(parents, at_head, [p for p, _ in files if p])
    mb = _git("merge-base", parents[0], parents[1]).strip()

    kept: list[tuple[str, str]] = []
    retired = 0
    for path, file_diff in files:
        if path in superseded:
            retired += 1
            continue
        blobs = ParentBlobs(
            base=_blob(mb, path),
            parent1=_blob(parents[0], path),
            parent2=_blob(parents[1], path),
        )
        merge_text = _blob(sha, path)
        head_text = _blob(at_head, path)

        def retire(hunk: str, blobs=blobs, head=head_text, merged=merge_text) -> bool:
            return _hunk_traced_to_the_parents(hunk, blobs) or _hunk_undone_at_head(
                hunk, head, merged
            )

        remaining, dropped = _drop_hunks(file_diff, retire)
        retired += dropped
        if remaining.strip():
            kept.append((path, remaining))
    return kept, retired


def _section(sha: str, head: str | None) -> str:
    """One merge's report section; empty when nothing survives the filters."""
    parents = _git("rev-list", "--parents", "-n1", sha).split()[1:]
    if len(parents) > 2:
        raise SystemExit(
            f"merge {sha} has {len(parents)} parents; --remerge-diff cannot "
            "reconstruct an octopus merge, so its resolution cannot be reviewed "
            "this way. Re-merge as a chain of two-parent merges."
        )
    if len(parents) < 2:
        return ""
    diff = _git("show", "--remerge-diff", "--no-color", "--format=", sha)
    if not diff.strip():
        return ""

    kept, retired = _surviving_diff(sha, parents, head or sha, diff)
    if not kept:
        return ""

    body = "".join(text for _, text in kept)
    subject = _git("log", "-1", "--format=%s", sha).strip().replace("`", "'")
    fence = _fence(body)
    lines = body.strip().count("\n") + 1
    note = f" — {retired} explained by a parent or already undone" if retired else ""
    provenance = _provenance(parents[0], parents[1], [p for p, _ in kept if p])
    # Collapsed, because deltas are long. GitHub renders the fence inside
    # <details> only after a blank line.
    return (
        f"\n<details><summary><code>{sha[:12]}</code> {subject} "
        f"({lines}-line delta{note})</summary>\n\n"
        f"{provenance}\n{fence}diff\n{body.rstrip()}\n{fence}\n\n</details>\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Render merge-resolution deltas.")
    parser.add_argument(
        "--commit",
        help="report only this merge commit, uncapped, instead of every merge in "
        "BASE_SHA..HEAD_SHA",
    )
    parser.add_argument(
        "--shas-out",
        help="write the merge SHAs this report covered, one per line, so a "
        "consumer can key state on which merges were read",
    )
    args = parser.parse_args()
    if args.commit:
        merges, head, max_bytes = [args.commit], None, None
    else:
        base, head = os.environ["BASE_SHA"], os.environ["HEAD_SHA"]
        merges = list(reversed(_git("rev-list", "--merges", f"{base}..{head}").split()))
        cap = os.environ.get("REMERGE_REPORT_MAX_BYTES")
        # UNSET MEANS NO CAP. Only the PR comment sets one; an audit must see all.
        max_bytes = int(cap) if cap else None

    sections = [(sha, _section(sha, head)) for sha in merges]
    sections = [(sha, text) for sha, text in sections if text]
    if args.shas_out:
        with open(args.shas_out, "w", encoding="utf-8") as fh:
            fh.write("".join(f"{sha}\n" for sha, _ in sections))
    if not sections:
        return
    # Truncate at section boundaries: a cut mid-fence leaves the fence open.
    report, dropped = _INTRO, []
    for sha, text in sections:
        if max_bytes is not None and len((report + text).encode()) > max_bytes:
            dropped.append(sha[:12])
        else:
            report += text
    if dropped:
        report += (
            f"\n**…{len(dropped)} merge(s) {OMITTED_NOTICE} "
            f"({', '.join(f'`{sha}`' for sha in dropped)}) — run "
            "`git show --remerge-diff <sha>` locally for those deltas.**\n"
        )
    print(report)


if __name__ == "__main__":
    main()
