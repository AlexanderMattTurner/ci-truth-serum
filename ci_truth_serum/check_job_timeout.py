#!/usr/bin/env python3
"""
Require an explicit `timeout-minutes` on every GitHub Actions job.

A job with no `timeout-minutes` gets the GitHub default of 360 minutes. One hung
step then holds a runner for six hours, and on a small pool other workflows wait.
The check rejects each `jobs.<id>` that omits `timeout-minutes`. A reusable-workflow
call (`uses:`) is exempt, because GitHub does not allow the key there. A job that
must run unbounded opts out with `# allow-no-timeout: <reason>` on its key line or
a body line. The reason is required.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import _job_blocks, workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import yaml_script_view  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ALLOW = "allow-no-timeout"

_MESSAGE = (
    "job '{name}' has no timeout-minutes — it inherits GitHub's 360-minute (6h) "
    "default, so a single wedged step pins a runner slot for six hours and "
    "starves a shared pool. Set timeout-minutes to an explicit ceiling above the "
    "job's real runtime, or add '# allow-no-timeout: <reason>' if it must run "
    "unbounded."
)


def _block_opted_out(block_text: str) -> bool:
    """True if a `# allow-no-timeout:` with a reason marks the job's source block.

    The marker sits in a YAML comment or a `run:` value. The match runs line by
    line, so a bare marker never takes its reason from the next line.
    """
    return any(annotated(line, ALLOW) for line in yaml_script_view(block_text))


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """Return (line, message) for every job missing timeout-minutes.

    A file that will not parse is itself a violation, with line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify "
                "timeout-minutes on jobs — fix the syntax (or run actionlint) and "
                "re-check.",
            )
        ]
    if not isinstance(doc, dict):
        return []
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []

    blocks = _job_blocks(text)
    violations: list[tuple[int | None, str]] = []
    for name, cfg in jobs.items():
        if not isinstance(cfg, dict):
            continue
        if "uses" in cfg:  # reusable-workflow call cannot carry timeout-minutes
            continue
        if "timeout-minutes" in cfg:
            continue
        block = blocks.get(str(name))
        if block and _block_opted_out(block[1]):
            continue
        line = block[0] if block else 1
        violations.append((line, _MESSAGE.format(name=name)))
    return violations


def main() -> int:
    return report_workflow_findings(
        workflow_files(WORKFLOWS_DIR),
        REPO_ROOT,
        check_file,
    )


if __name__ == "__main__":
    sys.exit(main())
