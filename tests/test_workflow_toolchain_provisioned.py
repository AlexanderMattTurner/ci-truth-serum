"""Every workflow job that reaches `uv` must also install `uv`, before the step that
reaches it.

The wiring suites drive each wrapper against a STUBBED `uv`, so they cannot see a missing
install. This test reads the real workflow tree and follows each `run:` body into the
scripts it invokes.
"""

import re

import pytest
import yaml

from tests._helpers import REPO_ROOT, load_hook

bash_ast = load_hook("_cts_bash_ast.py", "toolchain_provisioned_bash_ast")

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SCRIPTS = REPO_ROOT / ".github" / "scripts"
TOOL = "uv"
SETUP_ACTION = "./.github/actions/setup-base-env"
# The repo's own pinned uv installer, and the upstream action, which `setup-base-env` uses
# behind `setup-python`.
LOCAL_UV_ACTION = "./.github/actions/setup-uv"
SETUP_UV_ACTION = "astral-sh/setup-uv"
# A script path inside a run: body or another script. A false match only reads one file too
# many, which is harmless.
SCRIPT_REF = re.compile(r"\.github/scripts/[\w./-]+")


def _runs_tool(text: str) -> bool:
    """True when TEXT executes TOOL as a command word.

    The bash grammar tells an invocation from a `uv` in a message or a comment."""
    try:
        root = bash_ast.parse(text)
    except (bash_ast.UnparseableShellError, bash_ast.PathologicalInputError):
        # `${{ }}` templating may not be valid bash. The text match over-reports, which is
        # the safe direction.
        return re.search(rf"(?<![-\w]){re.escape(TOOL)}\s", text) is not None
    return any(
        bash_ast.command_name(node) == TOOL
        for node in bash_ast.iter_nodes(root, "command")
    )


def _scripts_reaching_tool() -> set[str]:
    """Repo-relative paths under `.github/scripts` that reach TOOL, transitively."""
    bodies = {
        str(path.relative_to(REPO_ROOT)): path.read_text(encoding="utf-8")
        for path in SCRIPTS.rglob("*")
        if path.is_file() and path.suffix in {".sh", ".bash", ""}
    }
    reaching = {rel for rel, body in bodies.items() if _runs_tool(body)}
    while True:
        grown = {
            rel
            for rel, body in bodies.items()
            if rel not in reaching and reaching & set(SCRIPT_REF.findall(body))
        }
        if not grown:
            return reaching
        reaching |= grown


def _provisions_tool(job: dict, before: int) -> bool:
    """True when JOB installs TOOL before step index BEFORE, through the shared action or
    setup-uv directly."""
    for index, step in enumerate(job.get("steps") or []):
        if index >= before:
            return False
        if not isinstance(step, dict):
            continue
        uses = str(step.get("uses", ""))
        if uses == LOCAL_UV_ACTION or uses.startswith(SETUP_UV_ACTION):
            return True
        if uses == SETUP_ACTION:
            # An absent input is `false`, the action's default. Any other value counts,
            # because this test cannot evaluate a `${{ }}` expression.
            if str((step.get("with") or {}).get("setup-python", "false")) != "false":
                return True
    return False


def _first_reaching_step(job: dict, scripts: set[str]) -> int | None:
    """The index of JOB's first step that reaches TOOL, or None when none does."""
    for index, step in enumerate(job.get("steps") or []):
        if not isinstance(step, dict) or not step.get("run"):
            continue
        body = str(step["run"])
        if _runs_tool(body) or scripts & set(SCRIPT_REF.findall(body)):
            return index
    return None


def _jobs_reaching_tool() -> list[tuple[str, str, int]]:
    """Every `(workflow file, job id, first reaching step index)`."""
    scripts = _scripts_reaching_tool()
    reaching = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            continue
        for job_id, job in (doc.get("jobs") or {}).items():
            index = _first_reaching_step(job, scripts)
            if index is not None:
                reaching.append((path.name, job_id, index))
    return reaching


def test_some_job_reaches_the_tool() -> None:
    """Non-vacuity: some job must match."""
    assert _jobs_reaching_tool(), (
        f"no workflow job reaches `{TOOL}` — the reachability walk found nothing, "
        "so the provisioning assertion cannot fail"
    )


def test_a_wrapper_script_is_reached_through_its_caller() -> None:
    """Non-vacuity: the walk really follows a `run:` body into a script."""
    assert ".github/scripts/startup-failure-scan.sh" in _scripts_reaching_tool()


def test_an_install_below_the_use_does_not_count() -> None:
    """Non-vacuity for the ordering rule: without the index, this job would pass."""
    job = {
        "steps": [
            {"run": "bash .github/scripts/startup-failure-scan.sh"},
            {"uses": LOCAL_UV_ACTION},
        ]
    }
    assert _first_reaching_step(job, _scripts_reaching_tool()) == 0
    assert not _provisions_tool(job, before=0)
    assert _provisions_tool(job, before=2)


@pytest.mark.parametrize(
    ("workflow", "job_id", "reaching_step"),
    _jobs_reaching_tool(),
    ids=lambda part: str(part),
)
def test_a_job_that_reaches_the_tool_provisions_it_first(
    workflow: str, job_id: str, reaching_step: int
) -> None:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert _provisions_tool(doc["jobs"][job_id], before=reaching_step), (
        f"{workflow} job {job_id!r} runs `{TOOL}` at step {reaching_step} but no "
        f"earlier step installs it — the step dies with `{TOOL}: command not "
        f"found`. Add a step that uses {LOCAL_UV_ACTION}, the repo's pinned "
        "installer, above it."
    )
