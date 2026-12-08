#!/usr/bin/env python3
"""Render a markdown report of each hand-authored merge-resolution delta in a PR's range.

A merge commit's tree can hold a change that NEITHER parent has (an "evil merge"), and a
one-parent diff never shows it. `git show --remerge-diff` diffs the recorded tree against
the mechanical 3-way merge, so it isolates what the resolver typed. The script prints one
section per merge in BASE_SHA..HEAD_SHA that still needs a human, and prints nothing when
no merge does. Three filters retire a file or a hunk:

  * SUPERSEDED: the file at head equals the mechanical merge or a parent, byte for byte.
  * TRACED: each block that the hunk touches is one parent's own edit since the merge-base.
  * UNDONE: a later commit removed every trace of the hunk.

Each file also gets a PROVENANCE block, because the reviewer has no shell to read the
parents. Without it, a line that a branch removed and a line that the resolver dropped
look the same.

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


# Every git call names its repository. Without it, the argv acts on the current
# directory. An in-process caller then reaches the developer's own checkout, and
# `merge-tree --write-tree` below writes objects into it.
REPO_ROOT = subprocess.run(
    ["git", "rev-parse", "--show-toplevel"],
    capture_output=True,
    text=True,
    check=True,
).stdout.strip()


def _git(*args: str) -> str:
    # cwd-git-ok: names the process's own working directory explicitly.
    # So an in-process caller elsewhere never inherits a stale one.
    # stderr is inherited, not captured: a failed call then prints git's own
    # reason in the log, where CalledProcessError alone shows only the argv.
    return subprocess.run(
        ["git", "-C", REPO_ROOT, *args],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        cwd=os.getcwd(),
    ).stdout


def _fence(text: str) -> str:
    """A backtick fence strictly longer than any backtick run inside `text`,
    so PR-controlled diff content cannot break out of its data block."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _side_log(mb: str, tip: str, path: str) -> str:
    """The commits on one side that touched `path` since the merge-base, capped with a marker.

    The reviewer reads "no commit on either side explains this hunk" as the evil-merge
    signal, so a silent cut would fake that signal. `:(literal)` keeps glob characters in
    a filename from matching another path."""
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
    """Which side of the merge changed each file that the resolution touched.

    Without the parents, a line that a branch removed on purpose and a line that the
    resolver dropped look the same as a `-`. These two logs tell them apart."""
    mb = _git("merge-base", p1, p2).strip()
    rows = []
    for path in sorted(files):
        sides = []
        for label, tip in (("parent 1", p1), ("parent 2", p2)):
            log = _side_log(mb, tip, path)
            # Backticks scrubbed for the same reason the merge subject's are:
            # commit subjects are PR-author text landing inside a fenced block.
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

    The mode is part of the identity, so an executable-bit flip is a real delta. A git
    failure raises through `_git`, because two failures that read as "absent" would
    compare equal and grant supersession."""
    return _git("ls-tree", rev, "--", f":(literal){path}").strip() or None


def _mechanical_tree(parent1: str, parent2: str) -> str:
    """The mechanical 3-way merge of two parents as a tree oid (conflicted paths
    keep their conflict markers embedded)."""
    res = subprocess.run(
        ["git", "-C", REPO_ROOT, "merge-tree", "--write-tree", parent1, parent2],
        capture_output=True,
        text=True,
        check=False,
        cwd=os.getcwd(),
    )
    tree = res.stdout.split("\n", 1)[0]
    # Exit 1 is git's conflicted-but-written verdict. Any other exit, or no tree on
    # stdout, fails loud. _tree_entry reads "absent in both" as equal, so a garbage
    # tree would mark every delta superseded on the merge under review.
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

    Bytes equal to a parent hold no neither-parent content. A conflicted file never
    matches the mechanical blob, because it embeds conflict markers. So only the parent
    compare can supersede a corrected conflict resolution."""
    mech = _mechanical_tree(parents[0], parents[1])
    parent_refs = [
        (parents[0], f"its first parent's ({parents[0][:12]}) exact bytes"),
        (parents[1], f"its second parent's ({parents[1][:12]}) exact bytes"),
    ]
    out: dict[str, str] = {}
    for p in paths:
        at_head = _tree_entry(head, p)
        # Absence matches only the MECHANICAL reference. A path absent at head and
        # absent from the mechanical merge agrees with the mechanical result.
        if at_head == _tree_entry(mech, p):
            out[p] = "the mechanical merge's exact bytes"
            continue
        # Against a PARENT, both entries must be PRESENT, because None == None.
        # Otherwise a resolution that DELETED a file of one parent would read as
        # superseded by the other parent, and drop out of the report.
        if at_head is None:
            continue
        for rev, source in parent_refs:
            if at_head == _tree_entry(rev, p):
                out[p] = source
                break
    return out


def _blob(rev: str, path: str) -> str:
    """The file's text at `rev`, or empty when the path is absent there.

    Empty reads as "no removal came back", so a deletion that stays deleted stays
    under review. Decoding replaces undecodable bytes, and a replaced character
    can only fail a block match, which keeps the hunk in the report."""
    res = subprocess.run(
        ["git", "-C", REPO_ROOT, "show", f"{rev}:{path}"],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    return res.stdout if res.returncode == 0 else ""


def _line_runs(hunk: str, sign: str) -> list[str]:
    """The hunk's maximal runs of consecutive `sign` lines, each joined back into its block.

    A run of several lines makes "is this still in the file" a real question. A conflict
    marker ends a run and is never part of one, because a block joined across a marker
    exists in no file."""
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
    one of two equal lines. For two equal texts, as `--commit` mode passes, nothing moves."""
    lines = text.split("\n")
    needle = block.split("\n")
    return sum(
        1
        for i in range(len(lines) - len(needle) + 1)
        if lines[i : i + len(needle)] == needle
    )


class ParentBlobs(NamedTuple):
    """One merge's three reference texts for a single file: the parents' common
    ancestor, and each parent."""

    base: str
    parent1: str
    parent2: str


def _hunk_traced_to_the_parents(hunk: str, blobs: ParentBlobs) -> bool:
    """Is each block this hunk touches one parent's own edit since the parents' merge-base?

    A removed block must occur fewer times in a parent than in the base, and an added
    block more times. So a guard that one parent ADDED and the resolution DELETED has a
    base count of zero, and stays under review. A hunk of only conflict markers passes."""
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

    Each added block must occur FEWER times than in `merge_text`, the file as the
    resolution left it, and each removed block MORE times. A partly undone hunk stays in
    the report. When head IS the merge, under `--commit`, no hunk is undone."""
    added = _line_runs(hunk, "+")
    removed = _line_runs(hunk, "-")
    if not added and not removed:
        return False
    return all(
        _count_block(head_text, b) < _count_block(merge_text, b) for b in added
    ) and all(_count_block(head_text, b) > _count_block(merge_text, b) for b in removed)


def _drop_hunks(file_diff: str, retire: Callable[[str], bool]) -> tuple[str, int]:
    """`file_diff` with every hunk `retire` accepts removed, and how many went.

    A MODE change keeps the file header with no hunks, because a content read
    cannot judge an executable-bit flip. A diff with no hunks at all, a mode-only
    delta, comes back untouched for the same reason."""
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

    The path comes from `+++ b/`, which carries it once, else from `--- a/` for a
    deletion. A section with neither gets an empty path and stays in the report."""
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
    """The parts of `diff` no filter retires, plus how many files and hunks went.

    Returns `(kept, retired)` where `kept` is `(path, that file's diff)`."""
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
    """The report section for one merge commit: empty when nothing hand-authored
    survives the three filters."""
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
    # Collapsed by default: these deltas are often long, and a report with
    # several merges would otherwise dominate the PR page. The summary keeps the
    # sha/subject/size visible so a reviewer can decide whether to expand. A
    # blank line after <summary> is required for GitHub to render the fenced
    # diff inside the <details>.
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
        # UNSET MEANS NO CAP. Only the PR-comment renderer sets one, for GitHub's size
        # limit. The readers that audit have no limit, and nobody looks at a merge
        # that their report drops.
        max_bytes = int(cap) if cap else None

    sections = [(sha, _section(sha, head)) for sha in merges]
    sections = [(sha, text) for sha, text in sections if text]
    if args.shas_out:
        with open(args.shas_out, "w", encoding="utf-8") as fh:
            fh.write("".join(f"{sha}\n" for sha, _ in sections))
    if not sections:
        return
    # Truncate at section boundaries, never mid-fence: a cut inside a fenced diff
    # would leave the fence open and render the notice as diff content.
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
