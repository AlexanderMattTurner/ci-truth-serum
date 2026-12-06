"""The per-check settings a consumer writes once, in `.ci-truth-serum.toml`.

A tier aggregate runs many checks under one hook id, so the hook's own `args:`,
`files:` and `exclude:` cannot say which check they belong to. This file is the one
place for per-check settings, and every aggregate reads it, whichever one runs the
check:

    [checks.check-flag-arity]
    args = ["--wrapper=retry_cmd"]

    [checks.check-relative-imports]
    exclude = ["vendor/", "*.generated.ts"]

Each table under ``checks`` names one aggregated check, by its hook id or its module
name. It takes one or more of these keys:

  * ``args`` — the tokens the check receives before its file arguments, one token
    per item, in the order written. ``--check-arg`` flags follow them.
  * ``files`` — the paths the check reports on. With no ``files``, it reports on
    every path.
  * ``exclude`` — the paths the check does not report on.

``files`` and ``exclude`` take gitignore-style patterns, relative to the repository
root. They decide which FINDINGS a check may report, not which files it reads, so a
check that compares files still sees all of them. A workflow check finds its own
input, and its findings are scoped the same way.

The file is read from the directory the hook runs in, which pre-commit sets to the
repository root. A missing file means no settings. Anything else that does not match
this shape is an error: a misspelled check name or key would otherwise configure
nothing, and the run would look configured.
"""

import re
import sys
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import pathspec

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

CONFIG_FILE = ".ci-truth-serum.toml"
_KEYS = ("args", "files", "exclude")


class ConfigFileError(ValueError):
    """`.ci-truth-serum.toml` does not have the shape this module reads."""


class CheckConfig(NamedTuple):
    """What `.ci-truth-serum.toml` says about one check."""

    args: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @property
    def scoped(self) -> bool:
        """True when ``files`` or ``exclude`` narrows what the check reports."""
        return bool(self.files or self.exclude)

    def in_scope(self, path: str) -> bool:
        """True when the check may report a finding at PATH (repo-relative)."""
        if self.files and not _spec(self.files).match_file(path):
            return False
        return not (self.exclude and _spec(self.exclude).match_file(path))


@lru_cache(maxsize=None)
def _spec(patterns: tuple[str, ...]) -> pathspec.GitIgnoreSpec:
    return pathspec.GitIgnoreSpec.from_lines(patterns)


def _values(path: Path, name: str, key: str, value: object) -> tuple[str, ...]:
    """VALUE as a non-empty tuple of strings, or a ConfigFileError naming KEY."""
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) for item in value)
    ):
        raise ConfigFileError(
            f"{path}: [checks.{name}] `{key}` must be a non-empty list of strings"
        )
    if key != "args":
        try:
            _spec(tuple(value))
        except (ValueError, re.error) as exc:
            raise ConfigFileError(
                f"{path}: [checks.{name}] `{key}` holds a bad pattern: {exc}"
            ) from None
    return tuple(value)


def check_configs(
    modules: Iterable[str], root: Path | None = None
) -> dict[str, CheckConfig]:
    """What `.ci-truth-serum.toml` under ROOT says about each check, keyed by module.

    MODULES is every check the file may name. Raises ConfigFileError for a file that
    does not parse, a key this module does not read, or a check outside MODULES.
    """
    path = (Path.cwd() if root is None else root) / CONFIG_FILE
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFileError(f"{path}: {exc}") from None
    extra_keys = set(data) - {"checks"}
    if extra_keys:
        raise ConfigFileError(
            f"{path}: unknown top-level key(s): {', '.join(sorted(extra_keys))}"
        )
    tables = data.get("checks", {})
    if not isinstance(tables, dict):
        raise ConfigFileError(f"{path}: `checks` must be a table of check tables")
    known = set(modules)
    configs: dict[str, CheckConfig] = {}
    for name, table in tables.items():
        module = name.replace("-", "_")
        if module not in known:
            raise ConfigFileError(
                f"{path}: [checks.{name}] names no check a tier aggregate runs; "
                "a standalone hook takes its settings in its own hook entry"
            )
        if module in configs:
            raise ConfigFileError(
                f"{path}: [checks.{name}] configures {module} a second time"
            )
        if not isinstance(table, dict) or not table or set(table) - set(_KEYS):
            raise ConfigFileError(
                f"{path}: [checks.{name}] takes one or more of these keys: "
                f"{', '.join(f'`{key}`' for key in _KEYS)}"
            )
        configs[module] = CheckConfig(
            **{key: _values(path, name, key, value) for key, value in table.items()}
        )
    return configs
