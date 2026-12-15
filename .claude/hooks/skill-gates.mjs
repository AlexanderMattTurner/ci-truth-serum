#!/usr/bin/env node
/**
 * PreToolUse entry point for the skill gates. It runs each judge and denies the call
 * with the first reason. Each judge states its own scope.
 *
 * It fails open: a crash lets the call through, and a missed reminder costs less than
 * a blocked session. It has no dependencies, so it runs on a bare `node`.
 */
import { judgePlanSkill } from "./gate-plan-skill.mjs";
import { judgePrSkill } from "./gate-pr-skill.mjs";
import { judgeTestsSkill } from "./gate-tests-skill.mjs";
import { denyToolCall, isMain, readStdinJson } from "./lib-hook-io.mjs";

/**
<<<<<<< local
 * The gates, in the order a reason is taken from.
 * @type {ReadonlyArray<(payload: any) => string|null>}
||||||| base
 * Every gate, in the order a reason is taken from. A payload triggers at most one
 * in practice, since their predicates name disjoint tools and paths.
 * @type {ReadonlyArray<(payload: any) => string|null>}
=======
 * Every gate, in the order a reason is taken from. A payload triggers at most one
 * in practice, since their predicates name disjoint tools and paths.
 * @type {ReadonlyArray<(payload: any) => Promise<string|null>>}
>>>>>>> template
 */
export const GATES = Object.freeze([
  judgePrSkill,
  judgeTestsSkill,
  judgePlanSkill,
]);

/**
<<<<<<< local
 * Every gate runs, because each gate also records the skill call it sees.
 * @param {any} payload @returns {string|null}
||||||| base
 * The first deny reason any gate returns, or null to allow. Every gate runs even
 * once one has denied, because a gate also RECORDS the skill invocation it sees —
 * stopping early would drop the marker for the others.
 * @param {any} payload @returns {string|null}
=======
 * The first deny reason any gate returns, or null to allow. Every gate runs even
 * once one has denied, because a gate also RECORDS the skill invocation it sees —
 * stopping early would drop the marker for the others.
 * @param {any} payload @returns {Promise<string|null>}
>>>>>>> template
 */
export async function judge(payload) {
  let denial = null;
  for (const gate of GATES) {
    const reason = await gate(payload);
    if (reason !== null && denial === null) denial = reason;
  }
  return denial;
}

/**
<<<<<<< local
 * @param {any} payload @returns {string}
||||||| base
 * The hook response for a payload: a deny decision, or nothing at all when the
 * call is allowed.
 * @param {any} payload @returns {string}
=======
 * The hook response for a payload: a deny decision, or nothing at all when the
 * call is allowed.
 * @param {any} payload @returns {Promise<string>}
>>>>>>> template
 */
export async function response(payload) {
  const reason = await judge(payload);
  return reason === null ? "" : JSON.stringify(denyToolCall(reason));
}

if (isMain(import.meta.url)) {
  try {
    const out = await response(await readStdinJson());
    if (out) process.stdout.write(out);
  } catch {
    // Fail open: see the header.
  }
}
