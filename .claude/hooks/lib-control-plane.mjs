/**
 * Bridge to the agent-agnostic control plane (agent-control-plane-core).
 *
 * Judges take a normalized event and return a verdict. The claude adapter parses the native
 * hook payload and renders the verdict, so the package is the one source of the Claude hook
 * wire format. This module owns the package load, `nativeStdout`, and `runJudgeCli`.
 *
 * Fail-open: each hook here that uses the control plane is advisory. A missing package leaves
 * the bindings undefined, and the hook passes the event through. `session-setup.sh`'s
 * `pnpm install` provides the package for warm turns.
 */
import { errMessage, lazyImport, readStdinJson } from "./lib-hook-io.mjs";

// A *caught* dynamic import: a static import would crash the hook at load on a fresh clone.
// A failed load leaves the bindings undefined, so controlPlane() throws into the hook's catch.
const { claudeAdapter } = await lazyImport("agent-control-plane-core/claude");
const { Decision, EventKind } = await lazyImport("agent-control-plane-core");

/**
 * The loaded bindings, or a throw that the hook's catch turns into its failure posture.
 * Overrides let tests drive the unavailable arm in-process.
 * @param {{ claudeAdapter?: unknown, Decision?: unknown, EventKind?: unknown }} [overrides]
 * @returns {{ claudeAdapter: any, Decision: any, EventKind: any }}
 */
export function controlPlane(overrides = {}) {
  const bindings = { claudeAdapter, Decision, EventKind, ...overrides };
  if (!bindings.claudeAdapter || !bindings.Decision || !bindings.EventKind)
    throw new Error(
      "agent-control-plane-core is unavailable (fresh clone / cold start?)",
    );
  return bindings;
}

/**
 * Serialize a native response for Claude Code's stdout, or null when the body says nothing
 * more than a silent exit 0. Claude Code parses hook stdout as JSON only on exit 0, so the
 * hooks always exit 0 and ignore the adapter's exit_code.
 * @param {{ stdout?: any }} response a native response from adapter.render
 * @returns {string | null}
 */
export function nativeStdout(response) {
  const stdout = response.stdout;
  if (!stdout) return null;
  // Directives live either at the top level (decision/reason) or inside
  // hookSpecificOutput; a body that is only the echoed hookEventName says nothing.
  const body = stdout.hookSpecificOutput;
  const meaningful =
    Object.keys(stdout).some((key) => key !== "hookSpecificOutput") ||
    (body !== undefined &&
      Object.keys(body).some((key) => key !== "hookEventName"));
  return meaningful ? JSON.stringify(stdout) : null;
}

/**
 * Run a judge hook's CLI transport: stdin, the claude adapter, the judge, stdout. Stdin is
 * read BEFORE the bindings, so a cold-start failure reaches `onError(err, input)` with the
 * input. Each throw goes to stderr and `onError`; the process always exits 0.
 * @param {string} hookName prefix for the stderr diagnostic
 * @param {(event: any) => any | Promise<any>} judge
 * @param {{
 *   onError: (err: unknown, input: unknown) => void,
 *   transformInput?: (input: unknown) => unknown,
 *   readInput?: () => Promise<unknown>,
 *   write?: (chunk: string) => void,
 * }} opts
 * @returns {Promise<void>}
 */
export async function runJudgeCli(
  hookName,
  judge,
  {
    onError,
    transformInput = (raw) => raw,
    readInput = readStdinJson,
    write = (chunk) => process.stdout.write(chunk),
  },
) {
  let input;
  try {
    input = await readInput();
    const { claudeAdapter: adapter } = controlPlane();
    const event = adapter.parse(transformInput(input));
    const out = nativeStdout(adapter.render(await judge(event), event));
    if (out !== null) write(out);
  } catch (err) {
    process.stderr.write(`${hookName} hook error: ${errMessage(err)}\n`);
    onError(err, input);
  }
}
