/** I/O helpers for hook scripts. */

import {
  closeSync,
  fstatSync,
  openSync,
  readSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

/**
 * Write `content` to `path`, never through a planted symlink: unlink, then create with `wx`.
 * Returns false rather than throwing.
 * @param {string} path @param {string} content @param {number} [mode]
 * @returns {boolean}
 */
export function writeFileNoFollow(path, content, mode = 0o600) {
  try {
    unlinkSync(path);
  } catch {
    // The exclusive create below is the real guard.
  }
  let fd;
  try {
    fd = openSync(path, "wx", mode);
  } catch {
    return false;
  }
  try {
    writeFileSync(fd, content);
    return true;
  } finally {
    closeSync(fd);
  }
}

/**
 * True when the caller is the process entry point, not an import.
 * @param {string} importMetaUrl
 * @returns {boolean}
 */
export function isMain(importMetaUrl) {
  return (
    Boolean(process.argv[1]) &&
    importMetaUrl === pathToFileURL(process.argv[1]).href
  );
}

/** Hard cap on hook stdin, so a runaway sender cannot OOM the hook. */
export const MAX_STDIN_BYTES = 64 * 1024 * 1024;

/**
 * Read a stream to one Buffer, and throw past `maxBytes`.
 * @param {AsyncIterable<Buffer>} stream
 * @param {number} [maxBytes]
 * @returns {Promise<Buffer>}
 */
export async function readAllBounded(stream, maxBytes = MAX_STDIN_BYTES) {
  const chunks = [];
  let total = 0;
  for await (const chunk of stream) {
    total += chunk.length;
    if (total > maxBytes)
      throw new Error(
        `hook stdin exceeds ${maxBytes} bytes; refusing to buffer`,
      );
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

/**
 * @param {number} [maxBytes]
 * @returns {Promise<any>}
 */
export async function readStdinJson(maxBytes = MAX_STDIN_BYTES) {
  return JSON.parse((await readAllBounded(process.stdin, maxBytes)).toString());
}

/**
 * Import `specifier`, or `{}` when it cannot load. A failed static import crashes the hook,
 * and the tool call proceeds UNGUARDED. With `{}`, the first use throws into the hook's catch.
 * @param {string} specifier
 * @returns {Promise<Record<string, any>>}
 */
export async function lazyImport(specifier) {
  try {
    return await import(specifier);
  } catch {
    return {};
  }
}

/**
 * A caught value's message, with one Error cause.
 * @param {unknown} err
 * @returns {string}
 */
export function errMessage(err) {
  if (!(err instanceof Error)) return String(err);
  const cause = err.cause instanceof Error ? `: ${err.cause.message}` : "";
  return err.message + cause;
}

/** The transcript bytes a hook reads, so it ends within the hook's timeout. */
export const TRANSCRIPT_TAIL_BYTES = 8 * 1024 * 1024;

/**
 * The last `maxBytes` of `path`, trimmed to whole JSONL lines.
 * @param {string} path
 * @param {number} [maxBytes]
 * @returns {string}
 */
export function readTranscriptTail(path, maxBytes = TRANSCRIPT_TAIL_BYTES) {
  const fd = openSync(path, "r");
  try {
    const size = fstatSync(fd).size;
    const start = Math.max(0, size - maxBytes);
    const buf = Buffer.alloc(size - start);
    readSync(fd, buf, 0, buf.length, start);
    const text = buf.toString("utf8");
    if (start === 0) return text;
    const nl = text.indexOf("\n");
    return nl === -1 ? "" : text.slice(nl + 1);
  } finally {
    closeSync(fd);
  }
}

/** A value that is already a safe filename segment: word characters and `-` only. */
export const SAFE_NAME_RE = /^[\w-]+$/;

/**
 * The directory a hook keeps its per-session state in: `$<envVar>` when set and
 * non-empty (tests point it at a scratch directory), else `<tmpdir>/<name>`.
 * @param {string} envVar @param {string} name @returns {string}
 */
export function hookStateDir(envVar, name) {
  return process.env[envVar] || join(tmpdir(), name);
}

/**
<<<<<<< local
 * The state file of one session, or null for an unsafe id: a rewrite could merge two sessions.
||||||| base
 * The state file a hook keeps for one session, or null when the session id is not
 * already a safe filename. The file sits in a shared `$TMPDIR`, so the id is a path
 * segment here and is validated rather than rewritten: a rewrite is many-to-one, so
 * two sessions could share one file and one session's state would drive the other's.
=======
 * The state file a hook keeps for one session, or null when the session id is not
 * already a safe filename.
 *
 * PROBLEM CLASS — a session id used as a path segment in a shared `$TMPDIR`. The id
 * is validated rather than rewritten: a rewrite is many-to-one, so two sessions
 * could share one file and one session's state would drive the other's.
>>>>>>> template
 * @param {unknown} sessionId
 * @param {string} dir
<<<<<<< local
 * @param {string} suffix
||||||| base
 * @param {string} suffix the file extension, `.segment` or `.json`
=======
 * @param {string} suffix the rest of the filename, such as `.json`
>>>>>>> template
 * @returns {string|null}
 */
export function sessionStatePath(sessionId, dir, suffix) {
  if (typeof sessionId !== "string" || !SAFE_NAME_RE.test(sessionId))
    return null;
  return join(dir, `${sessionId}${suffix}`);
}

/**
 * The `hookSpecificOutput` response body for a hook event.
 *
 * PROBLEM CLASS — a hook hand-rolling Claude Code's response JSON, so one copy
 * drifts (a missing `hookEventName`, a misspelt key) and the harness silently
 * ignores the verdict. The dependency-free hooks build every body here.
 * `lib-control-plane.mjs` renders through the `agent-control-plane-core` package
 * instead; that path loads an npm package, so a gate that must hold on a fresh
 * clone with no `node_modules` cannot use it.
 * @param {string} hookEventName @param {Record<string, unknown>} fields
 * @returns {{hookSpecificOutput: Record<string, unknown>}}
 */
export function hookSpecificOutput(hookEventName, fields) {
  return { hookSpecificOutput: { hookEventName, ...fields } };
}

/**
 * The PreToolUse body that BLOCKS the tool call. Every gating hook blocks through
 * this. A non-zero exit is not a block: Claude Code treats exit 1 as a
 * non-blocking error and runs the tool call anyway; only exit 2 or this body
 * blocks.
 * @param {string} reason shown to the agent
 */
export function denyToolCall(reason) {
  return hookSpecificOutput("PreToolUse", {
    permissionDecision: "deny",
    permissionDecisionReason: reason,
  });
}
