"""Make each `$(shell …)` call of a make run fail, and report each call whose failure make hides."""

import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from .trace_make import make_trace
from .trace_model import MakeCall, ShellCall, Trace, TraceFinding

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unquote,
)


# Commands that `/bin/sh` runs itself. A stub earlier on PATH cannot replace them.
SHELL_BUILTINS = frozenset(
    {
        "echo",
        "printf",
        "test",
        "[",
        "cd",
        "pwd",
        "read",
        "true",
        "false",
        ":",
        "eval",
        "exec",
        "export",
        "set",
        "type",
        "command",
    }
)
MAKE_REF_PLACEHOLDER = "__cts_make_ref__"


def _close(text: str, start: int, opener: str) -> int:
    """The index of the delimiter that closes the one at START, or -1.

    GNU make counts only the delimiter type that opened the reference, so
    `$(shell echo })` closes at the `)`."""
    closer = ")" if opener == "(" else "}"
    depth = 0
    for i in range(start, len(text)):
        if text[i] == opener:
            depth += 1
        elif text[i] == closer:
            depth -= 1
            if depth == 0:
                return i
    return -1


def shell_calls(text: str) -> list[ShellCall]:
    """Each `$(shell …)` and `${shell …}` call in the makefile TEXT.

    GNU make syntax has no Python parser, so this reads only what the fault
    injection needs: where a call starts and where its delimiter closes. A call
    on a line that starts with `#` is in a comment. A call that never closes is
    a make syntax error, and make reports it."""
    calls: list[ShellCall] = []
    for match in re.finditer(r"\$(?P<open>[({])shell\s", text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        if text[line_start : match.start()].lstrip().startswith("#"):
            continue
        end = _close(text, match.start() + 1, match.group("open"))
        if end == -1:
            continue
        line = text.count("\n", 0, match.start()) + 1
        calls.append(ShellCall(line, text[match.end() : end]))
    return calls


def _strip_make_refs(body: str) -> str:
    """BODY with each make reference made a placeholder, and `$$` made `$`."""
    out: list[str] = []
    i = 0
    while i < len(body):
        if body[i] != "$" or i + 1 >= len(body):
            out.append(body[i])
            i += 1
            continue
        nxt = body[i + 1]
        if nxt == "$":
            out.append("$")
            i += 2
        elif nxt in "({":
            end = _close(body, i + 1, nxt)
            out.append(MAKE_REF_PLACEHOLDER)
            i = len(body) if end == -1 else end + 1
        else:
            out.append(MAKE_REF_PLACEHOLDER)
            i += 2
    return "".join(out)


def fault_target(body: str) -> tuple[str, tuple[str, ...]] | None:
    """(program, literal arguments) of the first command in a `$(shell …)` BODY
    that a stub on PATH can replace, so `cd $(DIR) && git ls-files` targets git.

    The stub fails a call only when all these literal arguments are in its argv,
    so `git rev-parse --short HEAD` fails and `git rev-parse --show-toplevel`
    does not. None when the program name is itself an expansion."""
    for node in iter_nodes(parse(_strip_make_refs(body)), "command"):
        words = command_words(node)
        if not words:
            continue
        if MAKE_REF_PLACEHOLDER in words[0] or "$" in words[0]:
            return None
        if program_name(words[0]) in SHELL_BUILTINS:
            continue
        literals = tuple(
            unquote(w)
            for w in words[1:]
            if MAKE_REF_PLACEHOLDER not in w and "$" not in w
        )
        return program_name(words[0]), literals
    return None


def write_stub(
    stub_dir: Path, program: str, literals: tuple[str, ...], marker: Path
) -> bool:
    """A PROGRAM in STUB_DIR that exits 1 when its argv holds every one of
    LITERALS, and runs the real PROGRAM otherwise. False when PROGRAM is a shell
    builtin or is not on PATH, because no stub on PATH can replace it."""
    real = shutil.which(program)
    if program in SHELL_BUILTINS or real is None:
        return False
    stub_dir.mkdir(parents=True, exist_ok=True)
    stub = stub_dir / program
    stub.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"if all(w in sys.argv[1:] for w in {list(literals)!r}):\n"
        f"    open({str(marker)!r}, 'a').close()\n"
        "    sys.exit(1)\n"
        f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return True


def word_count(trace: Trace) -> int:
    """How many non-empty words the commands of TRACE hand to programs. A word
    that a failed `$(shell …)` empties out (`"x"` → `""`) stops counting."""
    total = 0
    for command in trace.commands:
        for node in iter_nodes(
            parse(command.text), "word", "string_content", "raw_string", "number"
        ):
            if unquote(node_text(node)).strip():
                total += 1
    return total


def _inject_faults(
    repo: Path,
    make: str,
    makefiles: list[str],
    baselines: dict[MakeCall, Trace],
    notes: list[str],
) -> list[TraceFinding]:
    """Make each `$(shell …)` call fail, and report a call whose failure leaves
    a CI call green with fewer commands or arguments.

    A stub fails every call of its program whose argv holds its literals, so
    two calls of one command fail together. They are made to fail once, and
    the finding at the first call names the others, because the effect can
    come from any of them."""
    findings: list[TraceFinding] = []
    skipped = unexercised = 0
    sites = [
        (mf, c, fault_target(c.body))
        for mf in makefiles
        for c in shell_calls((repo / mf).read_text(encoding="utf-8", errors="replace"))
    ]
    done: set[tuple[str, tuple[str, ...]]] = set()
    with tempfile.TemporaryDirectory(prefix="trace-ci-stubs-") as tmp:
        for n, (makefile, call_site, target) in enumerate(sites):
            if target in done:
                continue
            stub_dir, marker = Path(tmp) / str(n), Path(tmp) / f"{n}.fired"
            if target is None or not write_stub(stub_dir, *target, marker):
                skipped += 1
                continue
            done.add(target)
            also = [
                f"{mf}:{c.line}"
                for mf, c, t in sites
                if c is not call_site
                and t is not None
                and t[0] == target[0]
                and set(target[1]) <= set(t[1])
            ]
            effects: list[str] = []
            fired = False
            for call, base in baselines.items():
                if base.returncode != 0:
                    continue
                marker.unlink(missing_ok=True)
                faulted = make_trace(make, call.cwd, call.args, stub_dir, call.env)
                if not marker.exists():
                    continue
                fired = True
                if faulted.returncode != 0:
                    continue
                lost = sum(
                    (
                        Counter((c.makefile, c.first_line) for c in base.commands)
                        - Counter((c.makefile, c.first_line) for c in faulted.commands)
                    ).values()
                )
                fewer = word_count(base) - word_count(faulted)
                if lost > 0 or fewer > 0:
                    lessened = " and ".join(
                        part
                        for part in (
                            f"{lost} fewer commands" if lost > 0 else "",
                            f"{fewer} fewer arguments" if fewer > 0 else "",
                        )
                        if part
                    )
                    effects.append(
                        f"`make {' '.join(call.args)}` ({call.step.source}:{call.line}) runs {lessened}"
                    )
            unexercised += not fired
            if effects:
                expression = " ".join(call_site.body.split())
                if len(expression) > 60:
                    expression = expression[:59] + "…"
                findings.append(
                    TraceFinding(
                        makefile,
                        call_site.line,
                        "vacuous-on-failure",
                        f"when `$(shell {expression})` fails, make uses its empty output and still exits 0: "
                        + "; ".join(effects[:3])
                        + (
                            f"; and {len(effects) - 3} more CI calls"
                            if len(effects) > 3
                            else ""
                        )
                        + (
                            f". trace-ci made the same command fail at {', '.join(also)} too, so the effect can come from there"
                            if also
                            else ""
                        )
                        + ". Stop on the failure: test `$(.SHELLSTATUS)` after the call, or `$(error …)` when the value is empty",
                    )
                )
    if skipped:
        notes.append(
            f"{skipped} `$(shell …)` calls run a builtin, a program that is not "
            "on PATH, or a program that an expansion names, so trace-ci could not "
            "make them fail"
        )
    if unexercised:
        notes.append(
            f"{unexercised} `$(shell …)` calls did not run in any traced CI call, "
            "or ran their program by an absolute path, so no fault reached them"
        )
    return findings
