#!/usr/bin/env node
// Fail when a plain-object literal (`{}`) is a DYNAMIC-KEY MAP: a later `obj[expr] = …`
// write whose key is not a string or number literal. An untrusted key such as `__proto__`,
// `constructor` or `prototype` goes through the prototype chain. The field VANISHES, and an
// attacker can poison `Object.prototype`. The safe accumulators are `Object.create(null)`,
// a `Map`, and `Object.defineProperty`.
//
// The check flags a variable BOUND to an object literal (an initializer or a `= {}`
// default). It fires when a later write gives that variable a computed, non-literal key.
// Each write resolves to the innermost declaration of its name, so a closer non-`{}`
// binding shadows a `{}`.
//
// Exempt a safe site with `// proto-pollution-ok: <reason>` on the write's line or the
// line above. The reason is mandatory.
//
// The check walks a TypeScript AST, so a string, comment or regex body never reads as a
// write. Known false NEGATIVES: a `{}` assigned to a name declared with no initializer; a
// member-expression target such as `this.map[k] = …`; and `Object.assign` or `{ ...parsed }`.

import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import ts from "typescript";

const SUPPRESS = "proto-pollution-ok:";
const SUPPRESS_HINT = "// proto-pollution-ok:";

// The scan set: hook and CI-script code where untrusted keys land. `.github/actions`
// holds a composite action's own JS. Skipped: a generated `.bundle.mjs` (third-party
// code), and test/fuzz files (a `__proto__` fixture is not an accumulator).
export const DEFAULT_SCAN_DIRS = [
  ".claude/hooks",
  ".github/scripts",
  ".github/actions",
];

// CHECK_PROTO_SCAN_DIRS (comma- or space-separated) adds directories to the scan.
// An override can only widen coverage; the defaults always stay.
export function scanDirs(env = process.env) {
  return [
    ...new Set([
      ...DEFAULT_SCAN_DIRS,
      ...(env.CHECK_PROTO_SCAN_DIRS ?? "").split(/[\s,]+/).filter(Boolean),
    ]),
  ];
}

const SCAN_DIRS = scanDirs();

// --- scope / AST helpers -----------------------------------------------------

// A node that opens a lexical or function scope. A write sees a declaration only when
// the declaration's home scope is an ancestor of the write.
function isScopeNode(node) {
  return (
    ts.isSourceFile(node) ||
    ts.isBlock(node) ||
    ts.isModuleBlock(node) ||
    ts.isFunctionLike(node) ||
    ts.isForStatement(node) ||
    ts.isForInStatement(node) ||
    ts.isForOfStatement(node) ||
    ts.isCaseBlock(node) ||
    ts.isCatchClause(node)
  );
}

// The nearest enclosing scope node. A parameter's home is its function.
function enclosingScope(node) {
  let p = node.parent;
  while (p) {
    if (isScopeNode(p)) return p;
    p = p.parent;
  }
  return node.getSourceFile();
}

// Depth from the root, to pick the innermost same-named declaration.
function depthOf(node) {
  let d = 0;
  let p = node.parent;
  while (p) {
    d++;
    p = p.parent;
  }
  return d;
}

function isAncestorOf(ancestor, node) {
  let p = node.parent;
  while (p) {
    if (p === ancestor) return true;
    p = p.parent;
  }
  return false;
}

// A computed key that the author fully controls, so it cannot become `__proto__`: a
// string, numeric or no-substitution template literal, or a signed numeric literal.
function isLiteralKey(expr) {
  if (
    ts.isStringLiteral(expr) ||
    ts.isNumericLiteral(expr) ||
    ts.isNoSubstitutionTemplateLiteral(expr)
  )
    return true;
  if (
    ts.isPrefixUnaryExpression(expr) &&
    ts.isNumericLiteral(expr.operand) &&
    (expr.operator === ts.SyntaxKind.MinusToken ||
      expr.operator === ts.SyntaxKind.PlusToken)
  )
    return true;
  return false;
}

// --- detection ---------------------------------------------------------------

/**
 * Find every plain-object dynamic-key-map site in one file's source.
 * @param {string} source
 * @param {string} relPath
 * @returns {string[]} `file:line: …` problem strings.
 */
export function findProblems(source, relPath) {
  const kind =
    relPath.endsWith(".ts") || relPath.endsWith(".tsx")
      ? ts.ScriptKind.TS
      : ts.ScriptKind.JS;
  const sf = ts.createSourceFile(
    relPath,
    source,
    ts.ScriptTarget.Latest,
    /* setParentNodes */ true,
    kind,
  );
  const lines = source.split("\n");

  // Pass 1: every binding of a name, with its home scope and whether it is a `{}`.
  // Non-`{}` bindings go in too, so they can shadow a `{}`.
  /** @type {{name:string, scope:import("typescript").Node, depth:number, isObjLit:boolean}[]} */
  const decls = [];
  const recordDecl = (nameNode, initializer) => {
    if (!nameNode || !ts.isIdentifier(nameNode)) return;
    const scope = enclosingScope(nameNode);
    decls.push({
      name: nameNode.text,
      scope,
      depth: depthOf(scope),
      isObjLit: !!initializer && ts.isObjectLiteralExpression(initializer),
    });
  };

  // Pass 2: every `obj[expr] op= …` write to a bare identifier with a non-literal key.
  /** @type {{name:string, node:import("typescript").Node, keyText:string}[]} */
  const writes = [];

  const visit = (node) => {
    if (ts.isVariableDeclaration(node)) recordDecl(node.name, node.initializer);
    else if (ts.isParameter(node)) recordDecl(node.name, node.initializer);

    if (
      ts.isBinaryExpression(node) &&
      ts.isAssignmentOperator(node.operatorToken.kind) &&
      ts.isElementAccessExpression(node.left) &&
      ts.isIdentifier(node.left.expression) &&
      !isLiteralKey(node.left.argumentExpression)
    ) {
      writes.push({
        name: node.left.expression.text,
        node: node.left,
        keyText: node.left.argumentExpression.getText(sf),
      });
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);

  const problems = [];
  for (const w of writes) {
    // Resolve the target identifier to the innermost declaration visible here.
    const visible = decls.filter(
      (d) =>
        d.name === w.name &&
        (d.scope === sf ? true : isAncestorOf(d.scope, w.node)),
    );
    if (visible.length === 0) continue; // undeclared, global or member target: no proof of `{}`
    const maxDepth = Math.max(...visible.map((d) => d.depth));
    const innermost = visible.filter((d) => d.depth === maxDepth);
    // Flag only when ALL nearest bindings are `{}`; a shadowing safe binding clears it.
    if (!innermost.every((d) => d.isObjLit)) continue;

    const line = sf.getLineAndCharacterOfPosition(w.node.getStart(sf)).line;
    if (isSuppressed(lines, line)) continue;

    problems.push(
      `${relPath}:${line + 1}: \`${w.name}\` is a plain object (\`{}\`) written with ` +
        `a computed key \`${w.keyText}\` — a key like \`__proto__\` routes through the ` +
        `prototype chain (the field vanishes and Object.prototype can be poisoned). Use ` +
        `\`Object.create(null)\` or \`new Map()\` (or exempt with '${SUPPRESS_HINT} <reason>').`,
    );
  }
  return problems;
}

// The marker on the write's line or the line above exempts it; the reason is mandatory.
function isSuppressed(lines, zeroBasedLine) {
  for (const idx of [zeroBasedLine, zeroBasedLine - 1]) {
    const text = lines[idx] ?? "";
    const at = text.indexOf(SUPPRESS);
    if (at !== -1 && text.slice(at + SUPPRESS.length).trim().length > 0)
      return true;
  }
  return false;
}

// --- file enumeration --------------------------------------------------------

function trackedScanFiles() {
  // A directory pathspec matches every tracked file below it; `isScannable` filters.
  // A `**` pathspec without `:(glob)` matches nothing and gives a vacuous "clean".
  const out = execFileSync("git", ["ls-files", "-z", ...SCAN_DIRS], {
    encoding: "utf8",
  });
  return out.split("\0").filter(Boolean).filter(isScannable);
}

// Exported so a test pins the selection set: a too-broad exclusion is a silent false
// negative that the clean-tree smoke test misses.
export function isScannable(rel) {
  const name = rel.split("/").pop() ?? "";
  if (!/\.(?:mjs|js|ts)$/.test(name)) return false;
  if (name.endsWith(".bundle.mjs")) return false;
  if (/\.(?:test|fuzz)\.(?:mjs|js|cjs|ts)$/.test(name)) return false;
  return SCAN_DIRS.some((dir) => rel === dir || rel.startsWith(`${dir}/`));
}

function main() {
  const problems = [];
  for (const rel of trackedScanFiles()) {
    let source;
    try {
      source = readFileSync(rel, "utf8");
    } catch {
      continue;
    }
    problems.push(...findProblems(source, rel));
  }

  if (problems.length > 0) {
    process.stderr.write(
      `prototype-pollution violations:\n  ${problems.sort().join("\n  ")}\n`,
    );
    process.exit(1);
  }
}

// Run as a CLI, but stay importable for the test suite.
if (import.meta.url === `file://${process.argv[1]}`) {
  main();
}
