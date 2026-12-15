/**
 * PreToolUse reminder: a test edit needs the `writing-tests` skill in this session.
 * Tests often come as a side effect of another task. A reminder, not a boundary:
 * Bash and MCP writes are out of scope.
 */
import { createSkillGate, WRITE_TOOLS } from "./lib-skill-gate.mjs";

/** The skill this reminder requires. */
export const REQUIRED_SKILL = "writing-tests";

/**
 * The test-file naming conventions. Each matches whole path segments.
 * @type {ReadonlyArray<{name: string, re: RegExp}>}
 */
export const TEST_FILE_PATTERNS = Object.freeze([
  { name: "pytest module", re: /(?:^|\/)test_[^/]*\.py$/ },
  { name: "pytest module, suffix spelling", re: /(?:^|\/)[^/]*_test\.py$/ },
  { name: "node test module", re: /(?:^|\/)[^/]*\.test\.mjs$/ },
  { name: "pytest conftest", re: /(?:^|\/)conftest\.py$/ },
  // The harness modules that every suite imports.
  { name: "test harness module", re: /(?:^|\/)tests\/_[^/]*\.py$/ },
]);

<<<<<<< local
/** No `NotebookEdit`: no convention names one. */
const WRITE_TOOLS = new Set(["Write", "Edit"]);

/**
||||||| base
/**
 * The tools that write a file's contents. `NotebookEdit` is deliberately absent:
 * no convention above names a `.ipynb`, and this repo tracks no notebooks, so
 * including it would advertise coverage the gate does not have.
 */
const WRITE_TOOLS = new Set(["Write", "Edit"]);

/**
 * Is this path one of the repo's test files?
=======
/**
 * Is this path one of the repo's test files?
>>>>>>> template
 * @param {unknown} filePath @returns {boolean}
 */
export function isTestFile(filePath) {
  if (typeof filePath !== "string") return false;
  return TEST_FILE_PATTERNS.some(({ re }) => re.test(filePath));
}

/**
 * @param {any} payload @returns {boolean}
 */
export function editsTestFile(payload) {
  if (typeof payload?.tool_name !== "string") return false;
  if (!WRITE_TOOLS.has(payload.tool_name)) return false;
  return isTestFile(payload?.tool_input?.file_path);
}

/**
 * The deny text names only the next step, never a way around the gate.
 * @param {string} toolName @returns {string}
 */
export function denyReason(toolName) {
  return (
    `Editing a test file requires the \`${REQUIRED_SKILL}\` skill, not invoked ` +
    `in this session (blocked: ${toolName}). Call the Skill tool with ` +
    `skill="${REQUIRED_SKILL}", follow it — above all "test behavior, not ` +
    `source text" and the non-vacuity check that the test goes RED on the ` +
    `unfixed code — then retry this exact call. It will be allowed.`
  );
}

/**
 * @type {(payload: any) => string|null}
 */
export const judgeTestsSkill = createSkillGate({
  skill: REQUIRED_SKILL,
  triggered: editsTestFile,
  reason: denyReason,
});
