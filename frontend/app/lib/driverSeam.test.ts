/**
 * F2 architecture guard: console code must not branch on driver keys.
 *
 * Note: runs under vitest's default jsdom environment (where Node built-ins and
 * ``typescript`` are available) because ``app/test/setup.ts`` reads ``window.matchMedia``
 * unconditionally and Step 0 forbids changing existing files.
 *
 * Inspects TypeScript syntax trees (``typescript`` compiler API), never raw text.
 * Scope: ``frontend/app/**\/*.{ts,tsx}`` excluding ``*.test.*``, ``app/test/`` and ``app/drivers/``.
 * Hit: ``===``, ``!==``, ``==``, ``!=`` or ``case`` against a registered driver key literal
 * (from ``driverSeamExceptions.json#driver_keys``) or a ``const`` initialised with one
 * (local or imported).
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import ts from "typescript";
import { describe, expect, it } from "vitest";

import exceptionsDoc from "./driverSeamExceptions.json";

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_ROOT = path.resolve(THIS_DIR, "../..");
const APP_DIR = path.join(FRONTEND_ROOT, "app");

const EQUALITY_OPS = new Set<ts.SyntaxKind>([
  ts.SyntaxKind.EqualsEqualsEqualsToken,
  ts.SyntaxKind.ExclamationEqualsEqualsToken,
  ts.SyntaxKind.EqualsEqualsToken,
  ts.SyntaxKind.ExclamationEqualsToken,
]);

interface SeamHit {
  file: string;
  kind: "key-compare";
  line: number;
}

interface ExceptionEntry {
  file: string;
  kind: string;
  count: number;
  where?: string;
  reason?: string;
  removed_by?: string;
}

function stringLiteralValue(node: ts.Node | undefined): string | null {
  if (!node) return null;
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
    return node.text;
  }
  if (ts.isParenthesizedExpression(node)) {
    return stringLiteralValue(node.expression);
  }
  if (ts.isAsExpression(node) || ts.isSatisfiesExpression(node)) {
    return stringLiteralValue(node.expression);
  }
  return null;
}

function collectExportedKeyConsts(sf: ts.SourceFile, driverKeys: Set<string>): Map<string, string> {
  const exported = new Map<string, string>();
  for (const stmt of sf.statements) {
    if (
      ts.isVariableStatement(stmt) &&
      stmt.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword) &&
      (stmt.declarationList.flags & ts.NodeFlags.Const) !== 0
    ) {
      for (const decl of stmt.declarationList.declarations) {
        if (ts.isIdentifier(decl.name) && decl.initializer) {
          const val = stringLiteralValue(decl.initializer);
          if (val !== null && driverKeys.has(val)) {
            exported.set(decl.name.text, val);
          }
        }
      }
    }
  }
  return exported;
}

function scanSourceFile(
  sf: ts.SourceFile,
  relFile: string,
  driverKeys: Set<string>,
  importedConsts: Set<string> = new Set(),
  namespaceConsts: Map<string, Map<string, string>> = new Map(),
): SeamHit[] {
  const localConsts = new Set<string>(importedConsts);

  function collectLocal(node: ts.Node): void {
    if (ts.isVariableDeclarationList(node) && (node.flags & ts.NodeFlags.Const) !== 0) {
      for (const decl of node.declarations) {
        if (ts.isIdentifier(decl.name) && decl.initializer) {
          const val = stringLiteralValue(decl.initializer);
          if (val !== null && driverKeys.has(val)) {
            localConsts.add(decl.name.text);
          }
        }
      }
    }
    ts.forEachChild(node, collectLocal);
  }
  collectLocal(sf);

  function isKeyExpr(node: ts.Node | undefined): boolean {
    if (!node) return false;
    if (ts.isParenthesizedExpression(node)) return isKeyExpr(node.expression);
    if (ts.isAsExpression(node) || ts.isSatisfiesExpression(node)) return isKeyExpr(node.expression);
    const val = stringLiteralValue(node);
    if (val !== null && driverKeys.has(val)) return true;
    if (ts.isIdentifier(node) && localConsts.has(node.text)) return true;
    if (ts.isPropertyAccessExpression(node) && ts.isIdentifier(node.expression)) {
      const ns = namespaceConsts.get(node.expression.text);
      if (ns?.has(node.name.text)) return true;
    }
    return false;
  }

  const hits: SeamHit[] = [];
  function visit(node: ts.Node): void {
    if (ts.isBinaryExpression(node) && EQUALITY_OPS.has(node.operatorToken.kind)) {
      if (isKeyExpr(node.left) || isKeyExpr(node.right)) {
        const line = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
        hits.push({ file: relFile, kind: "key-compare", line });
      }
    } else if (ts.isCaseClause(node)) {
      if (isKeyExpr(node.expression)) {
        const line = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
        hits.push({ file: relFile, kind: "key-compare", line });
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(sf);
  return hits;
}

function scanSnippet(
  code: string,
  driverKeys: Set<string>,
  options: {
    fileName?: string;
    importedConsts?: Set<string>;
  } = {},
): SeamHit[] {
  const fileName = options.fileName ?? "app/sample.tsx";
  const sf = ts.createSourceFile(
    fileName,
    code,
    ts.ScriptTarget.Latest,
    true,
    fileName.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
  );
  return scanSourceFile(sf, fileName, driverKeys, options.importedConsts);
}

function walkAppFiles(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const rel = path.relative(APP_DIR, full).replace(/\\/g, "/");
      if (rel === "test" || rel.startsWith("test/") || rel === "drivers" || rel.startsWith("drivers/")) {
        continue;
      }
      walkAppFiles(full, out);
    } else if (/\.(ts|tsx)$/.test(entry.name) && !/\.test\.(ts|tsx)$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

function resolveImportPath(fromFile: string, specifier: string): string | null {
  let base: string;
  if (specifier.startsWith("~/")) {
    base = path.join(APP_DIR, specifier.slice(2));
  } else if (specifier.startsWith(".")) {
    base = path.resolve(path.dirname(fromFile), specifier);
  } else {
    return null;
  }
  for (const cand of [
    base,
    `${base}.ts`,
    `${base}.tsx`,
    path.join(base, "index.ts"),
    path.join(base, "index.tsx"),
  ]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) {
      return cand;
    }
  }
  return null;
}

function scanFrontend(driverKeys: Set<string>): SeamHit[] {
  const files = walkAppFiles(APP_DIR).sort();
  const parsed = files.map((file) => {
    const rel = path.relative(FRONTEND_ROOT, file).replace(/\\/g, "/");
    const sf = ts.createSourceFile(
      file,
      fs.readFileSync(file, "utf8"),
      ts.ScriptTarget.Latest,
      true,
      file.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
    );
    return { file, rel, sf };
  });

  const exportedByFile = new Map<string, Map<string, string>>();
  for (const { file, sf } of parsed) {
    const exp = collectExportedKeyConsts(sf, driverKeys);
    if (exp.size > 0) {
      exportedByFile.set(file, exp);
    }
  }

  const hits: SeamHit[] = [];
  for (const { file, rel, sf } of parsed) {
    const importedConsts = new Set<string>();
    const nsAliases = new Map<string, Map<string, string>>();
    for (const stmt of sf.statements) {
      if (ts.isImportDeclaration(stmt) && ts.isStringLiteral(stmt.moduleSpecifier)) {
        const target = resolveImportPath(file, stmt.moduleSpecifier.text);
        const exp = target ? exportedByFile.get(target) : undefined;
        const clause = stmt.importClause;
        if (exp && clause?.namedBindings) {
          if (ts.isNamedImports(clause.namedBindings)) {
            for (const el of clause.namedBindings.elements) {
              const orig = (el.propertyName ?? el.name).text;
              if (exp.has(orig)) importedConsts.add(el.name.text);
            }
          } else if (ts.isNamespaceImport(clause.namedBindings)) {
            nsAliases.set(clause.namedBindings.name.text, exp);
          }
        }
      }
    }
    hits.push(...scanSourceFile(sf, rel, driverKeys, importedConsts, nsAliases));
  }
  return hits;
}

function checkAgainstExceptions(hits: SeamHit[], entries: ExceptionEntry[]): string[] {
  const errors: string[] = [];
  const allowed = new Map<string, number>();

  for (const entry of entries) {
    if (entry.kind !== "key-compare") {
      errors.push(`invalid kind ${JSON.stringify(entry.kind)} for ${entry.file}`);
      continue;
    }
    if (!Number.isInteger(entry.count) || entry.count <= 0) {
      errors.push(`non-positive count ${entry.count} for ${entry.file}`);
      continue;
    }
    const key = `${entry.file}\0${entry.kind}`;
    if (allowed.has(key)) {
      errors.push(`duplicate exception entry for ${entry.file} [${entry.kind}]`);
      continue;
    }
    allowed.set(key, entry.count);
  }

  const actualByKey = new Map<string, number[]>();
  for (const hit of hits) {
    const key = `${hit.file}\0${hit.kind}`;
    const list = actualByKey.get(key) ?? [];
    list.push(hit.line);
    actualByKey.set(key, list);
  }

  for (const [key, lines] of [...actualByKey.entries()].sort()) {
    const [file, kind] = key.split("\0");
    const limit = allowed.get(key);
    if (limit === undefined) {
      errors.push(`unapproved ${kind} in ${file} (lines ${lines.join(", ")})`);
    } else if (lines.length > limit) {
      errors.push(`${file} [${kind}] has ${lines.length} hits (lines ${lines.join(", ")}), exceeding allowed ${limit}`);
    } else if (lines.length < limit) {
      errors.push(`${file} [${kind}] has ${lines.length} hits left (lines ${lines.join(", ")}); lower its count from ${limit}`);
    }
  }

  for (const [key, limit] of [...allowed.entries()].sort()) {
    const [file, kind] = key.split("\0");
    if (!actualByKey.has(key)) {
      errors.push(`stale exception entry ${file} [${kind}] (allowed ${limit}) has 0 hits left; remove it`);
    }
  }

  return errors;
}

describe("F2 frontend driver-seam guard", () => {
  const keys = new Set<string>(exceptionsDoc.driver_keys);

  describe("self-tests", () => {
    // Fixed on purpose: the snippets below must not depend on which drivers are registered.
    const sampleKeys = new Set(["ray", "standalone"]);

    it.each([
      ["strict equality literal", 'const x = driver === "ray";'],
      ["strict inequality literal", 'const x = driver !== "standalone";'],
      ["loose equality literal", 'const x = "ray" == driver;'],
      ["loose inequality literal", 'const x = driver != "standalone";'],
      ["switch case literal", 'switch (driver) { case "ray": break; }'],
      ["local const equality", 'const D = "standalone"; const x = driver === D;'],
      ["local const switch case", 'const D = "ray"; switch (driver) { case D: break; }'],
    ])("catches %s", (_label, snippet) => {
      const hits = scanSnippet(snippet, sampleKeys);
      expect(hits).toHaveLength(1);
    });

    it("catches imported driver-key consts", () => {
      const hits = scanSnippet("const x = driver === STANDALONE_DRIVER;", sampleKeys, {
        importedConsts: new Set(["STANDALONE_DRIVER"]),
      });
      expect(hits).toHaveLength(1);
    });

    it.each([
      ["const declaration without comparison", 'export const RAY_DRIVER = "ray";'],
      ["other string comparison", 'const x = status === "ready";'],
      ["let variable (not const)", 'let d = "ray"; const x = driver === d;'],
      ["object property / label", 'const labels = { ray: "Ray", standalone: "Mac" };'],
      ["log string", 'console.log("driver ray standalone");'],
    ])("ignores %s", (_label, snippet) => {
      expect(scanSnippet(snippet, sampleKeys)).toEqual([]);
    });

    it("enforces exception-list rules", () => {
      const h1: SeamHit = { file: "app/a.ts", kind: "key-compare", line: 10 };
      const h2: SeamHit = { file: "app/a.ts", kind: "key-compare", line: 20 };
      const entry: ExceptionEntry = { file: "app/a.ts", kind: "key-compare", count: 1 };

      expect(checkAgainstExceptions([h1], [entry])).toEqual([]);
      expect(checkAgainstExceptions([h1, h2], [entry]).length).toBeGreaterThan(0);
      expect(checkAgainstExceptions([h1], [{ ...entry, count: 2 }]).length).toBeGreaterThan(0);
      expect(checkAgainstExceptions([], [entry]).length).toBeGreaterThan(0);
      expect(checkAgainstExceptions([h1], []).length).toBeGreaterThan(0);
    });
  });

  it("has no unapproved driver-key comparisons in console source", () => {
    const hits = scanFrontend(keys);
    const errors = checkAgainstExceptions(hits, exceptionsDoc.entries);
    expect(errors).toEqual([]);
  });
});
