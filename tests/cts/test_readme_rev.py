"""The README's documented `rev:` pins must resolve for a consumer.

A release tags `v<package.json version>` (`tag-release.sh`), so a README rev resolves
when it names that version. A wrong rev fails at `pre-commit install-hooks`.
"""

import json
import re

import pytest

from tests._helpers import REPO_ROOT

_REV = re.compile(r"^\s*rev:\s*(?P<rev>\S+)", re.MULTILINE)


def _released_version() -> str:
    manifest = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    return manifest["version"]


@pytest.mark.drift_guard(
    "the README's yaml examples are prose a consumer copy-pastes — they cannot "
    "read package.json at render time, so the doc copy is pinned against the "
    "release SSOT here instead"
)
def test_readme_rev_pins_name_the_released_tag() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    revs = _REV.findall(readme)
    # Non-vacuity: the README genuinely documents rev-pinned consumer configs.
    assert len(revs) >= 2, "README no longer shows rev-pinned examples?"
    expected = f"v{_released_version()}"
    assert set(revs) == {expected}, (
        f"README documents rev(s) {sorted(set(revs))} but the released version "
        f"is {expected!r} — a consumer copy-pasting the config would pin a rev "
        "that does not resolve. Update the README pins together with the "
        "package.json bump."
    )
