"""Resolve the distribution version from ``package.json``, the release SSOT.

The release pipeline bumps only ``package.json``, so ``pyproject.toml`` declares
the version ``dynamic`` and reads it from here.

A sibling ``package.json`` wins, so a build in a virtualenv with an older install
reads the tree's version. With no sibling manifest, the installed metadata wins.
"""

import json
from importlib.metadata import version as _metadata_version
from pathlib import Path

_DIST = "ci-truth-serum"


def _manifest_version() -> str | None:
    """The ``version`` from the repo-root ``package.json``, or None if absent.

    Under ``site-packages``, the parent's parent holds unrelated distributions.
    The ``name`` check keeps their ``package.json`` out.
    """
    manifest = Path(__file__).resolve().parent.parent / "package.json"
    if not manifest.is_file():
        return None
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data.get("name") != _DIST:
        return None
    return data["version"]


def resolve_version() -> str:
    """The package version: the release SSOT when readable, else installed metadata."""
    return _manifest_version() or _metadata_version(_DIST)


__version__ = resolve_version()
