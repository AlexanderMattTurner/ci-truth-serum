"""The `--fix` mode of the two SHA-pin checks. Only the upstream repository knows
which tags point at a pinned commit, so the fix asks `git ls-remote --tags` and
never takes a version from a comment. An edit changes only a SHA or a version."""

import argparse
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple, Protocol

from packaging.version import InvalidVersion, Version

# `# v1`, `# v1.2`, `# v1.2.3`, with any text after it (`# v6.0.2 # zizmor: x`).
VERSION_COMMENT = re.compile(r"#\s*(?P<version>v\d+(?:\.\d+){0,2})(?:\s|$|#)")
_SHA = re.compile(r"[0-9a-f]{40}")
_GITHUB_NAME = re.compile(r"(?!\.\.?$)[\w.-]+")
Texts = list[tuple[str, str]]


class Edit(NamedTuple):
    """Put NEW in place of the characters from START to END of a text."""

    start: int
    end: int
    new: str


class LsRemote(Protocol):
    def __call__(self, url: str) -> str: ...


def git_ls_remote_tags(url: str) -> str:
    """The stdout of `git ls-remote --tags URL`. A failure or a hang raises."""
    # GIT_TERMINAL_PROMPT=0: a private repository fails at once, with no prompt.
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    argv = ["git", "ls-remote", "--tags", url]
    return subprocess.run(
        argv, stdout=subprocess.PIPE, text=True, check=True, env=env, timeout=60
    ).stdout


def parse_ls_remote(output: str) -> dict[str, str]:
    """Each tag in OUTPUT mapped to its commit; a malformed line raises. An
    annotated tag names its tag object, then its commit on a `^{}` line."""
    direct: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in output.splitlines():
        sha, tab, ref = line.partition("\t")
        if not tab or not _SHA.fullmatch(sha) or not ref.startswith("refs/tags/"):
            raise ValueError(f"not a `git ls-remote --tags` line: {line!r}")
        name = ref.removeprefix("refs/tags/")
        (peeled if name.endswith("^{}") else direct)[name.removesuffix("^{}")] = sha
    return {**direct, **peeled}


def release_version(tag: str) -> Version | None:
    """The version that TAG names when TAG is a release tag, else None."""
    try:
        version = Version(tag)
    except InvalidVersion:
        return None
    # `base_version` drops a pre-, post- or local part, so `v7.0.1rc1` fails.
    if len(version.release) > 3 or tag != f"v{version.base_version}":
        return None
    return version


def most_specific(tags: Iterable[str]) -> str | None:
    """The release tag in TAGS with the most version parts, else None."""
    ranked = [
        (len(version.release), version, tag)
        for tag in tags
        if (version := release_version(tag)) is not None
    ]
    return max(ranked)[2] if ranked else None


def repo_url(action: str) -> str:
    """The GitHub URL of ACTION (`owner/repo[/path]`); another name raises."""
    owner, repo = action.split("/")[:2]
    # `../x` would name some other repository on github.com.
    if not (_GITHUB_NAME.fullmatch(owner) and _GITHUB_NAME.fullmatch(repo)):
        raise ValueError(f"`{action}` names no https://github.com/ repository")
    return f"https://github.com/{owner}/{repo}"


class TagIndex:
    """The tags of each action repository, read once for each repository."""

    def __init__(self, actions: Iterable[str], ls_remote: LsRemote) -> None:
        urls = sorted({repo_url(action) for action in actions})
        self._tags = {url: parse_ls_remote(ls_remote(url)) for url in urls}

    def tags_at(self, action: str, sha: str) -> list[str]:
        """Every tag of ACTION's repository that points at the commit SHA."""
        tags = self._tags[repo_url(action)].items()
        return sorted(name for name, commit in tags if commit == sha)


def version_comment_edit(text: str, comments: str, start: int, tag: str) -> Edit:
    """The edit that sets the version comment after offset START of TEXT to TAG.
    COMMENTS is `yaml_comment_text(TEXT)`; with no version comment, `# TAG` goes
    before the first comment, or at the end of the line."""
    rest = (text[start:].splitlines() or [""])[0]
    line_comments = comments[start : start + len(rest)]
    if version := VERSION_COMMENT.search(line_comments):
        return Edit(start + version.start(1), start + version.end(1), tag)
    if (first_hash := line_comments.find("#")) >= 0:
        return Edit(start + first_hash, start + first_hash, f"# {tag} ")
    end = start + len(rest.rstrip(" \t"))
    return Edit(end, end, f" # {tag}")


def apply_edits(text: str, edits: Iterable[Edit]) -> str:
    """TEXT with each edit done. Edits that overlap raise ValueError."""
    out: list[str] = []
    done = 0
    for start, end, new in sorted(edits):
        if start < done:
            raise ValueError(f"overlapping edits at offset {start}")
        out += [text[done:start], new]
        done = end
    return "".join(out) + text[done:]


class PinFix(NamedTuple):
    texts: Texts
    rewrites: list[str]
    unfixed: list[str]


class CheckFiles(Protocol):
    def __call__(self, texts: Texts) -> list: ...


class FixFiles(Protocol):
    def __call__(self, texts: Texts, ls_remote: LsRemote) -> PinFix: ...


class PinCheck(NamedTuple):
    """One pin check, as `run_pin_check` drives it. SUMMARY takes `{n}`."""

    check_files: CheckFiles
    fix_files: FixFiles
    summary: str


def _replace(path: Path, text: str) -> None:
    """Put TEXT in the file that PATH names, in one rename, with its old mode. A
    tier runs both pin checks at once: two writes in place can mix their bytes,
    but with a rename the last one wins, and the next run redoes the lost fix."""
    target = path.resolve()
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=target.parent, delete=False
    ) as handle:
        handle.write(text)
    shutil.copymode(target, handle.name)
    os.replace(handle.name, target)


def run_pin_check(
    check: PinCheck,
    root: Path,
    paths: list[Path],
    argv: list[str] | None,
    ls_remote: LsRemote,
) -> None:
    """The CLI of a pin check. It exits 1 on a finding, or when `--fix` changed a
    file or could not fix a pin, so pre-commit stops for a new `git add`."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--fix", action="store_true", help="ask `git ls-remote`")
    parser.add_argument("paths", nargs="*", help="ignored: the check reads all")
    fix = parser.parse_args(argv).fix
    texts = []
    for path in paths:
        # newline="" keeps a `\r\n`, so a rewrite changes no other byte.
        with open(path, encoding="utf-8", newline="") as handle:
            texts.append((str(path.relative_to(root)), handle.read()))
    result = check.fix_files(texts, ls_remote) if fix else PinFix(texts, [], [])
    for (path, old), (_path, new) in zip(texts, result.texts):
        if new != old:
            _replace(root / path, new)
    for message in result.rewrites + result.unfixed:
        print(message)
    if result.rewrites:
        print(f"\n--fix rewrote {len(result.rewrites)} pin(s). Review and stage them.")
    violations = check.check_files(result.texts)
    for path, line, message in violations:
        print(f"::error file={path},line={line}::{message}")
    if violations:
        print(check.summary.format(n=len(violations)))
    if violations or result.rewrites or result.unfixed:
        raise SystemExit(1)
