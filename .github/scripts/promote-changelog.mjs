// Promote the `## Unreleased` block in CHANGELOG.md to a dated version section.
//
// version-bump.sh calls it after `pnpm publish`. The release notes come from
// environment variables, so commit text never enters a shell heredoc:
//
//   NEW_VERSION        — the semver string, e.g. "1.2.3"
//   RELEASE_DATE       — "YYYY-MM-DD" in UTC
//   CHANGELOG_SECTION  — markdown body for the new dated section
//
// An error is logged and the exit is still 0, so the caller still pushes the tag.
// The script imports node builtins only: the release workflow may run a trusted
// copy of this file.

import { writeFileSync, readFileSync, renameSync } from "node:fs";
import { dirname, basename, join } from "node:path";

const CHANGELOG_PATH = "CHANGELOG.md";

/**
 * @param {string} message
 */
function warn(message) {
  process.stderr.write(`CHANGELOG update: ${message}\n`);
}

/**
 * Write `contents` to `path` atomically through a temp file and a rename.
 * @param {string} path
 * @param {string} contents
 */
function atomicWrite(path, contents) {
  const tmp = join(dirname(path), `.${basename(path)}.${process.pid}.tmp`);
  writeFileSync(tmp, contents);
  renameSync(tmp, path);
}

/**
 * @returns {{newVersion: string, releaseDate: string, section: string} | null}
 */
function readEnv() {
  const required = ["NEW_VERSION", "RELEASE_DATE", "CHANGELOG_SECTION"];
  const values = Object.create(null);
  for (const name of required) {
    const value = process.env[name];
    if (!value) {
      warn(`missing required env var ${name}; skipping.`);
      return null;
    }
    values[name] = value;
  }
  return {
    newVersion: values.NEW_VERSION,
    releaseDate: values.RELEASE_DATE,
    section: values.CHANGELOG_SECTION,
  };
}

/**
 * Strip a leading "## [vX.Y.Z]" heading that the model can emit, and trim
 * trailing whitespace. The result can be empty.
 * @param {string} raw
 * @returns {string}
 */
function normalizeBody(raw) {
  return raw.replace(/^\s*## \[[^\]]+\][^\n]*\n+/, "").trimEnd();
}

/**
 * Return the text before the `## Unreleased` block and the text from the next
 * `## ` heading on. Returns null with no Unreleased heading.
 * @param {string} source
 * @returns {{before: string, afterBlock: string} | null}
 */
function splitAroundUnreleased(source) {
  const markerMatch = source.match(/^## Unreleased[ \t]*$/m);
  if (!markerMatch || markerMatch.index === undefined) return null;

  const blockStart = markerMatch.index + markerMatch[0].length;
  const rest = source.slice(blockStart);
  const nextHeadingOffset = rest.search(/\n## /);
  const bodyEnd =
    nextHeadingOffset === -1 ? source.length : blockStart + nextHeadingOffset;

  return {
    before: source.slice(0, markerMatch.index),
    afterBlock: source.slice(bodyEnd),
  };
}

function promoteUnreleased() {
  const env = readEnv();
  if (!env) return;

  const source = readFileSync(CHANGELOG_PATH, "utf8");
  const split = splitAroundUnreleased(source);
  if (!split) {
    warn(`no "## Unreleased" heading in ${CHANGELOG_PATH}; skipping.`);
    return;
  }

  const body = normalizeBody(env.section);
  if (!body) {
    warn("drafted changelog body is empty; skipping.");
    return;
  }

  const dated = `## [${env.newVersion}] - ${env.releaseDate}\n\n${body}\n`;
  const afterBlock = split.afterBlock.replace(/^\n+/, "\n");
  const updated = `${split.before}## Unreleased\n\n${dated}${afterBlock}`;

  atomicWrite(CHANGELOG_PATH, updated);
  process.stdout.write(
    `Promoted Unreleased → [${env.newVersion}] - ${env.releaseDate} in ${CHANGELOG_PATH}\n`,
  );
}

try {
  promoteUnreleased();
} catch (err) {
  // Exit 0: pnpm publish already succeeded, and the caller must push the tag.
  warn(
    `failed: ${err instanceof Error ? (err.stack ?? err.message) : String(err)}`,
  );
}
