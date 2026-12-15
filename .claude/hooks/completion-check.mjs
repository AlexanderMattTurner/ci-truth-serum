#!/usr/bin/env node
/**
 * Stop: after a push, ask ONCE whether ALL the requested work is finished, and block the
 * stop until it answers. It ARMS at a random moment after the first push, or at a random
 * k-th stop (k <= ARMING_STOPS_MAX), whichever comes first.
 *
<<<<<<< local
 * `.claude/settings.json` RECORDS the push with `--record-push` on PreToolUse under the
 * `Bash(git push:*)` matcher. `COMPLETION_CHECK_MAX` caps the pings (default 3), and
 * `COMPLETION_CHECK=0` disables the check. A turn with no tool, or only empty
 * `ReadNotifications` polls, does not spend the one shot.
 * Advisory: a malformed event or a state failure allows the stop. No dependencies.
||||||| base
 * The push is RECORDED, never parsed: `.claude/settings.json` runs this file with
 * `--record-push` on PreToolUse under the `Bash(git push:*)` matcher, the same
 * matcher pre-push-check.sh trusts, so Claude Code decides what a push is and no
 * shell text is read here. The pings are bounded (default 3, `COMPLETION_CHECK_MAX`)
 * and the check is one-shot, so a session can never be trapped; `COMPLETION_CHECK=0`
 * disables it. An armed stop with nothing to certify — a turn that called no tool,
 * or whose only tool calls were empty `ReadNotifications` polls — is allowed WITHOUT
 * spending the one shot. Advisory posture: malformed events and state failures allow
 * the stop. Dependency-free on purpose: the template ships no node_modules.
=======
 * The push is RECORDED by `push-gate.mjs`, which calls {@link recordPush} once its
 * checks let a push through, so this file reads no shell text. The pings are
 * bounded (default 3, `COMPLETION_CHECK_MAX`) and the check is one-shot, so a session can never be trapped; `COMPLETION_CHECK=0`
 * disables it. An armed stop with nothing to certify — a turn that called no tool,
 * or whose only tool calls were empty `ReadNotifications` polls — is allowed WITHOUT
 * spending the one shot. Advisory posture: malformed events and state failures allow
 * the stop. Dependency-free on purpose: the template ships no node_modules.
>>>>>>> template
 */
import { mkdirSync, readFileSync } from "node:fs";
import { dirname } from "node:path";

import {
  hookStateDir,
  isMain,
  readStdinJson,
  readTranscriptTail,
  sessionStatePath,
  writeFileNoFollow,
} from "./lib-hook-io.mjs";

/** The answer that ends the check. */
export const AFFIRMATION = "Yes.";

/**
 * The first line of a reply when work remains. Count only replies that OPEN with it:
 * the literal also sits in this file, its test and the question.
 */
export const RESUMPTION = "**Resuming work**";

/** The default ping cap. */
export const DEFAULT_MAX_PINGS = 3;

/** The window after the first push that holds the arming moment. */
export const PUSH_WINDOW_MS = 5 * 60 * 1000;

/** The largest arming stop count. */
export const ARMING_STOPS_MAX = 3;

/**
 * Whether the LAST non-empty line of the reply is the answer. Emphasis, backticks, case
 * and the period are ignored.
 * @param {string} text
 * @returns {boolean}
 */
export function isAffirmative(text) {
  const lines = text.split("\n").filter((line) => line.trim() !== "");
  const normalize = (/** @type {string} */ value) =>
    value.replace(/[`*_\s.]/g, "").toLowerCase();
  return normalize(lines.at(-1) ?? "") === normalize(AFFIRMATION);
}

/**
 * The question for a blocked stop.
 * @param {number} ping 1-based
 * @param {number} max
 * @returns {string}
 */
export function question(ping, max) {
  return (
    `Completion check ${ping} of ${max}. Are you done with ALL work?\n\n` +
    "Re-read the original request and check every part of it, including any " +
    "work you named but left undone, and any fix your own diagnosis implies " +
    `(CLAUDE.md → Autonomy). If work remains, reply \`${RESUMPTION}\` as your ` +
    "first line and do it now — do not ask me anything and do not report back " +
    "until it is done.\n\n" +
    `If, and only if, everything is complete, reply with exactly \`${AFFIRMATION}\` ` +
    "as the last line of your reply. That ends this check. Do not answer " +
    `\`${AFFIRMATION}\` while work remains.`
  );
}

/**
 * @typedef {{type?: unknown, text?: unknown, id?: unknown, name?: unknown,
 *   tool_use_id?: unknown, content?: unknown}} TranscriptPart
 */

/** The exact empty-poll result text `ReadNotifications` returns. */
const EMPTY_POLL_RESULT = "No queued notifications.";

/** The tool whose empty result is no work. */
const EMPTY_POLL_TOOL = "ReadNotifications";

const isToolResult = (/** @type {TranscriptPart} */ part) =>
  part?.type === "tool_result";

/**
 * Text of a tool_result part, from a string or a block array.
 * @param {TranscriptPart} part
 * @returns {string}
 */
function toolResultText(part) {
  const { content } = part;
  if (typeof content === "string") return content;
  if (Array.isArray(content))
    return content
      .flatMap((block) => (typeof block?.text === "string" ? [block.text] : []))
      .join("\n");
  return "";
}

/**
 * The last turn: its last assistant text, and whether it called a tool worth certifying.
 * A user entry with no `tool_result` opens a turn.
 * @param {string} transcript raw JSONL
 * @returns {{reply: string, usedTools: boolean}}
 */
export function readTurn(transcript) {
  let reply = null;
  /** @type {{id: unknown, name: unknown}[]} */
  const toolUses = [];
  /** @type {Map<unknown, string>} */
  const toolResults = new Map();
  for (const line of transcript.split("\n").reverse()) {
    let entry;
    try {
      entry = JSON.parse(line);
    } catch {
      continue;
    }
    // A subagent (sidechain) line carries the parent's session.
    if (entry?.isSidechain === true) continue;
    const message = entry?.message;
    const parts = /** @type {TranscriptPart[]} */ (
      Array.isArray(message?.content) ? message.content : []
    );
    if (message?.role !== "assistant") {
      if (message?.role !== "user") continue;
      for (const part of parts)
        if (isToolResult(part))
          toolResults.set(part.tool_use_id, toolResultText(part));
      if (!parts.some(isToolResult)) break;
      continue;
    }
    for (const part of parts)
      if (part?.type === "tool_use")
        toolUses.push({ id: part.id, name: part.name });
    const text = parts
      .flatMap((part) =>
        part?.type === "text" && typeof part.text === "string"
          ? [part.text]
          : [],
      )
      .join("\n")
      .trim();
    if (reply === null && text !== "") reply = text;
  }
  // Match each tool_use to its result by id; the text decides an empty poll.
  const usedTools = toolUses.some((use) => {
    if (use.name !== EMPTY_POLL_TOOL) return true;
    return toolResults.get(use.id)?.trim() !== EMPTY_POLL_RESULT;
  });
  return { reply: reply ?? "", usedTools };
}

/**
 * @typedef {{pushedAt: number|null, deadlineMs: number|null,
 *   stopsLeft: number, pings: number, done: boolean}} CheckState
 */

/** The state before a push. */
const FRESH = Object.freeze({
  pushedAt: null,
  deadlineMs: null,
  stopsLeft: 0,
  pings: 0,
  done: false,
});

/**
 * This session's state file, or null for an unsafe session id.
 * @param {unknown} sessionId
 * @param {string} [dir]
 * @returns {string|null}
 */
export function statePath(
  sessionId,
  dir = hookStateDir("COMPLETION_CHECK_STATE_DIR", "claude-completion-check"),
) {
  return sessionStatePath(sessionId, dir, ".json");
}

/**
 * The state in `path`. A damaged field gets its fresh value, so it arms.
 * @param {string} path
 * @returns {CheckState}
 */
export function readState(path) {
  let saved;
  try {
    saved = JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return { ...FRESH };
  }
  const number = (/** @type {unknown} */ value) =>
    typeof value === "number" && Number.isFinite(value) ? value : null;
  return {
    pushedAt: number(saved?.pushedAt),
    deadlineMs: number(saved?.deadlineMs),
    stopsLeft: number(saved?.stopsLeft) ?? 0,
    pings: number(saved?.pings) ?? 0,
    done: saved?.done === true,
  };
}

/**
 * @param {string} path
 * @param {CheckState} state
 * @returns {boolean} whether `state` reached `path`; on false, callers allow the stop
 */
function save(path, state) {
  try {
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  } catch {
    return false;
  }
  return writeFileNoFollow(path, JSON.stringify(state));
}

/**
<<<<<<< local
 * The PreToolUse arm: stamp the time of the first push.
 * @param {string} path
||||||| base
 * The PreToolUse arm: record when this session first ran a push. The matcher in
 * settings.json is what decided the command IS a push; this only stamps the time.
 * Later pushes leave the first stamp alone, so the arming window opens once.
 * @param {string} path the session's state file
=======
 * Record when this session first ran a push. `push-gate.mjs` decided the command
 * IS a push; this only stamps the time. Later pushes leave the first stamp alone,
 * so the arming window opens once.
 * @param {string} path the session's state file
>>>>>>> template
 * @param {number} now epoch milliseconds
 * @returns {boolean} whether this call recorded the first push
 */
export function recordPush(path, now) {
  const state = readState(path);
  if (state.pushedAt !== null) return false;
  return save(path, { ...state, pushedAt: now });
}

/**
<<<<<<< local
 * One Stop event: a block with the question, or null. An affirmation or the ping cap ends it.
 * @param {{session_id?: unknown, transcript_path?: unknown}} payload
||||||| base
 * One Stop event: the response that blocks it with the question, or null to allow
 * it. The arming draw is taken once, from the recorded push, and persists — so a
 * redraw on every event cannot keep it out of reach. Only an affirmation or a spent
 * ping budget ends the check; a stop allowed for any other reason leaves it armed.
 * @param {{session_id?: unknown, transcript_path?: unknown}} payload the Stop payload
=======
 * One Stop event: the response that blocks it with the question, or null to allow
 * it. The arming draw is taken once, from the recorded push, and persists — so a
 * redraw on every event cannot keep it out of reach. Only an affirmation or a spent
 * ping budget ends the check; a stop allowed for any other reason leaves it armed.
 * @param {{session_id?: unknown, transcript_path?: unknown,
 *   hook_event_name?: unknown}} payload the Stop payload
>>>>>>> template
 * @param {{stateDir?: string, maxPings?: number, now?: () => number,
 *   random?: () => number}} [options] test overrides
 * @returns {{decision: string, reason: string}|null}
 */
export function run(payload, options = {}) {
  if (process.env.COMPLETION_CHECK === "0") return null;
  // On another event a `decision: "block"` body would block that event instead.
  const event = payload?.hook_event_name;
  if (event !== undefined && event !== "Stop") return null;
  const path = statePath(payload?.session_id, options.stateDir);
  const transcript = payload?.transcript_path;
  if (path === null || typeof transcript !== "string") return null;
  const envMax = Number(process.env.COMPLETION_CHECK_MAX);
  // `Infinity` would never end the pings.
  const max =
    options.maxPings ??
    (Number.isInteger(envMax) && envMax > 0 ? envMax : DEFAULT_MAX_PINGS);
  const now = options.now ?? Date.now;
  const random = options.random ?? Math.random;

  const state = readState(path);
  if (state.done || state.pushedAt === null) return null;
  // Store the draw once, so every later Stop reads the same moment.
  const deadlineMs =
    state.deadlineMs ?? state.pushedAt + Math.floor(random() * PUSH_WINDOW_MS);
  const stopsLeft =
    state.deadlineMs === null
      ? 1 + Math.floor(random() * ARMING_STOPS_MAX)
      : state.stopsLeft;
  const armed = { ...state, deadlineMs, stopsLeft };

  const { reply, usedTools } = readTurn(readTranscriptTail(transcript));
  if (state.pings === 0) {
    // A turn with nothing to certify does not count, and the question stays owed.
    if (!usedTools || reply === "") {
      save(path, armed);
      return null;
    }
    if (now() < deadlineMs && stopsLeft > 1) {
      save(path, { ...armed, stopsLeft: stopsLeft - 1 });
      return null;
    }
  } else if (isAffirmative(reply)) {
    // Only after a ping does the reply answer the question, not the USER.
    save(path, { ...armed, done: true });
    return null;
  }
  const ping = state.pings + 1;
  if (ping > max) {
    save(path, { ...armed, done: true });
    return null;
  }
  return save(path, { ...armed, pings: ping })
    ? { decision: "block", reason: question(ping, max) }
    : null;
}

if (isMain(import.meta.url)) {
  try {
    const raw = await readStdinJson();
    const payload =
      typeof raw === "object" && raw !== null
        ? /** @type {{session_id?: unknown, transcript_path?: unknown}} */ (raw)
        : {};
    const response = run(payload);
    if (response) process.stdout.write(`${JSON.stringify(response)}\n`);
  } catch {
    // Fail open: a defect of this hook never holds a session open.
  }
}
