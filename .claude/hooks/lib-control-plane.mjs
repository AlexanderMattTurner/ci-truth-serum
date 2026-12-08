/**
 * Bridge to agent-control-plane-core, which owns the hook wire format.
 * Fail-open: with no package, the hook passes the event.
 */
import { errMessage, lazyImport, readStdinJson } from "./lib-hook-io.mjs";

// Caught, so a fresh clone with no package does not crash at load.
const { claudeAdapter } = await lazyImport("agent-control-plane-core/claude");
const { Decision, EventKind } = await lazyImport("agent-control-plane-core");

/**
 * The bindings, or a throw.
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
 * The stdout JSON, or null when it says nothing.
 * @param {{ stdout?: any }} response
 * @returns {string | null}
 */
export function nativeStdout(response) {
  const stdout = response.stdout;
  if (!stdout) return null;
  const body = stdout.hookSpecificOutput;
  const meaningful =
    Object.keys(stdout).some((key) => key !== "hookSpecificOutput") ||
    (body !== undefined &&
      Object.keys(body).some((key) => key !== "hookEventName"));
  return meaningful ? JSON.stringify(stdout) : null;
}

/**
 * Run a judge on stdin. A throw goes to stderr and `onError`.
 * @param {string} hookName @param {(event: any) => any | Promise<any>} judge
 * @param {{onError: (err: unknown, input: unknown) => void, transformInput?: (input: unknown)
 *   => unknown, readInput?: () => Promise<unknown>, write?: (chunk: string) => void}} opts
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
