/**
 * The shared machinery behind every "this action requires that skill" PreToolUse reminder.
 * A per-session, per-skill marker records the Skill call, and a judge denies the gated
 * action until that call. ONE module, because per-gate copies would share one $TMPDIR
 * namespace and drift apart. These are REMINDERS, not containment boundaries: a gate checks
 * the Skill call, not what the agent did after it. Each gate's header names what it leaves out.
 */
import { mkdirSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";

import { writeFileNoFollow } from "./lib-hook-io.mjs";

/** Both halves of a marker filename are path segments, so both are validated. */
const SAFE_NAME_RE = /^[\w-]+$/;

/**
 * The command-position anchor for every `gh`-matching gate: the command start, or just after
 * a shell separator. Without it, a gate denies a call that only MENTIONS the CLI in a quoted
 * argument, a grep pattern or a heredoc. Each gate appends its subcommand. The separator class
 * and the run after it do not overlap, because `\s*` there backtracks polynomially (ReDoS).
 */
export const GH_AT_COMMAND_POSITION = String.raw`(?:^|[\n;|&()])[ \t]*gh\s+`;

/**
 * This session's marker path for `skill`, or null when either half is not a safe filename.
 * A rewrite would be many-to-one, so `a/b` and `a_b` would share a marker.
 * @param {unknown} sessionId @param {string} skill @returns {string|null}
 */
export function markerPath(sessionId, skill) {
  if (typeof sessionId !== "string" || !SAFE_NAME_RE.test(sessionId))
    return null;
  if (!SAFE_NAME_RE.test(skill)) return null;
  const dir = process.env.CLAUDE_SKILL_GATE_DIR || join(tmpdir(), "skill-gate");
  // Per skill, not per session: one gate's invocation must not satisfy another's.
  return join(dir, `${sessionId}.${skill}.marker`);
}

/**
 * A `plugin:skill` spelling counts; a merely similar name (`pr-creation-notes`)
 * does not.
 * @param {any} payload @param {string} skill @returns {boolean}
 */
export function invokesSkill(payload, skill) {
  if (payload?.tool_name !== "Skill") return false;
  const invoked = payload?.tool_input?.skill;
  if (typeof invoked !== "string") return false;
  return invoked.split(":").at(-1)?.trim() === skill;
}

/** @param {string} path @param {string} skill @returns {boolean} */
function markerSays(path, skill) {
  try {
    return readFileSync(path, "utf8").trim() === skill;
  } catch {
    return false;
  }
}

/**
 * Build a gate's judge, which returns a deny reason for a payload, or null to pass. It
 * records the marker when the payload IS the skill invocation. `reason` builds the deny text.
 * @param {{skill: string, triggered: (p: any) => boolean, reason: (t: string) => string}} spec
 * @returns {(payload: any) => string|null}
 */
export function createSkillGate({ skill, triggered, reason }) {
  return function judge(payload) {
    const path = markerPath(payload?.session_id, skill);
    if (invokesSkill(payload, skill)) {
      // Best-effort: a failed write costs a reminder. writeFileNoFollow stops a squatted
      // symlink at this predictable $TMPDIR path from redirecting the write.
      if (path !== null)
        try {
          mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
          writeFileNoFollow(path, skill);
        } catch {
          return null;
        }
      return null;
    }
    if (!triggered(payload)) return null;
    // With no session key, the gate cannot tell whether the skill ran. A reminder that
    // nothing can satisfy is worse than a missed one.
    if (path === null || markerSays(path, skill)) return null;
    return reason(payload.tool_name);
  };
}
