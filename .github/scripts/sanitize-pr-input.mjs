// Filter untrusted PR text through agent-input-sanitizer before the review agent reads it.
// Stdin: UTF-8 text. Stdout: the sanitized text. Stderr: a report of each item that it
// neutralized (empty for clean input).
//
// Layer 1 only (`html: false`): it strips invisible format (Cf) characters and ANSI/SGR
// escapes, and it normalizes lone UTF-16 surrogates. The visible bytes stay, so the diff
// stays reviewable. The HTML layer would remove real HTML or markdown from the changed
// files. So the exfil-URL scan runs separately and only REPORTS suspicious URLs.
//
// `--model-text` is for text a MODEL wrote, bound for a posted body that also holds the
// poster's own `<!-- … -->` delimiters and markers. It then also turns every `<!--` into
// `&lt;!--`, so the text opens no HTML comment and forges no marker. The defuse runs AFTER
// the strip: `<`, U+200B, `!--` holds no `<!--` until the strip removes the U+200B. A diff
// bound for the model never takes the flag, so its own HTML comments stay byte-faithful.
//
// Usage: node sanitize-pr-input.mjs [--model-text] < raw.txt > cleaned.txt 2> report.txt
import { sanitize } from "agent-input-sanitizer";
import { detectExfil } from "agent-input-sanitizer/html";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const input = Buffer.concat(chunks).toString("utf8");

const { cleaned, found, warnings } = await sanitize(input, { html: false });

const exfilReasons = [
  ...new Set(
    (detectExfil(input) || []).map(
      (threat) =>
        `${threat.isImage ? "image" : "link"} to ${threat.target}: ${threat.reason}`,
    ),
  ),
];

const modelText = process.argv.slice(2).includes("--model-text");
process.stdout.write(
  modelText ? cleaned.replaceAll("<!--", "&lt;!--") : cleaned,
);

const report = [...warnings];
if (found.length > 0)
  report.unshift(`Neutralized categories: ${found.join(", ")}`);
if (exfilReasons.length > 0)
  report.push(`Exfil-shaped URLs detected: ${exfilReasons.join("; ")}`);
if (report.length > 0) process.stderr.write(`${report.join("\n")}\n`);
