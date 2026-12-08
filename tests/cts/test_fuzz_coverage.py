"""SSOT obligation gate: every hook that parses untrusted input MUST be exercised
by at least one property/fuzz suite.

This is the same discipline as agent-input-sanitizer's fuzz-coverage gate, ported
to Python: line coverage can be 100% while a passthrough bug ships (a parser runs
the line without violating any *asserted* invariant), so a percentage cannot catch
"this parser has no crash-resistance test". Requiring a named fuzz target per
input-parsing hook can.

Non-vacuity (CLAUDE.md): the gate enumerates the required modules as an explicit
set and asserts (a) the set is non-empty, (b) it exactly matches the live set of
hooks that read external input (so a NEW input-parsing hook fails this test until
fuzzed), and (c) at least one real ``@given``-driven suite exists. A negative
"module X is referenced" assertion is paired with the positive "fuzz suites were
discovered" marker so it can never pass because discovery silently found nothing.
"""

import importlib
import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(
    subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
)
HOOKS_DIR = REPO_ROOT / "ci_truth_serum"
FUZZ_DIR = REPO_ROOT / "tests" / "cts"
# Every module of the package by stem, the `trace_ci/` subpackage included. Its
# `__init__` and `__main__` hold an import and no code, so they are not hooks.
_PATHS = [
    p
    for p in sorted(HOOKS_DIR.rglob("*.py"))
    if p.parent == HOOKS_DIR or not p.stem.startswith("__")
]
HOOK_FILES = {p.stem: p for p in _PATHS}


def _load(stem: str, name: str) -> ModuleType:
    """The hook STEM, loaded by path. A subpackage module imports its siblings
    relatively, so it loads through its package."""
    path = HOOK_FILES[stem]
    if path.parent != HOOKS_DIR:
        dotted = path.relative_to(REPO_ROOT).with_suffix("").parts
        return importlib.import_module(".".join(dotted))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


# Every hook that ingests external/untrusted input (file text, parsed YAML, a CLI
# command line) and so owes a property/fuzz target. Keyed by module stem; the
# value is the public symbol a fuzz suite must reference.
#
# Intentionally EXCLUDED (documented so each omission is a choice, not a miss):
#   - run_tier, sync_required_checks, sync_merge_queue: orchestrators. run_tier
#     dispatches argv to other hooks (each fuzzed on its own); the two sync tools
#     are network/REST plumbing, and the only parser of the first,
#     tree_required_contexts (in _cts_required_checks), IS fuzzed in test_fuzz_parsers.
#   - check_absolute_symlinks.sh: a shell hook, not a Python parser.
FUZZ_REQUIRED = {
    "_cts_bash_ast": "parse",
    "_cts_js_ast": "parse",
    "_cts_py_ast": "trees",
    "_cts_comments": "comment_lines",
    "_cts_fastyaml": "safe_load",
    "_cts_linecheck": "comment_body",
    "_cts_annotations": "annotated",
    "_cts_sources": "source_lines",
    "_cts_yaml_views": "yaml_comment_view",
    "_cts_required_checks": "required_check_contexts",
    "_cts_concurrency": "group_is_per_ref",
    "_cts_failure_routing": "routing",
    "_cts_workflow": "locate_trigger",
    "check_exit_suppression": "violations",
    "check_stderr_suppression": "violations",
    "check_pipefail_grep_pipe": "violations",
    "check_folded_scalar_comment": "violations",
    "check_gh_slurp_jq": "violations",
    "check_main_push": "violations",
    "check_duplicate_local_hook": "findings",
    "check_substitution_exit_swallow": "violations",
    "check_argument_exit_swallow": "violations",
    "check_pinned_downloads": "violations",
    "check_pinned_base_images": "violations",
    "check_versionless_install": "violations",
    "check_global_stdio_swap": "violations",
    "check_replacement_expansion": "violations",
    "check_unpaged_all": "violations",
    "check_runner_var_foreign_shell": "violations",
    "check_workflow_pipefail": "analyze",
    "check_inline_run_length": "analyze",
    "check_always_reporter": "check_file",
    "check_required_reporter": "check_file",
    "check_required_event_closure": "check_file",
    "check_concurrency": "check_file",
    "check_static_concurrency": "check_file",
    "check_cancellable_required_check": "check_file",
    "check_frozen_head_sha": "check_file",
    "check_ready_for_review": "check_file",
    "check_pending_cancel_concurrency": "check_file",
    "check_collapsing_job_group": "check_file",
    "check_requires_concurrency": "check_file",
    "check_externalized_markers": "check_file",
    "check_pr_paths": "check_file",
    "check_claude_model": "check_file",
    "check_path_gate_deps": "check_file",
    "check_reusable_permissions": "check_file",
    "check_failure_notifier_coverage": "check_repo",
    "check_unnamed_regex_groups": "check_file",
    "check_drift_guards": "violations",
    "check_graceful_handwave": "violations",
    "check_historical_comments": "violations",
    "check_doc_line_refs": "violations",
    "check_workflow_refs": "violations",
    "check_flag_arity": "violations",
    "check_secret_file_perms": "violations",
    "check_token_fallback": "violations",
    "check_workflow_secret_names": "referenced_names",
    "check_provenance_repo_url": "normalize_repo_url",
    "check_pin_comment_truth": "pin_records",
    "check_divergent_action_pins": "check_files",
    "check_stderr_merge_parse": "violations",
    "check_echo_fallback": "violations",
    "check_silent_exit": "violations",
    "_cts_config": "check_args",
    "check_case_default": "violations",
    "check_soft_timeout": "violations",
    "check_embedded_program_length": "violations",
    "check_flock_fixed_fd": "violations",
    "check_redirect_order": "violations",
    "check_bare_return_status": "violations",
    "check_lockstep_pins": "check_pair",
    "check_cron_comment": "violations",
    "check_cron_alert_coverage": "violations",
    "check_multi_cron_gating": "violations",
    "check_toolchain_skips": "violations",
    "check_conclusion_coverage": "violations",
    "release_canary": "changelog_top_version",
    "check_job_timeout": "check_file",
    "check_uncached_download": "check_file",
    "check_failure_only_diagnostics": "check_file",
    "check_trusted_base": "check_file",
    "check_untrusted_exec": "check_file",
    "check_unscoped_tool_grant": "check_file",
    "check_env_symmetry": "analyze",
    "check_stray_tool_markup": "violations",
    "check_unused_reusable_input": "check_repo",
    "check_unreferenced_local_uses": "check_repo",
    "check_workflow_run_branch_filter": "violations",
    "check_test_predicate_shadow": "pure_predicates",
    "_cts_py_imports": "interpreter_scripts",
    "_cts_step_reach": "reach",
    "_cts_gha_expr": "parse",
    "_cts_cache_scope": "cache_scope",
    "check_bare_mkdir": "violations",
    "check_big_tuple_annotations": "violations",
    "check_curl_retry": "violations",
    "check_cwd_scoped_git": "violations",
    "check_dead_shell_functions": "find_dead",
    "check_duplicate_class_names": "top_level_classes",
    "check_duplicate_module_constant": "violations",
    "check_env_arith": "violations",
    "check_path_shadowed_interpreter": "violations",
    "check_positional_git_argv": "violations",
    "check_relative_imports": "violations",
    "check_retry_loop": "violations",
    "check_shell_source_declarations": "violations",
    "check_sleep_as_sync": "violations",
    "check_sparse_checkout_closure": "checkouts",
    "check_secondary_checkout_imports": "executions",
    "check_test_helper_kwargs": "findings",
    "check_truncating_pr_json": "violations",
    "check_unbounded_waits": "violations",
    "check_unreset_module_state": "violations",
    "check_unspecified_encoding": "violations",
    "check_wall_clock_assertions": "violations",
    "_cts_claude_settings": "decode",
    "check_pretooluse_timeout": "findings",
    "check_grant_wildcard": "findings",
    "check_bash32_portability": "violations",
    "check_counted_repo_root": "violations",
    "check_container_job_shell": "violations",
    "check_full_history_blobs": "violations",
    "check_required_step": "violations",
    "check_moving_runner_alias": "violations",
    "check_artifact_pattern_overlap": "violations",
    "check_rename_onto_symlink": "violations",
    "trace_faults": "shell_calls",
    "trace_make_args": "parse_make_args",
    "trace_make": "recipe_lines",
    "trace_make_calls": "make_calls",
    "trace_readers": "discover",
    "trace_shell": "dropped_statuses",
    "_cts_download_pins": "_literals",
    "_cts_download_outputs": "_store_flag",
    "_cts_python_fetch": "_bound_script",
    "_cts_cache_cover": "_fixed_head",
    "_cts_machine_installs": "machine_installs",
}

# Hooks that take only argv-of-paths / orchestrate and are deliberately not in the
# required set. Listed so the "exactly covers the live hooks" check below can
# subtract them and prove the required set is exhaustive over real parsers.
# ``_version`` is not a hook at all: it hands the build backend this repo's own
# package.json version, and a malformed first-party manifest must crash the build
# rather than be tolerated, so it has no untrusted-input surface to fuzz.
# Orchestrators, not input parsers: each drives the GitHub REST API or dispatches
# other hooks, so there is no attacker-shaped text for a property to fuzz.
# ``_cts_registry`` is data, not a parser: it declares which checks ship, in which
# tier, with which tags, and it reads no input at all.
# The four trace-ci modules below parse nothing a stranger writes: the records,
# the output of this pack's own lints, the findings and the command line.
_NON_PARSER_HOOKS = {
    "trace_model",
    "trace_lints",
    "trace_findings",
    "trace_cli",
    "run_tier",
    "run_selection",
    "check_stale_opt_out",
    "_cts_registry",
    "_cts_files",
    "sync_required_checks",
    "sync_merge_queue",
    "startup_failure_scan",
    "__init__",
    "_version",
}


def _strip_comments(source: str) -> str:
    """Drop import lines and comments so a name only counts when it appears in
    actual test code -- a name in an ``import`` or a comment is NOT evidence that a
    property exercises it (mirrors the JS gate's stripImportsAndComments)."""
    out_lines = []
    for line in source.splitlines():
        if re.match(r"\s*(?:from|import)\b", line):
            continue
        out_lines.append(re.sub(r"#.*$", "", line))
    return "\n".join(out_lines)


def _fuzz_suites() -> list[tuple[str, str]]:
    """(filename, comment-stripped source) for every test file that actually drives
    Hypothesis -- discovered by the ``@given(`` sentinel, not by filename, so a
    renamed suite is still found. This gate file is excluded: it names every
    required symbol as a string literal, so scanning it would pass vacuously."""
    suites = []
    for path in sorted(FUZZ_DIR.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        source = path.read_text(encoding="utf-8")
        if "@given(" in source:
            suites.append((path.name, _strip_comments(source)))
    return suites


SUITES = _fuzz_suites()


def test_gate_is_not_vacuous() -> None:
    # If discovery found no @given suites, every "is referenced" check below would
    # pass for the wrong reason. Pin both sides so the gate cannot pass empty.
    assert SUITES, "no @given fuzz suites discovered -- the gate would be vacuous"
    assert FUZZ_REQUIRED, "FUZZ_REQUIRED is empty -- nothing would be enforced"


def test_each_hook_stem_names_one_file() -> None:
    # The gate keys every hook by stem, so a stem that two files share would
    # hide one of them from both halves of the gate.
    assert len(HOOK_FILES) == len(_PATHS), sorted(p.stem for p in _PATHS)


def test_required_set_exactly_covers_live_input_parsing_hooks() -> None:
    # SSOT contract: the enumerated required set must match the live hooks on disk
    # (minus the documented non-parser orchestrators). A new check_*.py that reads
    # input fails here until added to FUZZ_REQUIRED and given a fuzz suite.
    live = {stem for stem in HOOK_FILES if stem not in _NON_PARSER_HOOKS}
    assert set(FUZZ_REQUIRED) == live, (
        "FUZZ_REQUIRED drifted from the live hooks: "
        f"missing={live - set(FUZZ_REQUIRED)}, "
        f"stale={set(FUZZ_REQUIRED) - live}"
    )


def test_every_required_symbol_is_a_real_module_member() -> None:
    # A stale entry (module/symbol renamed away) must fail loudly rather than be
    # silently satisfied by a string-literal match in some unrelated test.
    for stem, symbol in FUZZ_REQUIRED.items():
        assert stem in HOOK_FILES, f"{stem}: no such hook"
        mod = _load(stem, f"gate_{stem}")
        assert hasattr(mod, symbol), f"{stem}.{symbol} is not a real module member"


def test_non_parser_hooks_expose_no_fuzzable_parser_symbol() -> None:
    # The positive half of the exemption. REQUIRED (above) is disk-derived and
    # reddens for a new parser, but nothing proved _NON_PARSER_HOOKS members truly
    # lack a parser -- a real `violations()` mis-filed here would turn the gate
    # green with no fuzz suite ever written. Reuse FUZZ_REQUIRED's own symbol set
    # so the two halves cannot drift apart.
    parser_symbols = set(FUZZ_REQUIRED.values())
    for stem in sorted(_NON_PARSER_HOOKS):
        assert stem in HOOK_FILES, f"{stem}: no such hook"
        loaded = _load(stem, f"gate_exempt_{stem}")
        # Only symbols DEFINED in this module count -- an imported helper (e.g.
        # sync_required_checks importing _cts_required_checks.required_check_contexts) keeps
        # its origin module's __module__ and is fuzzed under that module's own
        # entry, not this one.
        own_symbols = {
            name
            for name, value in vars(loaded).items()
            if getattr(value, "__module__", None) == loaded.__name__
        }
        exposed = parser_symbols & own_symbols
        assert not exposed, (
            f"{stem} sits in _NON_PARSER_HOOKS, but exposes {sorted(exposed)} -- "
            "a real parser mis-filed as an orchestrator. Move it to FUZZ_REQUIRED "
            "and give it a fuzz suite."
        )


def test_every_input_parsing_hook_has_a_fuzz_suite() -> None:
    for stem, symbol in FUZZ_REQUIRED.items():
        # The module must be loaded by a fuzz suite (its name appears) AND its
        # required parser symbol must be referenced there -- both, so importing a
        # module without driving its parser does not satisfy the obligation.
        module_hits = [name for name, code in SUITES if stem in code]
        symbol_re = re.compile(rf"\b{re.escape(symbol)}\b")
        # Intersect: the symbol must be referenced in a suite that ALSO loads this
        # module. Otherwise a symbol shared across parsers (e.g. `check_file`) is
        # satisfied by some *other* module's suite, and this module could ship with
        # its parser undriven while the obligation reads as met.
        symbol_hits = [
            name for name, code in SUITES if stem in code and symbol_re.search(code)
        ]
        assert module_hits, f"{stem} parses input but no fuzz suite references it"
        assert symbol_hits, (
            f"{stem}.{symbol} is never exercised by a fuzz suite "
            "(module imported but its parser not driven)"
        )
