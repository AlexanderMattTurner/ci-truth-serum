#!/usr/bin/env node
/**
 * Once per segment, at a random moment, ask the agent one {@link PROMPTS} question.
 * One hash picks the moment and the question, so processes share no state.
 * Segments count from the session's OWN first event. The check rides a tool call or a
 * user prompt, so it never wakes an idle session; a missed moment moves to the next event.
 * Only the main thread is asked. Advisory: every fault exits silently. No dependencies.
 */
import { createHash } from "node:crypto";
import {
  closeSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  unlinkSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";

import {
  isMain,
  readStdinJson,
  sessionStatePath,
  writeFileNoFollow,
} from "./lib-hook-io.mjs";

/** The window that holds one check. */
export const SEGMENT_MS = 12 * 60 * 1000;

/** The questions. Each opens `**Bullshit check`, the prefix the wiring tests match. */
export const PROMPTS = Object.freeze([
  `<!-- periodic bullshit check -->
**Bullshit check.** Answer from artifacts, not from memory:
- Name the command whose output backs the claim you are about to make. No command? Say the claim is unverified, or run one now.
- Name the file or line that shows the work still matches the request.
- List any failure you got past without fixing — a skipped test, a waived check, a re-run over a red — and fix it or say why not.
Nothing to report? One sentence, then carry on.`,
  `<!-- periodic bullshit check -->
**Bullshit check — are you taking the principled solution?** The principled fix removes the cause; the other kind hides the symptom. Answer about the fix you are shipping, not the one you meant to ship:
- Name the root cause, and the line that shows this change removes it rather than the symptom you saw.
- Name what you took the shortcut on — a special case, a retry, a widened exception, a narrowed assertion, a number you guessed instead of deriving — and either take the principled fix now or say what forbids it.
- Name the search (a grep, a test run) that found the other sites that break the same way. Fix them, or say which ones you left and why.
Already principled? One sentence, then carry on.`,
  `<!-- periodic bullshit check -->
**Bullshit check — is any of this unnecessary?** Think from first principles about what the work is trying to achieve. Interrogate what you built before calling it done:
- Is anything here unnecessary, overly complicated, or based on a weak assumption? Challenge them.
- What can you delete entirely? Name it by file.
- What can you simplify now that the unnecessary pieces are gone?
Then make the changes. Prefer deleting over simplifying, simplifying over optimizing, and optimizing over automating. It might be done already: you do NOT have to change anything. If it is good, leave it alone.`,
]);

/**
 * @param {string} sessionId
 * @param {number} segment
 * @returns {string} the question for this segment
 */
export function promptFor(sessionId, segment) {
  return PROMPTS[digestOf(sessionId, segment).readUInt32BE(4) % PROMPTS.length];
}

/**
 * This session's state file, or null for an unsafe session id.
 * @param {unknown} sessionId
 * @param {string} [dir]
 * @returns {string|null}
 */
export function statePath(
  sessionId,
  dir = process.env.BULLSHIT_CHECK_STATE_DIR ||
    join(tmpdir(), "claude-bullshit-check"),
) {
  return sessionStatePath(sessionId, dir, ".segment");
}

/**
 * @param {number} now epoch milliseconds
 * @param {number} start epoch milliseconds of the first event
 * @param {number} [segmentMs]
 * @returns {number} the segment of `now`
 */
export function segmentOf(now, start, segmentMs = SEGMENT_MS) {
  return Math.floor((now - start) / segmentMs);
}

/**
 * @param {string} sessionId
 * @param {number} segment
 * @param {number} [segmentMs]
 * @returns {number} the offset into `segment`, in milliseconds
 */
export function offsetMs(sessionId, segment, segmentMs = SEGMENT_MS) {
  return digestOf(sessionId, segment).readUInt32BE(0) % segmentMs;
}

/**
 * @param {string} sessionId
 * @param {number} segment
 * @returns {Buffer} the hash that both draws read
 */
function digestOf(sessionId, segment) {
  return createHash("sha256").update(`${sessionId}:${segment}`).digest();
}

/**
 * @typedef {object} SessionState
 * @property {number} start epoch milliseconds of the first event
 * @property {number} last  the last segment resolved, or -1
 */

/**
 * @param {string} path
 * @returns {SessionState|null} the state, or null to re-anchor
 */
export function readState(path) {
  try {
    const fields = readFileSync(path, "utf8").trim().split(" ");
    if (fields.length !== 2) return null;
    const [start, last] = fields.map(Number);
    // Number("") is 0, so a blank field would anchor the session at the epoch.
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(last))
      return null;
    return start > 0 && last >= -1 ? { start, last } : null;
  } catch {
    return null;
  }
}

/**
 * Whether this event fires the check, at its moment or overdue, and what to record.
 * `carryOverdue` is for a tool call only: a prompt-woken session is overdue at each wake.
 * @param {{sessionId: string, now: number, state: SessionState|null, segmentMs?: number,
 *   carryOverdue?: boolean}} args
 * @returns {{fire: boolean, record: SessionState|null}}
 */
export function decide({
  sessionId,
  now,
  state,
  segmentMs = SEGMENT_MS,
  carryOverdue = true,
}) {
  // A clock that moved back past the anchor gives a negative segment: re-anchor.
  if (state === null || now < state.start)
    return { fire: false, record: { start: now, last: -1 } };
  const { start, last } = state;
  const segment = segmentOf(now, start, segmentMs);
  if (last >= segment) return { fire: false, record: null };
  const due =
    start + segment * segmentMs + offsetMs(sessionId, segment, segmentMs);
  if (now < due && (last >= segment - 1 || !carryOverdue))
    return { fire: false, record: null };
  return { fire: true, record: { start, last: segment } };
}

/**
 * Whether `record` reached `path` by an atomic rename.
 * @param {string} path
 * @param {SessionState} record
 * @returns {boolean}
 */
function publishState(path, record) {
  const tmp = `${path}.${process.pid}.tmp`;
  // A co-tenant could plant a symlink at this predictable $TMPDIR path.
  if (!writeFileNoFollow(tmp, `${record.start} ${record.last}`)) return false;
  try {
    renameSync(tmp, path);
    return true;
  } catch {
    // A planted directory refuses the rename.
    rmSync(tmp, { force: true });
    return false;
  }
}

/**
 * Remove the claim files of an earlier anchor, which would refuse new claims.
 * @param {string} path
 */
function dropStaleClaims(path) {
  const dir = dirname(path);
  const prefix = `${basename(path)}.`;
  for (const entry of readdirSync(dir))
    if (entry.startsWith(prefix) && !entry.endsWith(".tmp"))
      rmSync(join(dir, entry), { force: true });
}

/**
 * Whether THIS process asks for `segment`. Of two calls that both fire, one create wins.
 * @param {string} path
 * @param {number} segment
 * @param {number} spent the last spent segment, or -1; it names the old claim
 * @returns {boolean}
 */
function claimSegment(path, segment, spent) {
  try {
    closeSync(openSync(`${path}.${segment}`, "wx", 0o600));
  } catch {
    return false;
  }
  try {
    unlinkSync(`${path}.${spent}`);
  } catch {
    // No old claim to remove.
  }
  return true;
}

/** The events a question may ride. Neither wakes an idle session. */
const CARRYING_EVENTS = Object.freeze(["PostToolUse", "UserPromptSubmit"]);

/**
 * @typedef {{hook_event_name?: unknown, session_id?: unknown,
 *   agent_id?: unknown}} HookPayload
 */

/**
 * @param {HookPayload|undefined} payload
 * @returns {string|null} the event, or null
 */
export function carryingEvent(payload) {
  return (
    CARRYING_EVENTS.find((event) => event === payload?.hook_event_name) ?? null
  );
}

/**
 * @param {HookPayload|undefined} payload
 * @param {number} now
 * @returns {string|null} the question, or null. A failed record write drops it.
 */
export function runCheck(payload, now) {
  const event = carryingEvent(payload);
  if (event === null) return null;
  // A subagent's answer would cost the check and end with its context.
  if (payload?.agent_id !== undefined) return null;
  const sessionId = payload?.session_id;
  const path = statePath(sessionId);
  if (path === null) return null;
  const state = readState(path);
  const { fire, record } = decide({
    sessionId: /** @type {string} */ (sessionId),
    now,
    state,
    carryOverdue: event === "PostToolUse",
  });
  if (record === null) return null;
  try {
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  } catch {
    return null;
  }
  if (record.last === -1) dropStaleClaims(path);
  if (!publishState(path, record)) return null;
  if (!fire) return null;
  const claimed = claimSegment(
    path,
    record.last,
    /** @type {SessionState} */ (state).last,
  );
  return claimed
    ? promptFor(/** @type {string} */ (sessionId), record.last)
    : null;
}

if (isMain(import.meta.url)) {
  try {
    const raw = await readStdinJson();
    const payload =
      typeof raw === "object" && raw !== null
        ? /** @type {HookPayload} */ (raw)
        : undefined;
    const prompt = runCheck(payload, Date.now());
    if (prompt !== null)
      process.stdout.write(
        JSON.stringify({
          hookSpecificOutput: {
            hookEventName: carryingEvent(payload),
            additionalContext: prompt,
          },
        }),
      );
  } catch {
    // Advisory: a fault costs one check, never the tool call.
  }
}
