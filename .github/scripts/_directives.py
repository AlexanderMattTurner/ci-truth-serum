"""The one definition of which comment lines a MACHINE reads rather than a person.

`comment-block-length.py` asks this module which lines to free from the prose cap.
An analyzer's directive opens with the tool's own name. The names come from the
tools that this repo declares in its manifests and root config files.
`_REPO_DIRECTIVES` holds the hatches that this pack's own checks read.
agent-glovebox's `_directives.py` is the source of this port.
"""

import functools
import json
import re
import sys
from pathlib import Path

import tomllib
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _repo_root import (
    find_repo_root,  # noqa: E402  # pylint: disable=wrong-import-position
)

# The additional spelling of an analyzer whose directive is not its own name.
_EXTRA_TOKENS = {
    "ruff": ("noqa", "fmt"),
    "coverage": ("pragma",),
    "mypy": ("type",),
    "pyright": ("type",),
}

# Analyzers that this tree runs and that no manifest above declares by name.
_UNDECLARED_TOKENS = frozenset(
    {"actionlint", "istanbul", "mypy", "nosec", "pylint", "shellcheck", "stryker"}
)

# Tables that name no analyzer.
_NOT_ANALYZERS = frozenset({"uv", "pytest", "poetry", "setuptools", "hatch"})

# Pack hatches outside the `allow-<name>:` and `<name>-ok` families.
_REPO_DIRECTIVES = frozenset(
    {
        "required-check",
        "not-required-check",
        "cron-alert",
        "pin-exempt",
        "push-ungated",
        "push-gated-by-decide",
        "not-a-drift-guard",
        "gate-deps",
        "sparse-checkout-needs",
        "requires-step",
        "cache-exempt",
        "mute-failure-guard",
    }
)

_SLUG_NAME_RE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+$")

# The two characters that end a hatch's name and open its reason.
HATCH_DELIMITERS = (":", "=")

# As in `// Stryker disable next-line all`.
_DIRECTIVE_VERBS = ("disable", "enable", "restore", "ignore", "skip", "expect")

_PACKAGING_SUFFIX_RE = re.compile(r"(?:-pre-?commit|-py|\.git)$")
_DOTFILE_CONFIG_RE = re.compile(
    r"\.(?P<tool>[a-z0-9]{3,}?)(?:rc.*|\.(?:json|ya?ml|toml))"
)
_FLAT_CONFIG_RE = re.compile(r"(?P<tool>[a-z0-9]{3,})\.config\.[a-z]+")


def marker_head(word: str) -> str:
    """WORD up to its first hatch delimiter, which is the hatch's NAME."""
    for delimiter in HATCH_DELIMITERS:
        word = word.split(delimiter, 1)[0]
    return word


def is_slug(name: str) -> bool:
    """Whether NAME has a repo-local hatch's shape: hyphenated words."""
    return _SLUG_NAME_RE.match(name) is not None


def _pyproject_tools(root: Path) -> set[str]:
    path = root / "pyproject.toml"
    if not path.is_file():
        return set()
    return set(tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {}))


def _precommit_tools(root: Path) -> set[str]:
    """The project name of each hook repo URL. A hook id names a task, not a tool."""
    path = root / ".pre-commit-config.yaml"
    if not path.is_file():
        return set()
    repos = yaml.safe_load(path.read_text(encoding="utf-8"))["repos"]
    urls = [str(repo["repo"]).rstrip("/") for repo in repos]
    return {
        _PACKAGING_SUFFIX_RE.sub("", url.rsplit("/", 1)[1])
        for url in urls
        if "/" in url
    }


def _package_json_tools(root: Path) -> set[str]:
    """The JS dependencies. A scoped package names its tool in the scope."""
    path = root / "package.json"
    if not path.is_file():
        return set()
    blob = json.loads(path.read_text(encoding="utf-8"))
    names = set(blob.get("devDependencies", {})) | set(blob.get("dependencies", {}))
    out = set()
    for name in names:
        if not name.startswith("@"):
            out.add(name)
            continue
        scope = name[1:].partition("/")[0]
        out.update({scope, scope.split("-")[0]})
    return out


def _config_file_tools(root: Path) -> set[str]:
    """The tool that each root config file names: `.shellcheckrc` names shellcheck."""
    out = set()
    for path in root.iterdir():
        for pattern in (_DOTFILE_CONFIG_RE, _FLAT_CONFIG_RE):
            match = pattern.fullmatch(path.name)
            if match:
                out.add(match.group("tool"))
    return out


@functools.lru_cache(maxsize=1)
def tokens() -> frozenset[str]:
    """Every literal word that opens a machine-read comment in this tree."""
    root = find_repo_root(Path(__file__).resolve().parent)
    names = (
        _pyproject_tools(root)
        | _precommit_tools(root)
        | _package_json_tools(root)
        | _config_file_tools(root)
    )
    words = {name for name in names if name.isalnum() and name not in _NOT_ANALYZERS}
    for tool, extra in _EXTRA_TOKENS.items():
        if tool in names:
            words.update(extra)
    # No token means no manifest was found, so the root is wrong.
    if not words:
        raise RuntimeError(f"derived no directive tokens from {root}: wrong root?")
    return frozenset(words) | _REPO_DIRECTIVES | _UNDECLARED_TOKENS


@functools.lru_cache(maxsize=1)
def _named_only_pattern() -> re.Pattern[str]:
    """The pattern for a line that a DECLARED tool's token or a repo directive opens.

    A token opens a directive only when a directive shape follows it: `:`, `=`,
    a hyphenated verb (`eslint-disable`), a `word=value` argument, or a bare verb.
    Thus `# coverage of this branch` stays prose.
    """
    known = tokens()
    named = "|".join(sorted(re.escape(word) for word in known))
    bare_words = {word for extra in _EXTRA_TOKENS.values() for word in extra} | {
        "nosec"
    }
    bare = "|".join(sorted(re.escape(word) for word in bare_words & known))
    verbs = "|".join(_DIRECTIVE_VERBS)
    hyphen = rf"-(?:{verbs})(?:-[A-Za-z0-9-]+)?"
    tail = rf"(?:\s*[:=]|{hyphen}|\s+(?:[A-Za-z0-9_-]+=|(?:{verbs})(?:\s|$)))"
    hyphenated = "|".join(sorted(re.escape(word) for word in known if "-" in word))
    arms = [f"(?:{named}){tail}", f"(?:{bare})$", rf"(?:{hyphenated})(?:\s|$)"]
    return re.compile(r"^(?:#+|//|/\*|\*)\s*(?:" + "|".join(arms) + ")", re.IGNORECASE)


def is_named_directive(line: str) -> bool:
    """Whether a declared tool's token, or a repo directive, opens LINE."""
    return bool(_named_only_pattern().match(line.strip()))
