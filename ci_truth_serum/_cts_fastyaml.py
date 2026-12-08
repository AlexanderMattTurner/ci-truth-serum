"""The one YAML loader every check in this pack parses through.

`yaml.safe_load` uses PyYAML's pure-Python parser. The libyaml-backed
`CSafeLoader` in the same install is about 12x faster, and each check parses
the whole workflow tree again.

The helpers take the same input and return the same objects as `yaml.safe_load`,
`yaml.compose` and `yaml.scan`. A wheel built without libyaml falls back to the
pure-Python loader. Both loaders accept the same safe subset and raise the same
errors.

The name is not `_yaml`, because each check puts this directory on `sys.path`
and `_yaml` is PyYAML's own libyaml binding.
"""

from collections.abc import Iterator
from typing import Any, TextIO

import yaml

# `CSafeLoader` exists only on a wheel built against libyaml.
SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

# ruff's S506 cannot resolve `SafeLoader`, so the loads below carry `noqa`. The
# name holds only one of the two safe loaders, which construct no arbitrary object.


def safe_load(stream: str | bytes | TextIO) -> Any:
    """Parse one YAML document, as `yaml.safe_load` does."""
    return yaml.load(stream, Loader=SafeLoader)  # noqa: S506


def _marked_loader(stream: str | bytes | TextIO) -> type:
    """The loader whose marks index STREAM as the caller holds it.

    After a leading byte-order mark, a libyaml `mark.index` is one character
    early, so the Python scanner reads that text. That scanner refuses a tab
    after a plain scalar, so such a file is reported as unparseable.
    """
    if isinstance(stream, str) and stream.startswith("\ufeff"):
        return yaml.SafeLoader
    return SafeLoader


def compose(stream: str | bytes | TextIO) -> Any:
    """Parse one YAML document into its NODE tree, as `yaml.compose` does.

    The nodes carry `start_mark.line`, `.column` and `.index`, which is what a
    check that reports `<path>:<line>:` off the source reads.
    """
    return yaml.compose(stream, Loader=_marked_loader(stream))  # noqa: S506


def scan(stream: str | bytes | TextIO) -> Iterator[yaml.Token]:
    """Tokenize one YAML document, as `yaml.scan` does.

    `strip_yaml_comments` reads the scalar tokens' `start_mark.index` and
    `end_mark.index` to find the spans where a `#` cannot open a comment.
    """
    return yaml.scan(stream, Loader=_marked_loader(stream))  # noqa: S506
