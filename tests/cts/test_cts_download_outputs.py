"""Example tests for `_cts_download_outputs`, which reads where a download writes its bytes.

The rules of the check are pinned end to end in `test_check_uncached_download.py`.
These tests pin the word-level helpers that read an install command.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import load_hook

outputs = load_hook("_cts_download_outputs.py", "cts_download_outputs")


@pytest.mark.parametrize(
    ("words", "store"),
    [
        (["pip", "install", "--cache-dir", "/c", "x"], "/c"),
        (["npm", "install", "--cache=/n", "x"], "/n"),
        # A store that a variable names is not fixed by the text.
        (["pip", "install", "--cache-dir=$DIR", "x"], ""),
        (["pip", "install", "x"], ""),
        (["pip", "install", "--cache-dir"], ""),
    ],
)
def test_store_flag(words: list[str], store: str) -> None:
    assert outputs._store_flag(words) == store


def test_a_store_under_home_is_at_each_home() -> None:
    assert outputs._at_each_home("~/.npm") == {
        "~/.npm",
        "/home/runner/.npm",
        "/root/.npm",
        "/github/home/.npm",
    }
    assert outputs._at_each_home("/var/cache/apt/archives") == {
        "/var/cache/apt/archives"
    }
    assert outputs._at_each_home("") == set()


@pytest.mark.parametrize(
    ("words", "index", "installer"),
    [
        (["uv", "pip", "install", "ruff"], 3, "uv"),
        (["yarn", "global", "add", "x"], 3, "yarn"),
        (["pip3", "install", "ruff"], 2, "pip"),
        (["sudo", "apt-get", "-y", "install", "curl"], 4, "apt-get"),
    ],
)
def test_installer(words: list[str], index: int, installer: str) -> None:
    assert outputs._installer(words, index) == installer


@given(
    st.lists(
        st.sampled_from(
            ["pip", "install", "--cache-dir", "--cache=/n", "--cache-dir=$D", "/c", "x"]
        ),
        max_size=6,
    )
)
def test_a_store_flag_names_a_value_the_words_hold(words: list[str]) -> None:
    store = outputs._store_flag(words)
    assert store == "" or any(word.endswith(store) for word in words)
