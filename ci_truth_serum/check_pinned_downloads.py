#!/usr/bin/env python3
"""Demand that every downloaded artifact is checksum/signature-verified.

Without a digest check, a tampered mirror swaps what you run. The check flags
a ``curl``/``wget`` that saves a file (an output flag, a redirect, or a bare
``wget <url>``) or pipes into a shell. It also flags ``bash <(curl …)`` and a
Dockerfile ``ADD <http(s)-url>``. Within a few lines, a ``sha*sum``/``md5sum``,
``cosign verify``, ``gpg --verify``, ``_sha256_verify`` or
``ADD --checksum=sha256:`` must verify it.

The scan reads the bash grammar, so a message string or a heredoc written to a
file is text. Opt out with ``# pin-exempt: <reason>`` on the command or the
line above it.

A ``pin-exempt`` file must still prove that it holds bytes before a later
``bash``, ``source`` or ``chmod +x`` runs it. ``curl -f`` passes an empty body,
and ``bash`` on an empty file exits 0. An earlier ``[[ -s FILE ]]`` closes the
check. Opt out with ``# empty-download-ok: <reason>``.
"""

import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    command_arguments,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_message_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "pin-exempt"
EMPTY_OPT_OUT = "empty-download-ok"

MESSAGE = (
    "downloaded artifact is not checksum/signature verified — add a "
    f"sha256sum/cosign/gpg check after it, or annotate `# {OPT_OUT}: <reason>`"
)


def _empty_download_message(target: str, exec_line: int) -> str:
    """The message for a `pin-exempt`'d download whose saved file TARGET runs,
    with no proof of content, at 1-based line EXEC_LINE."""
    return (
        f"`{target}` runs at line {exec_line} with no check that the download "
        f"wrote real bytes — an empty file runs as a silent success. Add "
        f"`[[ -s {target} ]] || exit 1` before it, or annotate "
        f"`# {EMPTY_OPT_OUT}: <reason>`"
    )


# The lines after a download that may hold its verification.
_WINDOW = 25

_WGET = "wget"
_DOWNLOADERS = frozenset({"curl", _WGET})

# A token with a `scheme://` is a URL, never a command name.
_URL_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://")

# An output flag. `o`/`O` counts only at the END of a short-flag cluster
# (`-qO-`, `-sSLo f`). The target is the next token, `=`-joined, or a glued `-`.
_OUTPUT_FLAG = re.compile(
    r"^(?:-[A-Za-z]*[oO]|--output|--remote-name(?:-all)?)(?P<glued>|=\S*|-)$"
)

_NULL_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "-"})

# The shells whose `-c` argument is a script. `eval` and `ssh` also run their
# arguments. Only a string that one of these runs is parsed as commands.
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash", "busybox"})
_EVAL = "eval"
_SSH = "ssh"

_SOURCE_NAMES = frozenset({"source", "."})
_CHMOD = "chmod"
# A symbolic chmod mode that GRANTS execute (`+x`, `go+rx`, `=rwx`). A numeric
# mode needs the current bits to tell, so it never counts.
_CHMOD_EXEC_MODE = re.compile(r"^[ugoa]*[+=][rwxXst]*[xX][rwxXst]*$")

# A remote source for a Dockerfile `ADD`.
_HTTP_URL = re.compile(r"https?://")
_ADD = "ADD"

# Verification commands, each matched as a COMMAND TOKEN.
_VERIFY_COMMANDS = frozenset(
    {
        "sha256sum",
        "sha512sum",
        "sha384sum",
        "sha1sum",
        "shasum",
        "md5sum",
        "_sha256_verify",
    }
)
_CHECKSUM_FLAG = "--checksum=sha256:"  # Docker `ADD --checksum=sha256:<digest> <url>`

# The redirection operators that write the fetched bytes into a file.
_WRITE_OPERATORS = frozenset({">", ">>"})

# Nodes that pass a redirection to the commands inside them.
_REDIRECT_WRAPPERS = frozenset({"compound_statement", "subshell", "list"})


def _tokens(command) -> list[str]:
    """A `command` node's argument tokens as literal text. A quoted message is ONE token."""
    return [unquote(node_text(node)) for node in command_arguments(command)]


def _names(tokens: list[str]) -> set[str]:
    """The basename of each token that is not a URL. A wrapper such as `sudo`
    leaves the real name at a later position."""
    return {
        token.rsplit("/", 1)[-1] for token in tokens if not _URL_SCHEME.search(token)
    }


def _output_target(tokens: list[str]) -> tuple[bool, str | None]:
    """(an output flag is present, the file it names) for a fetch's TOKENS. The
    target is None when the name comes from the URL (curl's `-O`)."""
    for index, token in enumerate(tokens):
        flag = _OUTPUT_FLAG.match(token)
        if not flag:
            continue
        glued = flag.group("glued")
        if glued == "-":
            return True, "-"  # `-O-` writes to stdout
        if glued.startswith("="):
            return True, glued[1:]
        following = tokens[index + 1 :]
        return True, following[0] if following else None
    return False, None


def _write_target(redirect) -> str | None:
    """The real file a `file_redirect` node sends stdout into, or None.
    `>&2` and `2>/dev/null` move diagnostics, so neither counts."""
    kinds = {child.type for child in redirect.children}
    if "file_descriptor" in kinds or not kinds & _WRITE_OPERATORS:
        return None
    return next(
        (
            unquote(node_text(child))
            for child in redirect.children
            if child.type in ARGUMENT_TYPES
            and unquote(node_text(child)) not in _NULL_TARGETS
        ),
        None,
    )


def _redirect_target(command) -> str | None:
    """The real file a redirection covering COMMAND writes its stdout into, or None.

    The search climbs the grouping nodes, so `{ curl …; } > f` counts. In
    `a && curl … > f`, bash gives `> f` to the LAST branch of the `list` alone.
    """
    node = command
    while node.parent is not None:
        parent = node.parent
        if parent.type == "redirected_statement":
            return next(
                (
                    target
                    for child in parent.children
                    if child.type == "file_redirect"
                    and (target := _write_target(child)) is not None
                ),
                None,
            )
        if parent.type not in _REDIRECT_WRAPPERS:
            return None
        if parent.type == "list" and node != parent.named_children[-1]:
            return None
        node = parent
    return None


def _stage_command(stage):
    """The command a `pipeline` child runs, or None for a `|` token."""
    if stage.type == "command":
        return stage
    if stage.type == "redirected_statement":
        return next((c for c in stage.children if c.type == "command"), None)
    return None


def _piped_into_shell(command) -> bool:
    """True when a later STAGE of COMMAND's `pipeline` is an interpreter."""
    stage = command
    while stage.parent is not None and stage.parent.type != "pipeline":
        stage = stage.parent
    pipeline = stage.parent
    if pipeline is None:
        return False
    downstream = [
        _stage_command(child)
        for child in pipeline.children
        if child.start_byte >= stage.end_byte
    ]
    return any(_names(_tokens(sink)) & _SHELLS for sink in downstream if sink)


def _names_a_downloader(tokens: list[str]) -> bool:
    return bool(_names(tokens) & _DOWNLOADERS)


def _executes_an_inline_fetch(command, tokens: list[str]) -> bool:
    """True when COMMAND is an interpreter running bytes fetched inline, as in
    ``bash <(curl …)``. The fetch must sit inside the interpreter's substitution."""
    names = _names(tokens)
    if not (names & _SHELLS or _EVAL in names):
        return False
    return any(
        _names_a_downloader(_tokens(fetch))
        for subst in iter_nodes(command, "command_substitution", "process_substitution")
        for fetch in iter_nodes(subst, "command")
    )


def _adds_from_url(tokens: list[str]) -> bool:
    """True for a Dockerfile `ADD <url> <dest>`."""
    return bool(
        tokens
        and tokens[0].upper() == _ADD
        and any(_HTTP_URL.search(token) for token in tokens[1:])
    )


def _is_download(command, tokens: list[str]) -> bool:
    """True when COMMAND fetches remote bytes that then get saved or executed.
    `wget -qO- url > tool` writes `tool`, so a redirect beats a stdout sink."""
    if _executes_an_inline_fetch(command, tokens) or _adds_from_url(tokens):
        return True
    if not _names_a_downloader(tokens):
        return False
    if _piped_into_shell(command) or _redirect_target(command) is not None:
        return True
    flagged, target = _output_target(tokens)
    if flagged:
        return target not in _NULL_TARGETS
    # wget writes to disk by default, and curl writes to stdout.
    return _WGET in _names(tokens)


def _saved_file(command, tokens: list[str]) -> str | None:
    """The literal name of the file COMMAND saved, or None when the name comes
    from the URL or no file was saved. An output flag wins over a redirect."""
    flagged, target = _output_target(tokens)
    if flagged:
        return target if target is not None and target not in _NULL_TARGETS else None
    return _redirect_target(command)


def _verifies(tokens: list[str]) -> bool:
    """True when TOKENS check fetched bytes against a digest or a signature."""
    names = _names(tokens)
    return bool(
        names & _VERIFY_COMMANDS
        or ("cosign" in names and "verify" in tokens)
        or ("gpg" in names and "--verify" in tokens)
        or any(token.startswith(_CHECKSUM_FLAG) for token in tokens)
    )


def _executed_strings(tokens: list[str], args: list) -> list:
    """The string arguments that a shell's `-c`, `eval` or `ssh` RUNS."""
    quoted = [node for node in args if node.type in ("string", "raw_string")]
    if not (quoted and tokens):
        return []
    head = tokens[0].rsplit("/", 1)[-1]
    if head in (_EVAL, _SSH):
        return quoted[-1:] if head == _SSH else quoted
    for index, token in enumerate(tokens):
        if token.rsplit("/", 1)[-1] in _SHELLS and "-c" in tokens[index + 1 :]:
            return quoted[:1]
    return []


def _executed_scripts(
    command, tokens: list[str], args: list
) -> list[tuple[object, str]]:
    """(node, script) for each executed string, and for a heredoc that a shell
    reads (`bash <<'EOF'`)."""
    scripts = [
        (node, unquote(node_text(node))) for node in _executed_strings(tokens, args)
    ]
    # Only the command's OWN redirections carry its heredoc.
    statement = command.parent
    if _names(tokens) & _SHELLS and statement is not None:
        scripts += [
            (node, node_text(node))
            for redirect in statement.children
            if redirect.type == "heredoc_redirect"
            for node in iter_nodes(redirect, "heredoc_body")
        ]
    return scripts


def _executes(command, target: str) -> bool:
    """True when COMMAND runs TARGET as code: a shell, `source`/`.`, or a `chmod`
    that grants execute. A shell must come BEFORE TARGET, so
    `cp t /usr/local/bin/bash` does not count."""
    tokens = _tokens(command)
    if not tokens:
        return False
    target_at = tokens.index(target) if target in tokens else len(tokens)
    if _names(tokens[:target_at]) & _SHELLS:
        return True
    name = tokens[0].rsplit("/", 1)[-1]
    if name in _SOURCE_NAMES:
        return True
    if name == _CHMOD:
        return any(_CHMOD_EXEC_MODE.match(token) for token in tokens[1:])
    return False


def _execution_of(root, after_byte: int, target: str) -> int | None:
    """1-based line where the FIRST reference to TARGET after AFTER_BYTE runs it,
    or None. Any other first reference, such as `[[ -s TARGET ]]`, closes the search."""
    found, line = _first_reference(root, after_byte, target)
    return line if found else None


def _first_reference(root, after_byte: int, target: str) -> tuple[bool, int | None]:
    """(found, line) for the first reference to TARGET in ROOT at or after
    AFTER_BYTE. `found` is False when ROOT never names TARGET, so an outer
    search goes on. LINE is set only when the reference runs TARGET.
    """
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "command":
            args = command_arguments(node)
            tokens = [unquote(node_text(child)) for child in args]
            for script_node, script in _executed_scripts(node, tokens, args):
                if script_node.start_byte < after_byte:
                    continue
                nested_found, nested_line = _first_reference(parse(script), 0, target)
                if nested_found:
                    offset = script_node.start_point[0]
                    line = offset + nested_line if nested_line is not None else None
                    return True, line
        if node.type in ARGUMENT_TYPES and node.start_byte >= after_byte:
            if unquote(node_text(node)) == target:
                command = node
                while command is not None and command.type != "command":
                    command = command.parent
                if command is not None and _executes(command, target):
                    return True, command.start_point[0] + 1
                return True, None
        stack.extend(reversed(node.children))
    return False, None


@dataclass(frozen=True)
class _Download:
    """One flagged fetch: its 1-based (first, last) line, the file it saved or
    None, and the 1-based line where that file first runs or None."""

    first_line: int
    last_line: int
    target: str | None
    exec_line: int | None


def _findings(root) -> tuple[list[_Download], set[int]]:
    """(every download under ROOT, lines carrying a verification), all 1-based.
    It recurses into each executed script."""
    downloads: list[_Download] = []
    verified: set[int] = set()
    for command in iter_nodes(root, "command"):
        args = command_arguments(command)
        tokens = [unquote(node_text(node)) for node in args]
        for node, script in _executed_scripts(command, tokens, args):
            offset = node.start_point[0]
            inner_downloads, inner_verified = _findings(parse(script))
            downloads += [
                _Download(
                    offset + d.first_line,
                    offset + d.last_line,
                    d.target,
                    offset + d.exec_line if d.exec_line is not None else None,
                )
                for d in inner_downloads
            ]
            verified |= {offset + line for line in inner_verified}
        if _verifies(tokens):
            verified.add(command.start_point[0] + 1)
        if _is_download(command, tokens):
            target = _saved_file(command, tokens)
            exec_line = (
                _execution_of(root, command.end_byte, target)
                if target is not None
                else None
            )
            downloads.append(
                _Download(
                    command.start_point[0] + 1,
                    command.end_point[0] + 1,
                    target,
                    exec_line,
                )
            )
    return downloads, verified


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, message) for every download this check flags: unverified,
    or pin-exempt and run with no proof that it saved real bytes."""
    raw = source_lines(text)
    said = shell_comments(text)
    downloads, verified = _findings(parse(text))
    # One finding per line, with the WIDEST span that starts there.
    widest: dict[int, _Download] = {}
    for download in downloads:
        current = widest.get(download.first_line)
        if current is None or download.last_line > current.last_line:
            widest[download.first_line] = download
    starts = sorted(widest)
    hits: list[tuple[int, str]] = []
    for index, start in enumerate(starts):
        download = widest[start]
        # The window stops before the next download, so one checksum covers one fetch.
        limit = start + _WINDOW
        if index + 1 < len(starts):
            limit = min(limit, starts[index + 1] - 1)
        if any(start <= line <= limit for line in verified):
            continue
        if not annotated_near(
            raw, start, OPT_OUT, span_end=download.last_line, comments=said
        ):
            hits.append((start, MESSAGE))
            continue
        if download.exec_line is not None and not annotated_near(
            raw, start, EMPTY_OPT_OUT, span_end=download.exec_line, comments=said
        ):
            hits.append(
                (start, _empty_download_message(download.target, download.exec_line))
            )
    return hits


def main(argv: list[str]) -> int:
    return run_message_checks(argv, lambda text, _path: violations(text))


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
