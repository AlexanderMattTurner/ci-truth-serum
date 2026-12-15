/**
 * Shared code for the skill gates: a per-session marker records the Skill call, and a
 * judge denies the gated action until that call.
 */
import { mkdirSync, readFileSync } from "node:fs";
import { dirname } from "node:path";

<<<<<<< local
import { writeFileNoFollow } from "./lib-hook-io.mjs";

const SAFE_NAME_RE = /^[\w-]+$/;
||||||| base
import { writeFileNoFollow } from "./lib-hook-io.mjs";

/** Both halves of a marker filename are path segments, so both are validated. */
const SAFE_NAME_RE = /^[\w-]+$/;
=======
import {
  hookStateDir,
  SAFE_NAME_RE,
  sessionStatePath,
  writeFileNoFollow,
} from "./lib-hook-io.mjs";
>>>>>>> template

/**
<<<<<<< local
 * Anchors `gh` at a command start, so a quoted mention passes. `\s*` here causes ReDoS.
||||||| base
 * PROBLEM CLASS — a gate matches a CLI invocation that is only MENTIONED, not
 * run: the words sit inside a quoted argument (`git commit -m "... gh pr create
 * ..."`), a grep pattern, or a heredoc body, and the gate denies a call that
 * creates nothing. Every `gh`-matching gate needs the same anchor, so it is
 * defined once here: the start of the command, or just after a shell separator.
 *
 * A prefix string rather than a RegExp, because each gate appends its own
 * subcommand and compiles the result once at load. The separator class and the
 * run after it do not overlap — `\s*` there would also match the `\n` in the
 * class, which is polynomial-backtracking ReDoS.
=======
 * The tools that write a file's contents. `NotebookEdit` is deliberately absent:
 * no gate's path convention names a `.ipynb`, and this repo tracks no notebooks,
 * so including it would advertise coverage the gates do not have.
>>>>>>> template
 */
export const WRITE_TOOLS = new Set(["Write", "Edit"]);

/**
 * Null for an unsafe name, so `a/b` and `a_b` never collide.
 * @param {unknown} sessionId @param {string} skill @returns {string|null}
 */
function markerPath(sessionId, skill) {
  if (!SAFE_NAME_RE.test(skill)) return null;
<<<<<<< local
  const dir = process.env.CLAUDE_SKILL_GATE_DIR || join(tmpdir(), "skill-gate");
  return join(dir, `${sessionId}.${skill}.marker`);
||||||| base
  const dir = process.env.CLAUDE_SKILL_GATE_DIR || join(tmpdir(), "skill-gate");
  // Per skill, not per session: one gate's invocation must not satisfy another's.
  return join(dir, `${sessionId}.${skill}.marker`);
=======
  // Per skill, not per session: one gate's invocation must not satisfy another's.
  return sessionStatePath(
    sessionId,
    hookStateDir("CLAUDE_SKILL_GATE_DIR", "skill-gate"),
    `.${skill}.marker`,
  );
>>>>>>> template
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
<<<<<<< local
 * @param {{skill: string, triggered: (p: any) => boolean, reason: (t: string) => string}} spec
 * @returns {(payload: any) => string|null}
||||||| base
 * Build a gate's judge: a function returning a deny reason for a payload, or null
 * to pass. Records the marker when the payload IS the skill invocation, so the
 * observation and the check live together.
 *
 * @param {object} spec
 * @param {string} spec.skill        the skill the gate requires
 * @param {(payload: any) => boolean} spec.triggered  does this payload need it?
 * @param {(toolName: string) => string} spec.reason  the deny text
 * @returns {(payload: any) => string|null}
=======
 * Build a gate's judge: a function returning a deny reason for a payload, or null
 * to pass. Records the marker when the payload IS the skill invocation, so the
 * observation and the check live together.
 *
 * @param {object} spec
 * @param {string} spec.skill        the skill the gate requires
 * @param {(payload: any) => boolean|Promise<boolean>} spec.triggered  does this
 *   payload need it?
 * @param {(toolName: string) => string} spec.reason  the deny text
 * @returns {(payload: any) => Promise<string|null>}
>>>>>>> template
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
<<<<<<< local
    if (!triggered(payload)) return null;
    // With no session key, nothing can satisfy the gate, so it passes.
||||||| base
    if (!triggered(payload)) return null;
    // No session key means no way to tell whether the skill ran, and a reminder
    // that can never be satisfied is a wedge with no remedy — worse than a missed
    // one.
=======
    if (!(await triggered(payload))) return null;
    // No session key means no way to tell whether the skill ran, and a reminder
    // that can never be satisfied is a wedge with no remedy — worse than a missed
    // one.
>>>>>>> template
    if (path === null || markerSays(path, skill)) return null;
    return reason(payload.tool_name);
  };
}
