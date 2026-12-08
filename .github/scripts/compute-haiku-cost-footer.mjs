// Fold one Haiku thread-resolution run's cost into the reviewer's cost footnote, in place.
// Stdin: the review body. EXECUTION_FILE: this run's log. Stdout: the updated body.
// State lives in two hidden markers in the body:
//   <!-- review-cost usd=… -->   the reviewer's own cost
//   <!-- haiku-cost total=… runs=… -->   the follow-up tally that this script keeps
import {
  readRunCost,
  formatDollars,
  weeklyBudget,
  plansLine,
} from "./lib-review-cost.mjs";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const body = Buffer.concat(chunks).toString("utf8");

// A missing or unreadable log costs 0, but the run still counts.
const { cost } = readRunCost();
const thisCost =
  typeof cost === "number" && Number.isFinite(cost) && cost >= 0 ? cost : 0;

// The reviewer's cost: the marker, else the visible "This review cost **$X**" line, else 0.
function reviewerCost() {
  const marked = body.match(/<!-- review-cost usd=([0-9]*\.?[0-9]+) -->/);
  if (marked) return Number.parseFloat(marked[1]);
  const text = body.match(/This review cost \*\*\$([0-9]*\.?[0-9]+)\*\*/);
  return text ? Number.parseFloat(text[1]) : 0;
}

// The prior follow-up tally (0 when the marker is absent).
const prior = body.match(
  /<!-- haiku-cost total=([0-9]*\.?[0-9]+) runs=([0-9]+) -->/,
);
const priorTotal = prior ? Number.parseFloat(prior[1]) : 0;
const priorRuns = prior ? Number.parseInt(prior[2], 10) : 0;

const haikuTotal = priorTotal + thisCost;
const runs = priorRuns + 1;
const total = reviewerCost() + haikuTotal;
const weekly = weeklyBudget();

const haikuBlock =
  `<!-- haiku-cost total=${haikuTotal} runs=${runs} -->\n` +
  `<sub>🔁 Follow-up Haiku checks: **$${formatDollars(haikuTotal)}** across ${runs} run${runs === 1 ? "" : "s"}.</sub>`;

// Rebuild the Haiku block and the plans line. The plans line stays last.
const stripped = body
  .replace(/\n*<!-- haiku-cost [^>]*-->\n<sub>🔁[^\n]*<\/sub>/g, "")
  .replace(/\n*<sub>📉[^\n]*<\/sub>/g, "")
  .replace(/\s+$/, "");

const plans = plansLine(total, weekly);
const out = [stripped, haikuBlock, plans].filter(Boolean).join("\n");
process.stdout.write(out);
