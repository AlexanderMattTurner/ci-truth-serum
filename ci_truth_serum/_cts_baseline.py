"""Read each member's findings out of its output, then scope them and hold them to a
baseline.

A check reports a finding as one line, in one of three shapes:

  * ``path:line: message`` (or ``path:line:column: message``);
  * ``::error file=path,line=N::message``, GitHub's annotation command;
  * ``path: message``, for a finding about a whole file, such as a file the parser
    refused. This shape counts only when ``path`` names a file or directory.

A path that holds a space counts only when it names a file or directory. Without
that test, `see a.sh:3: …` in a summary would read as a finding. With no space
allowed at all, a new finding in `dir with spaces/b.sh` would read as context, and
the run would pass when the baseline cleared the member's other findings.

Every other line is context: a summary, a remedy, a traceback. ``judge`` reads one
member's run and decides two things. It drops each finding that the member's
``files``/``exclude`` scope puts out of reach (``_cts_config``). It then drops each
finding that the baseline file already holds.

THE BASELINE. ``.ci-truth-serum-baseline.json`` records the findings that a repository
holds on the day it adopts a check. A run fails only on a finding the file does not
hold. A finding is keyed by its check, its path and its message, with a count. The
line number is not part of the key, so an edit above a finding does not make it new.

The baseline only shrinks. A run that no longer sees a finding the file holds fails
too, and names the entry. ``--update-baseline`` rewrites the file. So a fixed finding
leaves the file in the same commit, and the file cannot hold a finding that is gone.
That is the pay-down plan: the count in the file is the debt, and it can only go down
unless a person writes a larger one into a reviewed commit.

A run judges only the entries it owns. A content check that read three files owns
the entries for those three paths, because pre-commit hands each run only the
changed files. A workflow check finds its own input in the whole tree, so it owns
every entry of its check. Every run owns the entries of a path that is gone.

WHAT IS NEVER SUPPRESSED. A member's failure is cleared only when it exited 1, printed
at least one finding, printed no traceback, and every finding it printed was dropped.
An exit code above 1 is a usage or a config error. A member that failed but printed no
finding failed for a reason this module cannot read. Either one fails the run with its
output intact.
"""

import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_config import CheckConfig  # noqa: E402,I001  # pylint: disable=wrong-import-position

BASELINE_FILE = ".ci-truth-serum-baseline.json"

# path:line: message, with an optional column. The path holds no colon, which
# keeps `note: …` and `ERROR: 3 …` out of this shape.
_LINE_FINDING = re.compile(r"^(?P<path>[^:]+):(?P<line>\d+)(?::\d+)?: (?P<msg>.*)$")
_ANNOTATION = re.compile(
    r"^::(?:error|warning|notice)(?: (?P<props>[^:]*))?::(?P<msg>.*)$"
)
_FILE_FINDING = re.compile(r"^(?P<path>[^:]+): (?P<msg>.+)$")
_TRACEBACK = "Traceback (most recent call last):"
# GitHub's workflow-command escapes for a property value.
_PROPERTY_ESCAPES = {"%25": "%", "%0D": "\r", "%0A": "\n", "%3A": ":", "%2C": ","}

# module -> path -> message -> count
Ledger = dict[str, dict[str, Counter]]


class BaselineFileError(ValueError):
    """The baseline file does not have the shape this module writes."""


class Reported(NamedTuple):
    """One finding a member printed: where it is, and what it says."""

    path: str
    message: str


def normalize(path: str) -> str:
    """PATH as a repo-relative POSIX path, which is how scope and the baseline key it."""
    path = path.replace("\\", "/")
    if os.path.isabs(path):
        relative = os.path.relpath(path)
        path = path if relative.startswith("..") else relative.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _unescape(value: str) -> str:
    return re.sub(
        "%(?:25|0D|0A|3A|2C)",
        lambda match: _PROPERTY_ESCAPES[match.group(0)],
        value,
    )


def _names_a_path(path: str) -> bool:
    """True when PATH can be a finding's path: it holds no space, or it exists."""
    return not any(char.isspace() for char in path) or os.path.exists(path)


def parse_finding(line: str) -> Reported | None:
    """The finding LINE reports, or None when LINE is context (see the module doc).

    An annotation with no ``file=`` property names no path; its path is "".
    """
    line = line.rstrip("\r")
    match = _ANNOTATION.match(line)
    if match:
        props = dict(
            part.partition("=")[::2]
            for part in (match.group("props") or "").split(",")
            if part
        )
        return Reported(normalize(_unescape(props.get("file", ""))), match.group("msg"))
    match = _LINE_FINDING.match(line)
    if match and _names_a_path(match.group("path")):
        return Reported(normalize(match.group("path")), match.group("msg"))
    match = _FILE_FINDING.match(line)
    if match and os.path.exists(match.group("path")):
        return Reported(normalize(match.group("path")), match.group("msg"))
    return None


def load(modules: Iterable[str], root: Path | None = None) -> Ledger | None:
    """The baseline under ROOT, or None when the repository has none.

    MODULES is every check the file may name. Raises BaselineFileError for a file
    that does not parse, holds the wrong shape, or names a check outside MODULES:
    an entry for a check that no longer exists would never be judged again.
    """
    path = (Path.cwd() if root is None else root) / BASELINE_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BaselineFileError(f"{path}: {exc}") from None
    known = set(modules)
    shape = BaselineFileError(
        f"{path}: expected {{check: {{path: {{message: count}}}}}} with a positive "
        "integer count; regenerate it with --update-baseline"
    )
    if not isinstance(data, dict):
        raise shape
    ledger: Ledger = {}
    for module, paths in data.items():
        if module not in known:
            raise BaselineFileError(
                f"{path}: `{module}` names no check this pack runs in an aggregate; "
                "remove its entries"
            )
        if not isinstance(paths, dict):
            raise shape
        for where, messages in paths.items():
            if not isinstance(messages, dict) or not all(
                isinstance(n, int) and not isinstance(n, bool) and n > 0
                for n in messages.values()
            ):
                raise shape
            ledger.setdefault(module, {})[where] = Counter(messages)
    return ledger


def dump(ledger: Ledger) -> str:
    """LEDGER as the text of the baseline file: sorted, two-space indented JSON.

    That is the text Prettier writes for this JSON, so a repository that formats
    JSON with Prettier gets no second diff.
    """
    data = {
        module: {
            where: dict(sorted(messages.items()))
            for where, messages in sorted(paths.items())
            if messages
        }
        for module, paths in sorted(ledger.items())
    }
    data = {module: paths for module, paths in data.items() if paths}
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


class Gate(NamedTuple):
    """What a run holds each member's findings to."""

    configs: Mapping[str, CheckConfig]
    baseline: Ledger | None
    # True under --update-baseline: every finding is recorded, and none fails.
    update: bool = False


class Verdict(NamedTuple):
    """What ``judge`` decided about one member's run."""

    failed: bool
    # The (stream, line) pairs to print, without their line endings.
    lines: list[tuple[str, str]]
    # path -> message -> count, for every in-scope finding the member printed.
    observed: dict[str, Counter]
    # How many in-scope findings the baseline cleared.
    suppressed: int
    # True when the member failed for a reason no finding explains.
    unexplained: bool


def judge(
    module: str,
    status: int,
    lines: list[tuple[str, str]],
    gate: Gate,
) -> Verdict:
    """Decide whether MODULE's run, which exited STATUS and printed LINES, fails.

    LINES are (stream, text) pairs. Mutates nothing; see the module doc for the
    rules.
    """
    if status == 0:
        return Verdict(False, lines, {}, 0, False)
    findings = [parse_finding(text) for _stream, text in lines]
    crashed = status != 1 or any(text.startswith(_TRACEBACK) for _, text in lines)
    if crashed or not any(findings):
        return Verdict(True, lines, {}, 0, True)
    config = gate.configs.get(module, CheckConfig())
    held = {
        where: Counter(messages)
        for where, messages in ((gate.baseline or {}).get(module, {})).items()
    }
    observed: dict[str, Counter] = {}
    kept: list[tuple[str, str]] = []
    suppressed = 0
    new = 0
    for (stream, text), finding in zip(lines, findings):
        if finding is None:
            kept.append((stream, text))
            continue
        if finding.path and not config.in_scope(finding.path):
            continue
        observed.setdefault(finding.path, Counter())[finding.message] += 1
        budget = held.get(finding.path, Counter())
        if gate.update or budget[finding.message] > 0:
            budget[finding.message] -= 1
            suppressed += 1
            continue
        new += 1
        kept.append((stream, text))
    if new == 0:
        return Verdict(False, [], observed, suppressed, False)
    return Verdict(True, kept, observed, suppressed, False)


def merge(into: Ledger, module: str, observed: Mapping[str, Counter]) -> None:
    """Add OBSERVED, one member run's findings, to the ledger INTO."""
    paths = into.setdefault(module, {})
    for where, messages in observed.items():
        paths.setdefault(where, Counter()).update(messages)


def owns(owned: "frozenset[str] | None", where: str) -> bool:
    """True when a run that read OWNED (None: the whole tree) judges entries at WHERE.

    Every run owns the entries of a path that no longer exists. Pre-commit never
    passes a deleted file, so without this its entries would stay in the file,
    and a file restored at that path would get their allowance back.
    """
    return (
        owned is None or where in owned or (bool(where) and not os.path.exists(where))
    )


class Stale(NamedTuple):
    """A baseline entry that no run of its check reproduced."""

    module: str
    path: str
    message: str
    count: int


def stale(
    baseline: Ledger,
    observed: Ledger,
    owned: Mapping[str, "frozenset[str] | None"],
) -> list[Stale]:
    """The entries of BASELINE that the members in OWNED should have reproduced and
    did not, in sorted order. A member absent from OWNED did not run."""
    found: list[Stale] = []
    for module, reads in owned.items():
        for where, messages in baseline.get(module, {}).items():
            if not owns(reads, where):
                continue
            seen = observed.get(module, {}).get(where, Counter())
            found.extend(
                Stale(module, where, message, count - seen[message])
                for message, count in messages.items()
                if count > seen[message]
            )
    return sorted(found)


def updated(
    baseline: Ledger | None,
    observed: Ledger,
    owned: Mapping[str, "frozenset[str] | None"],
) -> Ledger:
    """BASELINE with every entry that OWNED's members judged replaced by OBSERVED.

    Entries of a member that did not run, and of a path a content member did not
    read, stay as they are: this run saw nothing that could change them.
    """
    result: Ledger = {
        module: {where: Counter(messages) for where, messages in paths.items()}
        for module, paths in (baseline or {}).items()
    }
    for module, reads in owned.items():
        kept = {
            where: messages
            for where, messages in result.get(module, {}).items()
            if not owns(reads, where)
        }
        kept.update(
            (where, Counter(messages))
            for where, messages in observed.get(module, {}).items()
        )
        result[module] = kept
    return result
