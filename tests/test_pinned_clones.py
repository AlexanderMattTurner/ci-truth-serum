"""The clones of agent-review and of the resolver check out the pinned commit.

Both repositories' scripts run here beside write tokens, so the commit that runs
is the security control. `agent-review-dir.sh` reads the pin from the `uses:`
line of claude-review.yaml. `resolver-dir.sh` asks `resolver-ref.py`, which
reads the `uses:` line of auto-resolve-conflicts.yaml. A clone that names no ref
takes the remote's HEAD, which is code this repository never accepted.

Each test serves a local bare repository in place of github.com, through a git
`insteadOf` rule in the environment. The scripts have no knob for this, so the
tests run the same code that production runs.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests._helpers import REPO_ROOT

_SCRIPTS = REPO_ROOT / ".github" / "scripts"
_WORKFLOWS = REPO_ROOT / ".github" / "workflows"
_REVIEWER = "AlexanderMattTurner/agent-review"
_RESOLVER = "AlexanderMattTurner/agent-resolve-merge-conflicts"
_PROBE = "probe.txt"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, check=True, text=True
    ).stdout.strip()


def _bare_remote(tmp_path: Path, probe_dir: str) -> tuple[Path, str]:
    """A bare repository with two commits. Returns it and the OLDER sha.

    The probe file reads `PINNED` at the older commit and `HEAD` at the newer
    one, so a test can tell which commit the clone checked out.
    """
    work = tmp_path / "upstream"
    probe = work / probe_dir / _PROBE
    probe.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "t@t")
    _git(work, "config", "user.name", "t")
    probe.write_text("PINNED\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "pinned")
    pinned = _git(work, "rev-parse", "HEAD")
    probe.write_text("HEAD\n", encoding="utf-8")
    _git(work, "commit", "-qam", "head")
    bare = tmp_path / "upstream.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return bare, pinned


def _caller(root: Path, workflow: str, job: str, uses: str) -> None:
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / workflow).write_text(
        yaml.safe_dump({"jobs": {job: {"uses": uses}}}), encoding="utf-8"
    )


def _run(
    script: str, cwd: Path, tmp_path: Path, bare: Path, repository: str, **env: str
) -> subprocess.CompletedProcess:
    (tmp_path / "runner_temp").mkdir(exist_ok=True)
    out = tmp_path / "github_output"
    out.touch()
    environ = {
        **os.environ,
        "GITHUB_OUTPUT": str(out),
        "RUNNER_TEMP": str(tmp_path / "runner_temp"),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{bare}.insteadOf",
        "GIT_CONFIG_VALUE_0": f"https://github.com/{repository}.git",
        **env,
    }
    return subprocess.run(
        ["bash", str(_SCRIPTS / script)],
        cwd=cwd,
        env=environ,
        capture_output=True,
        text=True,
    )


def _emitted_dir(done: subprocess.CompletedProcess, tmp_path: Path) -> Path:
    assert done.returncode == 0, done.stderr
    line = (tmp_path / "github_output").read_text(encoding="utf-8").strip()
    assert line.startswith("dir="), line
    return Path(line.removeprefix("dir="))


def _resolver_consumer(tmp_path: Path, ref: str) -> Path:
    consumer = tmp_path / "consumer"
    _caller(
        consumer,
        "auto-resolve-conflicts.yaml",
        "resolve",
        f"{_RESOLVER}/.github/workflows/auto-resolve.yaml@{ref}",
    )
    scripts = consumer / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "resolver-ref.py").write_bytes(
        (_SCRIPTS / "resolver-ref.py").read_bytes()
    )
    return consumer


def test_agent_review_dir_checks_out_the_pin_and_never_the_remote_head(
    tmp_path: Path,
) -> None:
    bare, pinned = _bare_remote(tmp_path, ".")
    consumer = tmp_path / "consumer"
    _caller(
        consumer,
        "claude-review.yaml",
        "review",
        f"{_REVIEWER}/.github/workflows/review.yaml@{pinned}",
    )
    done = _run("agent-review-dir.sh", consumer, tmp_path, bare, _REVIEWER)
    served = _emitted_dir(done, tmp_path) / _PROBE
    assert served.read_text(encoding="utf-8") == "PINNED\n"


def test_resolver_dir_checks_out_the_pin_and_never_the_remote_head(
    tmp_path: Path,
) -> None:
    bare, pinned = _bare_remote(tmp_path, ".github/resolver")
    consumer = _resolver_consumer(tmp_path, pinned)
    done = _run(
        "resolver-dir.sh",
        consumer,
        tmp_path,
        bare,
        _RESOLVER,
        GITHUB_REPOSITORY="someone/consumer",
        RESOLVER_REPOSITORY=_RESOLVER,
        RESOLVER_PATHS=_PROBE,
    )
    served = _emitted_dir(done, tmp_path) / _PROBE
    assert served.read_text(encoding="utf-8") == "PINNED\n"


def test_resolver_dir_refuses_a_pin_that_lacks_a_declared_path(tmp_path: Path) -> None:
    bare, pinned = _bare_remote(tmp_path, ".github/resolver")
    consumer = _resolver_consumer(tmp_path, pinned)
    done = _run(
        "resolver-dir.sh",
        consumer,
        tmp_path,
        bare,
        _RESOLVER,
        GITHUB_REPOSITORY="someone/consumer",
        RESOLVER_REPOSITORY=_RESOLVER,
        RESOLVER_PATHS=f"{_PROBE} label-merge-conflicts.sh",
    )
    assert done.returncode != 0, done.stdout
    assert "carries no label-merge-conflicts.sh" in done.stderr
    assert (tmp_path / "github_output").read_text(encoding="utf-8") == ""


_UNUSABLE = pytest.mark.parametrize(
    "suffix", ["", "@", "@-upload-pack=evil"], ids=["no-ref", "empty-ref", "option-ref"]
)


@_UNUSABLE
def test_agent_review_dir_refuses_an_unusable_ref(tmp_path: Path, suffix: str) -> None:
    consumer = tmp_path / "consumer"
    _caller(
        consumer,
        "claude-review.yaml",
        "review",
        f"{_REVIEWER}/.github/workflows/review.yaml{suffix}",
    )
    done = _run("agent-review-dir.sh", consumer, tmp_path, tmp_path, _REVIEWER)
    assert done.returncode != 0, done.stdout
    assert "no usable @ref" in done.stderr
    assert not (tmp_path / "runner_temp" / "agent-review").exists()


@_UNUSABLE
def test_resolver_ref_refuses_an_unusable_ref(tmp_path: Path, suffix: str) -> None:
    _caller(
        tmp_path,
        "auto-resolve-conflicts.yaml",
        "resolve",
        f"{_RESOLVER}/.github/workflows/auto-resolve.yaml{suffix}",
    )
    done = subprocess.run(
        [sys.executable, str(_SCRIPTS / "resolver-ref.py"), str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0, done.stdout
    assert "no usable" in done.stderr


@pytest.mark.parametrize(
    ("workflow", "job"),
    [("claude-review.yaml", "review"), ("auto-resolve-conflicts.yaml", "resolve")],
)
def test_the_live_callers_pin_a_full_sha(workflow: str, job: str) -> None:
    """A branch or a tag can move under the pin; a 40-hex commit cannot."""
    document = yaml.safe_load((_WORKFLOWS / workflow).read_text(encoding="utf-8"))
    ref = document["jobs"][job]["uses"].partition("@")[2]
    assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), ref


def test_resolver_ref_reads_the_live_caller() -> None:
    document = yaml.safe_load(
        (_WORKFLOWS / "auto-resolve-conflicts.yaml").read_text(encoding="utf-8")
    )
    done = subprocess.run(
        [sys.executable, str(_SCRIPTS / "resolver-ref.py"), str(REPO_ROOT)],
        capture_output=True,
        check=True,
        text=True,
    )
    assert document["jobs"]["resolve"]["uses"].endswith("@" + done.stdout.strip())
