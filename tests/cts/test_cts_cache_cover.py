"""Example tests for `_cts_cache_cover`, which decides if a cache can name and hold a download.

The rules of the check are pinned end to end in `test_check_uncached_download.py`.
These tests pin how a key names a pin and how a path is read.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import load_hook

cover = load_hook("_cts_cache_cover.py", "cts_cache_cover")


@pytest.mark.parametrize(
    ("pin", "key", "names"),
    [
        ("TOOL_VERSION", "tool-${{ env.TOOL_VERSION }}", True),
        ("TOOL_VERSION", "tool-${{ matrix.TOOL_VERSION }}", True),
        # A bare word in a key is text, not a reference to the variable.
        ("TOOL_VERSION", "tool-TOOL_VERSION", False),
        ("2.7.0", "tool-2.7.0", True),
        ("2.7.0", "tool-v2.7.0-linux", True),
        ("2.7.0", "tool-2.7.0.1", False),
    ],
)
def test_pin_in_key(pin: str, key: str, names: bool) -> None:
    assert bool(cover._pin_in_key(pin).search(key)) is names


@pytest.mark.parametrize(
    ("path", "head", "fixed"),
    [
        ("~/.cache/pip", ["~", ".cache", "pip"], True),
        ("/home/runner/.npm", ["~", ".npm"], True),
        ("/tmp/$V/tool", ["", "tmp"], False),
        ("dist/*.whl", ["dist"], False),
    ],
)
def test_fixed_head(path: str, head: list[str], fixed: bool) -> None:
    assert cover._fixed_head(path) == (head, fixed)


@given(st.text(alphabet="ab/~.$*?[{", max_size=30))
def test_a_fixed_head_holds_no_unfixed_part(path: str) -> None:
    head, fixed = cover._fixed_head(path)
    assert not any(cover._UNFIXED_PART.search(part) for part in head)
    assert fixed is not any(
        cover._UNFIXED_PART.search(part) for part in path.split("/")
    )
