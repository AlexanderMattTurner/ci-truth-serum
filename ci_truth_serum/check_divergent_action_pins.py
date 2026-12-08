#!/usr/bin/env python3
"""Keep a SHA-pinned GitHub Action pinned to ONE SHA repo-wide.

A per-reference audit, such as zizmor's `unpinned-uses`, checks that each
reference has a SHA. This check finds two references to the SAME action with
DIFFERENT SHAs. Then a version bump missed a call site, and at least one
`# vX.Y` comment names the wrong release. A `./`-relative action and a tag or
branch ref are skipped.

The check reads `uses:` from a composed YAML tree, so a `uses:` line inside a
`run: |` block is data and a quoted value still counts.

Opt out with a same-line `# divergent-pin-ok: <reason>`. The reason is required.
Each occurrence still takes part in the comparison. So an unannotated stale pin
beside an annotated one is still reported, and only annotating every occurrence
silences a deliberate split.
"""

import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import yaml_comment_view  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import compose  # noqa: E402,I001  # pylint: disable=wrong-import-position
from check_pin_comment_truth import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ACTIONS_DIR,
    REPO_ROOT,
    Violation,
    WORKFLOWS_DIR,
)

OPT_OUT = "divergent-pin-ok"

# A `uses:` value that names a SHA-pinned Action: `owner/repo[/path]@<40-hex>`.
# A `./`-relative action and a tag or branch ref fail this match, which skips them.
_SHA_PIN = re.compile(r"^(?P<ref>[\w.-]+/[\w./-]+)@(?P<sha>[0-9a-f]{40})$")


def _iter_uses_nodes(node):
    """Yield every scalar VALUE node bound to a `uses:` key under the composed NODE."""
    if isinstance(node, yaml.MappingNode):
        for key_node, value_node in node.value:
            if (
                isinstance(key_node, yaml.ScalarNode)
                and key_node.value == "uses"
                and isinstance(value_node, yaml.ScalarNode)
            ):
                yield value_node
            else:
                yield from _iter_uses_nodes(value_node)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            yield from _iter_uses_nodes(child)


class ActionPin(NamedTuple):
    """One SHA-pinned `uses:` reference: where it sits, what it names, and
    whether it opted out of this check."""

    line: int
    action: str
    sha: str
    opted_out: bool


class ActionPinRecord(NamedTuple):
    """An `ActionPin` with its source file attached."""

    path: str
    line: int
    action: str
    sha: str
    opted_out: bool


def pin_records(text: str) -> list[ActionPin]:
    """(1-based line, action, sha, opted_out) for every SHA-pinned `uses:`
    reference composed from TEXT."""
    # Read each line's real comment, so a `#` inside a quoted scalar suppresses nothing.
    raw = yaml_comment_view(text)
    records: list[ActionPin] = []
    for value_node in _iter_uses_nodes(compose(text)):
        m = _SHA_PIN.match(value_node.value)
        if not m:
            continue
        lineno = value_node.start_mark.line + 1
        line = raw[lineno - 1] if 0 < lineno <= len(raw) else ""
        records.append(
            ActionPin(lineno, m.group("ref"), m.group("sha"), annotated(line, OPT_OUT))
        )
    return records


def check_files(texts: list[tuple[str, str]]) -> list[Violation]:
    """(path, line, message) for every divergent pin across the (path, content) TEXTS.

    A file that is not valid YAML is a violation at line 1, and the other files
    are still compared."""
    all_records: list[ActionPinRecord] = []
    parse_errors: list[Violation] = []
    for path, text in texts:
        try:
            records = pin_records(text)
        except yaml.YAMLError as err:
            first_line = str(err).partition("\n")[0]
            parse_errors.append(
                Violation(
                    path,
                    1,
                    f"could not parse as YAML ({first_line}); cannot check for "
                    "divergent action pins — fix the syntax (or run actionlint) "
                    "and re-check.",
                )
            )
            continue
        all_records += [
            ActionPinRecord(path, line, action, sha, opted)
            for line, action, sha, opted in records
        ]

    shas_by_action: dict[str, set[str]] = defaultdict(set)
    sites_by_action_sha: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(
        list
    )
    for path, line, action, sha, _opted in all_records:
        shas_by_action[action].add(sha)
        sites_by_action_sha[(action, sha)].append((path, line))

    found: list[Violation] = []
    for path, line, action, sha, opted in all_records:
        if opted:
            continue
        shas = shas_by_action[action]
        if len(shas) > 1:
            elsewhere = sorted(
                f"{other_path}:{other_line} ({other_sha})"
                for other_sha in shas - {sha}
                for other_path, other_line in sites_by_action_sha[(action, other_sha)]
            )
            found.append(
                Violation(
                    path,
                    line,
                    f"divergent pin: `{action}` is pinned to `{sha}` here, and "
                    f"differently at {elsewhere} — converge every call site on "
                    f"one SHA (or annotate `# {OPT_OUT}: <reason>` on every "
                    "occurrence if the split is deliberate).",
                )
            )
    return parse_errors + found


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    texts = [
        (str(path.relative_to(REPO_ROOT)), path.read_text(encoding="utf-8"))
        for path in workflow_files()
    ]
    violations = check_files(texts)
    for path, line, message in violations:
        print(f"::error file={path},line={line}::{message}")
    if violations:
        print(f"\nERROR: {len(violations)} divergent action pin(s) found.")
        print(
            "Pin each action to ONE SHA repo-wide, and update every call site "
            "together — a divergent pin means a bump missed one of them."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
