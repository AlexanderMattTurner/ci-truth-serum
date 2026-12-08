#!/usr/bin/env node
/**
 * UserPromptSubmit: drop two kinds of PR webhook turn that the agent cannot act on.
 *
 *   1. A CI failure on a HeadSHA that heads no remote branch. Branch protection
 *      judges only the current head, so the stale red blocks nothing.
 *   2. A github-actions[bot] alert that carries `[ignore-notif]`. The author gate
 *      reads only the trusted header, so a forged body cannot drive suppression.
 *
 * It fails OPEN: it is a noise filter, not a defense, so any doubt passes the turn.
 */
import { execFile } from "node:child_process";
import { join } from "node:path";
import { promisify } from "node:util";

import { readStdinJson, errMessage, isMain } from "./lib-hook-io.mjs";
import { controlPlane, runJudgeCli } from "./lib-control-plane.mjs";

const pExecFile = promisify(execFile);

/** Only a red run can drop. */
export const RED_CONCLUSIONS = ["failure", "cancelled", "timed_out"];

// The brackets stop a prompt that only discusses the feature from a match.
export const IGNORE_NOTIF_MARKER = "[ignore-notif]";

// A downstream repo adds the marker of each bot comment that each push regenerates.
export const NOISE_COMMENT_MARKERS = [IGNORE_NOTIF_MARKER];

/**
 * The text above `<untrusted_external_data`, which only the harness writes. A body can
 * forge a `HeadSHA:` line, so structural fields match only here.
 * @param {string} prompt @returns {string}
 */
export function trustedHeader(prompt) {
  const bodyAt = prompt.indexOf("<untrusted_external_data");
  return bodyAt === -1 ? prompt : prompt.slice(0, bodyAt);
}

/**
 * The body can be entity-encoded.
 * @param {string} prompt @param {string} marker @returns {boolean}
 */
function promptHasMarker(prompt, marker) {
  if (prompt.includes(marker)) return true;
  const escaped = marker.replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  return escaped !== marker && prompt.includes(escaped);
}

/**
 * The `PR:` line names the repo, so a multi-repo session queries the right origin.
 * @param {string} prompt @returns {{ sha: string, repo: string | null } | null}
 */
export function parseCiFailureEvent(prompt) {
  if (!prompt.includes("<github-webhook-activity>")) return null;
  const header = trustedHeader(prompt);
  const conclusion = /^Conclusion:[ \t]*(?<state>[a-z_]+)[ \t]*$/m.exec(header);
  if (!RED_CONCLUSIONS.includes(conclusion?.groups?.state ?? "")) return null;
  const sha = /^HeadSHA:[ \t]*(?<sha>[0-9a-f]{40})[ \t]*$/m.exec(header);
  const found = sha?.groups?.sha;
  if (!found) return null;
  const pr = /^PR:[ \t]*(?<repo>[\w.-]+\/[\w.-]+)#\d+[ \t]*$/m.exec(header);
  return { sha: found, repo: pr?.groups?.repo ?? null };
}

/**
 * The author must be the bot in the trusted header; the marker can be anywhere.
 * @param {string} prompt @returns {{ marker: string } | null}
 */
export function parseNoiseComment(prompt) {
  if (!prompt.includes("<github-webhook-activity>")) return null;
  const isBot = /^Author:[ \t]*github-actions\[bot\][ \t]*$/m.test(
    trustedHeader(prompt),
  );
  if (!isBot) return null;
  const marker = NOISE_COMMENT_MARKERS.find((mk) =>
    promptHasMarker(prompt, mk),
  );
  return marker ? { marker } : null;
}

/**
 * Origin only: a head on a fork or a deleted branch reads stale and drops.
 * @param {string} sha @param {string} lsRemoteOut @returns {boolean}
 */
export function isCurrentHead(sha, lsRemoteOut) {
  return lsRemoteOut.split("\n").some((line) => line.startsWith(`${sha}\t`));
}

/** @param {string} str @returns {string} */
function reEscape(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Any git failure reads false.
 * @param {string} dir @param {string} repo @returns {Promise<boolean>}
 */
async function originIsRepo(dir, repo) {
  try {
    const { stdout } = await pExecFile(
      "git",
      ["-C", dir, "remote", "get-url", "origin"],
      { timeout: 4000 },
    );
    return new RegExp(`[/:]${reEscape(repo)}(?:\\.git)?/?\\s*$`).test(
      stdout.trim(),
    );
  } catch {
    return false;
  }
}

/**
 * The root, or the sibling `<root>/<name>` in a multi-repo session. Null fails open.
 * @param {string} repo @param {(string | undefined)[]} roots
 * @returns {Promise<string | null>}
 */
export async function repoCheckoutDir(repo, roots) {
  const name = repo.slice(repo.indexOf("/") + 1);
  for (const root of roots) {
    if (!root) continue;
    for (const dir of [root, join(root, name)]) {
      if (await originIsRepo(dir, repo)) return dir;
    }
  }
  return null;
}

/**
 * Throws on any git failure, and the judge then passes the event.
 * @param {string} cwd @returns {Promise<string>}
 */
export async function remoteHeads(cwd) {
  const { stdout } = await pExecFile(
    "git",
    ["ls-remote", "--heads", "origin"],
    { cwd, timeout: 8000 },
  );
  return stdout;
}

/**
 * Throws when no checkout matches, so the judge fails open.
 * @param {{ sha: string, repo: string | null }} parsed @returns {Promise<string>}
 */
export async function defaultListHeads(parsed) {
  const roots = [process.env.CLAUDE_PROJECT_DIR, process.cwd()];
  const dir = parsed.repo
    ? await repoCheckoutDir(parsed.repo, roots)
    : roots.find(Boolean);
  if (!dir) throw new Error(`no local checkout found for ${parsed.repo}`);
  return remoteHeads(dir);
}

/**
 * @param {any} event
 * @param {(parsed: { sha: string, repo: string | null }) => Promise<string>} [listHeads]
 * @returns {Promise<{ decision: string, reason?: string }>}
 */
export async function judgeDropWebhookNoise(
  event,
  listHeads = defaultListHeads,
) {
  const { Decision, EventKind } = controlPlane();
  if (event.event !== EventKind.PROMPT_SUBMIT)
    return { decision: Decision.ALLOW };
  const prompt =
    typeof event.input.prompt === "string" ? event.input.prompt : "";

  const noise = parseNoiseComment(prompt);
  if (noise)
    return {
      decision: Decision.DENY,
      reason:
        `Dropped a non-actionable github-actions[bot] alert (marker ` +
        `${noise.marker}): a status comment regenerated in place on every push, ` +
        "or a notification explicitly opted out of waking the agent.",
    };

  const parsed = parseCiFailureEvent(prompt);
  if (!parsed) return { decision: Decision.ALLOW };
  let heads;
  try {
    heads = await listHeads(parsed);
  } catch {
    return { decision: Decision.ALLOW };
  }
  if (isCurrentHead(parsed.sha, heads)) return { decision: Decision.ALLOW };
  return {
    decision: Decision.DENY,
    reason:
      `Dropped superseded CI-failure event: ${parsed.sha.slice(0, 12)} is no ` +
      "longer the head of any remote branch, so a newer push already replaced " +
      "this run. Only failures on a PR's current head are actionable.",
  };
}

/**
 * @param {() => Promise<any> | any} read
 * @param {(chunk: string) => void} write
 * @param {(parsed: { sha: string, repo: string | null }) => Promise<string>} [listHeads]
 * @returns {Promise<void>}
 */
export async function main(read, write, listHeads = defaultListHeads) {
  await runJudgeCli(
    "drop-superseded-ci-events",
    (event) => judgeDropWebhookNoise(event, listHeads),
    {
      readInput: read,
      write,
      // Fail open: no stdout means no verdict.
      onError: (err) =>
        process.stderr.write(
          `drop-superseded-ci-events passing event through: ${errMessage(err)}\n`,
        ),
    },
  );
}

if (isMain(import.meta.url)) {
  await main(readStdinJson, (chunk) => process.stdout.write(chunk));
}
