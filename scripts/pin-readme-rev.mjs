// Rewrite the README's `rev:` pins to the version a release is cutting.
//
// A pin resolves only when it names a cut tag, and the tag comes from
// package.json. So the pins move in the commit that bumps the version;
// `tests/cts/test_readme_rev.py` checks this.
//
// Usage: node scripts/pin-readme-rev.mjs <version> [readme-path]

import { existsSync, readFileSync, writeFileSync } from "node:fs";

const REV = /^(\s*rev:\s*)(\S+)/gm;
const SEMVER = /^\d+\.\d+\.\d+$/;

/**
 * A function replacer, because `String.replace` expands `$1` in a string.
 * @returns {{text: string, count: number}} the rewritten text and how many pins moved.
 */
export const pinRevs = (text, version) => {
  if (!SEMVER.test(version)) {
    throw new Error(`version must be strict X.Y.Z, got: ${version}`);
  }
  let count = 0;
  const out = text.replace(REV, (_match, prefix) => {
    count += 1;
    return `${prefix}v${version}`;
  });
  return { text: out, count };
};

const main = (argv) => {
  const [version, readme = "README.md"] = argv;
  if (!version) {
    throw new Error("usage: node scripts/pin-readme-rev.mjs <version> [readme-path]");
  }
  if (!existsSync(readme)) {
    // A repo without this file still releases.
    console.log(`${readme} does not exist; nothing to move.`);
    return;
  }
  const { text, count } = pinRevs(readFileSync(readme, "utf8"), version);
  if (count === 0) {
    // Downstream repos with no `rev:` example run this too, and an error
    // would block their release.
    console.log(`${readme} documents no \`rev:\` pin; nothing to move.`);
    return;
  }
  writeFileSync(readme, text);
  console.log(`Pinned ${count} rev(s) in ${readme} to v${version}`);
};

if (import.meta.url === `file://${process.argv[1]}`) {
  main(process.argv.slice(2));
}
