/**
 * PreToolUse reminder: opening a PR requires the `pr-creation` skill in this session.
 *
 * It covers `gh pr create` and any MCP `create_pull_request` tool, because a gate on
 * one route sends the agent to the other. It is a reminder, not a boundary. Other
 * HTTP clients and the web UI are out of scope.
 */
import { createSkillGate, GH_AT_COMMAND_POSITION } from "./lib-skill-gate.mjs";

export const REQUIRED_SKILL = "pr-creation";

/** Suffix match: the server prefix can change. */
const PR_MCP_TOOL_RE = /^mcp__.*create_pull_request$/;

/** `create\b` matches `create-draft` but not `creates`. */
const GH_PR_CREATE_RE = new RegExp(
  GH_AT_COMMAND_POSITION + String.raw`pr\s+create\b`,
);

/**
 * @param {any} payload @returns {boolean}
 */
export function createsPullRequest(payload) {
  if (typeof payload?.tool_name !== "string") return false;
  if (PR_MCP_TOOL_RE.test(payload.tool_name)) return true;
  const command = payload?.tool_input?.command;
  return (
    payload.tool_name === "Bash" &&
    typeof command === "string" &&
    GH_PR_CREATE_RE.test(command)
  );
}

/**
 * The deny text names only the next step. A way around the gate would help the
 * agent skip it.
 * @param {string} toolName @returns {string}
 */
export function denyReason(toolName) {
  return (
    `Opening a PR requires the \`${REQUIRED_SKILL}\` skill, not invoked in this ` +
    `session (blocked: ${toolName}). Call the Skill tool with ` +
    `skill="${REQUIRED_SKILL}", follow it — above all the compress-critique-fix ` +
    `loop over the diff and the PR body, which is the point of the gate — then ` +
    `retry this exact call. It will be allowed.`
  );
}

/**
 * @type {(payload: any) => string|null}
 */
export const judgePrSkill = createSkillGate({
  skill: REQUIRED_SKILL,
  triggered: createsPullRequest,
  reason: denyReason,
});
