"""The one YAML loader every check in this pack uses.

The libyaml `CSafeLoader` is about 12x faster than `yaml.safe_load`. Without
libyaml, the helpers fall back to the pure-Python loader, which gives the same
results, except that it refuses a tab after a plain scalar. The name is not
`_yaml`: that is PyYAML's own libyaml binding.
"""

from collections.abc import Iterator
from typing import Any, TextIO

import yaml

SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

# ruff's S506 cannot see that `SafeLoader` is safe.


def safe_load(stream: str | bytes | TextIO) -> Any:
    """Parse one YAML document, as `yaml.safe_load` does."""
    return yaml.load(stream, Loader=SafeLoader)  # noqa: S506


def _marked_loader(stream: str | bytes | TextIO) -> type:
    """Use the Python loader after a byte-order mark: libyaml marks are one early."""
    if isinstance(stream, str) and stream.startswith("\ufeff"):
        return yaml.SafeLoader
    return SafeLoader


def compose(stream: str | bytes | TextIO) -> Any:
    """Parse one YAML document into nodes that carry source marks."""
    return yaml.compose(stream, Loader=_marked_loader(stream))  # noqa: S506


def scan(stream: str | bytes | TextIO) -> Iterator[yaml.Token]:
    """Tokenize one YAML document, as `yaml.scan` does."""
    return yaml.scan(stream, Loader=_marked_loader(stream))  # noqa: S506
