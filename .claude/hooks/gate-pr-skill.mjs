/**
 * PreToolUse reminder: opening a PR requires the `pr-creation` skill in this session.
 *
<<<<<<< local
 * It covers `gh pr create` and any MCP `create_pull_request` tool, because a gate on
 * one route sends the agent to the other. It is a reminder, not a boundary. Other
 * HTTP clients and the web UI are out of scope.
||||||| base
 * Covers both routes an agent actually reaches for: the `gh pr create` CLI and any
 * MCP `create_pull_request` tool, whatever server it is mounted under. Locking one of
 * two equivalent doors just routes the agent through the other, which is what a
 * Bash-only matcher did in a web session where the MCP tool is the default route.
 *
 * A REMINDER, not a containment boundary — which is what bounds its scope. It checks
 * that the Skill tool was called, not that the compress-critique-fix loop ran, and it
 * covers only those two tools. Deliberately out of scope, named so nobody reads this
 * as covering them: `gh api` to `repos/…/pulls` or the `createPullRequest` GraphQL
 * mutation, `curl` to the same endpoint, a script whose body runs `gh pr create`, the
 * web UI. Each is some HTTP client, so matching them means matching arbitrary
 * programs. The deny text claims only the two tools above.
=======
 * Covers both routes an agent actually reaches for: the `gh pr create` CLI and any
 * MCP `create_pull_request` tool, whatever server it is mounted under. Locking one of
 * two equivalent doors just routes the agent through the other, which is what a
 * Bash-only matcher did in a web session where the MCP tool is the default route.
 *
 * A REMINDER, not a containment boundary — which is what bounds its scope. It checks
 * that the Skill tool was called, not that the compress-critique-fix loop ran, and it
 * covers only the routes `opensPullRequest` names. The deny text claims only those.
>>>>>>> template
 */
import { createSkillGate } from "./lib-skill-gate.mjs";
import { opensPullRequest } from "./lib-shell-intent.mjs";

export const REQUIRED_SKILL = "pr-creation";

<<<<<<< local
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

||||||| base
/** Suffix-matched: the same tool arrives as `mcp__github__…` or `mcp__github_remote__…`. */
const PR_MCP_TOOL_RE = /^mcp__.*create_pull_request$/;

/**
 * `create\b` counts `create-draft` and not `creates`; the shared anchor rejects
 * `mygh pr create` and, equally, a quoted MENTION of the command in some other
 * program's argument.
 */
const GH_PR_CREATE_RE = new RegExp(
  GH_AT_COMMAND_POSITION + String.raw`pr\s+create\b`,
);

/**
 * Does this payload open a pull request, by either covered route?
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

=======
>>>>>>> template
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
  triggered: opensPullRequest,
  reason: denyReason,
});
