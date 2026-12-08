#!/usr/bin/env node
/**
 * UserPromptSubmit: drop non-actionable PR webhook turns before the model runs.
 *
 * A session subscribed to a PR wakes with a full-context `<github-webhook-activity>`
 * turn for each check run and each bot comment. Two kinds of turn carry nothing the
 * agent can act on:
 *
 *   1. A CI failure on a HeadSHA that a newer push superseded. Branch protection
 *      judges only the current head, so the stale red blocks nothing. The hook drops
 *      it when the HeadSHA heads no remote branch.
 *   2. A github-actions[bot] alert that carries the `[ignore-notif]` opt-out marker.
 *      The author gate reads only the TRUSTED HEADER, so a forged author line in an
 *      untrusted body cannot drive suppression.
 *
 * Posture: fail OPEN. This is an advisory noise filter, not a defense. The turn passes on
 * an unparsable payload, on a git or ls-remote failure, and on a SHA that heads a branch.
 *
 * The verdict goes out through agent-control-plane-core, which owns the hook wire format.
 */
import { execFile } from "node:child_process";
import { join } from "node:path";
import { promisify } from "node:util";

import { readStdinJson, errMessage, isMain } from "./lib-hook-io.mjs";
import { controlPlane, runJudgeCli } from "./lib-control-plane.mjs";

const pExecFile = promisify(execFile);

/** Conclusions that mark a run as red; success/skipped events are never dropped. */
export const RED_CONCLUSIONS = ["failure", "cancelled", "timed_out"];

// A universal opt-out marker: a github-actions[bot] alert that carries it is dropped,
// with no code change here. The brackets keep a prompt that discusses the feature
// from matching.
export const IGNORE_NOTIF_MARKER = "[ignore-notif]";

// Markers that make a github-actions[bot] turn noise. A downstream repo adds the HTML
// marker of each status comment that its bots regenerate on each push. A machine marker
// AND the bot author keep untrusted PR or CI text from driving suppression.
export const NOISE_COMMENT_MARKERS = [IGNORE_NOTIF_MARKER];

/**
 * The structural prefix that the harness renders ABOVE the untrusted body, which it
 * wraps in `<untrusted_external_data …>`. A body can hold a `^HeadSHA:` line of its own,
 * so structural fields match only this prefix, which the harness alone controls.
 * @param {string} prompt @returns {string}
 */
export function trustedHeader(prompt) {
  const bodyAt = prompt.indexOf("<untrusted_external_data");
  return bodyAt === -1 ? prompt : prompt.slice(0, bodyAt);
}

/**
 * Whether MARKER appears in PROMPT, literal or with `<` and `>` entity-escaped. The
 * harness may entity-encode the untrusted body, so the drop fires either way.
 * @param {string} prompt @param {string} marker @returns {boolean}
 */
function promptHasMarker(prompt, marker) {
  if (prompt.includes(marker)) return true;
  const escaped = marker.replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  return escaped !== marker && prompt.includes(escaped);
}

/**
 * The HeadSHA (and owner/repo, when present) of a red-CI webhook event, or null.
 * The red `Conclusion:` and full `HeadSHA:` lines must sit in the trusted header. The
 * `PR:` line names the repo, so a multi-repo session queries the RIGHT origin. With no
 * `PR:` line, the repo is `null`, and the project root answers.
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
 * The marker of a non-actionable github-actions[bot] alert, or null. The author gate
 * reads only the trusted header. So an attacker who quotes a marker in a PR comment
 * carries their own author, and the hook ignores it. The marker lives in the body, so
 * it matches over the whole prompt, literal or entity-encoded.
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
 * True when SHA heads any remote branch in `git ls-remote --heads` output.
 * Origin only: a head on a fork remote, or on a branch deleted after its run, reads
 * stale and drops. That is acceptable while only origin branches run CI.
 * @param {string} sha @param {string} lsRemoteOut @returns {boolean}
 */
export function isCurrentHead(sha, lsRemoteOut) {
  return lsRemoteOut.split("\n").some((line) => line.startsWith(`${sha}\t`));
}

/**
 * Escape a string for literal use inside a RegExp.
 * @param {string} str @returns {string}
 */
function reEscape(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * True when DIR is a git checkout whose `origin` remote URL points at the GitHub
 * `owner/repo`. Any git failure reads false, so a non-git or other dir is skipped.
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
 * The local checkout whose remote heads answer for REPO: the project root, or for a
 * multi-repo session the sibling <root>/<name>. Null when no origin matches, so an
 * unresolved repo fails OPEN.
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
 * `git ls-remote --heads origin` from CWD. Throws on any git failure/timeout;
 * the judge's catch converts that into a pass.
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
 * The remote heads of the repo that the CI event names, from its local checkout. An
 * event with no `PR:` line uses the project root. Throws when no checkout matches,
 * so the judge fails open.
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
 * ALLOW all but a bot alert with a noise marker, and a red-CI event on a superseded head.
 * @param {any} event normalized control-plane event
 * @param {(parsed: { sha: string, repo: string | null }) => Promise<string>} [listHeads] injectable head lister
 * @returns {Promise<{ decision: string, reason?: string }>}
 */
export async function judgeDropWebhookNoise(
  event,
  listHeads = defaultListHeads,
) {
  const { Decision, EventKind } = controlPlane();
  // Advisory filter: anything it cannot positively identify as noise passes,
  // including payloads the adapter cannot classify as a prompt submission.
  if (event.event !== EventKind.PROMPT_SUBMIT)
    return { decision: Decision.ALLOW };
  const prompt =
    typeof event.input.prompt === "string" ? event.input.prompt : "";

  // A marked bot alert is non-actionable by construction — no network needed,
  // so it is checked first and dropped immediately.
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
      // Fail-open posture: on any hook error the event passes through untouched
      // (no stdout = no verdict); it is never blocked blind.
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
