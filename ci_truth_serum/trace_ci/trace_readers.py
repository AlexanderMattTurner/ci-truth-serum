"""Find the CI files of a repository, and read the steps that each CI job runs."""

import fnmatch
import posixpath
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NamedTuple, Protocol

import yaml
from identify import identify

from .trace_model import CiStep, Image, TraceError
from .trace_shell import posix_shell

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_workflow import is_checkout_uses  # noqa: E402,I001  # pylint: disable=wrong-import-position


# CI configuration files, by path. The globs are the `fileMatch` values of the
# SchemaStore catalog (https://www.schemastore.org/api/json/catalog.json), which
# the YAML language servers use to find these files. `identify` names makefiles,
# Dockerfiles and Jenkinsfiles, but it tags every CI YAML file as plain `yaml`.
CI_GLOBS: dict[str, tuple[str, ...]] = {
    "github-actions": (
        "**/.github/workflows/*.yml",
        "**/.github/workflows/*.yaml",
        "**/.gitea/workflows/*.yml",
        "**/.gitea/workflows/*.yaml",
        "**/.forgejo/workflows/*.yml",
        "**/.forgejo/workflows/*.yaml",
    ),
    "circleci": ("**/.circleci/config.yml",),
    "gitlab-ci": (
        "**/.gitlab-ci.yml",
        "**/.gitlab-ci.yaml",
        "**/*.gitlab-ci.yml",
        "**/*.gitlab-ci.yaml",
    ),
    "azure-pipelines": ("azure-pipelines.yml", "azure-pipelines.yaml"),
    "bitbucket-pipelines": ("bitbucket-pipelines.yml",),
    "buildkite": (
        "buildkite.yml",
        "buildkite.yaml",
        "**/.buildkite/pipeline.yml",
        "**/.buildkite/pipeline.yaml",
        "**/.buildkite/pipeline.*.yml",
        "**/.buildkite/pipeline.*.yaml",
    ),
    "drone": (".drone.yml",),
    "travis": (".travis.yml",),
    "appveyor": ("appveyor.yml",),
    "cirrus": (".cirrus.yml",),
    "woodpecker": ("**/.woodpecker.yml", "**/.woodpecker.yaml"),
}

# CircleCI runs a step with this shell when the step and its job name none.
CIRCLECI_DEFAULT_SHELL = "/bin/bash -eo pipefail"
WINDOWS_SHELL = "powershell.exe"
# A GitHub Actions `${{ … }}` or a CircleCI `<< … >>` template expression. A
# CircleCI name always holds a dot (`parameters.x`), so `cat <<EOF >> f` is no match.
CI_EXPRESSION = re.compile(r"\$\{\{.*?\}\}|<<\s*\w+(?:\.[\w-]+)+\s*>>")
CI_PLACEHOLDER = "${CTS_CI_EXPRESSION}"


def _glob_match(path: str, pattern: str) -> bool:
    """Whether PATH matches PATTERN, where a leading `**/` matches zero or more
    directories. `fnmatch` alone lets `*` cross a `/`, so each side is split."""
    if pattern.startswith("**/"):
        tail = pattern[3:].split("/")
        parts = path.split("/")
        return len(parts) >= len(tail) and all(
            fnmatch.fnmatchcase(p, t) for p, t in zip(parts[-len(tail) :], tail)
        )
    parts, pat = path.split("/"), pattern.split("/")
    return len(parts) == len(pat) and all(
        fnmatch.fnmatchcase(p, t) for p, t in zip(parts, pat)
    )


def discover(files: Sequence[str]) -> dict[str, list[str]]:
    """The CI files in FILES, keyed by CI system, plus `make` and `dockerfile`."""
    found: dict[str, list[str]] = {}
    for path in files:
        for kind, globs in CI_GLOBS.items():
            if any(_glob_match(path, g) for g in globs):
                found.setdefault(kind, []).append(path)
        tags = identify.tags_from_filename(path)
        if "makefile" in tags:
            found.setdefault("make", []).append(path)
        if "dockerfile" in tags:
            found.setdefault("dockerfile", []).append(path)
        if "jenkins" in tags:
            found.setdefault("jenkins", []).append(path)
    return found


def _pairs(node: yaml.MappingNode) -> list[tuple[str, yaml.Node]]:
    """The keys and values of NODE, with each `<<: *anchor` merged in.

    `yaml.compose` leaves merge keys as they are written. PyYAML's own
    `flatten_mapping` merges them, and it puts the merged pairs first, so the
    LAST pair of a key is the value that a YAML loader gives it."""
    yaml.SafeLoader("").flatten_mapping(node)
    return [(k.value, v) for k, v in node.value if isinstance(k, yaml.ScalarNode)]


def _child(node: yaml.Node | None, key: str) -> yaml.Node | None:
    if not isinstance(node, yaml.MappingNode):
        return None
    return dict(_pairs(node)).get(key)


def _items(node: yaml.Node | None) -> list[tuple[str, yaml.Node]]:
    if not isinstance(node, yaml.MappingNode):
        return []
    return list(dict(_pairs(node)).items())


def _seq(node: yaml.Node | None) -> list[yaml.Node]:
    return list(node.value) if isinstance(node, yaml.SequenceNode) else []


def _scalar(node: yaml.Node | None) -> str | None:
    return node.value if isinstance(node, yaml.ScalarNode) else None


def scalar_lines(node: yaml.ScalarNode) -> tuple[int, ...]:
    """The source line of each line of NODE's value.

    Only a literal block (`|`) keeps its lines as written. Any other style can
    fold lines together, so each line of it maps to the line where it starts."""
    count = max(len(node.value.splitlines()), 1)
    if node.style == "|":
        first = node.start_mark.line + 2
        return tuple(range(first, first + count))
    return (node.start_mark.line + 1,) * count


# The variables that each CI system sets in every job.
CIRCLECI_ENV = {"CI": "true", "CIRCLECI": "true"}
GITHUB_ENV = {"CI": "true", "GITHUB_ACTIONS": "true"}
# The directory that GitHub runs a job in. Only paths relative to the checkout
# leave the readers, so any absolute name serves.
GITHUB_WORKSPACE = "/github/workspace"
# GitHub runs a step with this shell when the step and its defaults name none.
# It runs the `bash` and `sh` keywords with these options.
GITHUB_DEFAULT_SHELL = "bash -e {0}"
GITHUB_WINDOWS_SHELL = "pwsh"
GITHUB_SHELLS = {
    "bash": "bash --noprofile --norc -eo pipefail {0}",
    "sh": "sh -e {0}",
}


def _env(node: yaml.Node | None) -> dict[str, str]:
    """The variables of an `env:` or `environment:` mapping that have a literal
    value. A value with an expansion or a CI template expression is known only
    in CI, so the variable is left out."""
    return {
        k: v.value
        for k, v in _items(node)
        if isinstance(v, yaml.ScalarNode)
        and "$" not in v.value
        and not CI_EXPRESSION.search(v.value)
    }


@dataclass(frozen=True)
class _Job:
    """What a CI job gives each of its steps: the SHELL and DIRECTORY of a step
    that names none, the CHECKOUT directory that holds the code, and the ENV.
    DIRECTORY and CHECKOUT are absolute, or None when trace-ci cannot know
    them. LINT is whether the content lints read the steps of the job."""

    source: str
    name: str
    shell: str
    directory: str | None
    checkout: str | None
    env: dict[str, str]
    lint: bool


class _Run(NamedTuple):
    """A `run:` step, with the defaults of its job applied. DIRECTORY is
    absolute, or None when trace-ci cannot know it."""

    command: yaml.Node | None
    line: int
    shell: str
    directory: str | None
    env: yaml.Node | None


class _Call(NamedTuple):
    """A step that runs the step list STEPS of the file SOURCE: a CircleCI
    command or a local GitHub composite action, which NAME names."""

    name: str
    source: str
    steps: yaml.Node | None


class _ReadStep(Protocol):
    """Turns one step of a CI file into the runs and calls that it holds."""

    def __call__(self, entry: yaml.Node) -> list[_Run | _Call]: ...


def _job_steps(
    job: _Job,
    source: str,
    entries: yaml.Node | None,
    read: _ReadStep,
    calling: tuple[str, ...] = (),
) -> list[CiStep]:
    """The steps of JOB in the step list ENTRIES of SOURCE. A call runs where a
    job calls it, with the job's shell, directory and environment, so its
    steps are read at each call. CALLING names the calls that ENTRIES is
    inside, so a call to itself stops the trace instead of looping."""
    steps: list[CiStep] = []
    for entry in _seq(entries):
        for item in read(entry):
            if isinstance(item, _Run):
                steps.append(_ci_step(job, source, item))
                continue
            if item.name in calling:
                raise TraceError(
                    f"{source}: {item.name!r} calls itself, "
                    f"through {' -> '.join((*calling, item.name))}"
                )
            steps += _job_steps(
                job, item.source, item.steps, read, (*calling, item.name)
            )
    return steps


def _ci_step(job: _Job, source: str, run: _Run) -> CiStep:
    """The step RUN of JOB, which the file SOURCE holds."""
    if not isinstance(run.command, yaml.ScalarNode):
        raise TraceError(
            f"{source}:{run.line}: this `run:` step has no "
            "command string, so trace-ci cannot read what it runs"
        )
    directory = (
        None
        if run.directory is None or job.checkout is None
        else _inside(posixpath.relpath(run.directory, job.checkout))
    )
    return CiStep(
        source,
        job.name,
        run.shell,
        run.command.value,
        scalar_lines(run.command),
        directory,
        lint=job.lint and posix_shell(run.shell),
        env=tuple((job.env | _env(run.env)).items()),
    )


def _image(source: str, job: str, node: yaml.Node | None) -> list[Image]:
    """The image that NODE names for JOB, or none when NODE is not a literal
    image name."""
    if (
        not isinstance(node, yaml.ScalarNode)
        or "$" in node.value
        or CI_EXPRESSION.search(node.value)
    ):
        return []
    return [Image(source, job, node.value, node.start_mark.line + 1)]


def _ci_path(path: str, base: str | None) -> str | None:
    """PATH as an absolute path, where `~` stays the first part (`/~/project`).
    A relative PATH is read from BASE. None when PATH has an expansion, or is
    relative and BASE is None."""
    if "$" in path:
        return None
    if path == "~" or path.startswith("~/"):
        return posixpath.normpath("/" + path)
    if path.startswith("/"):
        return posixpath.normpath(path)
    return None if base is None else posixpath.normpath(posixpath.join(base, path))


def _inside(path: str) -> str | None:
    """PATH, relative to the checkout, normalised. None when it leaves the
    checkout, is absolute, or has an expansion. The checkout itself is ""."""
    path = posixpath.normpath(path)
    if "$" in path or path.startswith(("/", "~", "..")):
        return None
    return "" if path == "." else path


def circleci_steps(
    text: str, source: str, repo: Path, notes: list[str]
) -> tuple[list[CiStep], list[Image]]:
    """The `run:` steps and the job images of a CircleCI configuration.

    A reusable command under `commands:` is a call (see `_job_steps`). The
    steps of a `when` or an `unless` step are read as steps that run. A job
    takes its images, shell, directory and environment from the `executors:`
    entry that it names, and its own keys win. An executor from an orb is not
    in the file, so trace-ci cannot read it, and it says so in NOTES. A Windows
    job runs PowerShell unless it names a shell. REPO is not read: every
    reader takes it."""
    del repo
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    commands = dict(_items(_child(root, "commands")))
    executors = dict(_items(_child(root, "executors")))
    windows_orbs = {
        alias
        for alias, orb in _items(_child(root, "orbs"))
        if (_scalar(orb) or "").startswith("circleci/windows@")
    }
    steps: list[CiStep] = []
    images: list[Image] = []
    for name, body in _items(_child(root, "jobs")):
        executor_name = _scalar(_child(body, "executor")) or _scalar(
            _child(_child(body, "executor"), "name")
        )
        executor = executors.get(executor_name)
        if executor_name is not None and executor is None:
            notes.append(
                f"{source}: job {name!r} runs on the executor {executor_name!r}, "
                "which is not in this file (an orb executor), so trace-ci "
                "cannot read its images, and it reads its steps with the "
                "default shell of the job"
            )
        directory = _ci_path(
            _scalar(_job_field(body, executor, "working_directory")) or "~/project",
            None,
        )
        windows = _windows_job(body, executor, executor_name, windows_orbs)
        job = _Job(
            source,
            name,
            _scalar(_job_field(body, executor, "shell"))
            or (WINDOWS_SHELL if windows else CIRCLECI_DEFAULT_SHELL),
            directory,
            _circleci_checkout(body, directory),
            CIRCLECI_ENV
            | _env(_child(executor, "environment"))
            | _env(_child(body, "environment")),
            lint=True,
        )
        for entry in _seq(_job_field(body, executor, "docker")):
            images += _image(source, name, _child(entry, "image"))
        steps += _job_steps(
            job, source, _child(body, "steps"), partial(_circleci_step, job, commands)
        )
    return steps, images


def _windows_job(
    job: yaml.Node,
    executor: yaml.Node | None,
    executor_name: str | None,
    windows_orbs: set[str],
) -> bool:
    """Whether the CircleCI JOB runs on Windows: a Windows resource class or
    machine image of the job or its EXECUTOR, or an executor of an orb that
    WINDOWS_ORBS names (the aliases of `circleci/windows`)."""
    resource_class = _scalar(_job_field(job, executor, "resource_class")) or ""
    image = _scalar(_child(_job_field(job, executor, "machine"), "image")) or ""
    orb, slash, _ = (executor_name or "").partition("/")
    return (
        resource_class.startswith("windows.")
        or image.startswith("windows-")
        or (bool(slash) and orb in windows_orbs)
    )


def _job_field(
    job: yaml.Node, executor: yaml.Node | None, key: str
) -> yaml.Node | None:
    """The KEY of a CircleCI JOB, or of its EXECUTOR when the job has none."""
    own = _child(job, key)
    return own if own is not None else _child(executor, key)


def _circleci_step(
    job: _Job, commands: dict[str, yaml.Node], entry: yaml.Node
) -> list[_Run | _Call]:
    """The runs and calls in the CircleCI step ENTRY of JOB."""
    pairs = (
        [(entry.value, None)] if isinstance(entry, yaml.ScalarNode) else _items(entry)
    )
    found: list[_Run | _Call] = []
    for key, value in pairs:
        if key == "run":
            found.append(_circleci_run(job, value, entry.start_mark.line + 1))
        elif key in ("when", "unless"):
            for inner in _seq(_child(value, "steps")):
                found += _circleci_step(job, commands, inner)
        elif key in commands:
            found.append(_Call(key, job.source, _child(commands[key], "steps")))
    return found


def _circleci_run(job: _Job, run: yaml.Node, line: int) -> _Run:
    """The `run:` step whose value is RUN, on LINE of JOB. A relative
    `working_directory` is read from the job's directory."""
    if not isinstance(run, yaml.MappingNode):
        return _Run(run, line, job.shell, job.directory, None)
    wd = _scalar(_child(run, "working_directory"))
    return _Run(
        _child(run, "command"),
        line,
        _scalar(_child(run, "shell")) or job.shell,
        job.directory if wd is None else _ci_path(wd, job.directory),
        _child(run, "environment"),
    )


def _circleci_checkout(job: yaml.Node, job_dir: str | None) -> str | None:
    """Where JOB's `checkout` step puts the code. Its `path` is read from the
    job's directory, and the job's directory is the default. A job without a
    `checkout` step finds the code in `~/project`, the default checkout path."""
    for step in _seq(_child(job, "steps")):
        if _scalar(step) == "checkout":
            return job_dir
        if isinstance(step, yaml.MappingNode) and _child(step, "checkout") is not None:
            path = _scalar(_child(_child(step, "checkout"), "path"))
            return job_dir if path is None else _ci_path(path, job_dir)
    return "/~/project"


def workflow_steps(
    text: str, source: str, repo: Path, notes: list[str]
) -> tuple[list[CiStep], list[Image]]:
    """The `run:` steps and the job images of a GitHub Actions workflow.

    A step takes its shell and directory from the `defaults.run` of its job,
    and then of the workflow. A relative directory is read from the
    workspace. A job on a Windows runner runs `pwsh` unless it names a shell.
    A local composite action (`uses: ./dir`) in REPO is a call (see
    `_job_steps`). A remote action is code from another repository, so
    trace-ci does not read it, and it says so in NOTES for a local action
    that is not composite. The lints of this pack read the steps of a
    workflow already, so the content lints do not read them again."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    top_run = _child(_child(root, "defaults"), "run")
    top_env = GITHUB_ENV | _env(_child(root, "env"))
    steps: list[CiStep] = []
    images: list[Image] = []
    for name, body in _items(_child(root, "jobs")):
        job_run = _child(_child(body, "defaults"), "run")
        shell, wd = (
            _scalar(_child(job_run, key)) or _scalar(_child(top_run, key))
            for key in ("shell", "working-directory")
        )
        job = _Job(
            source,
            name,
            _github_shell(shell, _github_windows(_child(body, "runs-on"))),
            _ci_path(wd or ".", GITHUB_WORKSPACE),
            _github_checkout(_child(body, "steps")),
            top_env | _env(_child(body, "env")),
            lint=False,
        )
        services = [v for _, v in _items(_child(body, "services"))]
        for node in (_child(body, "container"), *services):
            image = node if isinstance(node, yaml.ScalarNode) else _child(node, "image")
            images += _image(source, name, image)
        steps += _job_steps(
            job,
            source,
            _child(body, "steps"),
            partial(_github_step, repo, job, notes),
        )
    return steps, images


def _github_shell(name: str | None, windows: bool = False) -> str:
    """The command that runs a step whose `shell:` is NAME, or that names none.
    A name that is not a keyword is a command already."""
    if name is None:
        return GITHUB_WINDOWS_SHELL if windows else GITHUB_DEFAULT_SHELL
    return GITHUB_SHELLS.get(name, name)


def _github_windows(runs_on: yaml.Node | None) -> bool:
    """Whether a job whose `runs-on:` is RUNS_ON runs on a Windows runner."""
    labels = [runs_on] if isinstance(runs_on, yaml.ScalarNode) else _seq(runs_on)
    return any((_scalar(label) or "").lower().startswith("windows") for label in labels)


def _github_checkout(steps: yaml.Node | None) -> str | None:
    """Where the first `actions/checkout` step of this repository puts the code:
    its `path`, read from the workspace. A job without one has the workspace."""
    for step in _seq(steps):
        given = _child(step, "with")
        if (
            is_checkout_uses(_scalar(_child(step, "uses")))
            and _child(given, "repository") is None
        ):
            return _ci_path(_scalar(_child(given, "path")) or ".", GITHUB_WORKSPACE)
    return GITHUB_WORKSPACE


def _github_step(
    repo: Path, job: _Job, notes: list[str], entry: yaml.Node
) -> list[_Run | _Call]:
    """The run or the call in the GitHub step ENTRY of JOB."""
    line = entry.start_mark.line + 1
    run = _child(entry, "run")
    if run is not None:
        shell = _scalar(_child(entry, "shell"))
        wd = _scalar(_child(entry, "working-directory"))
        return [
            _Run(
                run,
                line,
                job.shell if shell is None else _github_shell(shell),
                job.directory if wd is None else _ci_path(wd, GITHUB_WORKSPACE),
                _child(entry, "env"),
            )
        ]
    uses = _scalar(_child(entry, "uses")) or ""
    if not uses.startswith("./"):
        return []
    directory = _inside(uses)
    found = [
        posixpath.join(directory, name)
        for name in ("action.yml", "action.yaml")
        if directory is not None and (repo / directory / name).is_file()
    ]
    if not found:
        raise TraceError(
            f"{job.source}:{line}: the local action {uses!r} has no action.yml "
            "in the repository, so trace-ci cannot read its steps"
        )
    action = yaml.compose(
        (repo / found[0]).read_text(encoding="utf-8"), Loader=yaml.SafeLoader
    )
    runs = _child(action, "runs")
    using = _scalar(_child(runs, "using"))
    if using != "composite":
        notes.append(
            f"{job.source}:{line}: the local action {uses!r} runs with "
            f"`using: {using}`, so trace-ci does not read what it runs"
        )
        return []
    return [_Call(found[0], found[0], _child(runs, "steps"))]


# The CI systems whose steps this tool reads, and the reader of each.
READERS = {"circleci": circleci_steps, "github-actions": workflow_steps}
FOLLOWED = frozenset(READERS)


def ci_shell_text(command: str) -> str:
    """COMMAND with each CI template expression (`${{ … }}`, `<< … >>`) made a
    shell expansion. The CI system fills them in before the shell runs, so the
    shell grammar must not read `<<` as a heredoc. The length of each line can
    change, but no line is added or removed."""
    return CI_EXPRESSION.sub(lambda _: CI_PLACEHOLDER, command)
