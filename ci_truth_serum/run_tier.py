#!/usr/bin/env python3
"""
Run every check in a ci-truth-serum tier under a single hook id.

Consumers enable one aggregate — ``check-tier1`` / ``check-tier2`` /
``check-extras`` — instead of listing each lint, so a check added to that tier
later is picked up with no change to the consumer's ``.pre-commit-config.yaml``.

Each member runs exactly as its standalone hook would: the workflow lints
self-discover ``.github/{workflows,actions}`` (the passed file list is ignored),
and the content lints receive only the committed files of their kind (shell /
python / Dockerfile), classified with ``identify`` — the same library pre-commit
uses for its own ``types:`` filtering.

A content lint with no file of its kind cannot run, and the run says so on
stderr, naming each one. Pre-commit always passes the changed files, so this
reports on a commit that touches only one language. It also catches the hand
run: ``run_tier 1`` with no arguments still runs every workflow lint and exits
0, which without the note reads as a clean tier rather than a partial one.

A member that takes flags gets them from ``.ci-truth-serum.toml`` (see
``_cts_config``) and from ``--check-arg <check>=<flag>``, so a parameterised check
stays inside its tier instead of being skipped and re-listed as its own hook.
Repeat the flag to pass several; ``--wrapper=retry_cmd`` is one token, so a flag
and its value need one ``--check-arg``.

Five hooks are not aggregated. A consumer enables each one on its own:
  * ``check-stale-opt-out`` runs the covered checks again, once for each file
    that holds an opt-out, so an aggregate that held it would run them twice.
  * ``check-absolute-symlinks`` is a ``language: script`` shell hook, not a
    Python module, so it cannot run inside this Python aggregate.
  * ``check-lockstep-pins`` and ``check-env-symmetry`` scan the whole tree and
    take no file list. Every value they compare is per-repo, so a tier that
    carried them would carry one repo's configuration for every consumer.
  * ``check-bash32-portability`` judges every file it gets, so it needs the
    consumer's own ``files:`` naming the scripts that run on macOS. The contract test in
``tests/cts/test_run_tier.py`` asserts the registry stays in sync with
``.pre-commit-hooks.yaml`` so a newly added hook can't silently escape its tier.

The registry itself is ``ci_truth_serum/_cts_registry.py``, which also carries each
check's tags. ``run_selection`` runs a selection over those tags.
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
from itertools import repeat
from pathlib import Path
from typing import NamedTuple, TextIO

from identify import identify

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import is_workflow_path  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_config import CheckConfig, ConfigFileError, check_configs  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_baseline import BASELINE_FILE, BaselineFileError, Gate, dump, load, normalize  # noqa: E402,I001  # pylint: disable=wrong-import-position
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

# check_conclusion_coverage's repository override. It is not a consumer, but a
# commit that widens the declared set changes no consumer at all, so the check
# has to SEE the file to know it must re-verify the tree.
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

    A workflow lint finds its own input (`.github/*`, a settings file, or the
    pre-commit config) and ignores FILES, so it always runs and takes no
    arguments. A content lint reads only what it is given, so with no committed
    file of its kind it has nothing to scan. The caller must be able to tell that
    case from a pass — they are the same exit code, and a run that reports one
    as the other is the false green this pack exists to refuse.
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


def _as_lines(writes: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """WRITES, (stream, text) pairs from calls such as `print`'s, as whole lines."""
    lines: list[tuple[str, str]] = []
    pending = {"stdout": "", "stderr": ""}
    for stream, text in writes:
        *done, pending[stream] = (pending[stream] + text).split("\n")
        lines.extend((stream, line) for line in done)
    lines.extend((stream, rest) for stream, rest in pending.items() if rest)
    return lines


def run_check(module: str, argv: list[str]) -> CheckRun:
    """Run one member as its own subprocess; return its exit code and output.

    The output is captured rather than inherited because several members run at
    once (see `run_whole_list`), and a member writes its findings as
    `path:line: message` lines. Inherited streams would interleave those lines
    between members, so a reader could not tell which check refused what.
    Captured, the caller prints each member's output whole and in registry
    order — the order a serial run produced.
    """
    done = subprocess.run(
        [sys.executable, "-m", f"ci_truth_serum.{module}", *argv],
        check=False,
        capture_output=True,
    )
    return CheckRun(done.returncode, done.stdout, done.stderr)


def workers() -> int:
    """How many members may run at once.

    Each one is a subprocess, so the parent thread only waits on it. The bound
    is the machine's cores: the consumer that hit its job's cap runs this on a
    2-core runner, and one worker per core is what that machine can overlap. The
    ceiling keeps a large build machine from starting ninety interpreters.
    """
    return max(1, min(os.cpu_count() or 1, 8))


def run_whole_list(
    members: list[tuple[str, list[str]]],
    seconds: dict[str, float],
    gate: Gate | None = None,
) -> int:
    """Run each whole-list MEMBER over the files of its kind, several at once.

    These members are already isolated processes, so running them together
    changes nothing about what any of them reads or reports. It is where the
    remaining time is: 41 of the 90 checks self-discover `.github/` and take no
    file list, so each one parses that tree again in its own interpreter.
    """
    if not members:
        return 0
    gate = gate or Gate()

    def one(member: tuple[str, list[str]]) -> MemberRun:
        module, argv = member
        started = time.monotonic()
        run = run_check(module, argv)
        seconds[module] = time.monotonic() - started
        return MemberRun(module, *run)

    rc = 0
    with ThreadPoolExecutor(max_workers=workers()) as pool:
        # `map` yields in submission order, so what prints here is the registry
        # order a serial run printed, whatever order the members finished in.
        # Printed as each one yields rather than after the last: Actions cancels
        # this job at its cap, and holding the output to the end would lose
        # every finding already in hand — the case this runner exists for.
        for run in pool.map(one, members):
            # `surrogateescape` writes back the bytes each line held, whatever they were.
            out, err = (
                b.decode("utf-8", "surrogateescape") for b in (run.stdout, run.stderr)
            )
            lines = _as_lines([("stdout", out)]) + _as_lines([("stderr", err)])
            failed, lines = gate.judge(run.module, run.status, lines)
            for stream, text in lines:
                out = sys.stdout if stream == "stdout" else sys.stderr
                out.buffer.write((text + "\n").encode("utf-8", "surrogateescape"))
            sys.stdout.flush()
            sys.stderr.flush()
            if failed:
                rc = 1
    return rc


def run_in_process(module: str, argv: list[str]) -> int:
    """Run one member inside THIS interpreter; return its exit code.

    This is what makes a shared parse possible. `run_check` gives each member
    its own interpreter, so nothing a member parsed can reach the next one. The
    per-file pass below calls every member of a file in one process, where
    `_cts_py_ast.parse_whole` and `_cts_bash_ast.parse` hand the second member
    the tree the first one paid for.

    The subprocess also gave failure isolation for free: a member that raised
    printed its traceback and left the others to run. Keeping that is the one
    recovery this except clause performs, and it re-raises nothing only because
    the caller turns the status into a failed run. The traceback still prints,
    so a raising member is as loud as it was.
    """
    try:
        # Imported inside the boundary, not above it: a member whose module
        # fails to import would otherwise escape and end the whole tier, where
        # the subprocess it replaced recorded it as failed and let the rest run.
        check = importlib.import_module(f"ci_truth_serum.{module}")
        return check.main(argv) or 0
    except SystemExit as stop:
        # The code itself: the gate clears only a 1, so a usage error must stay a 2.
        if stop.code is None or isinstance(stop.code, int):
            return stop.code or 0
        print(stop.code, file=sys.stderr)  # as the interpreter does, with status 1
        return 1
    except Exception:  # pylint: disable=broad-except
        traceback.print_exc()
        return 1


# Below this many files the per-file pass stays in this process. A worker is a
# fresh interpreter that imports the members before its first file, so on a
# commit that touches a handful of files the start-up costs more than it saves.
PARALLEL_MIN_FILES = 64


class _Recorder(io.TextIOBase):
    """A stand-in for `sys.stdout` or `sys.stderr` that logs every write, tagged
    with the stream it was meant for, into one list shared by both streams.

    One list, not two buffers: a member that writes to both streams wrote them in
    an order, and a caller that merges the streams (pre-commit does) would see
    that order change if the two were replayed one after the other."""

    def __init__(self, log: list[tuple[str, str]], stream: str, real: TextIO) -> None:
        super().__init__()
        self._log = log
        self._stream = stream
        # Inside a worker's recorder, check each write against the real stream.
        self._real = real._real if isinstance(real, _Recorder) else real

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        # The real stream would refuse text its encoding cannot carry, inside
        # the member's own `print`, where `run_in_process` marks that member
        # failed. Refusing here keeps that; the parent's replay must not be the
        # first to find out, because there it would end the whole tier.
        text.encode(self._real.encoding, self._real.errors or "strict")
        self._log.append((self._stream, text))
        return len(text)


class ChunkRun(NamedTuple):
    """What one worker's share of the per-file pass left behind."""

    status: int
    writes: list[tuple[str, str]]
    seconds: dict[str, float]
    gate: Gate


def _run_files(
    members: list[tuple[str, list[str]]],
    files: list[str],
    extra: dict[str, list[str]],
    seconds: dict[str, float],
    gate: Gate | None = None,
) -> int:
    """The per-file loop itself, in this process: every member of each file in
    turn. See `run_per_file` for why it is file-outer. Each call's output is held
    until it ends, because the gate judges a call by everything it printed."""
    gate = gate or Gate()
    # Each member's files were classified once already, in `run_members`. This
    # tests membership against that answer rather than asking `matches` again
    # per (file, member) — a second classification sweep is the duplicate work
    # this runner exists to remove.
    mine = {module: set(argv) for module, argv in members}
    rc = 0
    for path in files:
        for module, _argv in members:
            if path not in mine[module]:
                continue
            started = time.monotonic()
            writes: list[tuple[str, str]] = []
            with contextlib.redirect_stdout(_Recorder(writes, "stdout", sys.stdout)):
                with contextlib.redirect_stderr(
                    _Recorder(writes, "stderr", sys.stderr)
                ):
                    status = run_in_process(module, [*extra.get(module, []), path])
            seconds[module] = seconds.get(module, 0.0) + time.monotonic() - started
            failed, lines = gate.judge(module, status, _as_lines(writes))
            for stream, text in lines:
                (sys.stdout if stream == "stdout" else sys.stderr).write(text + "\n")
            if failed:
                rc = 1
    return rc


def _run_chunk(
    members: list[tuple[str, list[str]]],
    files: list[str],
    extra: dict[str, list[str]],
    gate: Gate,
) -> ChunkRun:
    """`_run_files` over one contiguous slice of the files, in a worker process,
    with everything it prints recorded for the parent to replay."""
    writes: list[tuple[str, str]] = []
    seconds: dict[str, float] = {}
    # A fresh tally: the parent's copy already counts what ran before this pass.
    gate = Gate(gate.configs, gate.baseline, gate.update)
    with contextlib.redirect_stdout(_Recorder(writes, "stdout", sys.stdout)):
        with contextlib.redirect_stderr(_Recorder(writes, "stderr", sys.stderr)):
            status = _run_files(members, files, extra, seconds, gate)
    return ChunkRun(status, writes, seconds, gate)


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
    gate: Gate | None = None,
) -> int:
    """Run each per-file MEMBER over FILES, one FILE at a time; return the status.

    The loop is file-outer on purpose. Member-outer, a member finishes the whole
    tree before the next one starts, so a cache would have to hold every file's
    tree at once — 1292 MB of them on a consumer with 2516 Python files. File-
    outer, every member sees one file while it is the current one, so a cache of
    a single entry is enough and the memory stays flat.

    The files are cut into contiguous slices and each slice runs in a worker
    process, `workers()` at a time. This loop is pure Python, so threads would
    share one core; a process each is what uses the others. A slice keeps the
    file-outer order inside it, and the parent replays each slice's output in
    slice order, so both streams read exactly as one serial pass wrote them. A
    worker that dies (a segfault in a parser) breaks the pool, and the exception
    ends the tier: a member that did not finish never reads as a pass.

    Only a member the registry marks `per_file` may come through here. See
    `Check.per_file`.
    """
    gate = gate or Gate()
    wanted = {path for _module, argv in members for path in argv}
    files = [path for path in files if path in wanted]
    if len(files) < PARALLEL_MIN_FILES or workers() == 1:
        return _run_files(members, files, extra, seconds, gate)
    # More slices than workers, so a slice of large files does not leave the
    # other workers idle at the end of the pass. Each slice carries only its own
    # files in each member's list, so what a worker is sent stays slice-sized.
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
        return _run_files(members, files, extra, seconds, gate)
    with pool:
        runs = pool.map(
            _run_chunk, shares, chunks, repeat(extra), repeat(gate), chunksize=1
        )
        # `map` yields in submission order, so each slice prints as it lands and
        # the slices print in file order. Each write replays as the same call on
        # the same stream, and nothing here flushes, so a caller that merges the
        # two streams sees them interleave as one serial pass left them.
        for run in runs:
            for stream, text in run.writes:
                (sys.stdout if stream == "stdout" else sys.stderr).write(text)
            for module, took in run.seconds.items():
                seconds[module] = seconds.get(module, 0.0) + took
            gate.absorb(run.gate)
            if run.status:
                rc = 1
    return rc


def load_gate(
    extra: dict[str, list[str]], update: bool = False
) -> tuple[dict[str, list[str]], Gate]:
    """Each module's flags (`.ci-truth-serum.toml`'s, then EXTRA's), and the gate
    for its findings. Exits 2 on a config or baseline file its reader refuses. A
    skipped check's table or entry is no error: another hook may run that check."""
    modules = [check.module for check in CHECKS]
    try:
        configs = check_configs(modules)
        baseline = load(modules)
    except (ConfigFileError, BaselineFileError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    flags = {
        module: [*configs.get(module, CheckConfig()).args, *extra.get(module, [])]
        for module in {*configs, *extra}
    }
    return flags, Gate(configs, baseline, update)


def run_members(
    members: list[tuple[str, str]],
    files: list[str],
    extra: dict[str, list[str]] | None = None,
    gate: Gate | None = None,
) -> TierRun:
    """Run each (module, kind) member over FILES; return the exit code, the
    members that had no file of their kind to scan, and each member's seconds.

    EXTRA maps a module to its flags (see `load_gate`). They precede the file
    arguments, which is where argparse wants them. GATE holds their findings.

    The second value is what separates a member that passed from one that never
    ran: both leave exit code 0, and a caller that reports one as the other is
    the false green this pack exists to refuse.

    The third value is what names the member to cut. This runner is the whole
    cost of the job that runs it, and that job is capped, so a reader who cannot
    attribute the seconds re-measures them by hand against a consumer tree.
    `report_seconds` prints them.
    """
    extra = extra or {}
    gate = gate or Gate()
    rc = 0
    unscanned: list[str] = []
    seconds: dict[str, float] = {}
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"

    # A member with no file of its kind is unscanned whichever pass would have
    # run it, so the two passes are split only after that question is answered.
    # The classification is kept, not recomputed: `selected_files` answers both
    # "can this member run at all" and "over which files", and both passes below
    # take the second answer from here.
    scannable: list[tuple[str, list[str]]] = []
    for module, kind in members:
        argv = selected_files(kind, files)
        if argv is None:
            unscanned.append(module)
            continue
        scannable.append((module, argv))
        # A content member owns a path it read even when its scope drops it.
        reads = None if kind == WORKFLOW else frozenset(map(normalize, argv))
        gate.owned[module] = reads

    # A per-file call reports on its one file, so an out-of-scope file is skipped.
    per_file = [
        (m, [path for path in a if gate.in_scope(m, path)])
        for m, a in scannable
        if m in PER_FILE
    ]
    whole_list = [(m, a) for m, a in scannable if m not in PER_FILE]

    if whole_list:
        # Actions cancels the job at its cap mid-run, and a cancelled run reaches
        # no line below. This marker is what names the members in flight when it
        # died; several run at once, so it names the set rather than one member.
        if in_actions:
            names = ", ".join(module for module, _ in whole_list)
            print(
                f"--- run_tier: starting {len(whole_list)} members, "
                f"{workers()} at a time: {names}",
                file=sys.stderr,
                flush=True,
            )
        prepared = [(m, [*extra.get(m, []), *a]) for m, a in whole_list]
        if run_whole_list(prepared, seconds, gate):
            rc = 1

    if per_file:
        if in_actions:
            names = ", ".join(module for module, _ in per_file)
            print(
                f"--- run_tier: starting per-file pass ({names})",
                file=sys.stderr,
                flush=True,
            )
        if run_per_file(per_file, files, extra, seconds, gate):
            rc = 1
    return TierRun(rc, unscanned, seconds)


def _say(*lines: str) -> None:
    print(*lines, sep="\n", file=sys.stderr)


def settle(gate: Gate, status: int, rerun: str) -> int:
    """STATUS, or 1 for what only the whole run can judge: a baseline it may not
    write, or an entry it owns and did not reproduce. RERUN scans the tree."""
    path = Path(BASELINE_FILE)
    if gate.update and gate.unexplained:
        names = ", ".join(sorted(gate.unexplained))
        _say(
            f"error: {path} not written: these checks failed with no finding to "
            f"record: {names}"
        )
        return 1
    if gate.update:
        text = dump(gate.updated())
        if text != "{}\n" or path.is_file():
            path.write_text(text, encoding="utf-8")
        _say(
            f"{path}: recorded {gate.suppressed} finding(s) from the checks this run "
            "read; review the diff and commit it"
        )
        return status
    if gate.suppressed:
        _say(
            f"note: {gate.suppressed} finding(s) are in {path}, so they did not fail "
            "this run"
        )
    gone = gate.stale()
    if not gone:
        return status
    _say(
        f"error: {path} holds {sum(g[3] for g in gone)} finding(s) that no longer "
        "occur or are now out of scope. Remove them, so the file cannot hide one "
        "that comes back:",
        *(
            f"  {module}: {where or '(no path)'}: {message}"
            + (f" (x{count})" if count > 1 else "")
            for module, where, message, count in gone
        ),
        f"  to rewrite it: git ls-files -z | xargs -0 {rerun} --update-baseline",
    )
    return 1


def report_seconds(seconds: dict[str, float], subject: str) -> None:
    """Name each member's seconds, slowest first, on stderr.

    A whole-list member's figure is its own wall clock. A per-file member's is
    the sum of its calls, over every worker the pass ran in, so it measures the
    cores that member used and can exceed the tier's own wall clock.

    Only under Actions, where the job log is where this is read. A hand run
    reads its own wall clock.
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

    A member that never ran and a member that passed leave the same exit code,
    so a run with no file arguments reads as clean while every content lint sat
    out. SUBJECT names the set ("tier 1 checks"), RERUN is the command that
    scans the whole tree — the remedy only an empty file list has, because a
    caller who DID pass files has already scanned what they hold.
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


def refuse_outside(names: set[str], tier: str) -> None:
    """Exit 2 if any of NAMES is outside TIER, naming the hook that runs each one."""
    tier_of = {check.module: check.tier for check in CHECKS}
    outside = sorted(name for name in names if tier_of.get(name) != tier)
    if not outside:
        return
    lines = [f"error: not in tier {tier!r}:"]
    for name in outside:
        home = tier_of.get(name)
        hook = "check-extras" if home == "extras" else f"check-tier{home}"
        where = f"runs in tier {home!r}; pass it to `{hook}`"
        lines.append(f"  {name} {where if home else 'names no check in this pack'}")
    _say(
        *lines,
        f"  tier {tier!r}: {', '.join(mod for mod, _ in TIERS[tier])}",
        "  `.ci-truth-serum.toml` takes a check's args, files and exclude "
        "whichever aggregate runs it",
    )
    raise SystemExit(2)


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in TIERS:
        print(
            f"usage: run_tier <{'|'.join(TIERS)}> [--skip <check>]... "
            "[--check-arg <check>=<flag>]... [--update-baseline] [files...]",
            file=sys.stderr,
        )
        raise SystemExit(2)
    tier, rest = argv[0], argv[1:]

    skips: set[str] = set()
    extra: dict[str, list[str]] = {}
    files: list[str] = []
    update = False
    i = 0
    while i < len(rest):
        if rest[i] == "--update-baseline":
            update = True
            i += 1
        elif rest[i] == "--skip":
            if i + 1 >= len(rest):
                print("error: --skip requires an argument", file=sys.stderr)
                raise SystemExit(2)
            skips.add(rest[i + 1].replace("-", "_"))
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
            extra.setdefault(module.replace("-", "_"), []).append(flag)
            i += 2
        elif rest[i].startswith("--"):
            # A misspelled flag must not become a filename. `--skp <name>` would
            # otherwise pass two paths no member matches, and the tier would run
            # with the check the caller meant to drop still in it.
            print(f"error: unknown option {rest[i]!r}", file=sys.stderr)
            raise SystemExit(2)
        else:
            files.append(rest[i])
            i += 1

    refuse_outside(skips | set(extra), tier)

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
    flags, gate = load_gate(extra, update)
    rc, unscanned, seconds = run_members(members, files, flags, gate)
    report_seconds(seconds, f"tier {tier} member")
    rerun = f"python -m ci_truth_serum.run_tier {tier}"
    report_unscanned(unscanned, files, f"tier {tier} checks", rerun)
    rc = settle(gate, rc, rerun)
    if rc != 0:
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
