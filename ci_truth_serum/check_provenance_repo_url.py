#!/usr/bin/env python3
"""Verify the repo URLs a package publishes match the repo it actually lives in.

An npm publish with provenance signs `GITHUB_REPOSITORY` into its bundle. The
registry rejects the upload (`E422 … Failed to validate repository information`)
when `package.json`'s `repository.url` names another owner/repo. A fork of a
template hits this on its first release.

The publishing repo is `$GITHUB_REPOSITORY`, or else the `origin` remote. The
check flags:

  - a `package.json` `repository` URL, or a `[project.urls]` key such as
    `repository` or `source`, that names another owner/repo after normalization.
    `homepage` is not compared, because docs sites live elsewhere;
  - a workflow that runs `npm publish`/`pnpm publish` with no
    `repository.url` in `package.json`.

A rename leaves `origin` on the old URL. On a mismatch against `origin`, the
check makes one `git ls-remote` call and accepts the name GitHub redirects to.
There is no opt-out. With no manifest, or no publishing repo to compare
against, the check says so on stderr. It ignores the passed file list.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import strip_yaml_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

# [project.urls] keys that name the source repository.
_REPO_URL_KEYS = frozenset({"repository", "source", "source code", "repo"})

_PUBLISH = re.compile(r"\b(?:npm|pnpm)\s+publish\b")

# The files that can declare a repository URL.
_MANIFESTS = ("package.json", "pyproject.toml")


def normalize_repo_url(url: str) -> str | None:
    """OWNER/REPO (lowercased) named by URL, or None. Handles `git+https://`,
    `git@host:owner/repo.git`, `ssh://` and plain https forms."""
    u = url.strip().removeprefix("git+")
    u = re.sub(r"^[a-zA-Z][\w+.-]*://", "", u)  # scheme
    u = re.sub(r"^[^/@]*@", "", u)  # user@ (ssh)
    u = u.replace(":", "/", 1) if "//" not in u and ":" in u.split("/", 1)[0] else u
    parts = [p for p in u.split("/") if p][1:]  # drop host
    if len(parts) < 2:
        return None
    owner, repo = parts[-2], parts[-1]
    repo = repo.removesuffix(".git")
    repo = repo.split("#", 1)[0].split("?", 1)[0]
    if not owner or not repo:
        return None
    return f"{owner}/{repo}".lower()


def origin_repo(repo_root: Path) -> str | None:
    """OWNER/REPO of the `origin` remote, or None."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return normalize_repo_url(proc.stdout.strip())


def env_repo() -> str | None:
    """OWNER/REPO from `$GITHUB_REPOSITORY`, or None when it is not one pair."""
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").strip().partition("/")
    if not owner or not repo or "/" in repo:
        return None
    return f"{owner}/{repo}".lower()


# git prints this when HTTP follows a redirect. `LC_ALL=C` stops git translating it.
_REDIRECT_RE = re.compile(r"^warning: redirecting to (?P<url>\S+)", re.MULTILINE)

# Seconds to wait for that one probe.
_PROBE_TIMEOUT = 15


def redirected_origin_repo(repo_root: Path) -> str | None:
    """OWNER/REPO that the `origin` URL redirects to, or None when it does not
    or the probe cannot run. An ssh remote never redirects, so a rename there
    needs `git remote set-url origin <new URL>`.
    """
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-remote", "--quiet", "origin", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=_PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # The finding stands. The note tells a stale URL from a slow host.
        print(
            f"note: `git ls-remote origin` in {repo_root} did not answer within "
            f"{_PROBE_TIMEOUT}s, so a repository rename cannot be ruled out.",
            file=sys.stderr,
        )
        return None
    match = _REDIRECT_RE.search(proc.stderr)
    return normalize_repo_url(match.group("url")) if match else None


def package_json_repo_url(repo_root: Path) -> str | None:
    """The `repository` URL string from package.json, or None when absent."""
    path = repo_root / "package.json"
    if not path.exists():
        return None
    doc = json.loads(path.read_text(encoding="utf-8"))
    repository = doc.get("repository")
    if isinstance(repository, str):
        return repository
    if isinstance(repository, dict) and isinstance(repository.get("url"), str):
        return repository["url"]
    return None


# One `key = "value"` line inside [project.urls]. Another TOML layout yields no entry.
_TOML_URL_LINE = re.compile(
    r"""^\s*(?P<q>["']?)(?P<key>[\w .-]+)(?P=q)\s*=\s*(?P<vq>["'])(?P<url>[^"']*)(?P=vq)"""
)


def pyproject_repo_urls(repo_root: Path) -> list[tuple[str, str]]:
    """(key, url) for every repository-ish [project.urls] entry in
    pyproject.toml."""
    path = repo_root / "pyproject.toml"
    if not path.exists():
        return []
    entries: list[tuple[str, str]] = []
    in_urls = False
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_urls = stripped == "[project.urls]"
            continue
        if not in_urls:
            continue
        m = _TOML_URL_LINE.match(line)
        if m and m.group("key").strip().lower() in _REPO_URL_KEYS:
            entries.append((m.group("key").strip(), m.group("url")))
    return entries


def has_npm_publish(repo_root: Path) -> bool:
    """True when any workflow/composite action runs `npm publish`/`pnpm publish`.

    Comments are stripped first, so a note that says "npm publish" does not count.
    """
    return any(
        _PUBLISH.search(strip_yaml_comments(path.read_text(encoding="utf-8")))
        for path in _workflow_files(
            repo_root / ".github" / "workflows", repo_root / ".github" / "actions"
        )
    )


def check_repo(repo_root: Path) -> list[str]:
    """Every provenance-URL violation for the repo, as printable messages."""
    if not any((repo_root / name).exists() for name in _MANIFESTS):
        # An empty result here is not a pass, so say so.
        print(
            f"note: {repo_root} has no {' and no '.join(_MANIFESTS)} — "
            "this check scanned nothing.",
            file=sys.stderr,
        )
        return []

    pinned = env_repo()
    origin = pinned or origin_repo(repo_root)
    if origin is None:
        # An empty result here is not a pass, so say so.
        print(
            f"note: {repo_root} has no `origin` remote and no $GITHUB_REPOSITORY "
            "to compare against — this check scanned nothing.",
            file=sys.stderr,
        )
        return []

    accepted = {origin}
    probed = pinned is not None  # $GITHUB_REPOSITORY is final.

    def names_the_repo(named: str | None) -> bool:
        """True when NAMED is the repo that publishes. A first mismatch buys one
        redirect probe."""
        nonlocal probed
        if named in accepted:
            return True
        if probed:
            return False
        probed = True
        renamed = redirected_origin_repo(repo_root)
        if renamed is not None:
            accepted.add(renamed)
        return named in accepted

    def publisher() -> str:
        """The accepted names of the publishing repo, and their source."""
        source = "$GITHUB_REPOSITORY" if pinned else "the origin remote"
        return f"`{'` or `'.join(sorted(accepted))}` ({source})"

    found: list[str] = []
    pkg_url = package_json_repo_url(repo_root)
    if pkg_url is not None:
        named = normalize_repo_url(pkg_url)
        if not names_the_repo(named):
            found.append(
                f"::error file=package.json::repository.url names `{named or pkg_url}` "
                f"but the publishing repo is {publisher()}. npm provenance validates "
                "repository.url against the publishing repo and rejects the upload "
                "(E422) on mismatch — repoint the URL (forks must repoint every "
                "self-referential GitHub URL)."
            )
    elif (repo_root / "package.json").exists() and has_npm_publish(repo_root):
        found.append(
            "::error file=package.json::a workflow runs `npm/pnpm publish` but "
            "package.json has no repository.url — provenance publish dies with "
            f'E422 on the first release. Add: "repository": {{"type": "git", '
            f'"url": "git+https://github.com/{origin}.git"}}'
        )

    for key, url in pyproject_repo_urls(repo_root):
        named = normalize_repo_url(url)
        if not names_the_repo(named):
            found.append(
                f"::error file=pyproject.toml::[project.urls] {key} names "
                f"`{named or url}` but the publishing repo is {publisher()} — "
                "repoint the URL (forks must repoint every self-referential URL)."
            )
    return found


def main() -> int:
    violations = check_repo(REPO_ROOT)
    for message in violations:
        print(message)
    if violations:
        print(f"\nERROR: {len(violations)} provenance-URL violation(s) found.")
        print(
            "A repository URL naming a repo other than the one publishing kills "
            "the release at the registry's provenance validation."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
