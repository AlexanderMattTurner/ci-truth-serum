"""Hold each aggregate member's findings to its scope and to a baseline.

A finding is one output line: ``path:line[:col]: message``, GitHub's ``::error
file=…::message`` annotation, or ``path: message`` when ``path`` exists. A path that
holds whitespace counts only when it exists. Every other line is context.

``.ci-truth-serum-baseline.json`` keys a finding by check, path and message, with a
count and no line number. An entry that a run owns and does not reproduce fails the
run. The gate clears a failure only when the member exited 1, printed a finding and
no traceback, and the gate dropped every finding. Any other failure keeps its output.
"""

import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_config import CheckConfig  # noqa: E402,I001  # pylint: disable=wrong-import-position

BASELINE_FILE = ".ci-truth-serum-baseline.json"

# The path holds no colon, which keeps `note: …` and `ERROR: 3 …` out of this shape.
_LINE_FINDING = re.compile(r"^(?P<path>[^:]+):\d+(?::\d+)?: (?P<msg>.*)$")
_ANNOTATION = re.compile(
    r"^::(?:error|warning|notice)(?: (?P<props>[^:]*))?::(?P<msg>.*)$"
)
_FILE_FINDING = re.compile(r"^(?P<path>[^:]+): (?P<msg>.+)$")
_TRACEBACK = "Traceback (most recent call last):"
# GitHub's workflow-command escapes for a property value.
_ESCAPES = {"%25": "%", "%0D": "\r", "%0A": "\n", "%3A": ":", "%2C": ","}


class Entry(NamedTuple):
    """One baseline key: a check, a path and a message."""

    module: str
    path: str
    message: str


class Stale(NamedTuple):
    """A baseline entry that the run owns and did not reproduce COUNT times."""

    module: str
    path: str
    message: str
    count: int


Ledger = Counter[Entry]


class BaselineFileError(ValueError):
    """The baseline file does not have the shape this module writes."""


def normalize(path: str) -> str:
    """PATH as the repo-relative POSIX path that scope and the baseline key on."""
    path = path.replace("\\", "/")
    if os.path.isabs(path) and not os.path.relpath(path).startswith(".."):
        path = os.path.relpath(path).replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def parse_finding(line: str) -> tuple[str, str] | None:
    """The (path, message) that LINE reports, or None when LINE is context. An
    annotation with no ``file=`` property has the path ""."""
    line = line.rstrip("\r")
    match = _ANNOTATION.match(line)
    if match:
        props = (part.partition("=") for part in (match["props"] or "").split(","))
        path = {key: value for key, _, value in props}.get("file", "")
        path = re.sub("%(?:25|0D|0A|3A|2C)", lambda m: _ESCAPES[m[0]], path)
        return normalize(path), match["msg"]
    match = _LINE_FINDING.match(line)
    spaced = match and any(char.isspace() for char in match["path"])
    if match and (not spaced or os.path.exists(match["path"])):
        return normalize(match["path"]), match["msg"]
    match = _FILE_FINDING.match(line)
    if match and os.path.exists(match["path"]):
        return normalize(match["path"]), match["msg"]
    return None


def load(modules: Iterable[str], root: Path | None = None) -> Ledger:
    """The baseline under ROOT, empty when there is none. Raises BaselineFileError
    for a file that does not parse, has the wrong shape, or names a check outside
    MODULES, whose entries no run would judge again."""
    path = (Path.cwd() if root is None else root) / BASELINE_FILE
    if not path.is_file():
        return Counter()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BaselineFileError(f"{path}: {exc}") from None
    shape = BaselineFileError(
        f"{path}: expected {{check: {{path: {{message: count}}}}}} with a positive "
        "integer count; regenerate it with --update-baseline"
    )
    if not isinstance(data, dict) or not all(
        isinstance(paths, dict) and all(isinstance(m, dict) for m in paths.values())
        for paths in data.values()
    ):
        raise shape
    unknown = sorted(set(data) - set(modules))
    if unknown:
        raise BaselineFileError(
            f"{path}: `{unknown[0]}` names no check this pack runs in an aggregate; "
            "remove its entries"
        )
    ledger = Counter(
        {
            Entry(module, where, message): count
            for module, paths in data.items()
            for where, messages in paths.items()
            for message, count in messages.items()
        }
    )
    if not all(type(n) is int and n > 0 for n in ledger.values()):
        raise shape
    return ledger


def dump(ledger: Ledger) -> str:
    """LEDGER as sorted, two-space JSON: the text Prettier writes, so no second diff."""
    data: dict[str, dict[str, dict[str, int]]] = {}
    for (module, where, message), count in sorted(ledger.items()):
        data.setdefault(module, {}).setdefault(where, {})[message] = count
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


@dataclass
class Gate:
    """Holds each member call to its scope and the baseline, and tallies the run.
    ``owned`` maps each member that ran to the paths it read, None for all."""

    configs: Mapping[str, CheckConfig] = field(default_factory=dict)
    baseline: Ledger = field(default_factory=Counter)
    update: bool = False
    owned: dict[str, frozenset[str] | None] = field(default_factory=dict)
    observed: Ledger = field(default_factory=Counter)
    suppressed: int = 0
    unexplained: set[str] = field(default_factory=set)

    def in_scope(self, module: str, path: str) -> bool:
        """True when MODULE may report a finding at PATH."""
        return self.configs.get(module, CheckConfig()).in_scope(normalize(path))

    def judge(
        self, module: str, status: int, lines: list[tuple[str, str]]
    ) -> tuple[bool, list[tuple[str, str]]]:
        """Whether MODULE's call, which exited STATUS and printed the (stream, text)
        LINES, fails, and the lines to print."""
        if status == 0:
            return False, lines
        findings = [parse_finding(text) for _stream, text in lines]
        crashed = any(text.startswith(_TRACEBACK) for _stream, text in lines)
        if status != 1 or crashed or not any(findings):
            self.unexplained.add(module)
            return True, lines
        used: Ledger = Counter()
        kept: list[tuple[str, str]] = []
        new = False
        for line, finding in zip(lines, findings):
            if finding is None:
                kept.append(line)
                continue
            if finding[0] and not self.in_scope(module, finding[0]):
                continue
            key = Entry(module, *finding)
            self.observed[key] += 1
            if self.update or self.baseline[key] > used[key]:
                used[key] += 1
                self.suppressed += 1
            else:
                new = True
                kept.append(line)
        return (True, kept) if new else (False, [])

    def absorb(self, other: "Gate") -> None:
        """Add the tally of OTHER, a worker's copy of this gate."""
        self.observed.update(other.observed)
        self.suppressed += other.suppressed
        self.unexplained |= other.unexplained

    def owns(self, module: str, where: str) -> bool:
        """True when this run judges MODULE's entries at WHERE. A run owns a path
        that is gone, as pre-commit never passes one: a file restored there would
        otherwise get the entries' allowance back."""
        if module not in self.owned:
            return False
        reads = self.owned[module]
        gone = bool(where) and not os.path.exists(where)
        return reads is None or where in reads or gone

    def stale(self) -> list[Stale]:
        """The entries this run owns and did not reproduce, sorted."""
        return sorted(
            Stale(*key, count - self.observed[key])
            for key, count in self.baseline.items()
            if count > self.observed[key] and self.owns(*key[:2])
        )

    def updated(self) -> Ledger:
        """The baseline, with the entries at each path this run owns or reported on
        replaced by what it saw."""
        seen = {key[:2] for key in self.observed}
        return self.observed + Counter(
            {
                key: count
                for key, count in self.baseline.items()
                if key[:2] not in seen and not self.owns(*key[:2])
            }
        )
