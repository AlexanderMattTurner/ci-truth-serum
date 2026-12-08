#!/usr/bin/env python3
"""Flag a job that EXECUTES code resolved from an untrusted checkout while secrets
are live in that job.

``check_trusted_base`` reports a privileged job that checks out the PR head.
This check reports the step that runs code from that checkout, and it skips a
job that ``check_trusted_base`` already reports. ``# trusted-base-ok`` does not
suppress it. It counts three forms of execution from ``$GITHUB_WORKSPACE``:

  1. ``uses: ./path``, a local composite action;
  2. a package-manager script (``pnpm <script>``, ``npm run``, ``yarn``,
     ``npx``, ``make``) from the checkout's manifest;
  3. a workspace path (``bash ./x.sh``, ``node x.mjs``, ``./bin/x``), a
     ``python -m`` module the checkout holds, or ``pytest``.

The unit is the JOB. An earlier step can write ``$GITHUB_ENV`` and
``$GITHUB_PATH``, which apply to every later step. So the order of steps and a
copy in ``$RUNNER_TEMP`` do not help. Under ``pull_request``, a run from the
merge commit before a re-checkout of the default branch counts too.

Move the credential to another job, or run no workspace code there. Opt out
with ``# untrusted-exec-ok: <reason>`` inside the job's block.
"""

import posixpath
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_trusted_base as _trusted_base  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    iter_nodes,
    parse as _parse_bash,
    unquote,
)
from _cts_annotations import annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_concurrency import declared_events, job_admitted_events  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LINE_KEY,
    LineLoader as _LineLoader,
    _job_blocks,
    has_trigger,
    is_checkout_uses,
    report_workflow_findings,
)
from _cts_yaml_views import yaml_script_view  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import PathologicalInputError  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

ALLOW = "untrusted-exec-ok"
_ALLOW_RE = annotation_re(ALLOW)

# A checkout `ref:` that resolves to the pull-request head, or a `matrix` value
# with "head" in its name (`matrix.pr.head_ref`).
PR_HEAD_REF = re.compile(
    r"github\.event\.pull_request\.head\.(?:sha|ref)"
    r"|github\.head_ref"
    r"|matrix\.[\w.]*head[\w.]*"
)
# The same head reached from a privileged follow-up workflow. Conditionally
# untrusted: see _TRIGGER_PINNED.
WORKFLOW_RUN_REF = re.compile(r"github\.event\.workflow_run\.head_(?:sha|branch)")
# A job `if:` that pins the upstream run to a push or a branch literal. That
# makes a workflow_run head trusted, but never a `pull_request.head` ref.
_TRIGGER_PINNED = re.compile(r"workflow_run\.(?:head_branch|event)\s*==\s*['\"]")
# The spellings of a `pull_request` run's own merge commit, which the PR author writes.
_MERGE_REF = re.compile(
    r"github\.(?:sha|ref)\b|github\.event\.pull_request\.merge_commit_sha|^refs/pull/"
)
_SECRET_REF = re.compile(r"secrets\.(?P<name>\w+)")
# The default GITHUB_TOKEN counts only when the job can write with it.
_DEFAULT_TOKEN = "GITHUB_TOKEN"


# Package managers whose subcommand runs a script body out of the workspace
# manifest. `npx`/`pnpx`/`bunx` take a bin name directly.
_SCRIPT_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun"})
_BIN_RUNNERS = frozenset({"npx", "pnpx", "bunx"})
# Subcommands that fetch or inspect dependencies. `install` runs lifecycle
# scripts, but it is in every CI job, so the check does not count it.
_NON_SCRIPT_SUBCOMMANDS = frozenset(
    {
        "install",
        "i",
        "ci",
        "add",
        "remove",
        "rm",
        "uninstall",
        "update",
        "up",
        "upgrade",
        "audit",
        "list",
        "ls",
        "why",
        "outdated",
        "config",
        "store",
        "cache",
        "dlx",
        "create",
        "init",
        "publish",
        "version",
        "link",
        "unlink",
        "set",
        "get",
        "view",
        "info",
        "search",
        "pack",
        "prune",
        "dedupe",
        "fund",
        "docs",
        "repo",
        "whoami",
        "ping",
        "doctor",
        "explain",
        "help",
        "bin",
        "root",
        "prefix",
        "env",
    }
)
_INTERPRETERS = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "ksh",
        "dash",
        "node",
        "deno",
        "bun",
        "python",
        "python3",
        "ruby",
        "perl",
        "tsx",
    }
)
# Options of `env` that consume the next word.
_ENV_VALUE_OPTIONS = frozenset(
    {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}
)
# Options of `uv run` that consume the next word, so it is not read as the command.
_UV_RUN_VALUE_OPTIONS = frozenset(
    {
        "-p",
        "--python",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--extra",
        "--group",
        "--no-group",
        "--only-group",
        "--package",
        "--directory",
        "--project",
        "--env-file",
        "--index",
        "--default-index",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "--config-file",
        "--cache-dir",
        "--python-preference",
        "--resolution",
        "--prerelease",
        "--exclude-newer",
        "-C",
        "--config-setting",
    }
)
# A filename that is a workspace path even without a directory (`bash build.sh`).
_SCRIPT_SUFFIX = re.compile(r"\.(?:sh|bash|zsh|mjs|cjs|js|ts|py|rb|pl)$")


def _words(command) -> list[str]:
    """The literal source words of a tree-sitter ``command`` node, in order,
    without redirects and assignments."""
    out = []
    for child in command.children:
        if child.type in (
            "variable_assignment",
            "file_redirect",
            "herestring_redirect",
        ):
            continue
        out.append(child.text.decode("utf-8", "replace"))
    return out


def _is_workspace_path(word: str) -> bool:
    """True when WORD is a path GitHub resolves inside ``$GITHUB_WORKSPACE``. An
    absolute path, ``~`` and a leading expansion do not count.
    """
    bare = unquote(word)
    if not bare or bare.startswith(("-", "/", "~", "$")):
        return False
    return "/" in bare or bool(_SCRIPT_SUFFIX.search(bare))


def _first_operand(words: list[str]) -> str:
    """The first non-flag word after the command name, or ``""``."""
    return next((w for w in words[1:] if not w.startswith("-")), "")


def _script_execution(words: list[str]) -> tuple[str, str | None]:
    """The execution form WORDS is, as ``(label, path)``, or ``("", None)`` for none.
    PATH is None when the code resolves from the working directory (`make`).
    """
    if not words:
        return "", None
    name = unquote(words[0])
    if name == "env":
        return _script_execution(_after_env(words))
    if name == "uv" and len(words) > 1 and unquote(words[1]) == "run":
        return _uv_run_execution(words[2:])
    if name == "pytest":
        return "`pytest`", None
    # `/usr/bin/python3 x.py` runs x.py exactly as `python3 x.py` does.
    if name.startswith("/") and name.rsplit("/", 1)[-1] in _INTERPRETERS:
        name = name.rsplit("/", 1)[-1]
    if name == "make":
        target = _first_operand(words)
        return (f"`make {target}`" if target else "`make`"), None
    if name in _BIN_RUNNERS:
        binary = _first_operand(words)
        return (f"`{name} {binary}`" if binary else ""), None
    if name in _SCRIPT_RUNNERS:
        verb = _first_operand(words)
        operand = verb
        # `npm run build` and `pnpm build` are the same execution; keep the
        # source spelling in the label so the report points at a real line.
        if verb in ("run", "run-script", "exec"):
            operand = next(
                (w for w in words[words.index(verb) + 1 :] if not w.startswith("-")),
                "",
            )
        if not operand or operand in _NON_SCRIPT_SUBCOMMANDS:
            return "", None
        spelled = f"{verb} {operand}" if verb != operand else operand
        return f"`{name} {spelled}`", None
    if name in _INTERPRETERS:
        module = _module_operand(words[1:])
        if module:
            if module == "pytest":
                return f"`{name} -m pytest`", None
            if _is_workspace_module(module):
                return f"`{name} -m {module}`", module.split(".", 1)[0]
            return "", None
        operand = _first_operand(words)
        if _is_workspace_path(operand):
            return f"`{name} {operand}`", unquote(operand)
        return "", None
    return (f"`{name}`", name) if _is_workspace_path(name) else ("", None)


def _after_env(words: list[str]) -> list[str]:
    """The command `env` runs: WORDS without `env`, its options and its NAME=VALUE pairs."""
    rest = [unquote(w) for w in words[1:]]
    while rest and (rest[0].startswith("-") or "=" in rest[0]):
        rest = rest[2:] if rest[0] in _ENV_VALUE_OPTIONS else rest[1:]
    return rest


def _module_operand(args: list[str]) -> str:
    """The module after `-m` in ARGS, or `""` when ARGS run no module."""
    for at, word in enumerate(unquote(w) for w in args):
        if word == "-m":
            return unquote(args[at + 1]) if at + 1 < len(args) else ""
        if not word.startswith("-"):
            return ""
    return ""


def _is_workspace_module(module: str) -> bool:
    """True when `python -m MODULE` imports a package or module from the checkout."""
    top = module.split(".", 1)[0]
    return (REPO_ROOT / top).is_dir() or (REPO_ROOT / f"{top}.py").is_file()


def _uv_run_execution(args: list[str]) -> tuple[str, str | None]:
    """The execution form of `uv run ARGS`, judged as the command uv starts."""
    args = [unquote(w) for w in args]
    while args and args[0].startswith("-"):
        flag = args.pop(0)
        if flag in ("-m", "--module") and args:
            module = args[0]
            if module == "pytest":
                return "`uv run -m pytest`", None
            if _is_workspace_module(module):
                return f"`uv run -m {module}`", module.split(".", 1)[0]
            return "", None
        if flag == "--":
            break
        if flag in _UV_RUN_VALUE_OPTIONS and args:
            args.pop(0)
    label, path = _script_execution(args)
    return (f"`uv run {label.strip('`')}`" if label else ""), path


def run_execution_paths(script: str) -> list[tuple[str, str | None]]:
    """Every attacker-controlled execution in one ``run:`` body, as ``(label, path)``.
    ``PathologicalInputError`` propagates."""
    if not isinstance(script, str) or not script.strip():
        return []
    found = []
    for command in iter_nodes(_parse_bash(script), "command"):
        label, path = _script_execution(_words(command))
        if label and (label, path) not in found:
            found.append((label, path))
    return found


def run_executions(script: str) -> list[str]:
    """Every attacker-controlled execution in one ``run:`` body, as labels."""
    return list(dict.fromkeys(label for label, _ in run_execution_paths(script)))


def step_executions(step: dict) -> list[str]:
    """Every attacker-controlled execution form in one step, as labels."""
    uses = str(step.get("uses", "")).strip()
    # GitHub resolves a `uses:` starting with `.` against $GITHUB_WORKSPACE.
    if uses.startswith("./") or uses == ".":
        return [f"local composite action `uses: {uses}`"]
    return run_executions(step.get("run"))


def _workspace_dir(value: object) -> str | None:
    """VALUE as a normalised directory inside the workspace, or None."""
    text = str(value or ".").strip()
    if not text or text.startswith(("/", "~", "$")) or "${{" in text:
        return None
    norm = posixpath.normpath(text)
    return None if norm == ".." or norm.startswith("../") else norm


def step_execution_dirs(step: dict) -> list[tuple[str, str]]:
    """Every execution in one step as ``(label, workspace path it runs from)``,
    relative to the step's `working-directory`."""
    uses = str(step.get("uses", "")).strip()
    if uses.startswith("./") or uses == ".":
        return [(f"local composite action `uses: {uses}`", posixpath.normpath(uses))]
    base = _workspace_dir(step.get("working-directory"))
    if base is None:
        return []
    out = []
    for label, path in run_execution_paths(step.get("run")):
        where = posixpath.normpath(posixpath.join(base, path)) if path else base
        out.append((label, where))
    return out


def _steps(cfg: dict) -> list[dict]:
    steps = cfg.get("steps")
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


def job_checks_out_untrusted(cfg: dict) -> bool:
    """True when an ``actions/checkout`` in the job names a pull-request head or
    an unpinned workflow_run head. An opaque step output does not count."""
    pinned = bool(_TRIGGER_PINNED.search(str(cfg.get("if", ""))))
    for step in _steps(cfg):
        uses = step.get("uses")
        with_block = step.get("with")
        if not is_checkout_uses(uses):
            continue
        if not isinstance(with_block, dict):
            continue
        ref = str(with_block.get("ref", ""))
        if PR_HEAD_REF.search(ref) or (WORKFLOW_RUN_REF.search(ref) and not pinned):
            return True
    return False


def _own_checkout(step: dict) -> tuple[str, str] | None:
    """``(directory, ref)`` for an `actions/checkout` of THIS repository with a
    readable `path:`, else None."""
    uses = step.get("uses")
    if not is_checkout_uses(uses):
        return None
    with_block = step.get("with") if isinstance(step.get("with"), dict) else {}
    repository = str(with_block.get("repository") or "")
    if repository and "github.repository" not in repository:
        return None
    where = _workspace_dir(with_block.get("path"))
    return None if where is None else (where, str(with_block.get("ref") or ""))


def _tree_holding(path: str, trees: dict[str, bool]) -> bool:
    """True when the deepest checkout that holds PATH is untrusted."""
    holders = [d for d in trees if d == "." or path == d or path.startswith(d + "/")]
    return trees[max(holders, key=len)] if holders else False


def _names_a_fixed_branch(ref: str) -> bool:
    """True when REF is the default branch's context or a literal the PR cannot move."""
    if "${{" not in ref:
        return bool(ref) and not _MERGE_REF.search(ref)
    return "github.event.repository.default_branch" in ref


def merge_ref_executions(doc: dict, cfg: dict) -> tuple[int | None, list[str]]:
    """The executions a `pull_request` job runs from the PR's merge commit before
    it re-checks out a fixed branch, with the first one's line.
    """
    if not has_trigger(doc, "pull_request"):
        return None, []
    if "pull_request" not in job_admitted_events(cfg.get("if"), declared_events(doc)):
        return None, []
    line, forms, pending = None, [], []
    trees: dict[str, bool] = {}
    for step in _steps(cfg):
        checkout = _own_checkout(step)
        if checkout is None:
            pending += [
                (step.get(LINE_KEY), label)
                for label, where in step_execution_dirs(step)
                if _tree_holding(where, trees)
            ]
            continue
        where, ref = checkout
        if _names_a_fixed_branch(ref):
            for at, label in pending:
                line = at if line is None else line
                if label not in forms:
                    forms.append(label)
        untrusted = not ref or bool(_MERGE_REF.search(ref))
        trees[where] = untrusted
        if not untrusted:
            pending = []
    return line, forms


def _secret_names(value: object) -> set[str]:
    """Every ``secrets.NAME`` in the keys and values of VALUE (recursively)."""
    if isinstance(value, dict):
        parts = [
            _secret_names(part)
            for key, val in value.items()
            if key != LINE_KEY
            for part in (key, val)
        ]
    elif isinstance(value, list):
        parts = [_secret_names(item) for item in value]
    else:
        return {m.group("name") for m in _SECRET_REF.finditer(str(value))}
    return set().union(set(), *parts)


def live_secrets(doc: dict, cfg: dict) -> set[str]:
    """The secrets readable by code running in this job, by name. A writable
    ``GITHUB_TOKEN`` counts, named or not.
    """
    names = _secret_names(doc.get("env"))
    names |= _secret_names(cfg.get("env"))
    for step in _steps(cfg):
        names |= _secret_names(step.get("env"))
        names |= _secret_names(step.get("with"))
    if str(cfg.get("secrets")) == "inherit":
        names.add("inherit (all repository secrets)")
    names |= _secret_names(cfg.get("secrets"))
    perms = cfg["permissions"] if "permissions" in cfg else doc.get("permissions")
    if _trusted_base._grants_write(perms):
        names.add(_DEFAULT_TOKEN)
    else:
        names.discard(_DEFAULT_TOKEN)
    return names


def _opted_out(block: str) -> bool:
    """True when the job's own block carries a reason-bearing opt-out in its
    `yaml_script_view`."""
    return any(_ALLOW_RE.search(line) for line in yaml_script_view(block))


HEAD_SOURCE = "checks out untrusted (pull-request head) content"
MERGE_SOURCE = (
    "stages the pull request's merge commit, re-checks out a fixed branch only later,"
)


def analyze(doc: object, already_reported: frozenset[str] = frozenset()) -> list[tuple]:
    """Every violating job as ``(job_name, first_step_line, forms, secrets, source)``.

    ALREADY_REPORTED names the jobs ``check_trusted_base`` reports for this file;
    they are skipped so one job never yields two findings for one hole."""
    if not isinstance(doc, dict):
        return []
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []
    violations = []
    for name, cfg in jobs.items():
        if not isinstance(cfg, dict) or str(name) in already_reported:
            continue
        secrets = live_secrets(doc, cfg)
        if not secrets:
            continue
        forms: list[str] = []
        line = None
        source = HEAD_SOURCE
        if job_checks_out_untrusted(cfg):
            for step in _steps(cfg):
                labels = [lb for lb in step_executions(step) if lb not in forms]
                if labels and line is None:
                    line = step.get(LINE_KEY)
                forms += labels
        else:
            line, forms = merge_ref_executions(doc, cfg)
            source = MERGE_SOURCE
        if forms:
            violations.append((str(name), line, forms, sorted(secrets), source))
    return violations


def _message(name: str, forms: list[str], secrets: list[str], source: str) -> str:
    return (
        f"job '{name}' {source} AND "
        f"executes code resolved from that checkout — {', '.join(forms)} — while "
        f"these secrets are live in the job: {', '.join(secrets)}. The PR author "
        "rewrites those bytes, so they run with the credentials above; and because "
        "an attacker step can write $GITHUB_ENV/$GITHUB_PATH, every LATER step in "
        "the job is compromised too (staging a trusted copy under $RUNNER_TEMP "
        "does not rescue it — same uid, same PATH). Move the credential into a "
        "separate job that never touches the untrusted tree, or stop executing "
        f"workspace-resolved code here. Opt out with '# {ALLOW}: <reason>' in the "
        "job block."
    )


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """(line, message) for every violation in PATH. A file that PyYAML cannot
    parse is a finding."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = yaml.load(text, Loader=_LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify that "
                "untrusted checkouts are not executed with secrets in the job — "
                "fix the syntax (or run actionlint) and re-check.",
            )
        ]
    already = frozenset(_trusted_base.reported_job_names(doc, text))
    blocks = _job_blocks(text)
    out: list[tuple[int | None, str]] = []
    for name, line, forms, secrets, source in analyze(doc, already):
        block = blocks.get(name)
        if block and _opted_out(block[1]):
            continue
        out.append(
            (line or (block[0] if block else 1), _message(name, forms, secrets, source))
        )
    return out


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    return report_workflow_findings(
        workflow_files(),
        REPO_ROOT,
        check_file,
        unparseable=(PathologicalInputError,),
    )


if __name__ == "__main__":
    sys.exit(main())
