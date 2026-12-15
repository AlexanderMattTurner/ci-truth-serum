#!/usr/bin/env node
/**
 * PostToolUse advisory: read the transcript to see whether the current user-turn runs in
 * parallel, by sub-agent delegation or by tool batches in one message. After a long serial
 * streak, it adds a nudge with the real numbers, which enforces CLAUDE.md's parallelism rule.
 *
 * It never blocks, because serial work can be correct. It fails OPEN, and a /tmp sentinel
 * limits it to one nudge per user-turn segment. It has no dependencies.
 */
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  hookSpecificOutput,
  isMain,
  readStdinJson,
  readTranscriptTail,
  writeFileNoFollow,
} from "./lib-hook-io.mjs";

/** Serial tool-turns before the nudge. A short chain (read -> edit -> test) stays under it. */
export const SERIAL_TOOL_TURN_THRESHOLD = 15;

/** User-turns with NO delegation before the cadence nudge, for serial work over short turns. */
export const TURN_CADENCE_THRESHOLD = 8;

/** One call in the segment silences the nudge. The CLI names the sub-agent tool `Task`, and
 * the remote harness names it `Agent`. */
export const DELEGATION_TOOLS = new Set(["Task", "Agent", "Workflow"]);

/**
 * The tool_use blocks of a main-thread assistant line, else [].
 * @param {any} entry
 * @returns {Array<{ type: string, name: string }>}
 */
function toolUsesOf(entry) {
  if (typeof entry !== "object" || entry === null) return [];
  if (entry.isSidechain === true || entry.type !== "assistant") return [];
  const content = entry.message?.content;
  if (!Array.isArray(content)) return [];
  return content.filter(
    (block) =>
      block !== null && typeof block === "object" && block.type === "tool_use",
  );
}

/**
 * Stats after the last user prompt. A tool "turn" is one `message.id`, not one line.
 * @param {string} jsonlText transcript tail, JSONL
 * @returns {{
 *   toolTurns: number, totalCalls: number, batchedTurns: number,
 *   maxBatch: number, delegations: number, segmentKey: string,
 * }}
 */
export function analyzeParallelism(jsonlText) {
  /** @type {Map<string, { calls: number, delegations: number }>} */
  let turns = new Map();
  let segmentKey = "head";
  let turnsSinceDelegation = 0;
  for (const line of jsonlText.split("\n")) {
    if (line.trim() === "") continue;
    /** @type {any} */
    let entry;
    try {
      entry = JSON.parse(line);
    } catch {
      continue;
    }
    if (typeof entry !== "object" || entry === null) continue;
    if (
      entry.isSidechain !== true &&
      entry.type === "user" &&
      !("toolUseResult" in entry)
    ) {
      // A real user prompt: a tool result always carries toolUseResult.
      turns = new Map();
      segmentKey = typeof entry.uuid === "string" ? entry.uuid : "head";
      turnsSinceDelegation += 1;
      continue;
    }
    const uses = toolUsesOf(entry);
    if (uses.length === 0) continue;
    const id =
      typeof entry.message?.id === "string"
        ? entry.message.id
        : String(entry.uuid);
    const turn = turns.get(id) ?? { calls: 0, delegations: 0 };
    turn.calls += uses.length;
    turn.delegations += uses.filter((block) =>
      DELEGATION_TOOLS.has(block.name),
    ).length;
    turns.set(id, turn);
    if (uses.some((block) => DELEGATION_TOOLS.has(block.name)))
      turnsSinceDelegation = 0;
  }
  let totalCalls = 0;
  let batchedTurns = 0;
  let maxBatch = 0;
  let delegations = 0;
  for (const turn of turns.values()) {
    totalCalls += turn.calls;
    if (turn.calls >= 2) batchedTurns += 1;
    if (turn.calls > maxBatch) maxBatch = turn.calls;
    delegations += turn.delegations;
  }
  return {
    toolTurns: turns.size,
    totalCalls,
    batchedTurns,
    maxBatch,
    delegations,
    segmentKey,
    turnsSinceDelegation,
  };
}

/**
 * @param {ReturnType<typeof analyzeParallelism>} stats
 * @returns {string}
 */
export function nudgeMessage(stats) {
  return (
    `Parallelism check: ${stats.toolTurns} tool-calling turns ` +
    `(${stats.totalCalls} tool calls) this user-turn with ZERO sub-agent ` +
    `delegations and ${stats.batchedTurns} batched turn(s). CLAUDE.md says ` +
    `to run independent steps in parallel: partition the remaining work ` +
    `now, fan every independently-delegable piece out to parallel ` +
    `sub-agents (Task/Agent) in one batch, and batch independent tool ` +
    `calls into a single message. If ALL remaining work is genuinely ` +
    `dependent, continue — this note is advisory and fires at most once ` +
    `per user turn.`
  );
}

/**
 * @param {number} turnsSinceDelegation
 * @returns {string}
 */
export function cadenceNudgeMessage(turnsSinceDelegation) {
  return (
    `Subagent check: ${turnsSinceDelegation} turns have passed since you last ` +
    `delegated to a sub-agent. Before continuing, ask whether ANY remaining ` +
    `work is independently delegable right now — a standalone file plus its ` +
    `tests, a research question, a probe, a report, an independent ` +
    `investigation. CLAUDE.md says to run independent steps in parallel: if ` +
    `yes, partition the work and fan every disjoint piece out to parallel ` +
    `sub-agents (Task/Agent) in one batch, keeping only the truly serial or ` +
    `guard-blocked residue (.claude/) for yourself. If every remaining piece ` +
    `is genuinely dependent, continue — this note is advisory and re-asks ` +
    `every ${TURN_CADENCE_THRESHOLD} turns.`
  );
}

/**
 * The serial-streak nudge has more useful counts, so it wins over the cadence nudge.
 * @param {ReturnType<typeof analyzeParallelism>} stats
 * @returns {string | null}
 */
export function nudgeFor(stats) {
  if (stats.delegations === 0 && stats.toolTurns >= SERIAL_TOOL_TURN_THRESHOLD)
    return nudgeMessage(stats);
  if (
    stats.turnsSinceDelegation >= TURN_CADENCE_THRESHOLD &&
    stats.turnsSinceDelegation % TURN_CADENCE_THRESHOLD === 0
  )
    return cadenceNudgeMessage(stats.turnsSinceDelegation);
  return null;
}

/**
 * A hash key, so no id becomes a path component.
 * @param {string} sessionId @param {string} segmentKey @param {string} dir @returns {string}
 */
export function nudgeSentinel(sessionId, segmentKey, dir) {
  const key = createHash("sha256")
    .update(`${sessionId}\n${segmentKey}`)
    .digest("hex")
    .slice(0, 16);
  return join(dir, `.claude-parallelism-nudge-${key}`);
}

/**
 * @param {any} payload
 * @param {{ readTranscript: (path: string) => string,
 *   alreadyNudged: (sessionId: string, segmentKey: string) => boolean,
<<<<<<< local
 *   recordNudged: (sessionId: string, segmentKey: string) => void }} deps
 * @returns {{ hookSpecificOutput: { hookEventName: string, additionalContext: string } } | null}
||||||| base
 *   recordNudged: (sessionId: string, segmentKey: string) => void,
 * }} deps
 * @returns {{ hookSpecificOutput: { hookEventName: string, additionalContext: string } } | null}
=======
 *   recordNudged: (sessionId: string, segmentKey: string) => void,
 * }} deps
 * @returns {ReturnType<typeof hookSpecificOutput> | null}
>>>>>>> template
 */
export function judgeParallelism(payload, deps) {
  if (typeof payload !== "object" || payload === null) return null;
  if (payload.hook_event_name !== "PostToolUse") return null;
  if (DELEGATION_TOOLS.has(payload.tool_name)) return null;
  const { transcript_path: transcriptPath, session_id: sessionId } = payload;
  if (typeof transcriptPath !== "string" || typeof sessionId !== "string")
    return null;
  const stats = analyzeParallelism(deps.readTranscript(transcriptPath));
  const message = nudgeFor(stats);
  if (message === null) return null;
  if (deps.alreadyNudged(sessionId, stats.segmentKey)) return null;
  deps.recordNudged(sessionId, stats.segmentKey);
  return hookSpecificOutput("PostToolUse", { additionalContext: message });
}

if (isMain(import.meta.url)) {
  try {
    const payload = await readStdinJson();
    const sentinelDir = tmpdir();
    const response = judgeParallelism(payload, {
      readTranscript: (path) => readTranscriptTail(path),
      alreadyNudged: (sessionId, segmentKey) =>
        existsSync(nudgeSentinel(sessionId, segmentKey, sentinelDir)),
<<<<<<< local
      recordNudged: (sessionId, segmentKey) => {
        try {
          writeFileSync(nudgeSentinel(sessionId, segmentKey, sentinelDir), "");
        } catch {
          // A read-only /tmp only lets the note repeat.
        }
      },
||||||| base
      recordNudged: (sessionId, segmentKey) => {
        try {
          writeFileSync(nudgeSentinel(sessionId, segmentKey, sentinelDir), "");
        } catch {
          // A read-only /tmp just means the note may repeat — never a reason to fail.
        }
      },
=======
      // A failed write just means the note may repeat — never a reason to fail.
      recordNudged: (sessionId, segmentKey) =>
        writeFileNoFollow(
          nudgeSentinel(sessionId, segmentKey, sentinelDir),
          "",
        ),
>>>>>>> template
    });
    if (response !== null) process.stdout.write(JSON.stringify(response));
  } catch {
    process.exit(0); // Advisory: a hook fault never blocks the agent.
  }
}
