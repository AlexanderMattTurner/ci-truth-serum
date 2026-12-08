"""Example tests for `trace_model`, the records that the trace-ci modules pass to each other."""

import dataclasses
from pathlib import Path

import pytest

from ci_truth_serum.trace_ci import trace_model


def test_a_finding_has_the_fields_of_the_json_output() -> None:
    """`trace-ci --format json` prints each finding as `asdict`, so the field
    names and their order are the output format."""
    finding = trace_model.TraceFinding("Makefile", 3, "ignored-error", "m")
    assert dataclasses.asdict(finding) == {
        "path": "Makefile",
        "line": 3,
        "kind": "ignored-error",
        "message": "m",
    }
    assert list(dataclasses.asdict(finding)) == ["path", "line", "kind", "message"]


def test_a_record_is_a_frozen_value() -> None:
    """Two calls with the same fields are one call, and nothing can change a
    record after a reader makes it."""
    step = trace_model.CiStep("c.yml", "j", "bash", "make", (1,), "", True)
    one = trace_model.MakeCall(step, Path("/r"), ("check",), 1)
    two = trace_model.MakeCall(step, Path("/r"), ("check",), 1)
    assert one == two
    assert len({one, two}) == 1
    with pytest.raises(dataclasses.FrozenInstanceError):
        one.line = 2  # type: ignore[misc]
