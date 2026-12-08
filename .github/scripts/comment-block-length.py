#!/usr/bin/env python3
"""Refuse a change that grows over-cap comment prose in a file it touches.

`comment-block-length-policy.json` holds the caps. Four ratchets judge each file:
- lines past a comment block's cap;
- comment words past the file's budget;
- words past a sentence's cap;
- a JSON prose field past its caps.

Each ratchet compares the file with the diff base. Prose that was already over a
cap stays legal until a change grows it. A word-budget finding also needs the
whole change to grow its comment words.

A file in the installed `ci_truth_serum` package SHIPS, so its word-budget and
sentence findings refuse. Every other file only warns on those two. The block
and JSON caps refuse everywhere. A finding exits LENGTH_EXIT_STATUS, and a broken
policy exits 1. This is the check that agent-glovebox's `comment-block-length.py`
defines, adapted to this tree.
"""

import functools
import json
import math
import re
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import tomllib

# pysbd's own modules hold invalid escapes, so its first import prints SyntaxWarnings.
with warnings.catch_warnings(action="ignore", category=SyntaxWarning):
    try:
        import pysbd
        from pysbd.utils import TextSpan
    except ModuleNotFoundError as missing:
        raise SystemExit(
            "comment-block-length: pysbd is not installed: run `uv sync --extra dev`"
        ) from missing

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _comment_scan  # noqa: E402,I001  # pylint: disable=wrong-import-position
import _directives  # noqa: E402  # pylint: disable=wrong-import-position
import _growth_ratchet  # noqa: E402  # pylint: disable=wrong-import-position

JsonObject = dict[str, Any]

# Distinct from 1 (a broken policy or a crash) and from 2 (CPython could not open the script).
LENGTH_EXIT_STATUS = 3

# The characters that can stand between the start of a line and a marker.
_INTRODUCER_CHARS = " \t#/*!<>-'\"`"

# A list item opens a new sentence only under a line that ends in `:` or under another item.
_LIST_ITEM_RE = re.compile(r"^(?:[-*+•]|\d+[.)])\s")

# One comment introducer at the start of a line, so the sentence text starts at the prose.
_INTRODUCER_RE = re.compile(
    r"""^\s*(?:#+!?|//+!?|/\*+|\*+(?=\s|$)|;+|\"\"\"|'''|--)\s?"""
)

_SEGMENTER = pysbd.Segmenter(language="en", clean=False, char_span=True)

# A path as the opening word: two or more segments that `/` joins.
_INVENTORY_RE = re.compile(r"^[\w.@+-]+(?:/[\w.@+-]+)+[:,]?$")

_DATA_SUFFIX = ".json"


def _policy_path() -> Path:
    return Path(__file__).with_name("comment-block-length-policy.json")


def _units(text: str, policy: JsonObject) -> int:
    """What the line costs: its length in `line_width` lines. A long line pays
    what the same prose pays when it is wrapped."""
    return max(1, math.ceil(len(text.strip()) / policy["line_width"]))


def _first_word(text: str) -> str:
    """The comment's opening word, past the indent and the introducer characters."""
    content = text.strip().lstrip(_INTRODUCER_CHARS)
    return content.split(maxsplit=1)[0] if content.split() else ""


def _marker(text: str) -> bool:
    """Whether the line OPENS with an escape hatch that a tool reads.

    A declared tool's directive is one. Of the repo-local slugs, only
    `allow-<name>:` and `<name>-ok` are, so `# best-effort: retry later` stays
    prose. A hatch is free for ONE line, so prose cannot ride in as its reason.
    """
    content = text.strip().lstrip(_INTRODUCER_CHARS).strip()
    word = _first_word(text)
    marker = _directives.marker_head(word)
    if not marker:
        return False
    if _directives.is_named_directive(text):
        return True
    if not _directives.is_slug(marker):
        return False
    has_delimiter = marker != word
    if marker.startswith("allow-"):
        return has_delimiter
    return marker.endswith("-ok") and (has_delimiter or content == word)


def _indent(text: str) -> int:
    """How far the comment's own text sits past its introducer, in characters."""
    body = text.strip().lstrip(_INTRODUCER_CHARS.strip())
    return len(body) - len(body.lstrip())


def _inventory_free(
    block: _comment_scan.Block, source: _comment_scan.Source
) -> set[int]:
    """The block's lines that are an inventory entry, or a continuation of one.

    An ENTRY opens with a path, and a CONTINUATION is indented past the entry
    above it. A list of paths with a reason for each has no shorter form. A charge
    on it would make the deletion of a fact the cheapest way under the cap.
    """
    free: set[int] = set()
    entry_indent = -1
    for number in block.owned:
        text = source.lines[number - 1]
        indent = _indent(text)
        if 0 <= entry_indent < indent:
            free.add(number)
        elif _INVENTORY_RE.match(_first_word(text)):
            entry_indent = indent
            free.add(number)
        else:
            entry_indent = -1
    return free


def _charged(
    block: _comment_scan.Block, source: _comment_scan.Source, policy: JsonObject
) -> int:
    """What the block costs against its cap.

    A line with no letter or digit costs nothing. A hatch line and an inventory
    entry each get one line free and pay for any length past it.
    """
    inventory = _inventory_free(block, source)
    total = 0
    for number in block.owned:
        text = source.lines[number - 1]
        if not any(character.isalnum() for character in text):
            continue
        units = _units(text, policy)
        if _marker(text) or number in inventory:
            units -= 1
        total += units
    return total


def _word_count(text: str) -> int:
    """The tokens in TEXT that carry a letter or a digit."""
    return sum(
        any(character.isalnum() for character in token) for token in text.split()
    )


def _comment_words(source: _comment_scan.Source) -> int:
    """The words on every line that a comment block owns. No label buys a word."""
    return sum(
        _word_count(source.lines[number - 1])
        for block in source.blocks
        for number in block.owned
    )


def _sentence_runs(
    block: _comment_scan.Block, source: _comment_scan.Source
) -> list[list[tuple[int, str]]]:
    """The block's prose as runs that no sentence crosses, each a list of (line, text).

    A line with no letter or digit ends a run. A hatch line, a JSDoc `@` tag, an
    inventory entry, and a list item under a `:` line or another item each open one.
    """
    runs: list[list[tuple[int, str]]] = []
    run: list[tuple[int, str]] = []
    listing = False
    for number in block.owned:
        text = source.lines[number - 1]
        body = _INTRODUCER_RE.sub("", text, count=1).strip()
        if not any(character.isalnum() for character in body):
            runs.append(run)
            run, listing = [], False
            continue
        item = _LIST_ITEM_RE.match(body) is not None
        opens = (
            _marker(text)
            or body.startswith("@")
            or _INVENTORY_RE.match(_first_word(text)) is not None
            or (item and (listing or (bool(run) and run[-1][1].endswith(":"))))
        )
        if opens:
            runs.append(run)
            run = []
        listing = item or (listing and not opens and bool(run))
        run.append((number, body))
    runs.append(run)
    return [run for run in runs if run]


@dataclass(frozen=True, slots=True)
class Overage:
    """One over-cap block: where it starts, what it was charged, and its cap."""

    start: int
    charged: int
    cap: int

    def __str__(self) -> str:
        return f"{self.start}: {self.charged} lines of prose in one block exceeds the {self.cap}-line cap"


@dataclass(frozen=True, kw_only=True, slots=True)
class WordOverage:
    """One file past its word budget. The ratchet counts one site per word past it."""

    words: int
    code_lines: int
    budget: int

    def __str__(self) -> str:
        return f" {self.words} comment words against {self.code_lines} code lines pass its {self.budget}-word budget"


@dataclass(frozen=True, kw_only=True, slots=True)
class LongSentence:
    """One sentence past the cap. The ratchet counts one site per word past it."""

    line: int
    words: int
    cap: int

    def __str__(self) -> str:
        return (
            f"{self.line}: a {self.words}-word sentence passes the {self.cap}-word cap"
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class LongField:
    """One JSON prose field past a cap. The ratchet counts one site per unit past it."""

    key: str
    count: int
    cap: int
    unit: str

    def __str__(self) -> str:
        return f" `{self.key}` holds {self.count} {self.unit}s, past the {self.cap}-{self.unit} cap"


def _long_sentences(source: _comment_scan.Source, cap: int) -> list[LongSentence]:
    """Each sentence past CAP words in SOURCE's comments, at the line where it starts."""
    found: list[LongSentence] = []
    for block in source.blocks:
        for run in _sentence_runs(block, source):
            text = " ".join(part for _, part in run)
            if _word_count(text) <= cap:
                continue
            starts, offset = [], 0
            for number, part in run:
                starts.append((offset, number))
                offset += len(part) + 1
            for span in _SEGMENTER.segment(text):
                if not isinstance(span, TextSpan):
                    raise TypeError(
                        f"pysbd returned {type(span).__name__}, not a TextSpan"
                    )
                words = _word_count(span.sent)
                if words > cap:
                    line = max(n for at, n in starts if at <= span.start)
                    found.append(LongSentence(line=line, words=words, cap=cap))
    return found


def _content_line(lines: list[str], after: int) -> int:
    """The 1-based first non-blank line below AFTER, or 0 when there is none."""
    for number in range(after + 1, len(lines) + 1):
        if lines[number - 1].strip():
            return number
    return 0


def _joined(source: _comment_scan.Source) -> list[_comment_scan.Block]:
    """The source's blocks, with blocks that only blank lines separate joined into one.

    Otherwise a blank line would let a note over its cap pass as two notes under
    it. A docstring never joins a comment run, because each kind has its own cap.
    """
    joined: list[_comment_scan.Block] = []
    for block in source.blocks:
        previous = joined[-1] if joined else None
        if (
            previous is not None
            and previous.kind == block.kind == _comment_scan.COMMENT
            and _content_line(source.lines, previous.end) == block.start
        ):
            joined[-1] = _comment_scan.Block(block.kind, previous.owned + block.owned)
        else:
            joined.append(block)
    return joined


def _file_header(source: _comment_scan.Source) -> int:
    """The 1-based start of the block that opens the file, below any `#!` line."""
    shebang = 1 if source.lines and source.lines[0].startswith("#!") else 0
    return _content_line(source.lines, shebang)


def _module_docstring(source: _comment_scan.Source) -> frozenset[int]:
    """The lines of a Python module's docstring, or no lines for any other file."""
    if source.language != _comment_scan.PYTHON:
        return frozenset()
    return _comment_scan.module_docstring_lines(source.text, str(source.path))


def _cap(
    block: _comment_scan.Block,
    source: _comment_scan.Source,
    policy: JsonObject,
    opening: frozenset[int],
) -> int:
    """The cap that this block answers to. Only the block that opens the file, or a
    Python module docstring, is a header. Any other docstring answers to the
    docstring cap, and any other comment block to the note cap."""
    if block.start == _file_header(source) or not opening.isdisjoint(block.owned):
        return policy["header_cap"]
    if block.kind == _comment_scan.DOCSTRING:
        return policy["docstring_cap"]
    return policy["note_cap"]


@dataclass(frozen=True, kw_only=True, slots=True)
class _Reading:
    """One judged file: its blocks' overages, comment words, code lines and long sentences."""

    overages: tuple[Overage, ...]
    words: int
    code_lines: int
    sentences: tuple[LongSentence, ...]


def _measure_prose(source: _comment_scan.Source, policy: JsonObject) -> _Reading:
    opening = _module_docstring(source)
    overages: list[Overage] = []
    for block in _joined(source):
        cap = _cap(block, source, policy, opening)
        charged = _charged(block, source, policy)
        overages += [Overage(start=block.start, charged=charged, cap=cap)] * max(
            0, charged - cap
        )
    owned = {number for block in source.blocks for number in block.owned}
    code_lines = sum(
        1
        for number, line in enumerate(source.lines, start=1)
        if line.strip() and number not in owned
    )
    return _Reading(
        overages=tuple(overages),
        words=_comment_words(source),
        code_lines=code_lines,
        sentences=tuple(_long_sentences(source, policy["sentence_cap_words"])),
    )


def _prose_fields(
    node: object, keys: frozenset[str], at: str = ""
) -> Iterator[tuple[str, str]]:
    """Each (dotted key path, text) of a string under a KEYS key, at any depth of NODE."""
    children: Iterable[tuple[object, object]] = ()
    if isinstance(node, dict):
        children = cast("dict[object, object]", node).items()
    elif isinstance(node, list):
        children = enumerate(cast("list[object]", node))
    for key, value in children:
        path = f"{at}.{key}" if at else str(key)
        if key in keys and isinstance(value, str):
            yield path, value
        else:
            yield from _prose_fields(value, keys, path)


def _field_ratchets(policy: JsonObject) -> list[_growth_ratchet.GrowthRatchet]:
    """Sentences, then words, past a JSON prose field's cap, each its own ratchet."""
    keys = frozenset(policy["data_prose_keys"])
    caps = {
        "sentence": policy["data_prose_sentence_cap"],
        "word": policy["data_prose_word_cap"],
    }

    @functools.cache
    def fields(rel: str, text: str) -> tuple[LongField, ...]:
        if not rel.endswith(_DATA_SUFFIX):
            return ()
        try:
            document = json.loads(text)
        except json.JSONDecodeError as err:
            raise SystemExit(f"{rel}: not valid JSON: {err}") from err
        found: list[LongField] = []
        for key, prose in _prose_fields(document, keys):
            spans = [
                span for span in _SEGMENTER.segment(prose) if isinstance(span, TextSpan)
            ]
            counts = {
                "sentence": sum(1 for span in spans if _word_count(span.sent)),
                "word": _word_count(prose),
            }
            found += [
                LongField(key=key, count=counts[unit], cap=cap, unit=unit)
                for unit, cap in caps.items()
                if counts[unit] > cap
            ]
        return tuple(found)

    def field_sites(unit: str) -> _growth_ratchet.SiteMeasure:
        def measure(rel: str, text: str) -> list[LongField]:
            found = [field for field in fields(rel, text) if field.unit == unit]
            return [field for field in found for _ in range(field.count - field.cap)]

        return measure

    ratchet = _growth_ratchet.GrowthRatchet
    return [
        ratchet(measure=field_sites("sentence"), spec=_FIELD_SENTENCE_SPEC),
        ratchet(measure=field_sites("word"), spec=_FIELD_WORD_SPEC),
    ]


@functools.cache
def _shipped_packages() -> tuple[str, ...]:
    """The package directories that an install of this project holds, from `pyproject.toml`."""
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    packages = pyproject["tool"]["setuptools"]["packages"]
    if not packages:
        raise SystemExit("pyproject.toml lists no package, so no file would ship")
    return tuple(packages)


def ships(rel: str) -> bool:
    """Whether REL is part of the installed package that consumers run."""
    return any(rel.startswith(f"{package}/") for package in _shipped_packages())


def _ratchets(policy: JsonObject) -> list[_growth_ratchet.GrowthRatchet]:
    """Lines past a block's cap, words past a file's budget, and words past the sentence cap.

    Each is its own ratchet, so a cut in one buys no growth in another. A word-budget
    or sentence finding refuses only in a file that ships."""

    @functools.cache
    def read(rel: str, text: str) -> _Reading | None:
        if not _comment_scan.in_scope(
            rel, exists=lambda _path: True, read_text=lambda _path: text
        ):
            return None
        return _measure_prose(_comment_scan.parse(Path(rel), text), policy)

    def block_sites(rel: str, text: str) -> list[Overage]:
        reading = read(rel, text)
        return list(reading.overages) if reading else []

    def word_sites(rel: str, text: str) -> list[WordOverage]:
        reading = read(rel, text)
        if reading is None:
            return []
        # The floor keeps a small file's header usable.
        budget = max(
            policy["file_floor_words"],
            int(policy["words_per_code_line"] * reading.code_lines),
        )
        site = WordOverage(
            words=reading.words, code_lines=reading.code_lines, budget=budget
        )
        return [site] * max(0, reading.words - budget)

    def word_sites_where(shipped: bool) -> _growth_ratchet.SiteMeasure:
        def measure(rel: str, text: str) -> list[WordOverage]:
            return word_sites(rel, text) if ships(rel) == shipped else []

        return measure

    def all_words_where(shipped: bool) -> Callable[[str, str], int]:
        def measure(rel: str, text: str) -> int:
            reading = read(rel, text) if ships(rel) == shipped else None
            return reading.words if reading else 0

        return measure

    def sentence_sites_where(shipped: bool) -> _growth_ratchet.SiteMeasure:
        def measure(rel: str, text: str) -> list[LongSentence]:
            reading = read(rel, text)
            if reading is None or ships(rel) != shipped:
                return []
            return [
                sentence
                for sentence in reading.sentences
                for _ in range(sentence.words - sentence.cap)
            ]

        return measure

    refuses = policy["word_budget_refuses"]
    if not isinstance(refuses, bool):
        raise SystemExit(f"{_SPEC.label}: `word_budget_refuses` must be true or false")
    ratchet = _growth_ratchet.GrowthRatchet
    return [
        ratchet(measure=block_sites, spec=_SPEC),
        ratchet(
            measure=word_sites_where(True),
            total=all_words_where(True),
            spec=_WORD_SPEC if refuses else _ADVISORY_WORD_SPEC,
            refuses=refuses,
        ),
        ratchet(
            measure=word_sites_where(False),
            total=all_words_where(False),
            spec=_UNSHIPPED_WORD_SPEC,
            refuses=False,
        ),
        ratchet(measure=sentence_sites_where(True), spec=_SENTENCE_SPEC),
        ratchet(
            measure=sentence_sites_where(False),
            spec=_UNSHIPPED_SENTENCE_SPEC,
            refuses=False,
        ),
        *_field_ratchets(policy),
    ]


def _index_text(rel: str) -> str:
    """REL's blob in the INDEX, which holds the bytes that the commit carries."""
    shown = subprocess.run(
        ["git", "show", f":{rel}"],
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if shown.returncode != 0:
        raise SystemExit(
            f"{rel}: git could not read it from the index: {shown.stderr.strip()}"
        )
    return shown.stdout


def _control_text(path: Path, *, staged: bool) -> str:
    """A control file's bytes: from the index under `--staged`, else from the worktree."""
    if staged:
        resolved, root = path.resolve(), Path.cwd().resolve()
        if resolved.is_relative_to(root):
            return _index_text(str(resolved.relative_to(root)))
    return path.read_text(encoding="utf-8")


_SPEC = _growth_ratchet.RatchetSpec(
    label="comment-block-length",
    noun="line(s) of prose past a comment block's cap",
    why=(
        "past its cap a block explains where it should annotate, and the reader "
        "who came to change one line has to read the explanation first"
    ),
    remedy=(
        "shorten the block your change touched by saying less: delete prose the code "
        "or a nearby comment already states. Never MOVE a comment to fit, out of its "
        "file or past a line of code to split a block, and never delete a true fact. "
        "A long line pays what it would pay wrapped, and a blank line does not split "
        "a block. A charged line that is a MACHINE-READ hatch is a missing "
        "registration, not prose: add its name to `_REPO_DIRECTIVES` in "
        ".github/scripts/_directives.py"
    ),
)

_WORD_SPEC = _growth_ratchet.RatchetSpec(
    label="comment-word-budget",
    noun="comment word(s) past the file's budget",
    why=(
        "a file whose comments outweigh its code makes the reader who came to change "
        "the code read the prose first"
    ),
    remedy=(
        "cut comment words in THIS file until it holds no more past its budget than at "
        "the diff base: say less, move a rationale that spans files into a doc, and "
        "let a name carry what a comment restates. Never delete a true fact only to "
        "fit, and never pad code. The budget is the larger of `file_floor_words` and "
        "`words_per_code_line` per code line, from comment-block-length-policy.json"
    ),
)

_ADVISORY_WORD_SPEC = replace(_WORD_SPEC, label="warning: comment-word-budget")

_UNSHIPPED_WORD_SPEC = replace(
    _WORD_SPEC, label="warning: comment-word-budget, in a file no install contains,"
)

_SENTENCE_SPEC = _growth_ratchet.RatchetSpec(
    label="comment-sentence-length",
    noun="word(s) past a comment sentence's cap",
    why=(
        "a reader holds one idea per sentence; a long sentence packs several, and the "
        "word budget rewards packing"
    ),
    remedy=(
        "split the sentence your change touched: one idea per sentence, with an "
        "explicit subject. The cap is `sentence_cap_words` in "
        "comment-block-length-policy.json"
    ),
)

_UNSHIPPED_SENTENCE_SPEC = replace(
    _SENTENCE_SPEC,
    label="warning: comment-sentence-length, in a file no install contains,",
)

_FIELD_WORD_SPEC = _growth_ratchet.RatchetSpec(
    label="data-prose-length",
    noun="word(s) past a data file's prose cap",
    why=(
        "a prose field is a comment no code reads, and past a few sentences the reader "
        "who came to change one value reads its history first"
    ),
    remedy=(
        "cut the field your change touched to `data_prose_sentence_cap` sentences and "
        "`data_prose_word_cap` words, from comment-block-length-policy.json. Keep what "
        "someone needs to edit the data safely, and delete the rest: what restates the data, "
        "a key's name, the reader's code, history or a design argument"
    ),
)

_FIELD_SENTENCE_SPEC = replace(
    _FIELD_WORD_SPEC, noun="sentence(s) past a data file's prose cap"
)


def _judged(paths: list[str], *, staged: bool) -> list[str]:
    """The paths of a changed-file range that this check reads."""
    if staged:
        listed = subprocess.run(
            ["git", "ls-files", "--cached", "-z"],
            capture_output=True,
            check=True,
            text=True,
            encoding="utf-8",
        ).stdout.split("\0")
        in_index = frozenset(listed)
        return [
            p
            for p in paths
            if (p.endswith(_DATA_SUFFIX) and p in in_index)
            or _comment_scan.in_scope(
                p,
                exists=lambda path: str(path) in in_index,
                read_text=functools.partial(_control_text, staged=True),
            )
        ]
    return [
        p
        for p in paths
        if (p.endswith(_DATA_SUFFIX) and Path(p).is_file()) or _comment_scan.in_scope(p)
    ]


def _refuse_unjudged(paths: list[str], *, staged: bool) -> None:
    """Refuse a hand-typed path that this check does not judge, which it would otherwise pass in silence."""
    read = functools.partial(_control_text, staged=staged)
    unjudged = [
        p
        for p in paths
        if not (
            p.endswith(_DATA_SUFFIX)
            or _comment_scan.in_scope(p, exists=lambda _path: True, read_text=read)
        )
    ]
    if unjudged:
        raise SystemExit(
            f"this check does not judge {', '.join(unjudged)}: it reads "
            f"{', '.join(sorted(_comment_scan.SUFFIXES))}, {_DATA_SUFFIX}, and a "
            "suffix-less script whose `#!` line names python or a shell, and it drops test files"
        )


def _repo_relative(paths: list[str]) -> list[str]:
    """Each PATH relative to the working directory. lint-staged passes absolute paths."""
    root = Path.cwd().resolve()
    relative = []
    for path in paths:
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(root):
            raise SystemExit(f"{path} is outside {root}, so it names no tracked file")
        relative.append(str(resolved.relative_to(root)))
    return relative


_FLAGS = ("--from-diff", "--staged")


def main(argv: list[str] | None = None) -> None:
    """Refuse each named file that holds more over-cap prose than at the diff base.

    `--from-diff` says that the paths come from a changed-file range, so the check
    drops a path that it does not judge. `--staged` reads the files and the policy
    from the index. With no PATH, the check judges the files changed since the diff base.
    """
    args = list(argv or [])
    from_diff = "--from-diff" in args
    staged = "--staged" in args
    paths = [arg for arg in args if arg not in _FLAGS]
    if any(arg.startswith("-") for arg in paths):
        raise SystemExit(
            "usage: comment-block-length.py [--from-diff] [--staged] [PATH...]"
        )
    if from_diff and not paths:
        raise SystemExit("usage: --from-diff needs the PATH(s) the range named")
    if staged and not paths:
        raise SystemExit("usage: --staged needs the PATH(s) it reads from the index")
    if paths:
        paths = _repo_relative(paths)
    else:
        paths, _ = _growth_ratchet.changed_paths(
            _growth_ratchet.diff_base(), staged=False
        )
        from_diff = True
    if from_diff:
        paths = _judged(paths, staged=staged)
    else:
        _refuse_unjudged(paths, staged=staged)
    if not paths:
        return
    policy = json.loads(_control_text(_policy_path(), staged=staged))
    _growth_ratchet.run_growth_ratchets(
        paths, _ratchets(policy), staged=staged, growth_status=LENGTH_EXIT_STATUS
    )


if __name__ == "__main__":
    main(sys.argv[1:])
