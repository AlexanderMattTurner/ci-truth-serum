#!/usr/bin/env node
// Fail when a plain-object literal (`{}`) is a DYNAMIC-KEY MAP: a later `obj[expr] = …`
// write whose key is not a string or number literal. An untrusted key such as `__proto__`,
// `constructor` or `prototype` goes through the prototype chain. The field VANISHES, and an
// attacker can poison `Object.prototype` for the whole process. The safe accumulators are
// `Object.create(null)`, a `Map`, and `Object.defineProperty`.
//
// The check flags a variable BOUND to an object literal (a declaration initializer, or a
// `= {}` parameter default) that a later write gives a computed, non-literal key. Each write
// resolves its target to the innermost declaration of that name. So a binding to
// `Object.create(null)`, a `Map`, a parameter or an import shadows a `{}` elsewhere.
//
// Exempt a safe site, with keys from a closed allowlist, by a trailing
// `// proto-pollution-ok: <reason>` on the write's line or the line above. The reason is
// mandatory.
//
// The check walks a real TypeScript AST, so a string, comment or regex body never reads as a
// write. Known false NEGATIVES: a `{}` assigned to a name declared with no initializer; a
// member-expression target such as `this.map[k] = …`; and `Object.assign` or `{ ...parsed }`.

import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import ts from "typescript";

const SUPPRESS = "proto-pollution-ok:";
const SUPPRESS_HINT = "// proto-pollution-ok:";

// The scan set: the JS/TS hook + CI-script surface where untrusted keys land.
// `.github/scripts` holds untrusted-input sanitizers (PR/webhook parsers).
// `.github/actions` matches no production file today; it is where a composite
// action's own JS lands, because an action's scripts sit beside its action.yaml.
// Skipped: a generated `.bundle.mjs` (third-party code we cannot fix here), and
// test/fuzz files (an intentional `__proto__` fixture is not an accumulator).
export const DEFAULT_SCAN_DIRS = [
  ".claude/hooks",
  ".github/scripts",
  ".github/actions",
];

// Adopters with untrusted-input handlers outside the shipped surfaces extend the
// scan via CHECK_PROTO_SCAN_DIRS (comma/space-separated). The defaults are always
// included — an override can only widen coverage, never drop a shipped surface.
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

// A node that introduces a lexical/function scope. A declaration's "home" is the
// nearest such ancestor; a write can only see a declaration whose home scope is
// an ancestor of the write, which is exactly what shadowing resolution needs.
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

// The nearest enclosing scope node of `node` (its declaration's home scope, or
// the scope a write lives in). A parameter's home is its function.
function enclosingScope(node) {
  let p = node.parent;
  while (p) {
    if (isScopeNode(p)) return p;
    p = p.parent;
  }
  return node.getSourceFile();
}

// Ancestor depth from the source-file root (used to pick the innermost of
// several same-named declarations visible to a write).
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

// A computed key that a use-site author fully controls and thus can never make
// `__proto__` by surprise: a string literal, a numeric literal, a
// no-substitution template (`` `foo` ``), or a negated numeric literal.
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
 * Find every plain-object dynamic-key-map pollution site in one file's source.
 * Exported so the test suite drives the real detection (not a re-derivation).
 * @param {string} source
 * @param {string} relPath
 * @returns {string[]} human-readable `file:line: …` problem strings.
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

  // Pass 1: every binding of a name, with its home scope and whether it is bound
  // to an object literal. Non-`{}` bindings (Object.create(null), new Map(), a
  // param, no initializer) are recorded too so they can shadow a `{}` elsewhere.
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

  // Pass 2: every computed-key assignment to a bare identifier with a non-literal
  // key. `obj[expr] op= …` for any assignment operator; the vector is the write.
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
    if (visible.length === 0) continue; // undeclared / global / member target — can't prove `{}`
    const maxDepth = Math.max(...visible.map((d) => d.depth));
    const innermost = visible.filter((d) => d.depth === maxDepth);
    // Flag only if the nearest binding(s) are ALL `{}` literals; any shadowing
    // Object.create(null) / Map / param at that depth makes the write safe.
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

// A `// proto-pollution-ok: <reason>` on the write's own line or the line above
// exempts it; the reason (non-blank text after the marker) is mandatory.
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
  // Directory pathspecs match every tracked file underneath; the extension +
  // exclusion filtering is `isScannable`. (A `**` glob pathspec would need
  // `:(glob)` magic and silently matches nothing without it — scanning zero
  // files and reporting a vacuous "clean".)
  const out = execFileSync("git", ["ls-files", "-z", ...SCAN_DIRS], {
    encoding: "utf8",
  });
  return out.split("\0").filter(Boolean).filter(isScannable);
}

// Exported so the test pins the selection set by observable outcome — a
// too-broad exclusion (skipping a real hook) would slip past the clean-tree
// smoke test as a silent false negative.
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
