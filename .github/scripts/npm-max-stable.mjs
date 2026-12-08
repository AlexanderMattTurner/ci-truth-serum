// Print the highest STABLE X.Y.Z version from a list of npm versions, for
// release-canary.sh.
//
// Input: NPM_VERSIONS holds the output of `npm view <pkg> versions --json`, a
// JSON array or, for a single release, a JSON string. Output: the max stable
// version on stdout. Exit 3 when no stable version exists; the caller fails.
//
// Only a bare `X.Y.Z` counts (no prerelease, build metadata, or `v`). The
// `semver` package does the ordering.
import semver from "semver";

const raw = JSON.parse(process.env.NPM_VERSIONS ?? "");
const all = Array.isArray(raw) ? raw : [raw];
const stable = all.filter((v) => /^\d+\.\d+\.\d+$/.test(v));
if (stable.length === 0) process.exit(3);
const max = stable.reduce((acc, v) => (semver.gt(v, acc) ? v : acc));
process.stdout.write(max);
