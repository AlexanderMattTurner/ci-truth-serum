"""Find the package installs that run in a machine a job starts: an image, a guest, a container."""

import json
import re
import shlex
import sys
from pathlib import Path
from typing import NamedTuple

import yaml
from dockerfile_parse import DockerfileParser

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    iter_nodes,
    parse,
    program_name,
)
from _cts_step_reach import tokens  # noqa: E402,I001  # pylint: disable=wrong-import-position


# The verb that makes each package manager read its mirror, as a pattern.
_MACHINE_VERBS = {"apk": "add", "pacman": "-S[yuw]*|--sync"} | dict.fromkeys(
    ("apt-get", "apt", "aptitude", "dnf", "microdnf", "yum", "zypper"), "install"
)
_PREFIX_PROGRAMS = frozenset({"sudo", "env", "nice", "command", "exec"})
_SHELLS = frozenset({"sh", "bash", "ash", "dash"})
# The `docker build` options that take no value.
_BOOL_FLAGS = frozenset("--no-cache --pull --push --load -q --quiet --rm".split())
# A package file on disk. A path opens with `/`, since `pkg/release` names a
# release of the mirror, and a URL is a download.
_LOCAL_SPEC = re.compile(r"^(?!.*://)(?:\.{0,2}/|.*\.(?:deb|rpm|apk)$)")
# A shell option cluster that holds `-c`: `-c`, `-ec`, `-xc`.
_SHELL_C = re.compile(r"-[a-z]*c[a-z]*")


def machine_installs(script: str) -> list[tuple[str, bool]]:
    """Each package install that the shell SCRIPT runs, as its words and
    whether it reads local package files alone. The walk reads a `sh -c
    BODY` through BODY."""
    found = []
    for command in iter_nodes(parse(script), "command"):
        words = tokens(command)
        # A prefix program, its options and `NAME=value` words, or a
        # Dockerfile `RUN --mount=…` flag, only start the program after them.
        while words and (
            program_name(words[0]) in _PREFIX_PROGRAMS
            or words[0][:1] == "-"
            or re.match(r"\w+=", words[0])
        ):
            words = words[1:]
        program = program_name(words[0]) if words else ""
        found += [
            install
            for at, word in enumerate(words[1:-1], 1)
            if program in _SHELLS and _SHELL_C.fullmatch(word)
            for install in machine_installs(words[at + 1])
        ]
        verb = _MACHINE_VERBS.get(program)
        verbs = [w for w in words if verb and re.fullmatch(verb, w)]
        if verbs:
            specs = [w for w in words[words.index(verbs[0]) + 1 :] if w[:1] != "-"]
            local = bool(specs) and all(_LOCAL_SPEC.search(spec) for spec in specs)
            found.append((" ".join(words), local))
    return found


def _dockerfile_installs(path: Path) -> list[tuple[str, bool]]:
    """Each package install that the `RUN` instructions of the Dockerfile at
    PATH make. An exec form is a JSON list of words."""
    scripts, heredoc = [], None
    for instruction in DockerfileParser(fileobj=path.open("rb")).structure:
        value, content = instruction["value"], instruction["content"]
        # dockerfile-parse reads each line of a `RUN <<EOF` body as an
        # instruction of its own, so the body is rebuilt from those lines.
        if heredoc is not None:
            if content.strip() == heredoc:
                heredoc = None
            else:
                scripts[-1] += content
        elif instruction["instruction"] == "RUN":
            opener = re.match(r"(?:--\S+\s+)*<<-?['\"]?(?P<tag>\w+)", value)
            heredoc = opener["tag"] if opener else None
            scripts.append("" if opener else _shell_form(value))
    return [install for script in scripts for install in machine_installs(script)]


def _shell_form(value: str) -> str:
    """The script that the `RUN` VALUE runs. Docker reads a value that is not
    a JSON list as shell form, as in `RUN [ -f x ] && apk add y`."""
    try:
        words = json.loads(value)
    except json.JSONDecodeError:
        return value
    return shlex.join(words) if isinstance(words, list) else value


def _guest_installs(path: Path) -> list[tuple[str, bool]]:
    """Each package install that the `provision:` scripts of the Lima
    template at PATH make."""
    template = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = template.get("provision") if isinstance(template, dict) else None
    return [
        install
        for entry in entries or []
        if isinstance(entry, dict) and isinstance(entry.get("script"), str)
        for install in machine_installs(entry["script"])
    ]


class _Machine(NamedTuple):
    """An image, guest or container that a step starts, STORED from a cache."""

    machine: str
    installs: list[tuple[str, bool]]
    stored: bool = False
