#!/usr/bin/env node
/**
 * Once per segment, at a random moment inside it, ask the agent one of the
 * {@link PROMPTS} questions about its work. The same hash picks the moment and the
 * question, so each hook process agrees with no shared state.
 *
 * Segments count from the session's OWN first event, so each session's first moment
 * is ahead of it. An epoch-aligned grid drops the first segment for half the sessions.
 *
 * The check rides an event that the agent ALREADY runs under: its own tool call, or a
 * prompt from the user. So an idle session is never woken. A moment that passed while
 * the agent was idle moves to its next event. So a session that works in bursts is
 * asked at the same rate. Only the main thread is asked. Advisory: every fault exits
 * silently. The template ships no node_modules, so this has no dependencies.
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

/** The window each check falls in. One check per window, wherever in it the draw lands. */
export const SEGMENT_MS = 12 * 60 * 1000;

/**
 * The questions. Each opens `**Bullshit check`, the prefix the wiring tests match.
 * The first two ask for an ARTIFACT (a command, a file, a failure), not a re-reading
 * of the agent's own reasoning. The third asks what the work can delete.
 */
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
 * @returns {string} the question this session gets for this segment. It reads another
 *   word of the {@link offsetMs} digest, so the question and the moment vary apart.
 */
export function promptFor(sessionId, segment) {
  return PROMPTS[digestOf(sessionId, segment).readUInt32BE(4) % PROMPTS.length];
}

/**
 * This session's state file, or null when the session id is not a safe filename.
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
 * @param {number} start epoch milliseconds of this session's first event
 * @param {number} [segmentMs]
 * @returns {number} the index of the segment `now` falls in, counting from `start`,
 *   so segment 0 opens at the session's first event.
 */
export function segmentOf(now, start, segmentMs = SEGMENT_MS) {
  return Math.floor((now - start) / segmentMs);
}

/**
 * @param {string} sessionId
 * @param {number} segment
 * @param {number} [segmentMs]
 * @returns {number} how far into `segment` this session's check falls, in milliseconds.
 *   The hash is public: it spreads the moments, and hides nothing from an agent.
 */
export function offsetMs(sessionId, segment, segmentMs = SEGMENT_MS) {
  return digestOf(sessionId, segment).readUInt32BE(0) % segmentMs;
}

/**
 * @param {string} sessionId
 * @param {number} segment
 * @returns {Buffer} the bytes that both draws read, so the moment and the question
 *   always come from one hash of the pair.
 */
function digestOf(sessionId, segment) {
  return createHash("sha256").update(`${sessionId}:${segment}`).digest();
}

/**
 * @typedef {object} SessionState
 * @property {number} start epoch milliseconds of this session's first event
 * @property {number} last  the last segment resolved, or -1 when none is yet
 */

/**
 * @param {string} path
 * @returns {SessionState|null} the state at `path`, or null when the file is absent,
 *   unreadable, or holds anything but the two integers that {@link runCheck} writes.
 *   So an unknown record makes the session re-anchor.
 */
export function readState(path) {
  try {
    const fields = readFileSync(path, "utf8").trim().split(" ");
    if (fields.length !== 2) return null;
    const [start, last] = fields.map(Number);
    // Number("") is 0, so a blank field would anchor the session at the epoch and
    // put every segment boundary decades behind it.
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(last))
      return null;
    return start > 0 && last >= -1 ? { start, last } : null;
  } catch {
    return null;
  }
}

/**
 * Whether this event carries the segment's check, and what to record. Each segment is
 * asked once, at its moment, or at once when the segment before it spent no check.
 * @param {object} args
 * @param {string} args.sessionId
 * @param {number} args.now
 * @param {SessionState|null} args.state  what the state file holds
 * @param {number} [args.segmentMs]
 * @param {boolean} [args.carryOverdue] whether an overdue check may ride this event.
 *   Only a tool call can, because a session that prompts wake is overdue at each wake.
 * @returns {{fire: boolean, record: SessionState|null}}
 */
export function decide({
  sessionId,
  now,
  state,
  segmentMs = SEGMENT_MS,
  carryOverdue = true,
}) {
  // A clock that moved backwards past the anchor would put the session in a
  // negative segment, whose moment is behind it — so re-anchor instead.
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
 * Whether `record` reached `path`, by a rename from a sibling temp file. A concurrent
 * reader that saw no file would re-anchor the session and drop the segment's question.
 * @param {string} path
 * @param {SessionState} record
 * @returns {boolean}
 */
function publishState(path, record) {
  const tmp = `${path}.${process.pid}.tmp`;
  // writeFileNoFollow because this predictable $TMPDIR path is one a co-tenant
  // could pre-plant a symlink at.
  if (!writeFileNoFollow(tmp, `${record.start} ${record.last}`)) return false;
  try {
    renameSync(tmp, path);
    return true;
  } catch {
    // A directory planted at the path refuses the rename; leave no temp behind.
    rmSync(tmp, { force: true });
    return false;
  }
}

/**
 * Remove every claim file this session left under an earlier anchor. A re-anchored
 * session counts segments from a new start. So a stale `path.0` would refuse the new
 * segment 0's claim, and drop its question after the record marked it spent.
 * @param {string} path the state file's path
 */
function dropStaleClaims(path) {
  const dir = dirname(path);
  const prefix = `${basename(path)}.`;
  // `force` ignores a claim another process removed first.
  for (const entry of readdirSync(dir))
    if (entry.startsWith(prefix) && !entry.endsWith(".tmp"))
      rmSync(join(dir, entry), { force: true });
}

/**
 * Whether THIS process asks for `segment`. Two tool calls that finish together both
 * decide to fire, and only one exclusive create wins. It removes the old claim.
 * @param {string} path the state file's path
 * @param {number} segment
 * @param {number} spent the last segment that spent a check, or -1. It names the claim
 *   file on disk; `segment - 1` leaks a claim for each segment the session idled through.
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
    // No claim from that segment, or none spent yet, so nothing to clean up.
  }
  return true;
}

/**
 * The events a question may ride. The agent runs under both anyway, so neither wakes
 * an idle session.
 */
const CARRYING_EVENTS = Object.freeze(["PostToolUse", "UserPromptSubmit"]);

/**
 * @typedef {{hook_event_name?: unknown, session_id?: unknown,
 *   agent_id?: unknown}} HookPayload
 */

/**
 * @param {HookPayload|undefined} payload
 * @returns {string|null} the event this question would ride, or null. A payload that
 *   NAMES no event gives null too: Claude Code drops a response stamped with the wrong
 *   event, and the segment's check is gone.
 */
export function carryingEvent(payload) {
  return (
    CARRYING_EVENTS.find((event) => event === payload?.hook_event_name) ?? null
  );
}

/**
 * @param {HookPayload|undefined} payload
 * @param {number} now
 * @returns {string|null} the question to ask, or null when this call carries none.
 *   The record is written BEFORE the question goes out, and a failed write drops the
 *   question. So a check that cannot record itself never repeats in the segment.
 */
export function runCheck(payload, now) {
  const event = carryingEvent(payload);
  if (event === null) return null;
  // A subagent's tool call fires this hook too, with its own agent_id. An answer
  // there costs the segment's check and ends with the subagent's context.
  if (payload?.agent_id !== undefined) return null;
  const sessionId = payload?.session_id;
  const path = statePath(sessionId);
  if (path === null) return null;
  const state = readState(path);
  const { fire, record } = decide({
    // statePath returned a path, so the id passed its string test.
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
  // decide only fires on a state it read, so this is the record's own `last`.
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
    // carryingEvent gave non-null for any payload that produced a question. Claude
    // Code ignores a body stamped with another event.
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
    // Advisory only: a malformed payload or an unwritable state directory costs
    // one check, never the tool call.
  }
}
