// Cost accounting for the PR-review footnote. The Haiku resolver uses it too,
// so its tally matches the line it amends.
import { readFileSync } from "node:fs";

// Read `total_cost_usd` and the model from the Claude action's execution log.
// Return {} for a missing or bad log, so a missing cost never blocks the post.
export function readRunCost(executionFile) {
  const file =
    executionFile ||
    process.env.EXECUTION_FILE ||
    (process.env.RUNNER_TEMP
      ? `${process.env.RUNNER_TEMP}/claude-execution-output.json`
      : "");
  if (!file) return {};
  let parsed;
  try {
    parsed = JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return {};
  }
  const events = Array.isArray(parsed) ? parsed : [parsed];
  let cost;
  let model;
  for (const ev of events) {
    if (ev && typeof ev === "object") {
      if (typeof ev.total_cost_usd === "number") cost = ev.total_cost_usd;
      if (model === undefined && typeof ev.model === "string") model = ev.model;
    }
  }
  return { cost, model };
}

// A cost below one cent keeps four decimals; other costs keep two.
export function formatDollars(cost) {
  return cost < 0.01 ? cost.toFixed(4) : cost.toFixed(2);
}

// The Max 20x weekly budget in dollars (MAX20X_WEEKLY_USD); 0 when invalid.
export function weeklyBudget() {
  const w = Number.parseFloat(process.env.MAX20X_WEEKLY_USD || "2000");
  return Number.isFinite(w) && w > 0 ? w : 0;
}

// The footnote line: about how many PRs at this cost fit in a Max 20x week.
// Return "" when there is no cost or no budget.
export function plansLine(totalCost, weekly = weeklyBudget()) {
  if (!Number.isFinite(totalCost) || totalCost <= 0 || !weekly) return "";
  const prs = Math.floor(weekly / totalCost);
  return `<sub>📉 ~${prs.toLocaleString("en-US")} PRs/week at this rate on a Max 20× plan.</sub>`;
}
