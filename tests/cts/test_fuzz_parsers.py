"""Property/fuzz tests for the ci-truth-serum lint parsers.

The single most important invariant for a linter is CRASH RESISTANCE: a hook is
fed whatever bytes happen to be staged -- adversarial shell, malformed YAML, weird
Unicode, BOMs, gigantic inputs, CR/CRLF/LS/PS line endings -- and must never raise
an *unexpected* exception. A crash turns a pre-commit hook into a hard block on an
unrelated commit; worse, in CI it can mask the very failure the lint exists to
surface. Each public text/doc entrypoint is driven here over generated input and
asserted to either return findings or cleanly do nothing.

Beyond no-crash, we assert domain invariants that hold for every input:

  * every reported line number is in range (1..#lines) and refers to a real line;
  * idempotence/stability where the API is a pure function of its text;
  * determinism -- the same input yields the same result.

These complement (do not replace) the example-based suites, which pin the exact
rule semantics. Fuzzing pins the contract that holds for ALL inputs.
"""

import ast
import string
from pathlib import Path

from hypothesis import assume, given
from hypothesis import strategies as st

from tests._helpers import load_hook

# --- Loaded hooks (drive their public functions directly) --------------------
exit_suppression = load_hook("check_exit_suppression.py", "fuzz_exit_suppression")
stderr_suppression = load_hook("check_stderr_suppression.py", "fuzz_stderr_suppression")
pipefail_grep_pipe = load_hook("check_pipefail_grep_pipe.py", "fuzz_pipefail_grep_pipe")
substitution_exit_swallow = load_hook(
    "check_substitution_exit_swallow.py", "fuzz_substitution_exit_swallow"
)
argument_exit_swallow = load_hook(
    "check_argument_exit_swallow.py", "fuzz_argument_exit_swallow"
)
pinned_downloads = load_hook("check_pinned_downloads.py", "fuzz_pinned_downloads")
pinned_base_images = load_hook("check_pinned_base_images.py", "fuzz_pinned_base_images")
versionless_install = load_hook(
    "check_versionless_install.py", "fuzz_versionless_install"
)
global_stdio_swap = load_hook("check_global_stdio_swap.py", "fuzz_global_stdio_swap")
secret_file_perms = load_hook("check_secret_file_perms.py", "fuzz_secret_file_perms")
workflow_pipefail = load_hook("check_workflow_pipefail.py", "fuzz_workflow_pipefail")
inline_run_length = load_hook("check_inline_run_length.py", "fuzz_inline_run_length")
required_checks = load_hook("_cts_required_checks.py", "fuzz_required_checks")
workflow = load_hook("_cts_workflow.py", "fuzz_workflow")
annotations = load_hook("_cts_annotations.py", "fuzz_annotations")
yaml_views = load_hook("_cts_yaml_views.py", "fuzz_yaml_views")
concurrency = load_hook("_cts_concurrency.py", "fuzz_concurrency")
linecheck = load_hook("_cts_linecheck.py", "fuzz_linecheck")
env_symmetry = load_hook("check_env_symmetry.py", "fuzz_env_symmetry")
gh_slurp_jq = load_hook("check_gh_slurp_jq.py", "fuzz_gh_slurp_jq")
main_push = load_hook("check_main_push.py", "fuzz_main_push")
py_ast = load_hook("_cts_py_ast.py", "fuzz_py_ast")

# `violations(text) -> list[int]` line-oriented detectors. Each maps text to the
# 1-based physical line numbers it flags.
LINE_DETECTORS = {
    "check_exit_suppression": exit_suppression.violations,
    "check_stderr_suppression": stderr_suppression.violations,
    "check_pipefail_grep_pipe": pipefail_grep_pipe.violations,
    "check_substitution_exit_swallow": substitution_exit_swallow.violations,
    "check_argument_exit_swallow": argument_exit_swallow.violations,
    # check_pinned_downloads returns (line, message) pairs — one detector fires
    # two distinct messages on the same download (unverified vs. run-with-no-
    # content-check) — so only the line half goes through this shared contract.
    "check_pinned_downloads": lambda text: [
        line for line, _ in pinned_downloads.violations(text)
    ],
    "check_pinned_base_images": pinned_base_images.violations,
    "check_versionless_install": versionless_install.violations,
    "check_global_stdio_swap": global_stdio_swap.violations,
    "check_secret_file_perms": secret_file_perms.violations,
    "check_gh_slurp_jq": gh_slurp_jq.violations,
    "check_main_push": main_push.violations,
}


# --- Input strategies --------------------------------------------------------

# A grab-bag of tokens the detectors actually look for, so generated text isn't
# all inert noise -- it hits real branches (suppressors, downloaders, redirects,
# heredocs, FROM lines, stdio swaps, annotations, comment/quote boundaries).
_INTERESTING_TOKENS = [
    "git push origin HEAD:main",
    "|| true",
    "|| :",
    "| tee",
    "|& tee",
    "2>&1",
    ">|",
    "curl -o f https://x",
    "curl -O https://x",
    "wget -O t https://x",
    "sha256sum -c f",
    "cosign verify x",
    "gpg --verify x",
    "FROM node:22",
    "FROM scratch",
    "FROM x@sha256:" + "a" * 64,
    "AS build",
    "--platform=linux/amd64",
    "sys.stdout = x",
    "redirect_stdout(buf)",
    "printf x > tokenfile",
    "touch id_rsa",
    "install auth.pem /etc/auth.pem",
    "chmod 600 tokenfile",
    "umask 077",
    "(umask 077; echo x > credfile)",
    "# secret-perms-ok: x",
    "set -o pipefail",
    "<<EOF",
    "<<'EOF'",
    "EOF",
    "$(cmd)",
    "`cmd`",
    "# allow-exit-suppress: x",
    "# pin-exempt: x",
    "pip install ruff",
    "pip install ruff==0.14.5",
    "pip install -c constraints.txt ruff",
    "apt-get install -y shellcheck",
    "apt-get install -o Dpkg::Options::=--force-confnew -y curl",
    "pipx install pre-commit",
    "uv tool install ruff@0.14.5",
    "npm install -g pnpm",
    "yarn global add typescript",
    "# allow-stderr-suppress: x",
    "# allow-stdio-swap: x",
    "# allow-no-pipefail: x",
    "# allow-substitution-exit: x",
    "# allow-argument-exit: x",
    "set -e",
    "set -euo pipefail",
    "helper() { :; }",
    'helper "$(risky)"',
    'source "${SCRIPT_DIR}/lib.sh"',
    "gh api --slurp --jq . repos/x/y",
    "gh api --paginate --slurp repos/x/y",
    "gh api repos/x/y --slurp \\",
    "  --jq '.[][]'",
    "gh api --slurp -q .a repos/x/y",
    "gh api --slurp -iq repos/x/y",
    'gh api "$(build_url)" --slurp --jq .',
    "# allow-gh-slurp-jq: x",
    "done < <(jq -r .a f)",
    "mapfile -t v < <(yq .a f)",
    "jq .a f | while read -r x; do :; done",
    "command jq .a f",
    "echo done",
    "docker compose up",
    "DC=(docker compose)",
    '"${DC[@]}" up',
    "var=$(x) || true",
    "export GLOVEBOX_A=1",
    "GLOVEBOX_B=v run",
    "$GLOVEBOX_C",
    "${GLOVEBOX_D:-x}",
    'os.environ.get("GLOVEBOX_E")',
    "process.env.GLOVEBOX_F",
    "# env-symmetry-ok: GLOVEBOX_A supplied externally",
    "  ",
    "#",
    "'",
    '"',
    "\\",
    "\t",
]

# Newline variants the parsers must tolerate: LF, CRLF, lone CR, vertical tab,
# form feed, and the Unicode breaks str.splitlines() recognises -- U+0085 (NEL),
# U+2028 (line sep), U+2029 (paragraph sep). Written as escapes so no invisible
# byte hides in this source (CLAUDE.md: centralize/escape special chars).
_NEWLINES = ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"]

# Adversarial unicode: bidi override (U+202E), zero-width space/joiner
# (U+200B/U+200D), BOM (U+FEFF), a combining acute (U+0301), an astral emoji,
# and bracket noise. Escapes only -- a literal here once smuggled a NUL in.
_WEIRD_CHARS = st.sampled_from(
    ["\u202e", "\u200b", "\u200d", "\ufeff", "\u0301", "\U0001f600"] + list("(){}[]")
)


@st.composite
def source_text(draw: st.DrawFn) -> str:
    """A line-structured blob mixing interesting tokens, noise, and odd newlines."""
    n_lines = draw(st.integers(min_value=0, max_value=40))
    lines = []
    for _ in range(n_lines):
        kind = draw(st.integers(min_value=0, max_value=3))
        if kind == 0:
            lines.append(draw(st.sampled_from(_INTERESTING_TOKENS)))
        elif kind == 1:
            lines.append(
                draw(st.text(alphabet=string.printable, max_size=60))
                + draw(st.sampled_from(_INTERESTING_TOKENS))
            )
        elif kind == 2:
            lines.append(draw(st.text(_WEIRD_CHARS, max_size=20)))
        else:
            lines.append(draw(st.text(max_size=80)))
    sep = draw(st.sampled_from(_NEWLINES))
    text = sep.join(lines)
    if draw(st.booleans()):
        text += draw(st.sampled_from(_NEWLINES))
    # Bound the pipe density: tree-sitter-bash allocates quadratically on
    # chained pipeline stages (~330 MB at 5k stages, measured), so a maximally
    # pipe-dense example costs hundreds of MB per xdist worker and the bursts
    # stack into allocation failures INSIDE the C parser (a segfault, not a
    # Python error). 600 stages keeps the property adversarial (well past any
    # real script) at single-digit-MB parse cost.
    if text.count("|") > 600:
        head, _, tail = text.partition("|")
        while tail.count("|") >= 600:
            tail = tail.replace("|", " ", tail.count("|") - 599)
        text = head + "|" + tail
    return text


# YAML-ish strategy: real YAML mixed with garbage so the doc-level analyzers see
# both parseable documents (exercising the traversal) and parse errors.
_YAML_FRAGMENTS = [
    "on:\n  pull_request:\n    paths: ['a']\n",
    "on:\n  pull_request: null\n",
    "jobs:\n  a:\n    steps:\n      - run: cmd | tee log\n",
    "jobs:\n  a:\n    steps:\n      - run: cmd\n        shell: sh\n",
    "jobs:\n  a:\n    steps:\n      - with:\n          runCmd: cmd | tee x\n",
    "runs:\n  steps:\n    - run: a | b\n",
    "concurrency:\n  group: x\n",
    "concurrency:\n  group: ci-${{ github.ref }}\n  cancel-in-progress: true\n",
    "jobs:\n  report:\n    if: always()\n    # required-check: true\n",
    "jobs:\n  a:\n    name: t-${{ matrix.os }}\n    strategy:\n      matrix:\n        os: [x, y]\n",
    "[]",
    "null",
    "42",
    "- a\n- b\n",
    "key: : : :\n",
    "a: [unterminated\n",
    "\ttabs-are-illegal-indent: 1\n",
]


@st.composite
def yaml_text(draw: st.DrawFn) -> str:
    """A blob of concatenated YAML fragments plus optional garbage lines."""
    parts = draw(st.lists(st.sampled_from(_YAML_FRAGMENTS), max_size=4))
    if draw(st.booleans()):
        parts.append(draw(st.text(max_size=60)))
    return "\n".join(parts)


# --- Generic invariants over the line detectors ------------------------------


def _assert_valid_linenos(text: str, hits: list[int]) -> None:
    n = len(text.splitlines())
    for lineno in hits:
        assert isinstance(lineno, int)
        # Every reported line must exist (1-based, within the file).
        assert 1 <= lineno <= n, (lineno, n)
    # Findings are line numbers, reported once each, in nondecreasing order
    # (the scanners walk the file top-to-bottom).
    assert hits == sorted(hits)
    assert len(hits) == len(set(hits))


@given(text=source_text())
def test_line_detectors_never_crash_and_report_real_lines(text: str) -> None:
    for name, detect in LINE_DETECTORS.items():
        hits = detect(text)
        assert isinstance(hits, list), name
        _assert_valid_linenos(text, hits)


@given(text=source_text())
def test_py_ast_trees_stay_inside_the_source(text: str) -> None:
    """Every node ``_cts_py_ast.trees`` hands back must anchor on a line the SOURCE
    has — the per-line recovery shifts line numbers, and an off-by-one there would
    make its callers report a line the file does not contain."""
    count = len(py_ast.lines(text))
    for tree in py_ast.trees(text):
        for node in ast.walk(tree):
            lineno = getattr(node, "lineno", None)
            assert lineno is None or 1 <= lineno <= count, (lineno, count)


@given(text=source_text())
def test_line_detectors_are_deterministic(text: str) -> None:
    # A pure text -> findings function must be stable across calls; CI relies
    # on this, and a hidden global-state leak (e.g. a regex
    # accumulating state, a shared mutable default) would surface here.
    for detect in LINE_DETECTORS.values():
        assert detect(text) == detect(text)


@given(text=source_text())
def test_line_detectors_idempotent_under_repeat(text: str) -> None:
    # Doubling the file (with a separating newline) can only re-flag lines, never
    # crash or invent out-of-range numbers.
    doubled = (text + "\n" + text).replace("\r", "\n")
    for detect in LINE_DETECTORS.values():
        _assert_valid_linenos(doubled, detect(doubled))


# --- Doc-level analyzers -----------------------------------------------------


def _is_line_message(item: object) -> bool:
    """analyze() yields (line, message): line is the step's source line (int) or
    None when the doc carried no line tags; message is the human-readable string."""
    if not (isinstance(item, tuple) and len(item) == 2):
        return False
    line, msg = item
    return (line is None or isinstance(line, int)) and isinstance(msg, str)


@given(text=yaml_text())
def test_workflow_pipefail_analyze_never_crashes(text: str) -> None:
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        assume(False)  # check_file swallows these; analyze is only fed valid docs
    out = workflow_pipefail.analyze(doc)
    assert isinstance(out, list)
    assert all(_is_line_message(item) for item in out)


@given(text=yaml_text())
def test_inline_run_length_analyze_never_crashes(text: str) -> None:
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        assume(False)
    out = inline_run_length.analyze(doc)
    assert isinstance(out, list)
    assert all(_is_line_message(item) for item in out)


@given(
    obj=st.recursive(
        st.none() | st.booleans() | st.integers() | st.text(max_size=20),
        lambda children: (
            st.lists(children, max_size=4)
            | st.dictionaries(st.text(max_size=8), children, max_size=4)
        ),
        max_leaves=30,
    )
)
def test_doc_analyzers_tolerate_arbitrary_parsed_objects(obj: object) -> None:
    # safe_load can return any JSON-ish shape (scalar, list, nested dict). The
    # analyzers must treat a non-workflow shape as "nothing to report", not crash.
    assert isinstance(workflow_pipefail.analyze(obj), list)
    assert isinstance(inline_run_length.analyze(obj), list)


# --- Shared machinery of the checks ------------------------------------------


@given(text=yaml_text())
def test_required_check_contexts_never_crashes(text: str) -> None:
    # required_check_contexts mirrors the path-based workflow lints: it does NOT
    # swallow a YAMLError (a malformed/non-printable workflow makes pre-commit and
    # sync-required-checks surface the parse error loudly, by design). On any
    # PARSEABLE input it must return a clean list of strings rather than crash on
    # the traversal -- that is the invariant this guards.
    import yaml

    try:
        yaml.safe_load(text)
    except yaml.YAMLError:
        assume(False)
    out = required_checks.required_check_contexts(text)
    assert isinstance(out, list)
    assert all(isinstance(c, str) for c in out)


@given(caller=yaml_text(), callee=yaml_text())
def test_tree_required_contexts_never_crashes(caller: str, callee: str) -> None:
    # Two parseable workflows, one of which the other may call. The walk returns
    # a list of strings, or raises ValueError for a call it refuses to follow.
    import tempfile

    import yaml

    for text in (caller, callee):
        try:
            yaml.safe_load(text)
        except yaml.YAMLError:
            assume(False)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "ci.yaml").write_text(caller, encoding="utf-8")
        (root / "lint.yaml").write_text(callee, encoding="utf-8")
        try:
            out = required_checks.tree_required_contexts(root)
        except ValueError:
            return
    assert isinstance(out, list)
    assert all(isinstance(c, str) for c in out)


@given(text=source_text())
def test_job_blocks_linenos_in_range(text: str) -> None:
    blocks = workflow._job_blocks(text)
    assert isinstance(blocks, dict)
    n = len(text.splitlines())
    for name, (lineno, block) in blocks.items():
        assert isinstance(name, str)
        assert 1 <= lineno <= n
        assert isinstance(block, str)


@given(
    matrix=st.dictionaries(
        # 'include' and 'exclude' are 7 characters: a shorter cap can never
        # generate the two keys whose value shape this function branches on.
        st.sampled_from(["include", "exclude"])
        | st.text(alphabet=string.ascii_letters + "_-", min_size=1, max_size=8),
        # A bare string is the dynamic `${{ fromJSON(...) }}` spelling, which
        # only the run expands.
        st.text(max_size=12)
        | st.lists(st.integers() | st.text(max_size=6), max_size=4)
        | st.lists(
            st.dictionaries(st.text(max_size=6), st.integers(), max_size=3), max_size=3
        ),
        max_size=4,
    )
)
def test_matrix_combinations_never_crashes(matrix: dict) -> None:
    combos = required_checks.matrix_combinations(matrix)
    assert isinstance(combos, list)
    assert all(isinstance(c, dict) for c in combos)


def test_matrix_combinations_reads_no_combination_from_a_dynamic_include() -> None:
    # Only the run expands `${{ fromJSON(...) }}`, so no key it binds is
    # readable here. Iterating the string walked it one character at a time.
    dynamic = "${{ fromJSON(needs.plan.outputs.matrix) }}"
    assert required_checks.matrix_combinations({"include": dynamic}) == [{}]
    assert required_checks.matrix_combinations({"exclude": dynamic}) == [{}]
    assert required_checks.matrix_combinations(
        {"py": ["3.11"], "include": dynamic}
    ) == [{"py": "3.11"}]


@given(
    name=st.text(max_size=40),
    matrix=st.dictionaries(
        st.text(alphabet=string.ascii_letters, min_size=1, max_size=4),
        st.lists(st.text(max_size=6), max_size=3),
        max_size=3,
    ),
)
def test_expand_name_never_crashes(name: str, matrix: dict) -> None:
    out = required_checks.expand_name(name, matrix)
    assert isinstance(out, list)
    assert all(isinstance(c, str) for c in out)


@given(text=yaml_text())
def test_yaml_comment_view_keeps_every_line_and_column(text: str) -> None:
    # A caller indexes the view with the source's own line and column numbers,
    # so each view line is as long as its source line, and each character that
    # it keeps is the source character at that place.
    lines = text.splitlines()
    view = yaml_views.yaml_comment_view(text)
    assert len(view) == len(lines)
    for kept, source in zip(view, lines):
        assert len(kept) == len(source)
        assert all(k in (" ", c) for k, c in zip(kept, source))


@given(
    line=st.text(max_size=60)
    | st.builds(
        lambda a, b, c: a + b + c,
        st.text(max_size=20),
        st.sampled_from(["# tok", "# tok: why", "// tok: why", "<!-- tok: why -->"]),
        st.text(max_size=20),
    ),
    require_reason=st.booleans(),
)
def test_annotated_finds_the_token_only_where_the_line_holds_it(
    line: str, require_reason: bool
) -> None:
    found = annotations.annotated(line, "tok", require_reason=require_reason)
    assert isinstance(found, bool)
    if found:
        assert "tok" in line


@given(line=source_text())
def test_comment_body_is_a_tail_of_its_line(line: str) -> None:
    for one in line.splitlines() or [line]:
        body = linecheck.comment_body(one)
        assert body is None or one.endswith(body)


@given(
    group=st.text(max_size=60)
    | st.builds(
        lambda a, b: a + b,
        st.text(max_size=20),
        st.sampled_from(
            ["${{ github.ref }}", "${{ github.head_ref || github.run_id }}", "${{ x"]
        ),
    ),
    events=st.lists(
        st.sampled_from(["push", "pull_request", "schedule", "merge_group", "x"]),
        max_size=4,
    ),
)
def test_group_is_per_ref_needs_an_expression(group: str, events: list[str]) -> None:
    per_ref = concurrency.group_is_per_ref(group, events)
    assert isinstance(per_ref, bool)
    if "${{" not in group:
        assert per_ref is False


# --- check_env_symmetry: whole-tree write/read scanner -----------------------


@given(a=source_text(), b=source_text())
def test_env_symmetry_analyze_never_crashes(a: str, b: str) -> None:
    # The scanner is fed arbitrary tree text (a shell file and a YAML file). Its
    # detectors must return well-typed sets and analyze() a well-typed result list
    # for any input, and the two-direction result is mutually exclusive per name.
    prefix = "GLOVEBOX_"
    for text, path, is_yaml in ((a, "f.sh", False), (b, "g.yaml", True)):
        assert isinstance(env_symmetry.find_writes(text, prefix, is_yaml), set)
        assert isinstance(env_symmetry.find_reads(text, prefix), set)
        assert isinstance(env_symmetry.collect_optouts(text, path), set)
    results = env_symmetry.analyze({"f.sh": a, "g.yaml": b}, prefix)
    assert isinstance(results, list)
    seen = set()
    for item in results:
        assert isinstance(item, tuple) and len(item) == 3
        name, kind, files = item
        assert isinstance(name, str)
        assert kind in ("write-only", "read-only")
        assert isinstance(files, list) and files == sorted(files)
        assert name not in seen  # each var reported at most once
        seen.add(name)


# --- check_pinned_base_images: the fix/resolver helpers (offline only) --------


@given(text=source_text())
def test_fix_text_offline_never_crashes(text: str) -> None:
    # Resolve is injected so no network is touched; a stub that always fails
    # exercises the unfixed path. With every resolution failing, nothing is
    # rewritten: the text is unchanged and every violation is reported unfixed.
    def fail(_image: str) -> str:
        raise pinned_base_images.DigestResolutionError("offline")

    new_text, fixed, unfixed = pinned_base_images.fix_text(text, resolve=fail)
    assert isinstance(new_text, str)
    assert new_text == text
    assert fixed == []
    assert sorted(n for n, _ in unfixed) == sorted(pinned_base_images.violations(text))


@given(text=source_text())
def test_fix_text_with_stub_digest_preserves_line_count(text: str) -> None:
    stub = "sha256:" + "b" * 64

    def ok(_image: str) -> str:
        return stub

    new_text, fixed, unfixed = pinned_base_images.fix_text(text, resolve=ok)
    assert unfixed == []
    # The rewrite is line-local: it never changes how many lines the file has.
    assert len(new_text.splitlines(keepends=True)) == len(
        text.splitlines(keepends=True)
    )
    # Every line that was fixed is now digest-pinned, so a re-scan never re-flags
    # it (the set of fixed lines and the new violation set are disjoint).
    assert set(pinned_base_images.violations(new_text)).isdisjoint(fixed)


@given(image=st.text(max_size=40))
def test_split_ref_never_crashes(image: str) -> None:
    name, tag = pinned_base_images._split_ref(image)
    assert isinstance(name, str) and isinstance(tag, str)
    # A ref carrying no tag at all defaults to "latest"; a ref with an explicit
    # (even empty, e.g. "node:") tag keeps what it spelled. Either way two strings
    # come back and nothing raises -- a bad/empty tag degrades to a registry 404
    # (DigestResolutionError), leaving the FROM flagged rather than crashing --fix.
    if "@" not in image and ":" not in image.rsplit("/", 1)[-1]:
        assert tag == "latest"
