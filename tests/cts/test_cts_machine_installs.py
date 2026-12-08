"""Example tests for `_cts_machine_installs`, which finds the installs in a machine a job starts.

The rules of the check are pinned end to end in `test_check_uncached_download.py`.
These tests pin the shell reader that the image, guest and container cases share.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import load_hook

machines = load_hook("_cts_machine_installs.py", "cts_machine_installs")


@pytest.mark.parametrize(
    ("script", "installs"),
    [
        ("apt-get install -y curl", [("apt-get install -y curl", False)]),
        ("sudo apk add ./x.apk", [("apk add ./x.apk", True)]),
        ("sh -c 'dnf install -y git'", [("dnf install -y git", False)]),
        ("pacman -Syu --noconfirm git", [("pacman -Syu --noconfirm git", False)]),
        # The two probes: an install in a printed message and in a heredoc body.
        ('echo "apt-get install curl"', []),
        ("cat <<'EOF' > f\napt-get install curl\nEOF", []),
    ],
)
def test_machine_installs(script: str, installs: list[tuple[str, bool]]) -> None:
    assert machines.machine_installs(script) == installs


@given(
    st.lists(
        st.sampled_from(
            [
                "sudo",
                "apt-get",
                "apk",
                "add",
                "install",
                "-y",
                "curl",
                "./x.deb",
                ";",
                "&&",
                "echo",
                "sh",
                "-c",
                "'yum install git'",
                "\n",
            ]
        ),
        max_size=10,
    ).map(" ".join)
)
def test_each_install_names_a_package_manager(script: str) -> None:
    for words, _local in machines.machine_installs(script):
        assert words.split()[0] in machines._MACHINE_VERBS
