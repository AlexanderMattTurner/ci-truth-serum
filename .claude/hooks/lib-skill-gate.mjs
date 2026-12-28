/**
 * Shared code for the skill gates: a per-session marker records the Skill call, and a
 * judge denies the gated action until that call.
 */
import { mkdirSync, readFileSync } from "node:fs";
import { dirname } from "node:path";

import {
  hookStateDir,
  SAFE_NAME_RE,
  sessionStatePath,
  writeFileNoFollow,
} from "./lib-hook-io.mjs";

/**
 * The tools that write a file's contents. `NotebookEdit` is deliberately absent:
 * no gate's path convention names a `.ipynb`, and this repo tracks no notebooks,
 * so including it would advertise coverage the gates do not have.
 */
export const WRITE_TOOLS = new Set(["Write", "Edit"]);

/**
 * Null for an unsafe name, so `a/b` and `a_b` never collide.
 * @param {unknown} sessionId @param {string} skill @returns {string|null}
 */
function markerPath(sessionId, skill) {
  if (!SAFE_NAME_RE.test(skill)) return null;
  // Per skill, not per session: one gate's invocation must not satisfy another's.
  return sessionStatePath(
    sessionId,
    hookStateDir("CLAUDE_SKILL_GATE_DIR", "skill-gate"),
    `.${skill}.marker`,
  );
}

/**
 * `plugin:skill` counts; `pr-creation-notes` does not.
 * @param {any} payload @param {string} skill @returns {boolean}
 */
export function invokesSkill(payload, skill) {
  if (payload?.tool_name !== "Skill") return false;
  const invoked = payload?.tool_input?.skill;
  if (typeof invoked !== "string") return false;
  return invoked.split(":").at(-1)?.trim() === skill;
}

function markerSays(path, skill) {
  try {
    return readFileSync(path, "utf8").trim() === skill;
  } catch {
    return false;
  }
}

/**
 * @param {{skill: string, triggered: (p: any) => boolean|Promise<boolean>, reason: (t: string) => string}} spec
 * @returns {(payload: any) => Promise<string|null>}
 */
export function createSkillGate({ skill, triggered, reason }) {
  return async function judge(payload) {
    const path = markerPath(payload?.session_id, skill);
    if (invokesSkill(payload, skill)) {
      // No-follow blocks a planted symlink. A failed write costs only a reminder.
      if (path !== null)
        try {
          mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
          writeFileNoFollow(path, skill);
        } catch {
          return null;
        }
      return null;
    }
    if (!(await triggered(payload))) return null;
    // With no session key, nothing can satisfy the gate, so it passes.
    if (path === null || markerSays(path, skill)) return null;
    return reason(payload.tool_name);
  };
}
