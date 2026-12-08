// markdownlint rule: a table row after a blank line renders as paragraph text.
// MD055/MD056/MD060 check only rows inside a table.
//
// It only reports: a wrong auto-fix changes the file on each `--fix` run.
// markdownlint-cli2 loads it with no other packages, so it imports nothing.

// Four leading spaces make a code block. A quoted row (`> | a |`) is out of scope.
const TABLE_ROW = /^ {0,3}\|.*\|/;

/** Paragraph tokens, flattened out of the micromark token tree. */
const paragraphs = (tokens) => {
  const found = [];
  const walk = (token) => {
    if (token.type === "paragraph") found.push(token);
    for (const child of token.children ?? []) walk(child);
  };
  for (const token of tokens) walk(token);
  return found;
};

export default {
  names: ["orphan-table-row"],
  description:
    "Line is written as a table row but renders as paragraph text (blank line severs a GFM table)",
  tags: ["tables"],
  parser: "micromark",
  function: ({ lines, parsers }, onError) => {
    for (const paragraph of paragraphs(parsers.micromark.tokens)) {
      for (let n = paragraph.startLine; n <= paragraph.endLine; n++) {
        const line = lines[n - 1];
        if (!TABLE_ROW.test(line)) continue;
        onError({
          lineNumber: n,
          detail:
            "GFM tables end at the first blank line; this row renders as literal text",
          context: line.length > 60 ? `${line.slice(0, 57)}...` : line,
        });
      }
    }
  },
};
