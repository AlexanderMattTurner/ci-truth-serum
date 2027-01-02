"""Every shell-content lint scans through a SHARED traversal.

A lint that iterates ``text.splitlines()`` sees one physical line at a time, so a
construct wrapped across lines slips past it. Each lint must use the bash grammar
(``_cts_bash_ast``) or the continuation joiner (``_cts_linecheck.logical_lines``).

``run_tier.TIERS`` supplies the lints, so a new one is covered with no edit here.
"""

import re

from tests._helpers import HOOKS_DIR, load_hook

rt = load_hook("run_tier.py", "rt_for_traversal_contract")

_SHELL_KINDS = frozenset({rt.SHELL, rt.SHELL_OR_DOCKERFILE, rt.SHELL_OR_WORKFLOW_YAML})


def _shell_lints() -> list[str]:
    return sorted(
        {
            module
            for members in rt.TIERS.values()
            for module, kind in members
            if kind in _SHELL_KINDS
        }
    )


def test_shell_lint_enumeration_is_nonvacuous() -> None:
    """Non-vacuity: an empty selection would make every test below pass."""
    lints = _shell_lints()
    assert len(lints) >= 5
    assert "check_exit_suppression" in lints and "check_pipefail_grep_pipe" in lints


def test_every_shell_lint_uses_a_shared_traversal() -> None:
    offenders = []
    for module in _shell_lints():
        src = (HOOKS_DIR / f"{module}.py").read_text(encoding="utf-8")
        uses_ast = "from _cts_bash_ast import" in src
        uses_joiner = bool(re.search(r"\blogical_lines\b", src))
        if not (uses_ast or uses_joiner):
            offenders.append(module)
    assert offenders == [], f"shell lints with no shared traversal: {offenders}"


def test_no_shell_lint_scans_physical_lines_directly() -> None:
    """An index into ``text.splitlines()`` for a neighbour lookup is fine. Only a scan
    driven by ``enumerate`` is banned."""
    banned = re.compile(r"enumerate\(\s*(?:text|physical)\.splitlines\(\)")
    offenders = [
        module
        for module in _shell_lints()
        if banned.search((HOOKS_DIR / f"{module}.py").read_text(encoding="utf-8"))
    ]
    assert offenders == [], f"shell lints scanning physical lines: {offenders}"
    # Non-vacuity: the regex still matches the idiom.
    assert banned.search("for lineno, raw in enumerate(text.splitlines(), 1):")


def test_the_one_joiner_lives_in_linecheck_and_nowhere_else() -> None:
    assert "def logical_lines(" in (HOOKS_DIR / "_cts_linecheck.py").read_text(
        encoding="utf-8"
    )
    copies = [
        path.name
        for path in HOOKS_DIR.glob("*.py")
        if path.name != "_cts_linecheck.py"
        and re.search(r"def _?logical_lines\(", path.read_text(encoding="utf-8"))
    ]
    assert copies == [], f"private logical-line joiner copies: {copies}"
