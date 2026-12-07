// Code Update Bot - Node codemod çalıştırıcısı (ts-morph)
//
// Python tarafı (ecosystems/node/codemod.py) bu programı her codemod birimi için bir kez,
// ayrı ve kısıtlı bir süreçte çalıştırır:
//
//   node --permission --allow-fs-read=<bu klasör> dist/codemod.js  < girdi.json
//
// Girdi (stdin): { code?: string, template?: string, params?: {...},
//                  files: [{ path, text, targets: [[satır, sütun], ...] }] }
// Çıktı (stdout): { files: [{ path, text, error?, allowed: [[ilk, son], ...] }] }
//
// - template: hazır, botla gelen dönüşümler (LLM yok): "route-pattern", "rename-member".
// - code: LLM'in yazdığı `function transform(file, ctx) { ... }`. Bir vm bağlamında çalışır;
//   require/import/process yoktur. Ayrıca süreç Node'un izin modeliyle başlatılır (dosya yazma,
//   alt süreç, worker yasak) ve Python tarafı kodu önceden statik olarak denetler.
// - allowed: hedeflerin bulunduğu deyimlerin satırları. Python tarafı codemod'un bunların ve
//   import bloğunun dışındaki satırlara dokunmadığını denetler.

import { readFileSync } from "node:fs";
import vm from "node:vm";
import { Node, Project, SourceFile, SyntaxKind, ts } from "ts-morph";

interface FileInput {
  path: string;
  text: string;
  targets: [number, number][];
}

interface Input {
  code?: string;
  template?: string;
  params?: Record<string, string>;
  files: FileInput[];
}

interface FileOutput {
  path: string;
  text: string;
  error?: string;
  allowed: [number, number][];
}

// ---------------------------------------------------------------------------
// Hedefler ve LLM koduna verilen yardımcılar (ctx)
// ---------------------------------------------------------------------------

function statementOf(node: Node): Node {
  let current = node;
  for (let parent = current.getParent(); parent; parent = current.getParent()) {
    if (Node.isSourceFile(parent) || Node.isBlock(parent) || Node.isModuleBlock(parent) ||
        Node.isCaseClause(parent) || Node.isDefaultClause(parent) || Node.isClassDeclaration(parent) || Node.isClassExpression(parent)) {
      return current;
    }
    current = parent;
  }
  return current;
}

class Context {
  readonly SyntaxKind = SyntaxKind;
  readonly Node = Node;
  readonly targets: Node[];

  constructor(private readonly file: SourceFile, targets: Node[]) {
    this.targets = targets;
  }

  private live(): Node[] {
    return this.targets.filter((t) => !t.wasForgotten());
  }

  /** Düğüm bir hedefle başlıyor mu? a.b() için hedef 'b' ise a.b ve a.b() de hedeftir. */
  isTarget(node: Node): boolean {
    if (!node || node.wasForgotten()) return false;
    for (const target of this.live()) {
      if (target === node || target.getStart() === node.getStart() && target.getEnd() <= node.getEnd()) {
        return true;
      }
    }
    if (Node.isPropertyAccessExpression(node)) return this.isTarget(node.getNameNode());
    if (Node.isCallExpression(node) || Node.isNewExpression(node)) return this.isTarget(node.getExpression());
    return false;
  }

  /** Düğümün içinde bir hedef var mı? */
  containsTarget(node: Node): boolean {
    if (!node || node.wasForgotten()) return false;
    return this.live().some((t) => t.getStart() >= node.getStart() && t.getEnd() <= node.getEnd());
  }

  /** Düğüm bir hedefin satırında mı başlıyor? */
  onTargetLine(node: Node): boolean {
    const lines = new Set(this.live().map((t) => t.getStartLineNumber()));
    return lines.has(node.getStartLineNumber());
  }

  /** import { name } from "module" (yoksa ekler; aynı modülden import varsa ona katar). */
  addNamedImport(module: string, name: string): void {
    const existing = this.file.getImportDeclaration((d) => d.getModuleSpecifierValue() === module &&
      !d.getNamespaceImport());
    if (existing) {
      if (!existing.getNamedImports().some((n) => n.getName() === name)) existing.addNamedImport(name);
    } else {
      this.file.addImportDeclaration({ moduleSpecifier: module, namedImports: [name] });
    }
  }

  /** import name from "module" */
  addDefaultImport(module: string, name: string): void {
    const existing = this.file.getImportDeclaration((d) => d.getModuleSpecifierValue() === module);
    if (existing && !existing.getDefaultImport() && !existing.getNamespaceImport()) {
      existing.setDefaultImport(name);
    } else if (!existing || existing.getDefaultImport()?.getText() !== name) {
      this.file.insertImportDeclaration(0, { moduleSpecifier: module, defaultImport: name });
    }
  }

  /** import { name } kaldırılır, ama sadece dosyada artık kullanılmıyorsa. */
  removeNamedImport(module: string, name: string): void {
    for (const declaration of this.file.getImportDeclarations()) {
      if (declaration.getModuleSpecifierValue() !== module) continue;
      for (const specifier of declaration.getNamedImports()) {
        const local = specifier.getAliasNode()?.getText() ?? specifier.getName();
        if (specifier.getName() !== name) continue;
        const uses = this.file.getDescendantsOfKind(SyntaxKind.Identifier)
          .filter((id) => id.getText() === local && !id.getFirstAncestorByKind(SyntaxKind.ImportDeclaration));
        if (uses.length === 0) specifier.remove();
      }
      if (!declaration.getDefaultImport() && !declaration.getNamespaceImport() &&
          declaration.getNamedImports().length === 0 && declaration.getImportClause()) {
        declaration.remove();
      }
    }
  }
}

// ---------------------------------------------------------------------------
// Hazır şablonlar
// ---------------------------------------------------------------------------

/** express 5 / path-to-regexp 8: '*' -> '{*splat}', ':ad?' -> '{/:ad}'. Düzenli ifade
 *  grupları '(...)' ve '+' otomatik çevrilemez. */
export function convertRoute(path: string): string {
  if (/[()+]/.test(path)) {
    throw new Error(`'${path}': düzenli ifade grubu ya da '+' içeren kalıp elle düzeltilmeli`);
  }
  let result = path.replace(/([/.-]?)(:[A-Za-z_$][\w$]*)\?/g, "{$1$2}");
  let count = 0;
  result = result.replace(/\*(?![A-Za-z_$])/g, () => {
    count += 1;
    return count === 1 ? "{*splat}" : `{*splat${count}}`;
  });
  if (result.startsWith("{*")) result = "/" + result;
  if (result.includes("?")) throw new Error(`'${path}': '?' otomatik çevrilemedi`);
  return result;
}

function routePattern(file: SourceFile, ctx: Context): void {
  for (const target of ctx.targets) {
    if (target.wasForgotten()) continue;
    if (!Node.isStringLiteral(target) && !Node.isNoSubstitutionTemplateLiteral(target)) continue;
    const text = target.getText();
    const quote = text[0];
    const converted = convertRoute(target.getLiteralText());
    if (converted !== target.getLiteralText()) target.replaceWithText(`${quote}${converted}${quote}`);
  }
}

function renameMember(file: SourceFile, ctx: Context, params: Record<string, string>): void {
  for (const target of ctx.targets) {
    if (target.wasForgotten() || !Node.isIdentifier(target)) continue;
    if (target.getText() === params.from) target.replaceWithText(params.to);
  }
}

const TEMPLATES: Record<string, (file: SourceFile, ctx: Context, params: Record<string, string>) => void> = {
  "route-pattern": routePattern,
  "rename-member": renameMember,
};

// ---------------------------------------------------------------------------
// LLM kodu: vm bağlamında
// ---------------------------------------------------------------------------

function compile(code: string): vm.Context {
  const context = vm.createContext({}, { codeGeneration: { strings: false, wasm: false } });
  new vm.Script(`"use strict";\n${code}\n`, { filename: "codemod.js" })
    .runInContext(context, { timeout: 2000 });
  if (typeof (context as Record<string, unknown>).transform !== "function") {
    throw new Error("kod 'function transform(file, ctx)' tanımlamıyor");
  }
  return context;
}

function runCode(context: vm.Context, file: SourceFile, ctx: Context): void {
  const scope = context as Record<string, unknown>;
  scope.__file = file;
  scope.__ctx = ctx;
  try {
    new vm.Script("transform(__file, __ctx);", { filename: "codemod-call.js" })
      .runInContext(context, { timeout: 20000 });
  } finally {
    delete scope.__file;
    delete scope.__ctx;
  }
}

// ---------------------------------------------------------------------------
// Ana akış
// ---------------------------------------------------------------------------

function allowedLines(file: SourceFile, targets: Node[]): [number, number][] {
  const ranges: [number, number][] = [];
  // import bildirimleri ve en üst düzeydeki require deyimleri (çok satırlı olabilir)
  for (const statement of file.getStatements()) {
    const text = statement.getText();
    if (Node.isImportDeclaration(statement) || Node.isImportEqualsDeclaration(statement) ||
        (Node.isVariableStatement(statement) && /\brequire\s*\(/.test(text))) {
      ranges.push([statement.getStartLineNumber(), statement.getEndLineNumber()]);
    }
  }
  for (const target of targets) {
    const statement = statementOf(target);
    ranges.push([statement.getStartLineNumber(), statement.getEndLineNumber()]);
  }
  return ranges;
}

function processFile(input: Input, entry: FileInput, compiled: vm.Context | undefined): FileOutput {
  const project = new Project({
    useInMemoryFileSystem: true,
    compilerOptions: { allowJs: true, jsx: ts.JsxEmit.Preserve, target: ts.ScriptTarget.ES2022 },
  });
  const file = project.createSourceFile("/" + entry.path, entry.text, { overwrite: true });
  const targets: Node[] = [];
  for (const [line, column] of entry.targets) {
    const lines = entry.text.split("\n");
    if (line < 1 || line > lines.length) continue;
    const position = file.compilerNode.getPositionOfLineAndCharacter(line - 1, column - 1);
    const node = file.getDescendantAtPos(position);
    if (node) targets.push(node);
  }
  const output: FileOutput = { path: entry.path, text: entry.text, allowed: allowedLines(file, targets) };
  if (targets.length === 0) {
    output.error = "hedef konumlarda düğüm bulunamadı";
    return output;
  }
  const ctx = new Context(file, targets);
  try {
    if (input.template) {
      const template = TEMPLATES[input.template];
      if (!template) throw new Error(`bilinmeyen şablon: ${input.template}`);
      template(file, ctx, input.params ?? {});
    } else if (compiled) {
      runCode(compiled, file, ctx);
    }
    output.text = file.getFullText();
  } catch (error) {
    output.error = (error as Error)?.message ?? String(error);
    output.text = entry.text;
  }
  return output;
}

function main(): void {
  const input = JSON.parse(readFileSync(0, "utf-8")) as Input; // stdin
  let compiled: vm.Context | undefined;
  if (!input.template) {
    try {
      compiled = compile(input.code ?? "");
    } catch (error) {
      const message = (error as Error)?.message ?? String(error);
      console.log(JSON.stringify({ error: `kod derlenemedi: ${message}`, files: [] }));
      return;
    }
  }
  const files = input.files.map((entry) => processFile(input, entry, compiled));
  console.log(JSON.stringify({ files }));
}

main();
