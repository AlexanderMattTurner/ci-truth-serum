/**
 * PreToolUse reminder: a formal plan needs the `explore-plan` skill in this session.
 * It covers a plan FILE and a plan ISSUE. It is a reminder, not a boundary: it knows a
 * plan only by its NAME.
 */
import { createSkillGate, WRITE_TOOLS } from "./lib-skill-gate.mjs";
import { bashCommand, runsGh } from "./lib-shell-intent.mjs";

export const REQUIRED_SKILL = "explore-plan";

/** Prose extensions only, so plan-building code stays out. */
const PLAN_EXTENSIONS = new Set(["", "md", "markdown", "txt"]);

<<<<<<< local
const WRITE_TOOLS = new Set(["Write", "Edit"]);

/** Suffix-matched for any MCP mount point. */
||||||| base
/** The tools that write a file's contents. */
const WRITE_TOOLS = new Set(["Write", "Edit"]);

/** Suffix-matched: the same tool arrives under any mount point the server takes. */
=======
/** Suffix-matched: the same tool arrives under any mount point the server takes. */
>>>>>>> template
const ISSUE_MCP_TOOL_RE = /^mcp__.*(?:issue_write|create_issue)$/;

<<<<<<< local
/** The anchor keeps a quoted MENTION out. */
const GH_ISSUE_CREATE_RE = new RegExp(
  GH_AT_COMMAND_POSITION + String.raw`issue\s+create\b`,
);

||||||| base
/** The CLI spelling of the same issue. The anchor keeps a quoted MENTION out. */
const GH_ISSUE_CREATE_RE = new RegExp(
  GH_AT_COMMAND_POSITION + String.raw`issue\s+create\b`,
);

=======
>>>>>>> template
/**
 * Whether the text has "plan" as a WORD, so `explanation` does not match.
 * @param {unknown} text @returns {boolean}
 */
export function namesAPlan(text) {
  if (typeof text !== "string") return false;
  return text
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .some((word) => word === "plan" || word === "plans");
}

/**
 * Whether the BASENAME names a plan. A directory match would gate the skill's own files.
 * @param {unknown} filePath @returns {boolean}
 */
export function isPlanFile(filePath) {
  if (typeof filePath !== "string") return false;
  const base = filePath.slice(filePath.lastIndexOf("/") + 1);
  const dot = base.lastIndexOf(".");
  const stem = dot > 0 ? base.slice(0, dot) : base;
  const ext = dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
  return PLAN_EXTENSIONS.has(ext) && namesAPlan(stem);
}

/**
<<<<<<< local
 * Whether the payload creates a plan issue. Only `create` counts.
 * @param {any} payload @returns {boolean}
||||||| base
 * Does this payload open a plan issue, by either spelling? A terminal session
 * takes the CLI route and a web session the MCP route, so covering one moves the
 * session to the other.
 *
 * Only `create`: an issue that already exists already passed the gate. The CLI arm reads the whole
 * command rather than the `--title` argument, which needs no shell parser and
 * errs toward the reminder rather than the miss.
 * @param {any} payload @returns {boolean}
=======
 * Does this payload open a plan issue, by either spelling? A terminal session
 * takes the CLI route and a web session the MCP route, so covering one moves the
 * session to the other.
 *
 * Only `create`: an issue that already exists already passed the gate. The CLI
 * arm looks for "plan" in the whole command rather than in the `--title`
 * argument, which errs toward the reminder rather than the miss.
 * @param {any} payload @returns {Promise<boolean>}
>>>>>>> template
 */
async function createsPlanIssue(payload) {
  const command = bashCommand(payload);
  if (command !== null)
    return namesAPlan(command) && runsGh(command, "issue", "create");
  if (!ISSUE_MCP_TOOL_RE.test(payload.tool_name)) return false;
  const { method, title } = payload.tool_input ?? {};
  if (typeof method === "string" && method !== "create") return false;
  return namesAPlan(title);
}

/**
<<<<<<< local
 * @param {any} payload @returns {boolean}
||||||| base
 * Does this payload write a formal plan, by any covered route?
 * @param {any} payload @returns {boolean}
=======
 * Does this payload write a formal plan, by any covered route?
 * @param {any} payload @returns {Promise<boolean>}
>>>>>>> template
 */
export async function writesFormalPlan(payload) {
  if (typeof payload?.tool_name !== "string") return false;
  if (WRITE_TOOLS.has(payload.tool_name))
    return isPlanFile(payload?.tool_input?.file_path);
  return createsPlanIssue(payload);
}

/**
 * The deny text names only the next step, never a way around the gate.
 * @param {string} toolName @returns {string}
 */
export function denyReason(toolName) {
  return (
    `Writing a formal plan requires the \`${REQUIRED_SKILL}\` skill, not ` +
    `invoked in this session (blocked: ${toolName}). Call the Skill tool with ` +
    `skill="${REQUIRED_SKILL}", follow it — above all the delete-toward verdict ` +
    `on every constraint and the critique pass to a fixed point — then retry ` +
    `this exact call. It will be allowed.`
  );
}

/**
 * @type {(payload: any) => string|null}
 */
export const judgePlanSkill = createSkillGate({
  skill: REQUIRED_SKILL,
  triggered: writesFormalPlan,
  reason: denyReason,
});
