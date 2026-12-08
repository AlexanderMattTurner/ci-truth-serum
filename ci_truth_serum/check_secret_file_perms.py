#!/usr/bin/env python3
"""Flag a secret file created world-readable and only ``chmod``'d private AFTERWARD.

Between the create (usually 0644) and the ``chmod``, another user can read the
secret. Create it private: ``(umask 077; …)`` or ``install -m 600``. The check
flags a create when:

- it writes a path that ``_SECRET_RE`` matches, through ``>``, ``>>``,
  ``touch``, ``tee`` or ``install``;
- no ``umask 0?77`` at file scope or in its own statement guards it;
- a ``chmod 0?[46]00`` on that path follows within ``_LOOKAHEAD`` statements.

Opt out with ``# secret-perms-ok: <reason>`` on the create's lines.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "secret-perms-ok"

MESSAGE = (
    "creates a secret file world-readable and only chmods it private "
    "afterward — a co-tenant can read it in the window between; create it "
    "private from the start (`(umask 077; …)`, `install -m 600 …`, or an "
    f"O_EXCL 0600 open), or annotate `# {OPT_OUT}: <reason>`"
)

# Substrings on purpose: `.credentials.json` matches `cred`.
_SECRET_RE = re.compile(
    r"token|secret|cred|key|passwd|password|npmrc|auth|pem|refresh|cookie|id_rsa",
    re.IGNORECASE,
)

# An owner-only mode (`600`, `0400`) — as a chmod argument or an `install -m` value.
_PRIVATE_MODE_RE = re.compile(r"^0?[46]00$")
# A umask that clears every group/other bit, so files land 0600.
_PRIVATE_UMASK_RE = re.compile(r"^0*77$")

_LOOKAHEAD = 3  # statements after the create's own to search for its chmod

# Commands that create a file at a path given as a positional argument.
_CREATORS = frozenset({"touch", "tee"})
# Prefixes that run the following word as the command.
_WRAPPERS = frozenset({"sudo", "doas", "command", "env", "exec", "nice", "time"})
# Flags that consume the following token as their value, so it is not a path.
_VALUE_FLAGS = frozenset({"-m", "--mode", "-o", "--owner", "-g", "--group", "-t"})

# Redirect operators that OPEN a file. `>&` (`2>&1`) opens nothing.
_WRITE_OPERATORS = frozenset({">", ">>", "&>", "&>>"})


def _words(command) -> list[str]:
    """COMMAND's name followed by its argument words, wrapper prefixes and
    environment assignments stripped, so the first entry is the program run."""
    words = command_words(command)
    while words and (words[0].rsplit("/", 1)[-1] in _WRAPPERS or "=" in words[0]):
        words = words[1:]
    return words


def _positionals(words: list[str]) -> list[str]:
    """WORDS with flags — and the values of the flags that take one — removed."""
    out: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
            continue
        if word.startswith("-"):
            skip = word in _VALUE_FLAGS
            continue
        out.append(word)
    return out


def _mode_flag(words: list[str]) -> str | None:
    """The value of an ``-m``/``--mode`` flag, however it is spelled."""
    for index, word in enumerate(words):
        if word in ("-m", "--mode") and index + 1 < len(words):
            return words[index + 1]
        for prefix in ("-m", "--mode="):
            if word.startswith(prefix) and len(word) > len(prefix):
                return word[len(prefix) :]
    return None


def _redirect_target(redirect) -> str | None:
    """The path REDIRECT opens for writing, or None when it opens no file — a
    ``<`` reads, and a ``>&`` points one descriptor at another."""
    children = redirect.children
    index = next(
        (i for i, child in enumerate(children) if child.type in _WRITE_OPERATORS),
        None,
    )
    if index is None or index + 1 >= len(children):
        return None
    return unquote(node_text(children[index + 1]))


def _install_targets(words: list[str]) -> list[str]:
    """Path args of an ``install`` that is NOT ``-d`` or a private ``-m``."""
    mode = _mode_flag(words)
    directory = any(
        word.startswith("--directory") or (re.match(r"^-[a-zA-Z]*d", word))
        for word in words
        if word.startswith("-")
    )
    if directory or (mode is not None and _PRIVATE_MODE_RE.match(mode)):
        return []
    return _positionals(words)[1:]


def _creates(root) -> list[tuple[object, list[str]]]:
    """(node, secret-named paths it creates) for every create in ROOT. A
    redirect is walked alone, as it can belong to a group (``{ …; } > f``)."""
    found: list[tuple[object, list[str]]] = []
    for redirect in iter_nodes(root, "file_redirect"):
        target = _redirect_target(redirect)
        if target is not None and _SECRET_RE.search(target):
            found.append((redirect, [target]))
    for command in iter_nodes(root, "command"):
        words = _words(command)
        head = words[0].rsplit("/", 1)[-1] if words else ""
        if head in _CREATORS:
            raw = _positionals(words)[1:]
        elif head == "install":
            raw = _install_targets(words)
        else:
            continue
        targets = [unquote(t) for t in raw if _SECRET_RE.search(t)]
        if targets:
            found.append((command, targets))
    return found


def _chmod_targets(command) -> list[str]:
    """Paths a private ``chmod 0?[46]00`` on COMMAND tightens (empty if it is not
    one)."""
    words = _words(command)
    if not words or words[0].rsplit("/", 1)[-1] != "chmod":
        return []
    positionals = _positionals(words)[1:]
    if not positionals or not _PRIVATE_MODE_RE.match(positionals[0]):
        return []
    return [unquote(target) for target in positionals[1:]]


def _is_private_umask(command) -> bool:
    """True when COMMAND is a ``umask 0?77`` that makes later creates private."""
    words = _words(command)
    return (
        len(words) == 2
        and words[0].rsplit("/", 1)[-1] == "umask"
        and bool(_PRIVATE_UMASK_RE.match(words[1]))
    )


def _statement(node):
    """The top-level statement NODE belongs to."""
    while node.parent is not None and node.parent.type != "program":
        node = node.parent
    return node


def _guarded(create, umasks: list) -> bool:
    """True when an earlier ``umask 0?77`` covers CREATE, at file scope or in
    CREATE's own statement."""
    statement = _statement(create).id
    return any(
        umask.start_byte < create.start_byte
        and (umask.parent.type == "program" or _statement(umask).id == statement)
        for umask in umasks
    )


def _window(create, statements: list) -> list:
    """CREATE's own statement and the next ``_LOOKAHEAD``, where a chmod
    tightens THIS create."""
    statement = _statement(create).id
    index = next((i for i, node in enumerate(statements) if node.id == statement), None)
    return [] if index is None else statements[index : index + 1 + _LOOKAHEAD]


def violations(text: str) -> list[int]:
    """1-based line numbers in TEXT of unguarded secret creates that are tightened
    by a nearby later chmod, without a ``# secret-perms-ok:`` opt-out."""
    lines = source_lines(text)
    said = shell_comments(text)
    root = parse(text)
    statements = [child for child in root.children if child.type != "comment"]
    umasks = [c for c in iter_nodes(root, "command") if _is_private_umask(c)]

    hits = set()
    for create, targets in _creates(root):
        if _guarded(create, umasks):
            continue
        tightened = {
            target
            for statement in _window(create, statements)
            for later in iter_nodes(statement, "command")
            if later.start_byte > create.start_byte
            for target in _chmod_targets(later)
        }
        if not tightened & set(targets):
            continue
        start = create.start_point[0] + 1
        # The span covers the whole statement, as a redirect can end it later.
        end = _statement(create).end_point[0] + 1
        if not annotated_near(lines, start, OPT_OUT, span_end=end, comments=said):
            hits.add(start)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Run the detector over ARGV, refusing by name a file it cannot read."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
