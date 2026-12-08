#!/usr/bin/env python3
"""Demand that every Docker base image is pinned to an immutable digest.

A ``FROM`` on a tag (``node:22.3.0``, ``:latest``) lets the registry serve
different bytes under the same name. ``@sha256:<digest>`` makes the base
reproducible. hadolint's DL3006/DL3007 accept any explicit tag, so this check
is stronger. A ``FROM`` needs no digest when it names ``scratch`` or an earlier
``AS <name>`` stage.

Pass ``--fix`` to append, in place, the digest that the registry serves for
each unpinned tag now. Only ``--fix`` reaches the network. It leaves an image
whose digest it cannot fetch untouched and reported.
"""

import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position

_FROM = re.compile(r"^\s*FROM\s+(?P<rest>.+?)\s*$", re.IGNORECASE)
_AS = re.compile(r"\bAS\s+(?P<name>\S+)\s*$", re.IGNORECASE)
# `ARG NAME=default`, the value that a `FROM ${NAME}` resolves to.
_ARG_DEFAULT = re.compile(
    r"^\s*ARG\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>.+?)\s*$", re.IGNORECASE
)
# A FROM ref that is ONLY a build-arg expansion: `${NAME}` or `$NAME`.
_ARG_REF = re.compile(r"^\$\{?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}?$")
# A digest: `sha256:` and exactly 64 lowercase hex chars.
_SHA256_HEX = r"sha256:[0-9a-f]{64}"
# A real digest pin at the end of the ref, so `node@sha256:` with no hex fails.
_DIGEST_PINNED = re.compile(rf"@{_SHA256_HEX}$")


def _stage_names(lines: list[str]) -> set[str]:
    """Names introduced by `FROM … AS <name>`, referenceable by later stages."""
    names = set()
    for line in lines:
        m = _FROM.match(line)
        if not m:
            continue
        a = _AS.search(m.group("rest"))
        if a:
            names.add(a.group("name").lower())
    return names


def _arg_defaults(lines: list[str]) -> dict[str, str]:
    """`{NAME: default}` for every `ARG NAME=default` line."""
    return {
        m.group("name"): m.group("value")
        for line in lines
        if (m := _ARG_DEFAULT.match(line))
    }


def _resolve_arg(image: str, arg_defaults: dict[str, str]) -> str:
    """IMAGE with a whole-value `${NAME}` / `$NAME` resolved to its ARG default.
    An unresolved reference stays VERBATIM, so the digest check refuses it."""
    m = _ARG_REF.match(image)
    if m and m.group("name") in arg_defaults:
        return arg_defaults[m.group("name")]
    return image


def violations(text: str) -> list[int]:
    """1-based line numbers of FROM lines whose base image isn't digest-pinned."""
    lines = text.splitlines()
    stages = _stage_names(lines)
    arg_defaults = _arg_defaults(lines)
    hits = []
    for i, line in enumerate(lines):
        m = _FROM.match(line)
        if not m:
            continue
        # The image is the first token after the `--platform=…` flags.
        tokens = [t for t in m.group("rest").split() if not t.startswith("--")]
        if not tokens:
            continue
        image = _resolve_arg(tokens[0], arg_defaults)
        if image.lower() == "scratch" or image.lower() in stages:
            continue
        if not _DIGEST_PINNED.search(image):
            hits.append(i + 1)
    return hits


_MESSAGE = (
    "base image is not pinned to @sha256:<digest> — pin it so the build is reproducible"
)

# The manifest media types, newest first. A multi-arch index resolves to the
# index digest, which is what a `FROM` should pin.
_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ]
)
_DIGEST = re.compile(rf"^{_SHA256_HEX}$")
_DOCKER_HUB = "registry-1.docker.io"


class DigestResolutionError(Exception):
    """A base image's current digest could not be fetched from its registry."""


def _split_ref(image: str) -> tuple[str, str]:
    """(name, tag) for an image ref, without any ``@digest``. A bare name gets
    ``latest``. Only the FINAL path component holds a tag, so ``host:port`` is not one.
    """
    ref = image.split("@", 1)[0]
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
        return name, tag
    return ref, "latest"


def _registry_and_repo(name: str) -> tuple[str, str]:
    """(registry_host, repository) for an image name. A first component with a
    dot or a colon, or ``localhost``, is the registry. Docker Hub is the default."""
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        return first, name.split("/", 1)[1]
    return _DOCKER_HUB, name if "/" in name else f"library/{name}"


def _bearer_token(challenge: str) -> str | None:
    """Fetch a pull token for a ``WWW-Authenticate: Bearer realm=…`` challenge."""
    if not challenge.strip().lower().startswith("bearer "):
        return None
    # Docker Hub, ghcr.io and quay quote each value. Unquoted values fail closed.
    params = dict(re.findall(r'(?P<key>\w+)="(?P<value>[^"]*)"', challenge))
    realm = params.get("realm")
    if not realm:
        return None
    query = urllib.parse.urlencode(
        {k: params[k] for k in ("service", "scope") if params.get(k)}
    )
    with urllib.request.urlopen(
        f"{realm}?{query}" if query else realm, timeout=15
    ) as r:
        body = json.load(r)
    return body.get("token") or body.get("access_token")


def resolve_digest(image: str) -> str:
    """The ``sha256:…`` digest the registry currently serves for IMAGE's tag.

    It answers one Bearer-token challenge. It raises DigestResolutionError on a
    network failure or a bad digest header.
    """
    name, tag = _split_ref(image)
    registry, repo = _registry_and_repo(name)
    url = f"https://{registry}/v2/{repo}/manifests/{tag}"

    def _open(token: str | None):
        req = urllib.request.Request(url)  # noqa: S310 — https URL built from an image ref
        req.add_header("Accept", _ACCEPT)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        return urllib.request.urlopen(req, timeout=15)

    try:
        try:
            resp = _open(None)
        except urllib.error.HTTPError as unauth:
            if unauth.code != 401:
                raise
            token = _bearer_token(unauth.headers.get("WWW-Authenticate", ""))
            if not token:
                raise DigestResolutionError(
                    f"{image}: registry demanded auth"
                ) from unauth
            resp = _open(token)
    except (urllib.error.URLError, OSError) as exc:
        raise DigestResolutionError(f"{image}: {exc}") from exc
    with resp:
        digest = resp.headers.get("Docker-Content-Digest", "")
    if not _DIGEST.match(digest):
        raise DigestResolutionError(f"{image}: registry returned no digest")
    return digest


def _pin_from_line(line: str, resolve: Callable[[str], str]) -> str | None:
    """LINE with its base image digest-pinned, or None when LINE has no image to pin."""
    m = _FROM.match(line)
    if not m:
        return None
    rest = m.group("rest")
    tokens = [t for t in rest.split() if not t.startswith("--")]
    if not tokens or tokens[0].lower() == "scratch":
        return None
    image = tokens[0]
    pinned = f"{image.split('@', 1)[0]}@{resolve(image)}"
    # A function replacer inserts the registry's digest verbatim.
    new_rest = re.sub(
        rf"(?<!\S){re.escape(image)}(?!\S)", lambda _: pinned, rest, count=1
    )
    return line[: m.start("rest")] + new_rest


class FixResult(NamedTuple):
    """The rewritten text, the fixed lines, and the (line, reason) of each failure."""

    new_text: str
    fixed_linenos: list[int]
    unfixed: list[tuple[int, str]]


def fix_text(text: str, resolve: Callable[[str], str] | None = None) -> FixResult:
    """Digest-pin every unpinned FROM in TEXT.

    Only the lines that ``violations()`` flags change. RESOLVE defaults to
    ``resolve_digest``, read at call time so tests can patch it.
    """
    resolve = resolve or resolve_digest
    lines = text.splitlines(keepends=True)
    fixed: list[int] = []
    unfixed: list[tuple[int, str]] = []
    for lineno in violations(text):
        raw = lines[lineno - 1]
        # Keep the line's own terminator (LF, CRLF, CR, U+2028, …) verbatim.
        parts = raw.splitlines()
        content = parts[0] if parts else raw
        nl = raw[len(content) :]
        try:
            pinned = _pin_from_line(content, resolve)
        except DigestResolutionError as exc:
            unfixed.append((lineno, str(exc)))
            continue
        if pinned is None:
            continue
        lines[lineno - 1] = pinned + nl
        fixed.append(lineno)
    return FixResult("".join(lines), fixed, unfixed)


def _run_fix(paths: list[str]) -> int:
    """Rewrite each path's unpinned bases in place. Return 1 when a file changed
    or a digest could not be resolved."""
    status = 0
    for path in paths:
        text = read_text_or_none(path)
        if text is None:
            continue
        new_text, fixed, unfixed = fix_text(text)
        if new_text != text:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(new_text)
            for lineno in fixed:
                print(f"{path}:{lineno}: pinned base image to digest", file=sys.stderr)
            status = 1
        for lineno, reason in unfixed:
            print(f"{path}:{lineno}: could not pin — {reason}", file=sys.stderr)
            status = 1
    return status


def main(argv: list[str]) -> int:
    if "--fix" in argv:
        return _run_fix([a for a in argv if a != "--fix"])
    return run_line_checks(argv, violations, _MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
