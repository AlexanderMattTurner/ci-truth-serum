"""Ask git which release tags name the commit that a GitHub Action pin holds.

The `--fix` mode of `check_pin_comment_truth` and of `check_divergent_action_pins`
uses this module. A pin such as `uses: actions/checkout@<sha> # v6` names a
commit, and only the upstream repository knows which tags point at that commit.
`git ls-remote --tags` asks the repository, so this module never guesses a
version from the comment text.

An annotated tag is a separate object that points at a commit. `git ls-remote`
gives the object on one line and the commit on a second line that ends in
`^{}`. The module reads the commit from the second line.

A release tag is a tag that a pin comment can carry: `v7`, `v7.0` or `v7.0.1`.
`packaging.version` parses each tag, and the module keeps only the tags that
spell their version in that form. The most specific release tag has the most
version parts, so `v7.0.1` wins over `v7.0` and `v7`. The module also edits the
version comment on a line and keeps every other character of the file.
"""

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, Protocol

from packaging.version import InvalidVersion, Version

# The version comment a SHA pin carries: `# v1`, `# v1.2`, `# v1.2.3`, with any
# text after it (`# v6.0.2 # zizmor: ignore[...]`).
VERSION_COMMENT = re.compile(r"#\s*(?P<version>v\d+(?:\.\d+){0,2})(?:\s|$|#)")

# A remote that does not answer must not stop a commit hook forever, so the call
# has a time limit. TimeoutExpired propagates.
LS_REMOTE_TIMEOUT = 60

_PEELED = "^{}"
_TAG_PREFIX = "refs/tags/"
_SHA = re.compile(r"[0-9a-f]{40}")


class LsRemote(Protocol):
    """Gives the stdout of `git ls-remote --tags URL`."""

    def __call__(self, url: str) -> str: ...


def git_ls_remote_tags(url: str) -> str:
    """The stdout of `git ls-remote --tags URL`. A failure of git raises."""
    # GIT_TERMINAL_PROMPT=0: a missing or private repository fails at once
    # instead of a wait for a password that nobody types.
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", "ls-remote", "--tags", url],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        env=env,
        timeout=LS_REMOTE_TIMEOUT,
    ).stdout


def parse_ls_remote(output: str) -> dict[str, str]:
    """Each tag name in OUTPUT of `git ls-remote --tags`, mapped to its commit.

    The commit of an annotated tag comes from its `^{}` line, in any order of
    lines. A line in another shape raises ValueError.
    """
    direct: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in output.splitlines():
        sha, tab, ref = line.partition("\t")
        if not tab or not _SHA.fullmatch(sha) or not ref.startswith(_TAG_PREFIX):
            raise ValueError(f"not a `git ls-remote --tags` line: {line!r}")
        name = ref[len(_TAG_PREFIX) :]
        if name.endswith(_PEELED):
            peeled[name[: -len(_PEELED)]] = sha
        else:
            direct[name] = sha
    return {**direct, **peeled}


def release_version(tag: str) -> Version | None:
    """The version that TAG names when TAG is a release tag, else None."""
    try:
        version = Version(tag)
    except InvalidVersion:
        # A tag such as `latest` or `node20` names no release.
        return None
    # `base_version` drops a pre-release, post-release or local part, so this
    # keeps only `v` followed by the plain version that a pin comment can carry.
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
    """The clone URL of the repository that holds ACTION (`owner/repo[/path]`)."""
    owner, repo = action.split("/")[:2]
    return f"https://github.com/{owner}/{repo}"


class TagIndex:
    """The tags of each action repository, read once for each repository."""

    def __init__(self, actions: Iterable[str], ls_remote: LsRemote) -> None:
        urls = sorted({repo_url(action) for action in actions})
        # The calls wait on the network, so they run at the same time.
        with ThreadPoolExecutor(max_workers=8) as pool:
            outputs = list(pool.map(ls_remote, urls))
        self._tags = {
            url: parse_ls_remote(output) for url, output in zip(urls, outputs)
        }

    def tags_at(self, action: str, sha: str) -> list[str]:
        """Every tag of ACTION's repository that points at the commit SHA."""
        tags = self._tags[repo_url(action)]
        return sorted(name for name, commit in tags.items() if commit == sha)


class Edit(NamedTuple):
    """Put NEW in place of the characters from START to END of a text."""

    start: int
    end: int
    new: str


def version_comment_edit(text: str, comments: str, start: int, tag: str) -> Edit:
    """The edit that sets the version comment after offset START of TEXT to TAG.

    COMMENTS is `yaml_comment_text(TEXT)`, so a `#` in a quoted value is not a
    comment. The edit replaces only the version token of a version comment. If
    the line has no version comment, the edit puts `# TAG` in front of the first
    comment, or at the end of the line when the line has no comment.
    """
    rest = (text[start:].splitlines() or [""])[0]
    line_comments = comments[start : start + len(rest)]
    version = VERSION_COMMENT.search(line_comments)
    if version:
        return Edit(
            start + version.start("version"), start + version.end("version"), tag
        )
    first_hash = line_comments.find("#")
    if first_hash >= 0:
        return Edit(start + first_hash, start + first_hash, f"# {tag} ")
    end = start + len(rest.rstrip(" \t"))
    return Edit(end, end, f" # {tag}")


def apply_edits(text: str, edits: Iterable[Edit]) -> str:
    """TEXT with each edit done. Edits that overlap raise ValueError."""
    out: list[str] = []
    done = 0
    for edit in sorted(edits):
        if edit.start < done:
            raise ValueError(f"overlapping edits at offset {edit.start}")
        out += [text[done : edit.start], edit.new]
        done = edit.end
    out.append(text[done:])
    return "".join(out)


class PinFix(NamedTuple):
    """What a `--fix` pass made: each (path, text) of its input with the edits
    done, one line for each rewrite, and one line for each pin it cannot fix."""

    texts: list[tuple[str, str]]
    rewrites: list[str]
    unfixed: list[str]


def read_texts(root: Path, paths: list[Path]) -> list[tuple[str, str]]:
    """(path relative to ROOT, text) for each of PATHS, with line ends as written."""
    texts = []
    for path in paths:
        # newline="" keeps a `\r\n` as it is, so a rewrite changes no other byte.
        with open(path, encoding="utf-8", newline="") as handle:
            texts.append((str(path.relative_to(root)), handle.read()))
    return texts


def _replace(path: Path, text: str) -> None:
    """Put TEXT in the file at PATH in one step, with the mode it had.

    A tier aggregate runs both pin checks at the same time, and both can fix one
    file. Two writes in place can mix their bytes. A rename cannot: the last
    one wins, and the next run applies the fix that it lost. The rename goes to
    the file a symlink names, so the link stays a link.
    """
    target = path.resolve()
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=target.parent, delete=False
    ) as handle:
        handle.write(text)
    shutil.copymode(target, handle.name)
    os.replace(handle.name, target)


def finish_fix(root: Path, before: list[tuple[str, str]], result: PinFix) -> bool:
    """Write each text that RESULT changed under ROOT, and print what it did.

    Returns True when the run must fail: it changed a file, which pre-commit
    must stop for a new `git add`, or it found a pin that it cannot fix.
    """
    for (path, old), (_path, new) in zip(before, result.texts):
        if new != old:
            _replace(root / path, new)
    for message in result.rewrites + result.unfixed:
        print(message)
    if result.rewrites:
        print(f"\n--fix rewrote {len(result.rewrites)} pin(s). Review and stage them.")
    return bool(result.rewrites or result.unfixed)
