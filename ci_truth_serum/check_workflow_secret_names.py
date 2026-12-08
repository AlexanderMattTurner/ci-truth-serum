#!/usr/bin/env python3
"""Round-trip the secret and var names that workflows reference against a
checked-in allowlist.

On GitHub, `secrets.WRONG_NAME` is not an error. The expression is empty, and
the API call or release token that it fed fails quietly.

Each `secrets.<NAME>` or `vars.<NAME>` inside an expression under
`.github/workflows/` or `.github/actions/` must be in
`.github/workflow-secrets.txt`. Each listed name must still be referenced. The
file holds one name per line, sorted, and `#` starts a comment. A name in a
`#` comment is not a reference. `GITHUB_TOKEN` is always allowed and never
listed. On a mismatch, the check prints the corrected file content. It ignores
the passed file list.
"""

import re
import sys
from collections.abc import Iterator
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import strip_yaml_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
ALLOWLIST = Path(".github") / "workflow-secrets.txt"

# GitHub provisions this secret itself, so it is implicitly allowed.
IMPLICIT = frozenset({"GITHUB_TOKEN"})

# GitHub evaluates a context only inside an expression: a `${{ … }}` span, or an
# `if:` value, which is an expression without the wrapper. Everywhere else
# `vars.json` is text, such as `scrubbed-env-vars.json` in a `paths:` filter.
_EXPRESSION = re.compile(r"\$\{\{(?P<body>.*?)\}\}", re.DOTALL)
# An expression's string literal is single-quoted, with `''` as the escape.
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
# A `secrets.NAME` or `vars.NAME` context reference. The lookbehind rejects a
# longer path (`inputs.vars.X`).
_REF = re.compile(r"(?<![\w.])(?:secrets|vars)\.(?P<name>[A-Za-z_][A-Za-z0-9_]*)")


def _if_conditions(node: object) -> Iterator[str]:
    """Every string value under an `if` key anywhere in a loaded workflow."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "if" and isinstance(value, str):
                yield value
            else:
                yield from _if_conditions(value)
    elif isinstance(node, list):
        for item in node:
            yield from _if_conditions(item)


def referenced_names(text: str) -> set[str]:
    """Every secret/var name TEXT's expressions reference, minus the implicit set.
    A name in a comment is not a reference.
    """
    expressions = [
        m.group("body") for m in _EXPRESSION.finditer(strip_yaml_comments(text))
    ]
    try:
        document = yaml.safe_load(text)
    # GitHub refuses a workflow YAML cannot parse, so its bare `if:` values never
    # run; its `${{ … }}` spans are still read above.
    except yaml.YAMLError:
        document = None
    expressions += _if_conditions(document)
    return {
        m.group("name")
        for expression in expressions
        for m in _REF.finditer(_STRING_LITERAL.sub("''", expression))
    } - IMPLICIT


def parse_allowlist(text: str) -> set[str]:
    """Names listed in an allowlist file."""
    names: set[str] = set()
    for raw in text.splitlines():
        entry = raw.split("#", 1)[0].strip()
        if entry:
            names.add(entry)
    return names


def corrected_content(referenced: set[str]) -> str:
    """The exact allowlist file content matching REFERENCED."""
    header = (
        "# Secret/var names referenced by .github/workflows and .github/actions.\n"
        "# Kept in sync by check-workflow-secret-names; GITHUB_TOKEN is implicit.\n"
    )
    return header + "".join(f"{name}\n" for name in sorted(referenced))


def check_repo(referenced: set[str], allowlist_text: str | None) -> list[str]:
    """Every round-trip violation, as printable messages. ALLOWLIST_TEXT is the
    allowlist file's content, or None when the file does not exist."""
    if allowlist_text is None:
        if not referenced:
            return []
        return [
            f"::error file={ALLOWLIST}::workflows reference secrets/vars but "
            f"{ALLOWLIST} does not exist. Create it with exactly this content:\n"
            f"{corrected_content(referenced)}"
        ]

    listed = parse_allowlist(allowlist_text)
    unlisted = sorted(referenced - listed)
    stale = sorted(listed - referenced)
    if not unlisted and not stale:
        return []
    detail = "; ".join(
        part
        for part in (
            f"referenced but not listed (typo or unreviewed addition): {unlisted}"
            if unlisted
            else "",
            f"listed but no longer referenced (stale): {stale}" if stale else "",
        )
        if part
    )
    return [
        f"::error file={ALLOWLIST}::secret/var allowlist is out of sync with the "
        f"workflows — {detail}. Replace the file content with:\n"
        f"{corrected_content(referenced)}"
    ]


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    referenced: set[str] = set()
    for path in workflow_files():
        referenced |= referenced_names(path.read_text(encoding="utf-8"))
    allowlist_path = REPO_ROOT / ALLOWLIST
    allowlist_text = (
        allowlist_path.read_text(encoding="utf-8") if allowlist_path.exists() else None
    )
    violations = check_repo(referenced, allowlist_text)
    for message in violations:
        print(message)
    if violations:
        print(f"\nERROR: {len(violations)} secret-name violation(s) found.")
        print(
            "A misspelled secret evaluates to empty and the workflow silently "
            "degrades; the allowlist makes every name a reviewed choice."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
