"""Example tests for `_cts_concurrency`, which reads events and concurrency groups."""

import pytest
import yaml

from tests._helpers import load_hook

concurrency = load_hook("_cts_concurrency.py", "cts_concurrency")


# ── concurrency_line / job_concurrency_line ──────────────────────────────
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The line of the TOP-LEVEL key, past earlier lines.
        ("name: x\non: push\nconcurrency:\n  group: x\n", 3),
        ("concurrency:\n  group: x\n", 1),
        ("name: x\nconcurrency :\n  group: x\n", 2),
        # A quoted key is the same key.
        ('name: x\n"concurrency":\n  group: x\n', 2),
        ("name: x\n'concurrency' :\n  group: x\n", 2),
        # A key quoted on one side only is not a key.
        ('name: x\n"concurrency:\n  group: x\n', 1),
        # An INDENTED key is job-level.
        ("name: x\njobs:\n  a:\n    concurrency:\n      group: x\n", 1),
        # No key falls back to line 1.
        ("name: x\njobs: {}\n", 1),
    ],
)
def test_concurrency_line(text: str, expected: int) -> None:
    assert concurrency.concurrency_line(text) == expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        # The 3rd line of a block that starts at line 10: 10 + 2.
        ((10, "  job:\n    needs: a\n    concurrency:\n      group: x\n"), 12),
        ((4, "  job:\n    concurrency:\n      group: x\n"), 5),
        # No key and no block both fall back.
        ((10, "  job:\n    runs-on: ubuntu-latest\n"), 99),
        (None, 99),
    ],
)
def test_job_concurrency_line(block, expected: int) -> None:
    assert concurrency.job_concurrency_line(block, 99) == expected


# ── group_is_per_ref: the key must sit inside a ${{ }} expression span ────
@pytest.mark.parametrize(
    "group,per_ref",
    [
        ("ci-${{ github.ref }}", True),
        ("${{ github.workflow }}-${{ github.head_ref || github.run_id }}", True),
        ("pr-${{ github.event.number }}", True),
        # A literal mention outside an expression is one static string for every ref.
        ("github.ref-shared", False),
        ("docs about ${{ github.workflow }} and github.head_ref", False),
        ("static-lock", False),
    ],
)
def test_group_is_per_ref_requires_expression_span(group: str, per_ref: bool) -> None:
    assert concurrency.group_is_per_ref(group) is per_ref


# ── group_is_per_ref: the key must also HOLD a value on every declared event ──
# `github.head_ref` is empty off a pull request. `github.ref` is the default branch
# on an event with no ref of its own, so this group is static there.
HOUSE_GROUP = "${{ github.workflow }}-${{ github.head_ref || github.ref }}"


@pytest.mark.parametrize(
    "group,events,per_ref",
    [
        (HOUSE_GROUP, ["pull_request"], True),
        (HOUSE_GROUP, ["pull_request", "push"], True),
        # These events carry no ref of their own.
        (HOUSE_GROUP, ["pull_request", "workflow_run"], False),
        (HOUSE_GROUP, ["schedule"], False),
        (HOUSE_GROUP, ["issue_comment"], False),
        # pull_request_target runs in the BASE repo, so every open PR onto main has
        # the github.ref refs/heads/main.
        ("x-${{ github.ref }}", ["pull_request_target"], False),
        ("x-${{ github.ref_name }}", ["pull_request_target"], False),
        # github.head_ref and the PR number stay per-PR there.
        (HOUSE_GROUP, ["pull_request_target"], True),
        ("x-${{ github.event.pull_request.number }}", ["pull_request_target"], True),
        # The table does not model github.ref on a review event, so the code declines.
        ("x-${{ github.ref }}", ["pull_request_review"], True),
        # Nor on a deployment, which names a branch, a tag, or nothing for a raw SHA.
        ("x-${{ github.ref }}", ["deployment"], True),
        # head_ref with no fallback is empty on every non-PR event.
        ("x-${{ github.head_ref }}", ["pull_request"], True),
        ("x-${{ github.head_ref }}", ["pull_request", "push"], False),
        # Of these two events, only the review sets a PR number.
        ("x-${{ github.event.pull_request.number }}", ["pull_request_review"], True),
        ("x-${{ github.event.pull_request.number }}", ["schedule"], False),
        # github.run_id is fresh on every run.
        ("x-${{ github.run_id }}", ["workflow_run", "schedule"], True),
        (
            "x-${{ github.event.pull_request.number || github.run_id }}",
            ["schedule"],
            True,
        ),
        # A literal fallback makes the group static.
        ("x-${{ github.head_ref || 'main' }}", ["pull_request", "push"], False),
        # An operand that the code cannot classify may be per-ref.
        (
            "x-${{ github.event.workflow_run.head_branch || github.ref }}",
            ["workflow_run"],
            True,
        ),
        # Only a plain `||` chain is judged.
        (
            "x-${{ github.event_name == 'push' && github.ref || github.head_ref }}",
            ["workflow_run"],
            True,
        ),
        # An event outside the table is not judged.
        (HOUSE_GROUP, ["workflow_call"], True),
        # With no events, only the key's presence counts.
        (HOUSE_GROUP, [], True),
        ("static-lock", ["pull_request"], False),
    ],
)
def test_group_is_per_ref_reads_the_key_under_each_event(
    group: str, events: list[str], per_ref: bool
) -> None:
    assert concurrency.group_is_per_ref(group, events) is per_ref


def test_group_collapse_event_names_the_event() -> None:
    """The lint message names the event that makes the group static."""
    assert concurrency.group_collapse_event(
        HOUSE_GROUP, ["pull_request", "workflow_run"]
    ) == ("workflow_run")
    assert (
        concurrency.group_collapse_event(HOUSE_GROUP, ["pull_request", "push"]) is None
    )


@pytest.mark.parametrize(
    "group,events,expected",
    [
        ("static-lock", ["push"], "is static (no github.ref / github.head_ref key)"),
        (HOUSE_GROUP, ["schedule"], "collapses to one static string on a 'schedule'"),
    ],
)
def test_static_group_reason_distinguishes_the_two_failures(
    group: str, events: list[str], expected: str
) -> None:
    assert expected in concurrency.static_group_reason(group, events)


@pytest.mark.parametrize(
    "on_block,expected",
    [
        ("on: push\n", {"push"}),
        ("on: [push, schedule]\n", {"push", "schedule"}),
        (
            "on:\n  pull_request:\n  workflow_dispatch:\n",
            {"pull_request", "workflow_dispatch"},
        ),
        # YAML 1.1 reads a bare `on:` as the boolean True, so read either key.
        ("'on':\n  push:\n", {"push"}),
        ("name: x\n", set()),
    ],
)
def test_declared_events(on_block: str, expected: set) -> None:
    assert concurrency.declared_events(yaml.safe_load(on_block)) == expected
