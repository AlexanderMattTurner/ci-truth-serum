/** I/O helpers for hook scripts. */

import {
  closeSync,
  fstatSync,
  openSync,
  readSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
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

/**
 * The state file of one session, or null for an unsafe id: a rewrite could merge two sessions.
 * @param {unknown} sessionId
 * @param {string} dir
 * @param {string} suffix
 * @returns {string|null}
 */
export function sessionStatePath(sessionId, dir, suffix) {
  if (typeof sessionId !== "string" || !/^[\w-]+$/.test(sessionId)) return null;
  return join(dir, `${sessionId}${suffix}`);
}
