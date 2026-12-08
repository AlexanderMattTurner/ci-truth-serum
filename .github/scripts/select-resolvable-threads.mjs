// Select the reviewer threads (threads.json) that the Haiku verdicts
// (verdicts.json) mark addressed. Only `addressed === true` on a known, unique
// 1-based `index` selects a thread.
//
// `reason` and `path` go to GitHub, so they are sanitized first.
//
// Output: one JSON line ({id, path, line, reason}) per thread to resolve, in
// $PR_INPUT_DIR/resolve-list.jsonl. The count goes to stdout.
import { readFileSync, writeFileSync } from "node:fs";
import { sanitize } from "agent-input-sanitizer";

const dir = process.env.PR_INPUT_DIR;
if (!dir) throw new Error("PR_INPUT_DIR required");

const threads = JSON.parse(readFileSync(`${dir}/threads.json`, "utf8"));

// A missing or bad verdicts.json means "nothing addressed". A crash would skip
// the approval step that follows.
let verdicts = { results: [] };
try {
  const raw = readFileSync(`${dir}/verdicts.json`, "utf8");
  if (raw.trim()) verdicts = JSON.parse(raw);
} catch (err) {
  process.stderr.write(
    `no usable verdicts.json (${err.code || err.message}); resolving nothing\n`,
  );
}

const byIndex = new Map();
for (const t of Array.isArray(threads) ? threads : []) {
  if (Number.isInteger(t?.index) && typeof t.id === "string")
    byIndex.set(t.index, t);
}

// Remove invisible characters and ANSI escapes.
async function clean(text) {
  if (typeof text !== "string" || !text) return "";
  const { cleaned } = await sanitize(text, { html: false });
  return cleaned;
}

const results = Array.isArray(verdicts?.results) ? verdicts.results : [];
const seen = new Set();
const selected = [];
for (const v of results) {
  if (!Number.isInteger(v?.index) || v.addressed !== true) continue;
  if (seen.has(v.index)) continue;
  seen.add(v.index);
  const t = byIndex.get(v.index);
  if (!t) continue;
  const reason = (
    await clean(typeof v.reason === "string" ? v.reason : "")
  ).trim();
  // Keep a null path null: clean() would make it "", an empty-path thread.
  const path =
    typeof t.path === "string" ? await clean(t.path) : (t.path ?? null);
  selected.push({ id: t.id, path, line: t.line, reason });
}

writeFileSync(
  `${dir}/resolve-list.jsonl`,
  selected.map((s) => JSON.stringify(s)).join("\n") +
    (selected.length ? "\n" : ""),
);
process.stdout.write(`${selected.length}\n`);
process.stderr.write(
  `resolving ${selected.length} of ${byIndex.size} unresolved reviewer thread(s)\n`,
);
