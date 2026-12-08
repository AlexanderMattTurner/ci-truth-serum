#!/usr/bin/env python3
"""Print the resolver ref `auto-resolve-conflicts.yaml` names on its `uses:`.

PROBLEM CLASS — one resolver version named by several readers.
The resolver runs beside this repository's tokens, so its version is a security
control. A clone with no ref runs the remote's HEAD, which nobody accepted.
GitHub interpolates nothing into a `uses:`, so that line is the source.

Standard library plus PyYAML only: these jobs install no venv.
"""

import sys
from pathlib import Path

import yaml

CALLER = Path(".github/workflows/auto-resolve-conflicts.yaml")
JOB = "resolve"


def resolver_ref(root: Path) -> str:
    """The git ref the `resolve` job's `uses:` names.

    INVARIANT: the result is safe as a `git fetch` argument. Git parses options
    past the remote name, so a `--upload-pack=…` ref would run as an option.
    """
    doc = yaml.safe_load((root / CALLER).read_text(encoding="utf-8"))
    uses = doc["jobs"][JOB]["uses"]
    target, sep, ref = uses.partition("@")
    if not sep or not ref or ref.startswith("-"):
        raise SystemExit(
            f"{CALLER}'s `{JOB}` job calls {target!r} with no usable `@ref` — the "
            "resolver version must be named on the `uses:` line, and never with a "
            "leading `-`, which a `git fetch` would read as an option."
        )
    return ref


if __name__ == "__main__":
    print(resolver_ref(Path(sys.argv[1] if len(sys.argv) > 1 else ".")))
