#!/usr/bin/env python3
"""Demand a version on every install command that would otherwise take "latest".

An install with no version takes what the registry serves today. A runtime
installed as `apt-get install docker-sbx` once served v0.37.1 while the repo
pinned v0.35.0. The check flags an install with a package spec that has no
version, in four families:

- pip (`pip install`, `python -m pip install`, `uv pip install`): `pkg==1.2.3`;
- `pipx install` and `uv tool install`: `pkg==1.2.3` or `pkg@1.2.3`;
- `apt-get`, `apt` or `aptitude` `install`, with options before the verb:
  `pkg=1.2.3-1`;
- global Node (`npm install -g`, `pnpm add -g`, `yarn global add`): `pkg@1.2.3`.

The check reads the bash grammar. It skips a constraints file, a pipx `--spec`,
a path, a URL, a shell value, a printing command, and a local `npm install`. It parses a string
that runs as code (`bash -c`, `eval`, `ssh host`) as a script.

Opt out with ``# pin-exempt: <reason>`` on the command's lines or the line
above, for example for a distro package on a moving index. hadolint covers
Dockerfiles. A workflow path has each `run:` block scanned.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: I001  # pylint: disable=wrong-import-position
    command_arguments,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # pylint: disable=wrong-import-position
from _cts_linecheck import (  # pylint: disable=wrong-import-position
    MESSAGE_PREFIX,
    per_run_script,
    run_file_cli,
    run_message_checks,
)
from _cts_sources import source_lines  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # pylint: disable=wrong-import-position

OPT_OUT = "pin-exempt"

MESSAGE = (
    "install command names no version, so a later run installs different bytes "
    "than the ones you reviewed — pin it (`pkg==1.2.3` / `pkg=1.2.3-1` / "
    f"`pkg@1.2.3`), or annotate `# {OPT_OUT}: <reason>`"
)

# Each package spec is judged by the version syntax of its installer family.
PIP = "pip"  # `pkg==1.2.3`
TOOL = "tool"  # pipx / uv tool: `pkg==1.2.3` or `pkg@1.2.3`
APT = "apt"  # `pkg=1.2.3-1`
NODE = "node"  # `pkg@1.2.3` (global installs only)

# The command words that open an install, searched at any token position, so a
# wrapper in front needs no list.
_INSTALL_COMMANDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (PIP, ("pip", "install")),
    (PIP, ("uv", "pip", "install")),
    (TOOL, ("pipx", "install")),
    (TOOL, ("uv", "tool", "install")),
    (APT, ("apt-get", "install")),
    (APT, ("apt", "install")),
    (APT, ("aptitude", "install")),
    (NODE, ("npm", "install")),
    (NODE, ("npm", "i")),
    (NODE, ("npm", "add")),
    (NODE, ("pnpm", "add")),
    (NODE, ("pnpm", "install")),
    (NODE, ("yarn", "global", "add")),
)
_APT_PROGRAMS = frozenset(
    words[0] for family, words in _INSTALL_COMMANDS if family == APT
)
# `pip3`/`pip3.11` are the same installer; `python -m pip` reaches it the long way.
_PIP_ALIAS = re.compile(r"^pip[\d.]*$")
_PYTHON = re.compile(r"^python[\d.]*$")

# Flags that consume the next token, per family (`-o Foo=bar` is no spec).
_VALUE_FLAGS = {
    PIP: {
        "-r",
        "--requirement",
        "-c",
        "--constraint",
        "-t",
        "--target",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "-e",
        "--editable",
        "--python",
        "--prefix",
        "--root",
        "--upgrade-strategy",
        "--no-binary",
        "--only-binary",
        "--platform",
        "--python-version",
        "--implementation",
        "--abi",
        "--cache-dir",
        "--config-settings",
        "--report",
    },
    TOOL: {
        "--with-requirements",
        "--python",
        "-p",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "--pip-args",
    },
    APT: {"-o", "--option", "-t", "--target-release", "-c", "--config-file"},
    NODE: {"--prefix", "--registry", "--workspace"},
}

# Flags whose value pins the whole command, per family, as apt's `-c` pins
# nothing. `--with pkg` installs another package, so it is a spec.
_PINS_THE_COMMAND = {
    PIP: {"-c", "--constraint"},
    TOOL: {"-c", "--constraint", "--spec"},
    APT: frozenset(),
    NODE: frozenset(),
}

# A positional that is not a registry package name: a path, a URL or a VCS spec.
_NOT_A_REGISTRY_SPEC = re.compile(
    r"^[./~]"  # ./pkg, ../pkg, /tmp/x.whl, ~/pkg
    r"|^[a-z][a-z0-9+.-]*://"  # https://…, file://…
    r"|^(?:git|hg|bzr|svn)\+"  # git+https://…@rev
    r"|\.(?:whl|deb|tar\.gz|tgz|tar\.bz2|zip)$"
)

# A local `npm install` pins its range in package.json. This check and
# check_uncached_download share this one test.
_GLOBAL_FLAG = re.compile(r"^(?:-\w*g\w*|--global|--prefix)$")


def writes_outside_the_lockfile(tokens: list[str], index: int) -> bool:
    """True when the Node install at TOKENS[INDEX] lands outside the project
    tree: a flag after the verb, or `global` before it (`yarn global add`).
    """
    return "global" in tokens[:index] or any(
        _GLOBAL_FLAG.match(token) for token in tokens[index:]
    )


# The shells whose `-c` argument is a script, and the commands whose arguments are
# code. Such a string is parsed as its own script.
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash", "busybox"})
_CODE_COMMANDS = frozenset({"eval", "ssh"})

# The node types of a value decided at run time by the shell.
_DYNAMIC_TYPES = frozenset(
    {"expansion", "simple_expansion", "command_substitution", "arithmetic_expansion"}
)


def _is_dynamic(node) -> bool:
    """True when NODE's value depends on a shell expansion."""
    return next(iter_nodes(node, *_DYNAMIC_TYPES), None) is not None


def _apt_verb(tokens: list[str], start: int) -> int | None:
    """The index of the `install` verb when TOKENS[START] is an apt program and
    only options or expansions stand between the two (`apt-get -qq install`)."""
    if tokens[start] not in _APT_PROGRAMS:
        return None
    index = start + 1
    while index < len(tokens) and tokens[index] != "install":
        word = tokens[index]
        if not word.startswith(("-", "$")):
            return None
        index += 2 if word in _VALUE_FLAGS[APT] else 1
    return index if index < len(tokens) else None


def _find_install(tokens: list[str]) -> tuple[str, int] | None:
    """(family, index of the first argument) for the install invocation in TOKENS,
    or None. `python -m pip install` and `pip3`/`pip3.11` resolve to pip, and
    apt options may stand before apt's `install` verb."""
    for start, token in enumerate(tokens):
        if _PYTHON.match(token) and tokens[start + 1 : start + 4] == [
            "-m",
            "pip",
            "install",
        ]:
            return PIP, start + 4
        verb = _apt_verb(tokens, start)
        if verb is not None:
            return APT, verb + 1
        for family, words in _INSTALL_COMMANDS:
            end = start + len(words)
            candidate = tokens[start:end]
            if len(candidate) < len(words):
                continue
            head_matches = candidate[0] == words[0] or (
                words[0] == "pip" and bool(_PIP_ALIAS.match(candidate[0]))
            )
            if head_matches and candidate[1:] == list(words[1:]):
                return family, end
    return None


def _is_pinned(spec: str, family: str) -> bool:
    """True when SPEC names the version FAMILY's installer would otherwise pick."""
    if family in (PIP, TOOL) and "==" in spec:
        return True
    if family == APT:
        return "=" in spec
    if family in (TOOL, NODE):
        # `pkg@1.2.3`; the leading `@` of a scoped npm name (`@scope/pkg`) is not a
        # version separator, so look past it.
        return "@" in spec[1:]
    return False


def spec_scan(args: list, family: str) -> tuple[list[str], list[str]]:
    """(specs that name a version, specs that name none) among ARGS. A spec from
    the shell is in neither list, unless its text holds the pin. check_uncached_download
    reads the pinned list.
    """
    pinned: list[str] = []
    unpinned: list[str] = []
    skip_next = False
    for node in args:
        raw = unquote(node_text(node))
        if skip_next:
            skip_next = False
            continue
        if raw.startswith("-"):
            flag = raw.split("=", 1)[0]
            if flag in _PINS_THE_COMMAND[family]:
                return [], []
            skip_next = flag in _VALUE_FLAGS[family] and "=" not in raw
            continue
        if _NOT_A_REGISTRY_SPEC.search(raw):
            continue
        if _is_pinned(raw, family):
            pinned.append(raw)
        elif not _is_dynamic(node):
            unpinned.append(raw)
    return pinned, unpinned


def _executed_strings(tokens: list[str], args: list) -> list:
    """String arguments whose contents something RUNS, so they hold commands."""
    quoted = [node for node in args if node.type in ("string", "raw_string")]
    if not (quoted and tokens):
        return []
    if tokens[0] in _CODE_COMMANDS:
        return quoted[-1:] if tokens[0] == "ssh" else quoted
    for index, token in enumerate(tokens):
        if token.split("/")[-1] in _SHELLS and "-c" in tokens[index + 1 :]:
            return quoted[:1]
    return []


def _install_spans(root) -> list[tuple[int, int]]:
    """(first line, last line) of every unpinned install command under ROOT, both
    1-based, executed strings included."""
    spans: list[tuple[int, int]] = []
    for command in iter_nodes(root, "command"):
        args = command_arguments(command)
        tokens = [unquote(node_text(node)) for node in args]
        for node in _executed_strings(tokens, args):
            offset = node.start_point[0]
            spans += [
                (offset + first, offset + last)
                for first, last in _install_spans(parse(unquote(node_text(node))))
            ]
        if tokens and MESSAGE_PREFIX.match(tokens[0]):
            continue  # a command that only prints; its arguments are text
        found = _find_install(tokens)
        if not found:
            continue
        family, index = found
        rest = args[index:]
        if family == NODE and not writes_outside_the_lockfile(tokens, index):
            continue
        if spec_scan(rest, family)[1]:
            spans.append((command.start_point[0] + 1, command.end_point[0] + 1))
    return spans


def violations(text: str) -> list[int]:
    """1-based line numbers of install commands that name no version."""
    raw = source_lines(text)
    said = shell_comments(text)
    # One finding per line, with the WIDEST span that starts there.
    widest: dict[int, int] = {}
    for start, end in _install_spans(parse(text)):
        widest[start] = max(widest.get(start, end), end)
    hits = []
    for start, end in sorted(widest.items()):
        if annotated_near(raw, start, OPT_OUT, span_end=end, comments=said):
            continue
        hits.append(start)
    return hits


def main(argv: list[str]) -> int:
    return run_message_checks(
        argv,
        per_run_script(lambda text, _path: [(n, MESSAGE) for n in violations(text)]),
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
