#!/usr/bin/env python3
"""
Run every check in a ci-truth-serum tier under a single hook id.

A consumer enables one aggregate, such as ``check-tier1``, so a check added to the tier
later runs with no change to the consumer's ``.pre-commit-config.yaml``.

Each member runs as its standalone hook does. A workflow lint finds its own input and
ignores the file list. A content lint gets only the files of its kind, by ``identify``.
A content lint with no file of its kind cannot run. The run names it on stderr, so a
partial run does not read as a clean tier.

A member gets its flags from ``.ci-truth-serum.toml`` and from ``--check-arg
<check>=<flag>``. Repeat ``--check-arg`` to pass several flags, one token each.

Five hooks are not aggregated, so a consumer enables each one on its own:
  - ``check-stale-opt-out`` runs the covered checks again, so a tier would run them twice.
  - ``check-absolute-symlinks`` is a shell hook, not a Python module.
  - ``check-lockstep-pins`` and ``check-env-symmetry`` compare values that each repo sets.
  - ``check-bash32-portability`` needs a ``files:`` that names the scripts for macOS.

``tests/cts/test_run_tier.py`` keeps the registry in step with ``.pre-commit-hooks.yaml``.
"""

import contextlib
import importlib
import io
import multiprocessing
import os
import re
import subprocess
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, TextIO

from identify import identify

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import is_workflow_path  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_config import ConfigFileError, check_args  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_registry import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    CHECKS,
    COMMENTED_CODE,
    DOCKERFILE,
    DRIFT,
    JS,
    JS_OR_PYTHON,
    MARKDOWN,
    PROSE_OR_COMMENTED_CODE,
    PYTHON,
    REFERENCING_TEXT,
    SHELL,
    SHELL_OR_DOCKERFILE,
    SHELL_OR_WORKFLOW_YAML,
    PER_FILE,
    SHELL_PYTHON_OR_WORKFLOW_YAML,
    TIERS,
    WORKFLOW,
)

# The file classes whose `#`/`//` comments the comment lints can read, and the
# prose classes scanned line-by-line.
_COMMENT_TAGS = frozenset({"shell", "python", "javascript", "ts"})
_PROSE_TAGS = frozenset({"markdown", "rst"})

# check_conclusion_coverage's repository override. A commit can change only this
# file, so the check must see it to know that it must verify the tree again.
_CONCLUSION_CONFIG = re.compile(r"(?:^|/)\.github/conclusion-coverage\.ya?ml$")


def matches(path: str, kind: str) -> bool:
    """True if PATH is a file of the class a KIND-selector content lint wants."""
    tags = identify.tags_from_path(path)
    if kind == SHELL:
        return "shell" in tags
    if kind == PYTHON:
        return "python" in tags
    if kind == DOCKERFILE:
        return "dockerfile" in tags
    if kind == SHELL_OR_DOCKERFILE:
        return "shell" in tags or "dockerfile" in tags
    if kind == SHELL_OR_WORKFLOW_YAML:
        return "shell" in tags or ("yaml" in tags and is_workflow_path(path))
    if kind == MARKDOWN:
        return "markdown" in tags
    if kind == COMMENTED_CODE:
        return bool(tags & _COMMENT_TAGS)
    if kind == PROSE_OR_COMMENTED_CODE:
        return bool(tags & (_COMMENT_TAGS | _PROSE_TAGS))
    if kind == REFERENCING_TEXT:
        return bool(tags & (_COMMENT_TAGS | _PROSE_TAGS | {"yaml"}))
    if kind == SHELL_PYTHON_OR_WORKFLOW_YAML:
        normalized = path.replace("\\", "/")
        return bool(tags & {"shell", "python"}) or bool(
            "yaml" in tags
            and (is_workflow_path(path) or _CONCLUSION_CONFIG.search(normalized))
        )
    if kind == JS_OR_PYTHON:
        return bool(tags & {"python", "javascript", "jsx", "ts", "tsx"})
    if kind == JS:
        return bool(tags & {"javascript", "jsx", "ts", "tsx"})
    if kind == DRIFT:
        return bool(tags & {"python", "javascript", "ts", "shell"})
    return False


def selected_files(kind: str, files: list[str]) -> list[str] | None:
    """The file arguments a KIND member receives, or None when it cannot run.

    A workflow lint finds its own input, so it always runs and takes no arguments.
    None tells the caller that a content lint had nothing to scan. That case and a
    pass have the same exit code.
    """
    if kind == WORKFLOW:
        return []
    return [f for f in files if matches(f, kind)] or None


class CheckRun(NamedTuple):
    """What one member's subprocess left behind."""

    status: int
    stdout: bytes
    stderr: bytes


class MemberRun(NamedTuple):
    """A `CheckRun` with the member that produced it."""

    module: str
    status: int
    stdout: bytes
    stderr: bytes


class TierRun(NamedTuple):
    """What a whole tier run reports back."""

    status: int
    unscanned: list[str]
    seconds: dict[str, float]


def run_check(module: str, argv: list[str]) -> CheckRun:
    """Run one member as its own subprocess; return its exit code and output.

    Several members run at once, so the output is captured. The caller then
    prints each member's output whole, in registry order.
    """
    done = subprocess.run(
        [sys.executable, "-m", f"ci_truth_serum.{module}", *argv],
        check=False,
        capture_output=True,
    )
    return CheckRun(done.returncode, done.stdout, done.stderr)


def workers() -> int:
    """How many members may run at once.

    The bound is one worker per core. The ceiling stops a large machine from
    starting ninety interpreters.
    """
    return max(1, min(os.cpu_count() or 1, 8))


def run_whole_list(
    members: list[tuple[str, list[str]]],
    seconds: dict[str, float],
) -> int:
    """Run each whole-list MEMBER over the files of its kind, several at once.

    Each member is its own process, so a parallel run changes no verdict.
    """
    if not members:
        return 0

    def one(member: tuple[str, list[str]]) -> MemberRun:
        module, argv = member
        started = time.monotonic()
        run = run_check(module, argv)
        seconds[module] = time.monotonic() - started
        return MemberRun(module, *run)

    rc = 0
    with ThreadPoolExecutor(max_workers=workers()) as pool:
        # `map` yields in registry order. Each run prints as it yields, so a job
        # that Actions cancels at its cap keeps the findings already in hand.
        for run in pool.map(one, members):
            sys.stdout.buffer.write(run.stdout)
            sys.stderr.buffer.write(run.stderr)
            sys.stdout.flush()
            sys.stderr.flush()
            if run.status:
                rc = 1
    return rc


def run_in_process(module: str, argv: list[str]) -> int:
    """Run one member inside THIS interpreter; return its exit code.

    In one process, the members of a file share one parse tree. A member that
    raises prints its traceback and fails, and the other members still run.
    """
    try:
        # The import is inside the boundary, so an import error fails only this member.
        check = importlib.import_module(f"ci_truth_serum.{module}")
        return check.main(argv)
    except SystemExit as stop:
        return 0 if stop.code in (0, None) else 1
    except Exception:  # pylint: disable=broad-except
        traceback.print_exc()
        return 1


# Below this many files, the per-file pass stays in this process. A worker's
# start-up costs more than it saves on a small commit.
PARALLEL_MIN_FILES = 64


class _Recorder(io.TextIOBase):
    """A stand-in for `sys.stdout` or `sys.stderr` that logs each write, tagged
    with its stream. Both streams share one list, so a caller that merges them
    sees the original order."""

    def __init__(self, log: list[tuple[str, str]], stream: str, real: TextIO) -> None:
        super().__init__()
        self._log = log
        self._stream = stream
        self._real = real

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        # Refuse text the real stream cannot encode here, in the member's own
        # `print`. In the parent's replay, the error would end the whole tier.
        text.encode(self._real.encoding, self._real.errors or "strict")
        self._log.append((self._stream, text))
        return len(text)


class ChunkRun(NamedTuple):
    """What one worker's share of the per-file pass left behind."""

    status: int
    writes: list[tuple[str, str]]
    seconds: dict[str, float]


def _run_files(
    members: list[tuple[str, list[str]]],
    files: list[str],
    extra: dict[str, list[str]],
    seconds: dict[str, float],
) -> int:
    """The per-file loop itself, in this process: every member of each file in
    turn. See `run_per_file` for why it is file-outer."""
    # `run_members` already classified each member's files, so reuse that answer.
    mine = {module: set(argv) for module, argv in members}
    rc = 0
    for path in files:
        for module, _argv in members:
            if path not in mine[module]:
                continue
            started = time.monotonic()
            failed = run_in_process(module, [*extra.get(module, []), path])
            seconds[module] = seconds.get(module, 0.0) + time.monotonic() - started
            if failed:
                rc = 1
    return rc


def _run_chunk(
    members: list[tuple[str, list[str]]],
    files: list[str],
    extra: dict[str, list[str]],
) -> ChunkRun:
    """`_run_files` over one contiguous slice of the files, in a worker process,
    with everything it prints recorded for the parent to replay."""
    writes: list[tuple[str, str]] = []
    seconds: dict[str, float] = {}
    with contextlib.redirect_stdout(_Recorder(writes, "stdout", sys.stdout)):
        with contextlib.redirect_stderr(_Recorder(writes, "stderr", sys.stderr)):
            status = _run_files(members, files, extra, seconds)
    return ChunkRun(status, writes, seconds)


def _chunks(files: list[str], count: int) -> list[list[str]]:
    """FILES cut into COUNT contiguous slices whose sizes differ by at most one."""
    size, rest = divmod(len(files), count)
    out, start = [], 0
    for index in range(count):
        end = start + size + (1 if index < rest else 0)
        out.append(files[start:end])
        start = end
    return [chunk for chunk in out if chunk]


def run_per_file(
    members: list[tuple[str, list[str]]],
    files: list[str],
    extra: dict[str, list[str]],
    seconds: dict[str, float],
) -> int:
    """Run each per-file MEMBER over FILES, one FILE at a time; return the status.

    The loop is file-outer, so a one-entry parse cache serves every member. Worker
    processes run contiguous slices, and the parent replays each slice in order. A
    worker that dies ends the tier, so no unfinished member reads as a pass. Only a
    member that the registry marks `per_file` may come here.
    """
    wanted = {path for _module, argv in members for path in argv}
    files = [path for path in files if path in wanted]
    if len(files) < PARALLEL_MIN_FILES or workers() == 1:
        return _run_files(members, files, extra, seconds)
    # More slices than workers, so one slice of large files does not leave the
    # other workers idle at the end.
    chunks = _chunks(files, workers() * 4)
    shares = []
    for chunk in chunks:
        inside = set(chunk)
        shares.append([(m, [p for p in argv if p in inside]) for m, argv in members])
    rc = 0
    context = multiprocessing.get_context("spawn")
    try:
        pool = ProcessPoolExecutor(max_workers=workers(), mp_context=context)
    except (NotImplementedError, OSError):
        # A host with no working semaphores (no `/dev/shm`) cannot start a pool.
        # The serial loop reaches the same answer, only on one core.
        return _run_files(members, files, extra, seconds)
    with pool:
        runs = pool.map(_run_chunk, shares, chunks, [extra] * len(chunks), chunksize=1)
        # `map` yields in file order. Each write replays on its own stream with no
        # flush, so merged streams interleave as one serial pass left them.
        for run in runs:
            for stream, text in run.writes:
                (sys.stdout if stream == "stdout" else sys.stderr).write(text)
            for module, took in run.seconds.items():
                seconds[module] = seconds.get(module, 0.0) + took
            if run.status:
                rc = 1
    return rc


def configured_flags(extra: dict[str, list[str]]) -> dict[str, list[str]]:
    """Each module's flags: those `.ci-truth-serum.toml` gives it, then EXTRA's.

    Exits 2 on a config file `_cts_config` refuses. A table for a check this hook
    skips is not an error: the file is shared, and another hook may run that check."""
    try:
        configured = check_args(check.module for check in CHECKS)
    except ConfigFileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    return {
        module: [*configured.get(module, []), *extra.get(module, [])]
        for module in {*configured, *extra}
    }


def run_members(
    members: list[tuple[str, str]],
    files: list[str],
    extra: dict[str, list[str]] | None = None,
) -> TierRun:
    """Run each (module, kind) member over FILES. Return the exit code, the
    members with no file of their kind, and each member's seconds.

    EXTRA maps a module to its flags, which go before the file arguments. The
    second value tells a member that never ran from one that passed. The third
    value names the slow member in a capped job.
    """
    extra = extra or {}
    rc = 0
    unscanned: list[str] = []
    seconds: dict[str, float] = {}
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"

    # Classify once, before the split. Both passes take their files from here.
    scannable: list[tuple[str, list[str]]] = []
    for module, kind in members:
        argv = selected_files(kind, files)
        if argv is None:
            unscanned.append(module)
        else:
            scannable.append((module, argv))

    per_file = [(m, a) for m, a in scannable if m in PER_FILE]
    whole_list = [(m, a) for m, a in scannable if m not in PER_FILE]

    if whole_list:
        # A job that Actions cancels reaches no line below, so this marker names
        # the members in flight.
        if in_actions:
            names = ", ".join(module for module, _ in whole_list)
            print(
                f"--- run_tier: starting {len(whole_list)} members, "
                f"{workers()} at a time: {names}",
                file=sys.stderr,
                flush=True,
            )
        prepared = [(m, [*extra.get(m, []), *a]) for m, a in whole_list]
        if run_whole_list(prepared, seconds):
            rc = 1

    if per_file:
        if in_actions:
            names = ", ".join(module for module, _ in per_file)
            print(
                f"--- run_tier: starting per-file pass ({names})",
                file=sys.stderr,
                flush=True,
            )
        if run_per_file(per_file, files, extra, seconds):
            rc = 1
    return TierRun(rc, unscanned, seconds)


def report_seconds(seconds: dict[str, float], subject: str) -> None:
    """Name each member's seconds, slowest first, on stderr.

    A per-file member's figure sums its calls over every worker, so it can exceed
    the tier's wall clock. The report prints only under Actions.
    """
    if not seconds or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    print(f"--- {subject} seconds, slowest first", file=sys.stderr)
    for module, took in sorted(seconds.items(), key=lambda row: -row[1]):
        print(f"{took:8.1f}  {module}", file=sys.stderr)


def report_unscanned(
    unscanned: list[str], files: list[str], subject: str, rerun: str
) -> None:
    """Name the members that had no file of their kind, on stderr.

    SUBJECT names the set ("tier 1 checks"). RERUN is the command that scans the
    whole tree, which the note offers only for an empty file list.
    """
    if not unscanned:
        return
    print(
        f"note: these {subject} did not run, because no file of their kind was "
        f"passed: {', '.join(unscanned)}",
        file=sys.stderr,
    )
    if not files:
        print(
            f"  to scan the whole tree: git ls-files -z | xargs -0 {rerun}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in TIERS:
        print(
            f"usage: run_tier <{'|'.join(TIERS)}> [--skip <check>]... "
            "[--check-arg <check>=<flag>]... [files...]",
            file=sys.stderr,
        )
        raise SystemExit(2)
    tier, rest = argv[0], argv[1:]

    skips: set[str] = set()
    extra: dict[str, list[str]] = {}
    files: list[str] = []
    i = 0
    while i < len(rest):
        if rest[i] == "--skip":
            if i + 1 >= len(rest):
                print("error: --skip requires an argument", file=sys.stderr)
                raise SystemExit(2)
            skips.add(rest[i + 1])
            i += 2
        elif rest[i] == "--check-arg":
            if i + 1 >= len(rest):
                print("error: --check-arg requires an argument", file=sys.stderr)
                raise SystemExit(2)
            module, sep, flag = rest[i + 1].partition("=")
            if not sep or not module or not flag:
                print(
                    f"error: --check-arg takes <check>=<flag>, got {rest[i + 1]!r}",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            extra.setdefault(module, []).append(flag)
            i += 2
        elif rest[i].startswith("--"):
            # A misspelled flag such as `--skp <name>` must not become two paths,
            # or the tier runs the check that the caller meant to drop.
            print(f"error: unknown option {rest[i]!r}", file=sys.stderr)
            raise SystemExit(2)
        else:
            files.append(rest[i])
            i += 1

    members_of_tier = {mod for mod, _ in TIERS[tier]}
    unknown = (skips | set(extra)) - members_of_tier
    if unknown:
        print(
            f"error: unknown check(s) for tier {tier!r}: {', '.join(sorted(unknown))}",
            file=sys.stderr,
        )
        print(
            f"  valid: {', '.join(mod for mod, _ in TIERS[tier])}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    # A check both skipped and configured is a contradiction: the flags would
    # silently do nothing, and the caller believes they configured the check.
    contradictory = skips & set(extra)
    if contradictory:
        print(
            "error: --check-arg names a check that --skip removes: "
            f"{', '.join(sorted(contradictory))}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    members = [(m, k) for m, k in TIERS[tier] if m not in skips]
    flags = configured_flags(extra)
    rc, unscanned, seconds = run_members(members, files, flags)
    report_seconds(seconds, f"tier {tier} member")
    report_unscanned(
        unscanned,
        files,
        f"tier {tier} checks",
        f"python -m ci_truth_serum.run_tier {tier}",
    )
    if rc != 0:
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
