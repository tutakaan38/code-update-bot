// Code Update Bot - Node diferansiyel test yardımcıları
//
//   node dist/difftest.js plan --project <klasör> --usages kullanimlar.json --examples 30
//       Kullanımları içeren üst düzey, dışa açık (export) fonksiyonları ve değerleri bulur,
//       saf görünmeyenleri eler ve parametre tiplerinden fast-check ile girdiler üretir.
//       Girdiler BOTUN sürecinde, sabit tohumla üretilir ve JSON'dur: eski ve yeni ortamda
//       birebir aynı girdi kullanılır.
//
//   node dist/difftest.js bundle --project <kopya> --entries a.ts,b.ts --outdir <klasör>
//       Her giriş dosyasını esbuild ile tek bir ESM dosyasına paketler. npm paketleri DIŞARIDA
//       kalır (packages: "external"): paket, kopyanın kendi node_modules'undan yüklenir. Böylece
//       aynı kaynak eski kopyada eski kütüphaneyle, yeni kopyada yeni kütüphaneyle çalışır.
//       TypeScript, yol takma adları (tsconfig paths) ve JSX esbuild tarafından çözülür.

import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import * as path from "node:path";
import * as esbuild from "esbuild";
import fc from "fast-check";
import ts from "typescript";

interface UsageInput {
  file: string;
  line: number;
  column: number;
  symbol: string;
}

interface Candidate {
  id: string;
  file: string;
  line: number;
  name: string; // dosyadaki adı
  export: string; // dışa açılan adı ("default" olabilir)
  kind: "function" | "value";
  params: string[];
  inputs: unknown[][];
  changes: string[];
}

const IMPURE_NAMES = new Set([
  "process", "console", "fetch", "require", "setTimeout", "setInterval", "setImmediate",
  "globalThis", "window", "document", "localStorage", "sessionStorage", "XMLHttpRequest",
  "WebSocket", "Date", "crypto", "performance", "navigator", "eval", "Function",
]);
const IMPURE_MODULES = /^(node:)?(fs|fs\/promises|child_process|http|https|http2|net|dgram|dns|os|readline|worker_threads|cluster|tty|vm)$|^(axios|node-fetch|got|undici|execa|better-sqlite3|pg|mysql2?|mongodb|mongoose|redis|ioredis|ws|nodemailer|@prisma\/client)(\/.*)?$/;

const MAX_DEPTH = 4;

// ---------------------------------------------------------------------------
// Program
// ---------------------------------------------------------------------------

function options(root: string): ts.CompilerOptions {
  let compiler: ts.CompilerOptions = {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler, esModuleInterop: true,
  };
  const config = ts.findConfigFile(root, ts.sys.fileExists, "tsconfig.json");
  if (config && path.dirname(config).startsWith(root)) {
    const read = ts.readConfigFile(config, ts.sys.readFile);
    if (!read.error) compiler = ts.parseJsonConfigFileContent(read.config, ts.sys, path.dirname(config)).options;
  }
  return { ...compiler, allowJs: true, checkJs: false, noEmit: true, skipLibCheck: true,
    composite: false, incremental: false };
}

// ---------------------------------------------------------------------------
// Saflık
// ---------------------------------------------------------------------------

function impurity(node: ts.Node, checker: ts.TypeChecker, source: ts.SourceFile): string | undefined {
  let reason: string | undefined;
  const visit = (current: ts.Node): void => {
    if (reason) return;
    if (ts.isAwaitExpression(current)) {
      reason = "await kullanıyor (muhtemelen G/Ç)";
    } else if (ts.isIdentifier(current) && IMPURE_NAMES.has(current.text)) {
      const parent = current.parent;
      const isMember = ts.isPropertyAccessExpression(parent) && parent.name === current;
      const isKey = (ts.isPropertyAssignment(parent) || ts.isPropertySignature(parent)) && parent.name === current;
      if (!isMember && !isKey) reason = `'${current.text}' kullanıyor`;
    } else if (ts.isPropertyAccessExpression(current) && current.getText(source) === "Math.random") {
      reason = "Math.random kullanıyor";
    } else if (ts.isIdentifier(current)) {
      const symbol = checker.getSymbolAtLocation(current);
      const decl = symbol?.declarations?.[0];
      const importDecl = decl && findAncestor(decl, ts.isImportDeclaration);
      if (importDecl && ts.isStringLiteral(importDecl.moduleSpecifier) &&
          IMPURE_MODULES.test(importDecl.moduleSpecifier.text)) {
        reason = `'${importDecl.moduleSpecifier.text}' modülünü kullanıyor`;
      }
    }
    ts.forEachChild(current, visit);
  };
  visit(node);
  return reason;
}

function findAncestor<T extends ts.Node>(node: ts.Node, test: (n: ts.Node) => n is T): T | undefined {
  for (let current: ts.Node | undefined = node; current; current = current.parent) {
    if (test(current)) return current;
  }
  return undefined;
}

// ---------------------------------------------------------------------------
// Tipten fast-check girdisi
// ---------------------------------------------------------------------------

class Untestable extends Error {}

function arbitraryFor(type: ts.Type, checker: ts.TypeChecker, depth = 0): fc.Arbitrary<unknown> {
  if (depth > MAX_DEPTH) throw new Untestable("tip çok derin");
  const flags = type.flags;
  if (flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) return fc.jsonValue({ maxDepth: 2 });
  if (flags & ts.TypeFlags.StringLiteral) return fc.constant((type as ts.StringLiteralType).value);
  if (flags & ts.TypeFlags.NumberLiteral) return fc.constant((type as ts.NumberLiteralType).value);
  if (flags & ts.TypeFlags.BooleanLiteral) return fc.constant(checker.typeToString(type) === "true");
  if (flags & ts.TypeFlags.String) return fc.string({ maxLength: 20 });
  if (flags & ts.TypeFlags.Number) {
    return fc.oneof(fc.integer({ min: -1000, max: 1000 }),
      fc.double({ min: -1e6, max: 1e6, noNaN: true, noDefaultInfinity: true }));
  }
  if (flags & ts.TypeFlags.Boolean) return fc.boolean();
  if (flags & ts.TypeFlags.Null) return fc.constant(null);
  if (flags & ts.TypeFlags.Undefined || flags & ts.TypeFlags.Void) return fc.constant(undefined);
  if (type.isUnion()) {
    const members = type.types.map((t) => arbitraryFor(t, checker, depth + 1));
    return fc.oneof(...members);
  }
  if (checker.isArrayType(type)) {
    const [element] = checker.getTypeArguments(type as ts.TypeReference);
    return fc.array(arbitraryFor(element, checker, depth + 1), { maxLength: 5 });
  }
  if (checker.isTupleType(type)) {
    const elements = checker.getTypeArguments(type as ts.TypeReference);
    return fc.tuple(...elements.map((t) => arbitraryFor(t, checker, depth + 1)));
  }
  if (flags & ts.TypeFlags.Object) {
    const name = type.getSymbol()?.getName() ?? "";
    if (type.getCallSignatures().length || type.getConstructSignatures().length) {
      throw new Untestable(`fonksiyon tipi (${checker.typeToString(type)})`);
    }
    if (["Date", "Map", "Set", "Promise", "RegExp", "Buffer", "Uint8Array"].includes(name)) {
      throw new Untestable(`${name} tipi`);
    }
    const symbol = type.getSymbol();
    if (symbol && symbol.flags & ts.SymbolFlags.Class) {
      throw new Untestable(`sınıf örneği (${checker.typeToString(type)})`);
    }
    const index = type.getStringIndexType();
    const properties = checker.getPropertiesOfType(type);
    if (index && properties.length === 0) {
      return fc.dictionary(fc.string({ minLength: 1, maxLength: 8 }), arbitraryFor(index, checker, depth + 1),
        { maxKeys: 4 });
    }
    const record: Record<string, fc.Arbitrary<unknown>> = {};
    const required: string[] = [];
    for (const property of properties) {
      const decl = property.valueDeclaration ?? property.declarations?.[0];
      const propertyType = decl ? checker.getTypeOfSymbolAtLocation(property, decl) : checker.getTypeOfSymbol(property);
      if (propertyType.getCallSignatures().length) {
        throw new Untestable(`metot içeren nesne (${checker.typeToString(type)})`);
      }
      record[property.name] = arbitraryFor(checker.getNonNullableType(propertyType), checker, depth + 1);
      if (!(property.flags & ts.SymbolFlags.Optional)) required.push(property.name);
    }
    return fc.record(record, { requiredKeys: required });
  }
  throw new Untestable(`desteklenmeyen tip (${checker.typeToString(type)})`);
}

/** undefined JSON'da yok: işaretle. */
function encode(value: unknown): unknown {
  if (value === undefined) return { __undefined__: true };
  if (Array.isArray(value)) return value.map(encode);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, encode(v)]));
  }
  return value;
}

// ---------------------------------------------------------------------------
// plan
// ---------------------------------------------------------------------------

interface Skipped {
  file: string;
  line: number;
  name: string;
  reason: string;
}

function exportNames(checker: ts.TypeChecker, source: ts.SourceFile): Map<ts.Symbol, string> {
  const names = new Map<ts.Symbol, string>();
  const moduleSymbol = checker.getSymbolAtLocation(source);
  if (!moduleSymbol) return names;
  for (const exported of checker.getExportsOfModule(moduleSymbol)) {
    const target = exported.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(exported) : exported;
    if (!names.has(target)) names.set(target, exported.name);
  }
  return names;
}

function plan(root: string, usages: UsageInput[], examples: number, seed: number) {
  const files = [...new Set(usages.map((u) => path.join(root, u.file)))];
  const program = ts.createProgram(files, options(root));
  const checker = program.getTypeChecker();
  const groups = new Map<ts.Node, { usages: UsageInput[]; source: ts.SourceFile }>();
  const skipped: Skipped[] = [];
  const seenSkip = new Set<string>();
  const skip = (source: ts.SourceFile, node: ts.Node, name: string, reason: string) => {
    const line = source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1;
    const file = path.relative(root, source.fileName).split(path.sep).join("/");
    const key = `${file}:${line}`;
    if (!seenSkip.has(key)) {
      seenSkip.add(key);
      skipped.push({ file, line, name, reason });
    }
  };

  for (const usage of usages) {
    const source = program.getSourceFile(path.join(root, usage.file));
    if (!source) continue;
    const lines = source.getLineStarts();
    if (usage.line < 1 || usage.line > lines.length) continue;
    const position = source.getPositionOfLineAndCharacter(usage.line - 1, Math.max(0, usage.column - 1));
    let node: ts.Node | undefined = findToken(source, position);
    while (node && node.parent && !ts.isSourceFile(node.parent)) node = node.parent;
    if (!node || ts.isImportDeclaration(node)) continue; // import satırları aday değil
    const entry = groups.get(node) ?? { usages: [], source };
    entry.usages.push(usage);
    groups.set(node, entry);
  }

  const candidates: Candidate[] = [];
  for (const [node, { usages: found, source }] of groups) {
    const exports = exportNames(checker, source);
    let name = "";
    let kind: "function" | "value" = "value";
    let target: ts.Node | undefined;
    let declaration: ts.Declaration | undefined;
    if (ts.isFunctionDeclaration(node) && node.body) {
      name = node.name?.text ?? "default";
      kind = "function";
      target = node.body;
      declaration = node;
    } else if (ts.isVariableStatement(node) && node.declarationList.declarations.length === 1) {
      const decl = node.declarationList.declarations[0];
      if (!ts.isIdentifier(decl.name) || !decl.initializer) {
        skip(source, node, "?", "çözümlenemeyen değişken tanımı");
        continue;
      }
      name = decl.name.text;
      declaration = decl;
      const init = decl.initializer;
      if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) {
        kind = "function";
        target = init.body;
      } else {
        target = init;
        if (!(node.declarationList.flags & ts.NodeFlags.Const)) {
          skip(source, node, name, "const olmayan değişken");
          continue;
        }
      }
    } else if (ts.isClassDeclaration(node)) {
      skip(source, node, node.name?.text ?? "?", "sınıf (örnek ve kurucu argümanları gerektirir)");
      continue;
    } else {
      skip(source, node, "-", "modül düzeyinde kod (fonksiyon ya da değer değil)");
      continue;
    }
    const symbol = declaration && checker.getSymbolAtLocation((declaration as ts.NamedDeclaration).name ?? declaration);
    const exported = (symbol && exports.get(symbol)) ??
      (ts.isFunctionDeclaration(node) && node.modifiers?.some((m) => m.kind === ts.SyntaxKind.DefaultKeyword) ? "default" : undefined);
    if (!exported) {
      skip(source, node, name, "dışa açık değil (export edilmemiş)");
      continue;
    }
    const impure = target ? impurity(target, checker, source) : undefined;
    if (impure) {
      skip(source, node, name, `saf değil: ${impure}`);
      continue;
    }
    const line = source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1;
    const file = path.relative(root, source.fileName).split(path.sep).join("/");
    const changes = [...new Set(found.map((u) => u.symbol))];
    const params: string[] = [];
    let inputs: unknown[][] = [[]];
    if (kind === "function") {
      const fn = ts.isFunctionDeclaration(node) ? node
        : (node as ts.VariableStatement).declarationList.declarations[0].initializer as ts.FunctionLikeDeclaration;
      try {
        const arbitraries: fc.Arbitrary<unknown>[] = [];
        fn.parameters.forEach((parameter, index) => {
          params.push(ts.isIdentifier(parameter.name) ? parameter.name.text : `arg${index + 1}`);
          if (parameter.dotDotDotToken) throw new Untestable("...rest parametresi");
          const type = checker.getTypeAtLocation(parameter);
          const optional = !!(parameter.questionToken || parameter.initializer);
          let arbitrary = arbitraryFor(optional ? checker.getNonNullableType(type) : type, checker);
          if (optional) arbitrary = fc.option(arbitrary, { nil: undefined, freq: 3 });
          arbitraries.push(arbitrary);
        });
        if (arbitraries.length) {
          const seen = new Set<string>();
          inputs = [];
          for (const sample of fc.sample(fc.tuple(...arbitraries), { numRuns: examples * 3, seed })) {
            const encoded = encode(sample) as unknown[];
            const key = JSON.stringify(encoded);
            if (seen.has(key)) continue;
            seen.add(key);
            inputs.push(encoded);
            if (inputs.length >= examples) break;
          }
        }
      } catch (error) {
        if (error instanceof Untestable) {
          skip(source, node, name, `girdi üretilemedi: ${error.message}`);
          continue;
        }
        throw error;
      }
    }
    candidates.push({ id: String(candidates.length), file, line, name, export: exported, kind,
      params, inputs, changes });
  }
  return { candidates, skipped };
}

function findToken(source: ts.SourceFile, position: number): ts.Node | undefined {
  let found: ts.Node | undefined;
  const visit = (node: ts.Node): void => {
    if (position < node.getFullStart() || position >= node.getEnd()) return;
    found = node;
    ts.forEachChild(node, visit);
  };
  visit(source);
  return found;
}

// ---------------------------------------------------------------------------
// bundle
// ---------------------------------------------------------------------------

const BANNER = [
  "import { createRequire as __cubRequire } from 'node:module';",
  "import { fileURLToPath as __cubPath } from 'node:url';",
  "const require = __cubRequire(import.meta.url);",
  "const __filename = __cubPath(import.meta.url);",
  "const __dirname = __filename.slice(0, __filename.lastIndexOf('/'));",
].join("\n");

/** npm paketlerindeki .json dosyaları pakete gömülür: Node ESM'de JSON içe aktarmak
 *  `with { type: "json" }` ister ve proje kodu bunu yazmamış olabilir (opencommit:
 *  @dqbd/tiktoken/encoders/cl100k_base.json). Her kopya kendi node_modules'undakini gömer. */
const inlineJson: esbuild.Plugin = {
  name: "paket-json",
  setup(build) {
    build.onResolve({ filter: /\.json$/ }, (args) => {
      if (args.path.startsWith(".") || path.isAbsolute(args.path)) return undefined;
      try {
        const resolver = createRequire(path.join(args.resolveDir || process.cwd(), "__cub__.js"));
        return { path: resolver.resolve(args.path) };
      } catch {
        return undefined;
      }
    });
  },
};

async function bundle(project: string, entries: string[], outdir: string) {
  const config = path.join(project, "tsconfig.json");
  const result: Record<string, { bundle?: string; error?: string }> = {};
  for (const [index, entry] of entries.entries()) {
    const outfile = path.join(outdir, `giris-${index}.mjs`);
    try {
      await esbuild.build({
        entryPoints: [path.join(project, entry)], bundle: true, platform: "node", format: "esm",
        packages: "external", outfile, absWorkingDir: project, logLevel: "silent",
        target: "node18", banner: { js: BANNER },
        tsconfig: ts.sys.fileExists(config) ? config : undefined,
        loader: { ".json": "json", ".node": "file" }, plugins: [inlineJson],
      });
      result[entry] = { bundle: outfile };
    } catch (error) {
      const failure = error as esbuild.BuildFailure;
      const first = failure.errors?.[0];
      result[entry] = { error: first ? `${first.location?.file ?? ""}:${first.location?.line ?? ""} ${first.text}` : String(error) };
    }
  }
  return result;
}

// ---------------------------------------------------------------------------

function option(args: string[], name: string): string | undefined {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : undefined;
}

async function main(argv: string[]): Promise<number> {
  const [command, ...args] = argv;
  if (command === "plan") {
    const project = path.resolve(option(args, "--project") ?? ".");
    const usages = JSON.parse(readFileSync(option(args, "--usages") ?? "", "utf-8")) as UsageInput[];
    const examples = Number(option(args, "--examples") ?? "30");
    const seed = Number(option(args, "--seed") ?? "0");
    writeFileSync(option(args, "--out") ?? "/dev/stdout", JSON.stringify(plan(project, usages, examples, seed)));
    return 0;
  }
  if (command === "bundle") {
    const project = path.resolve(option(args, "--project") ?? ".");
    const entries = (option(args, "--entries") ?? "").split(",").filter(Boolean);
    const outdir = path.resolve(option(args, "--outdir") ?? ".");
    console.log(JSON.stringify(await bundle(project, entries, outdir)));
    return 0;
  }
  console.log(JSON.stringify({ error: `bilinmeyen komut: ${command}` }));
  return 2;
}

main(process.argv.slice(2)).then((code) => { process.exitCode = code; });
