"""Example tests for `_cts_python_fetch`, which reads the downloads of a Python file.

The rules of the check are pinned end to end in `test_check_uncached_download.py`.
These tests pin the import reader and the `bash -c` argument binder.
"""

import ast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import load_hook

python_fetch = load_hook("_cts_python_fetch.py", "cts_python_fetch")


def test_aliases_map_each_bound_name_to_what_it_means() -> None:
    nodes = ast.parse(
        "import os.path\nimport hashlib as h\nfrom urllib import request as r\n"
    ).body
    assert python_fetch._aliases(nodes) == {
        "os": "os",
        "h": "hashlib",
        "r": "urllib.request",
    }


@pytest.mark.parametrize(
    ("script", "positionals", "bound"),
    [
        ('curl -o "$1" "$2"', ["bash", "out", "url"], "curl -o out url"),
        ('tool "$@"', ["bash", "a", "b"], "tool a b"),
        ("shift; echo $1", ["bash", "a", "b"], "shift; echo b"),
        # A positional that the call does not pass is the empty string.
        ("echo $3", ["bash", "a"], 'echo ""'),
        # A named variable is not a positional.
        ("echo $HOME", ["bash", "a"], "echo $HOME"),
    ],
)
def test_bound_script(script: str, positionals: list[str], bound: str) -> None:
    assert python_fetch._bound_script(script, positionals) == bound


@given(st.text(alphabet="abc ;|&\n'\"-=", max_size=60))
def test_a_script_with_no_expansion_binds_to_itself(script: str) -> None:
    assert python_fetch._bound_script(script, ["bash", "x"]) == script
