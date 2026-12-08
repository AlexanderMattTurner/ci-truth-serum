// markdownlint custom rule: a line written as a table row that the parser does
// not put in a table.
//
// GFM tables end at the first blank line, so a row after one renders as a stray
// paragraph. MD055/MD056/MD060 inspect only rows inside a table. The rule only
// reports: a safe `--fix` must prove the row rejoins the table above.
//
// markdownlint-cli2 loads it with no other packages, so it imports nothing.

// Up to three leading spaces; a fourth makes an indented code block. A quoted
// row (`> | a | b |`) is out of scope.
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
