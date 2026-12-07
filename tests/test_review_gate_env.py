"""`review-gate-env.sh` hands every gate caller the same settings.

agent-review's gate scripts read their settings from the environment. Four
callers here run them, so this wrapper sets the settings once. The pull-request
leg in review-findings-gate.yaml passes the same settings as `with:` inputs, and
a test below checks that the two agree.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests._helpers import REPO_ROOT

_SCRIPT = REPO_ROOT / ".github" / "scripts" / "review-gate-env.sh"
_SETTINGS = (
    "SEVERITY_CONFIG",
    "UNREVIEWED_STATE",
    "REVIEW_SKIP_TYPES",
    "REVIEW_SKIP_BOT_AUTHORS",
)


def _settings() -> dict[str, str]:
    """The settings, as the command that the wrapper runs sees them."""
    program = "".join(f'printf "%s\\0" "${{{name}}}"; ' for name in _SETTINGS)
    env = {k: v for k, v in os.environ.items() if k not in _SETTINGS}
    out = subprocess.run(
        ["bash", str(_SCRIPT), "bash", "-uc", program],
        env=env,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return dict(zip(_SETTINGS, out.split("\0")[:-1], strict=True))


def test_the_command_gets_each_setting() -> None:
    settings = _settings()
    config = json.loads(Path(settings["SEVERITY_CONFIG"]).read_text(encoding="utf-8"))
    assert (
        Path(settings["SEVERITY_CONFIG"])
        == REPO_ROOT / "config" / "review-severities.json"
    )
    assert config["gate_context"] == "Review findings resolved"
    assert settings["UNREVIEWED_STATE"] == "failure"
    assert json.loads(settings["REVIEW_SKIP_TYPES"]) == ["chore", "style", "release"]
    assert settings["REVIEW_SKIP_BOT_AUTHORS"] == "true"


def test_the_command_s_exit_status_is_the_wrapper_s() -> None:
    done = subprocess.run(["bash", str(_SCRIPT), "bash", "-c", "exit 7"], check=False)
    assert done.returncode == 7


def test_no_command_is_a_usage_error() -> None:
    done = subprocess.run(
        ["bash", str(_SCRIPT)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 2
    assert "usage:" in done.stderr


@pytest.mark.drift_guard(
    "a reusable workflow's `with:` inputs cannot read a file, so the pull-request "
    "leg of the gate restates the settings that review-gate-env.sh exports"
)
def test_the_pull_request_leg_passes_the_same_settings() -> None:
    workflow = REPO_ROOT / ".github" / "workflows" / "review-findings-gate.yaml"
    inputs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["evaluate"][
        "with"
    ]
    settings = _settings()
    config = json.loads(Path(settings["SEVERITY_CONFIG"]).read_text(encoding="utf-8"))
    assert {
        "status-context": inputs["status-context"],
        "unreviewed-state": inputs["unreviewed-state"],
        "review-skip-types": json.loads(inputs["review-skip-types"]),
        "review-skip-bot-authors": str(inputs["review-skip-bot-authors"]).lower(),
    } == {
        "status-context": config["gate_context"],
        "unreviewed-state": settings["UNREVIEWED_STATE"],
        "review-skip-types": json.loads(settings["REVIEW_SKIP_TYPES"]),
        "review-skip-bot-authors": settings["REVIEW_SKIP_BOT_AUTHORS"],
    }
