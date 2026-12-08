"""Example tests for `_cts_download_pins`, which finds the pins that fix the bytes of a download.

The rules of the check are pinned end to end in `test_check_uncached_download.py`.
These tests pin the two text predicates that the other helpers build on.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import load_hook

pins = load_hook("_cts_download_pins.py", "cts_download_pins")

DIGEST = "160c6253e2922e9e0a6a9771c5c4c40a4b3c6090b34a3cdd5e80c96cc2e4218b"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://e.com/releases/download/v2.7.0/tool", {"2.7.0"}),
        ("ruff==0.14.0", {"0.14.0"}),
        (f"echo {DIGEST}  tool.tgz", {DIGEST}),
        # A version inside a longer dotted word is not one.
        ("lib.1.2.so", set()),
        ("tool-latest", set()),
    ],
)
def test_literals_are_the_versions_and_digests_of_the_text(
    text: str, expected: set[str]
) -> None:
    assert pins._literals(text) == expected


@pytest.mark.parametrize(
    ("name", "value", "is_pin"),
    [
        ("TOOL_VERSION", None, True),
        ("ruff_sha", None, True),
        ("REL", "v1.2.3", True),
        ("ARCH", None, False),
        ("ARCH", "amd64", False),
    ],
)
def test_a_pin_name_says_so_or_holds_a_fixed_value(
    name: str, value: str | None, is_pin: bool
) -> None:
    assert pins._is_pin_name(name, value) is is_pin


@given(st.text(alphabet="v0123456789.abcdef-=/ @", max_size=80))
def test_each_literal_is_written_in_the_text(text: str) -> None:
    for literal in pins._literals(text):
        assert literal in text
