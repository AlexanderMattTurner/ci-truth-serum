#!/usr/bin/env bash
# Weekly sensor: name this repo's workflows whose runs failed before any job
# started.
#
# Takes one argument, the `owner/name` of the repo to scan. Writes the report
# to the run summary, then exits with the scan's status, so a finding turns
# the run red.
#
# The report is written before the exit. Under `set -e`, a non-zero scan would
# otherwise end the script with the finding still in a variable.
set -euo pipefail

repo="${1:?usage: startup-failure-scan.sh <owner/name>}"

# `uv run` uses pyproject.toml's [project.scripts], the entry point that the
# README tells consumers to install.
report=""
rc=0
report="$(uv run --frozen startup-failure-scan --repo "$repo" --format markdown)" || rc=$?

printf '%s\n' "$report" >>"${GITHUB_STEP_SUMMARY:-/dev/stdout}"
printf '%s\n' "$report"
exit "$rc"
