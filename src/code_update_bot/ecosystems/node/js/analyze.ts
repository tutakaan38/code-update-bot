// Code Update Bot - Node analizcisi
//
// Python tarafı bu programı alt süreç olarak çalıştırır ve stdout'a yazılan JSON'u okur.
//
//   node dist/analyze.js api-surface --root <klasör> --package express
//       <klasör>/node_modules içine kurulmuş paketin .d.ts dosyalarından dışa açık API'yi
//       (sınıflar, fonksiyonlar, arayüzler, tipler, enum'lar, ad alanları ve üyeleri)
//       TypeScript Compiler API ile çıkarır. İki sürümün karşılaştırması Python tarafında
//       (ecosystems/node/api_diff.py) yapılır.
//
//   node dist/analyze.js impact --project <klasör> --package openai --targets hedefler.json
//       Projenin kendi node_modules'u ile bir TypeScript programı kurar (JS dosyaları dahil),
//       her tanımlayıcıyı tip denetleyicisiyle bildirimine kadar çözer ve bildirim kimliği
//       değişen bir API'ninkiyle aynıysa kullanım olarak yazar. Tip çözülemezse (paket kurulu
//       değil, alıcı 'any') paketi içe aktaran dosyalarda isimle eşleştirir ("olası").
//
// Çıkış kodları: 0 başarılı, 2 bilinmeyen komut / hatalı argüman, 3 paketin tip tanımı yok.

import * as path from "node:path";
import ts from "typescript";

// ---------------------------------------------------------------------------
// Çıktı biçimi (Python tarafı ile aynı alan adları)
// ---------------------------------------------------------------------------

interface Param {
  name: string;
  type: string;
  optional: boolean;
  rest: boolean;
}

interface Signature {
  params: Param[];
  returns: string;
  text: string;
  deprecated?: string;
}

interface ApiSymbol {
  kind: string; // function, class, interface, type, enum, enum-member, variable, namespace, method, property
  id: string; // aynı nesneye giden farklı yollar aynı id'yi taşır (takma adları ayıklamak için)
  signatures?: Signature[]; // çağrılabilenler
  construct?: Signature[]; // sınıfın yapıcıları
  type?: string; // değişken, özellik, tip takma adı, enum üyesi değeri
  optional?: boolean;
  readonly?: boolean;
  static?: boolean;
  protected?: boolean;
  deprecated?: string; // @deprecated etiketi (boş metin: açıklamasız)
}

interface Surface {
  package: string;
  entry: string;
  default_export?: string; // "export default X" ya da "export = X" hangi yola gidiyor
  symbols: Record<string, ApiSymbol>;
  warnings: string[];
}

const FORMAT =
  ts.TypeFormatFlags.NoTruncation |
  ts.TypeFormatFlags.UseSingleQuotesForStringLiteralType |
  ts.TypeFormatFlags.WriteArrowStyleSignature;

const MAX_DEPTH = 6;

// ---------------------------------------------------------------------------
// Giriş dosyasını bulma
// ---------------------------------------------------------------------------

function compilerOptions(root: string): ts.CompilerOptions {
  return {
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.ESNext,
    // Bundler: package.json "exports" içindeki "types" koşulunu da, eski "types"/"typings"
    // alanını da ve node_modules/@types/<paket> klasörünü de tanır.
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    typeRoots: [path.join(root, "node_modules", "@types")],
    skipLibCheck: true,
    noEmit: true,
    allowJs: false,
    esModuleInterop: true,
    lib: ["lib.es2022.d.ts", "lib.dom.d.ts"],
  };
}

function resolveEntry(root: string, pkg: string, options: ts.CompilerOptions): string | undefined {
  const containing = path.join(root, "__code_update_bot_entry__.ts");
  const result = ts.resolveModuleName(pkg, containing, options, ts.sys);
  const file = result.resolvedModule?.resolvedFileName;
  if (file && /\.d\.[cm]?ts$|\.[cm]?ts$/.test(file)) return file;
  // Bundler bulamadıysa klasik Node çözümlemesi ("typesVersions" kullanan eski paketler)
  const classic = ts.resolveModuleName(pkg, containing,
    { ...options, moduleResolution: ts.ModuleResolutionKind.Node10, module: ts.ModuleKind.CommonJS },
    ts.sys);
  const other = classic.resolvedModule?.resolvedFileName;
  return other && /\.d\.[cm]?ts$|\.[cm]?ts$/.test(other) ? other : undefined;
}

// ---------------------------------------------------------------------------
// API yüzeyini dolaşma
// ---------------------------------------------------------------------------

class Walker {
  readonly symbols: Record<string, ApiSymbol> = {};
  readonly warnings: string[] = [];
  readonly paths = new Map<ts.Symbol, string>(); // nesne -> ilk yazıldığı yol
  private readonly visiting = new Set<ts.Symbol>();

  constructor(private readonly checker: ts.TypeChecker, private readonly root: string) {}

  private text(type: ts.Type): string {
    return clean(this.checker.typeToString(type, undefined, FORMAT));
  }

  private id(symbol: ts.Symbol): string {
    return symbolIds(symbol)[0] ?? `?#${symbol.name}`;
  }

  private signature(sig: ts.Signature): Signature {
    const params: Param[] = [];
    for (const p of sig.getParameters()) {
      if (p.name === "this") continue;
      const decl = p.valueDeclaration as ts.ParameterDeclaration | undefined;
      const type = decl ? this.checker.getTypeOfSymbolAtLocation(p, decl) : this.checker.getTypeOfSymbol(p);
      params.push({
        name: p.name,
        type: this.text(type),
        optional: !!(decl && (decl.questionToken || decl.initializer)),
        rest: !!(decl && decl.dotDotDotToken),
      });
    }
    const result: Signature = {
      params,
      returns: this.text(sig.getReturnType()),
      text: clean(this.checker.signatureToString(sig, undefined, FORMAT)),
    };
    const deprecated = deprecation(sig.getJsDocTags());
    if (deprecated !== undefined) result.deprecated = deprecated;
    return result;
  }

  private deprecated(symbol: ts.Symbol): string | undefined {
    return deprecation(symbol.getJsDocTags(this.checker));
  }

  private put(name: string, entry: ApiSymbol): void {
    if (!(name in this.symbols)) this.symbols[name] = entry;
  }

  remember(symbol: ts.Symbol, name: string): void {
    if (!this.paths.has(symbol)) this.paths.set(symbol, name);
  }

  /** Bir modülün (ya da ad alanının) dışa açtığı her şey. */
  exports(moduleSymbol: ts.Symbol, prefix: string, depth: number): void {
    const exported = this.checker.getExportsOfModule(moduleSymbol);
    const named = new Set(exported.filter((e) => e.name !== "default").map((e) => this.resolve(e)));
    for (const exp of exported) {
      if (isPrivateName(exp.name)) continue;
      // "export default OpenAI" ve "export { OpenAI }" aynı nesne: tek yoldan yaz
      if (exp.name === "default" && named.has(this.resolve(exp))) continue;
      this.visit(exp, `${prefix}.${exp.name}`, depth);
    }
  }

  resolve(symbol: ts.Symbol): ts.Symbol {
    return symbol.flags & ts.SymbolFlags.Alias ? this.checker.getAliasedSymbol(symbol) : symbol;
  }

  visit(original: ts.Symbol, name: string, depth: number): void {
    const symbol = this.resolve(original);
    if (depth > MAX_DEPTH || this.visiting.has(symbol)) return;
    this.visiting.add(symbol);
    this.remember(symbol, name);
    try {
      this.visitResolved(symbol, name, depth);
    } catch (error) {
      this.warnings.push(`${name}: ${(error as Error).message}`);
    } finally {
      this.visiting.delete(symbol);
    }
  }

  private visitResolved(symbol: ts.Symbol, name: string, depth: number): void {
    const flags = symbol.flags;
    const checker = this.checker;
    const id = this.id(symbol);
    const deprecated = this.deprecated(symbol);
    const base = (kind: string): ApiSymbol => {
      const entry: ApiSymbol = { kind, id };
      if (deprecated !== undefined) entry.deprecated = deprecated;
      return entry;
    };

    // Aynı ad birden fazla şey olabilir: function Router() + interface Router (express),
    // class OpenAI + namespace OpenAI. Tür önceliği: sınıf > fonksiyon > enum > arayüz >
    // tip > değişken > ad alanı; çağrı imzaları değer tarafından, üyeler arayüzden alınır.
    const valueType = flags & ts.SymbolFlags.Value && !(flags & ts.SymbolFlags.Class)
      ? checker.getTypeOfSymbol(symbol) : undefined;
    const calls = valueType?.getCallSignatures() ?? [];

    if (flags & ts.SymbolFlags.Class) {
      const entry = base("class");
      const staticType = checker.getTypeOfSymbol(symbol);
      entry.construct = staticType.getConstructSignatures().map((s) => this.signature(s));
      this.put(name, entry);
      this.members(checker.getDeclaredTypeOfSymbol(symbol), name, false);
      this.members(staticType, name, true);
    } else if (flags & ts.SymbolFlags.Function) {
      const entry = base("function");
      entry.signatures = calls.map((s) => this.signature(s));
      this.put(name, entry);
    } else if (flags & ts.SymbolFlags.Enum) {
      this.put(name, base("enum"));
      for (const member of checker.getExportsOfModule(symbol)) {
        const decl = member.valueDeclaration as ts.EnumMember | undefined;
        const value = decl ? checker.getConstantValue(decl) : undefined;
        const entry: ApiSymbol = { kind: "enum-member", id: this.id(member) };
        if (value !== undefined) entry.type = JSON.stringify(value);
        this.put(`${name}.${member.name}`, entry);
      }
    } else if (flags & ts.SymbolFlags.Interface) {
      const entry = base("interface");
      const own = calls.length ? calls : checker.getDeclaredTypeOfSymbol(symbol).getCallSignatures();
      if (own.length) entry.signatures = own.map((s) => this.signature(s));
      this.put(name, entry);
    } else if (flags & ts.SymbolFlags.TypeAlias) {
      const entry = base("type");
      const decl = symbol.declarations?.find(ts.isTypeAliasDeclaration);
      entry.type = decl ? normalize(decl.type.getText()) : this.text(checker.getDeclaredTypeOfSymbol(symbol));
      this.put(name, entry);
    } else if (flags & ts.SymbolFlags.Variable && valueType) {
      const entry = base("variable");
      entry.type = this.text(valueType);
      const decl = symbol.valueDeclaration;
      if (decl && ts.getCombinedNodeFlags(decl) & ts.NodeFlags.Const) entry.readonly = true;
      if (calls.length) entry.signatures = calls.map((s) => this.signature(s));
      this.put(name, entry);
    } else if (flags & (ts.SymbolFlags.ValueModule | ts.SymbolFlags.NamespaceModule)) {
      this.put(name, base("namespace"));
    }
    if (flags & ts.SymbolFlags.Interface) {
      this.members(checker.getDeclaredTypeOfSymbol(symbol), name, false);
    }

    // Ad alanı birleşmeleri: function e() + namespace e, class OpenAI + namespace OpenAI
    if (flags & (ts.SymbolFlags.ValueModule | ts.SymbolFlags.NamespaceModule) && symbol.exports?.size) {
      this.exports(symbol, name, depth + 1);
    }
  }

  /** Sınıf ya da arayüz üyeleri (kalıtımla gelenler dahil). */
  private members(type: ts.Type, owner: string, isStatic: boolean): void {
    for (const member of this.checker.getPropertiesOfType(type)) {
      if (isPrivateName(member.name) || (isStatic && member.name === "prototype")) continue;
      const decl = member.valueDeclaration ?? member.declarations?.[0];
      const modifiers = decl ? ts.getCombinedModifierFlags(decl as ts.Declaration) : 0;
      if (modifiers & ts.ModifierFlags.Private) continue;
      const memberType = decl ? this.checker.getTypeOfSymbolAtLocation(member, decl) : this.checker.getTypeOfSymbol(member);
      const isMethod = !!(member.flags & ts.SymbolFlags.Method);
      const entry: ApiSymbol = { kind: isMethod ? "method" : "property", id: this.id(member) };
      const calls = memberType.getCallSignatures();
      if (isMethod || calls.length) entry.signatures = calls.map((s) => this.signature(s));
      if (!isMethod) {
        entry.type = this.text(memberType);
        if (member.flags & ts.SymbolFlags.Optional) entry.optional = true;
        const getterOnly = member.flags & ts.SymbolFlags.GetAccessor && !(member.flags & ts.SymbolFlags.SetAccessor);
        if (modifiers & ts.ModifierFlags.Readonly || getterOnly) entry.readonly = true;
      }
      if (isStatic) entry.static = true;
      if (modifiers & ts.ModifierFlags.Protected) entry.protected = true;
      const deprecated = this.deprecated(member);
      if (deprecated !== undefined) entry.deprecated = deprecated;
      this.put(`${owner}.${member.name}`, entry);
    }
  }
}

// ---------------------------------------------------------------------------
// Sembol kimliği: aynı bildirim iki ayrı programda (önbellekteki paket ve projenin kendi
// node_modules'u) aynı kimliği almalı. Kimlik = node_modules'tan sonraki dosya yolu +
// bildirimin iç içe adları: "openai/dist/api.d.ts#OpenAIApi.createChatCompletion".
// ---------------------------------------------------------------------------

/** ".../node_modules/.pnpm/openai@3.3.0/node_modules/openai/dist/api.d.ts" -> "openai/dist/api.d.ts" */
export function moduleRelative(file: string): string {
  const normalized = file.split(path.sep).join("/");
  const marker = "/node_modules/";
  const index = normalized.lastIndexOf(marker);
  return index >= 0 ? normalized.slice(index + marker.length) : path.basename(normalized);
}

function declarationName(node: ts.Node): string | undefined {
  if (ts.isModuleDeclaration(node)) {
    return ts.isIdentifier(node.name) ? node.name.text : undefined; // declare module "x" sayılmaz
  }
  if (ts.isVariableStatement(node) || ts.isSourceFile(node)) return undefined;
  const name = (node as ts.NamedDeclaration).name;
  if (!name) return undefined;
  if (ts.isIdentifier(name) || ts.isPrivateIdentifier(name)) return name.text;
  if (ts.isStringLiteral(name) || ts.isNumericLiteral(name)) return name.text;
  return undefined;
}

const NAMED_KINDS = new Set([
  ts.SyntaxKind.ClassDeclaration, ts.SyntaxKind.InterfaceDeclaration, ts.SyntaxKind.ModuleDeclaration,
  ts.SyntaxKind.FunctionDeclaration, ts.SyntaxKind.MethodSignature, ts.SyntaxKind.MethodDeclaration,
  ts.SyntaxKind.PropertySignature, ts.SyntaxKind.PropertyDeclaration, ts.SyntaxKind.EnumDeclaration,
  ts.SyntaxKind.EnumMember, ts.SyntaxKind.TypeAliasDeclaration, ts.SyntaxKind.VariableDeclaration,
  ts.SyntaxKind.GetAccessor, ts.SyntaxKind.SetAccessor, ts.SyntaxKind.ClassExpression,
]);

export function declarationId(decl: ts.Node): string {
  const names: string[] = [];
  for (let node: ts.Node | undefined = decl; node && !ts.isSourceFile(node); node = node.parent) {
    if (!NAMED_KINDS.has(node.kind)) continue;
    const name = declarationName(node);
    if (name !== undefined) names.unshift(name);
  }
  return `${moduleRelative(decl.getSourceFile().fileName)}#${names.join(".")}`;
}

/** Bir sembolün bütün bildirimlerinin kimlikleri (birleşen bildirimler birden fazla). */
export function symbolIds(symbol: ts.Symbol): string[] {
  return [...new Set((symbol.declarations ?? []).map(declarationId))];
}

function deprecation(tags: readonly ts.JSDocTagInfo[]): string | undefined {
  const tag = tags.find((t) => t.name === "deprecated");
  return tag ? normalize(ts.displayPartsToString(tag.text ?? [])) : undefined;
}

function isPrivateName(name: string): boolean {
  return name.startsWith("#") || name.startsWith("__#") || name.startsWith("__") || name === "export=";
}

function normalize(text: string): string {
  return text.replace(/\s+/g, " ").replace(/;\s*}/g, " }").trim();
}

/** import("/.../node_modules/x/index").Foo -> Foo: iki sürümün klasörleri farklı. */
function clean(text: string): string {
  return normalize(text.replace(/import\("[^"]*"\)\./g, ""));
}

// ---------------------------------------------------------------------------
// Komutlar
// ---------------------------------------------------------------------------

function apiSurface(root: string, pkg: string): Surface | undefined {
  const options = compilerOptions(root);
  const entry = resolveEntry(root, pkg, options);
  if (!entry) return undefined;
  const program = ts.createProgram([entry], options);
  const checker = program.getTypeChecker();
  const source = program.getSourceFile(entry);
  let moduleSymbol = source ? checker.getSymbolAtLocation(source) : undefined;
  if (!moduleSymbol) {
    // Global bildirim dosyası: declare module "paket" { ... }
    moduleSymbol = checker.getAmbientModules().find((m) => m.name.replace(/"/g, "") === pkg);
  }
  const walker = new Walker(checker, path.join(root, "node_modules"));
  let defaultExport: string | undefined;
  if (!moduleSymbol) {
    walker.warnings.push(`${path.relative(root, entry)} bir modül değil`);
  } else {
    // export = e: modülün kendisi çağrılabilir (express())
    const assigned = moduleSymbol.exports?.get(ts.InternalSymbolName.ExportEquals);
    if (assigned) {
      const target = walker.resolve(assigned);
      if (target.flags & (ts.SymbolFlags.Function | ts.SymbolFlags.Class | ts.SymbolFlags.Variable)) {
        walker.visit(target, pkg, 0);
      }
    }
    walker.exports(moduleSymbol, pkg, 0);
    const exported = moduleSymbol.exports?.get(ts.InternalSymbolName.Default) ?? assigned;
    if (exported) defaultExport = walker.paths.get(walker.resolve(exported));
  }
  return {
    package: pkg,
    entry: path.relative(root, entry),
    ...(defaultExport ? { default_export: defaultExport } : {}),
    symbols: walker.symbols,
    warnings: walker.warnings,
  };
}

// ---------------------------------------------------------------------------
// impact: değişen API'nin projede kullanıldığı yerler
// ---------------------------------------------------------------------------

interface Target {
  key: number;
  path: string; // "openai.OpenAIApi.createChatCompletion"
  ids: string[]; // api-surface kimlikleri (boşsa sadece isimle aranır)
  name: string; // son parça: "createChatCompletion"
  members: boolean; // silinen/taşınan sınıf, arayüz, ad alanı: üyelerine erişim de kullanım
  member_names?: string[]; // tip çözülemezse üye adlarıyla da (olası) eşleşir
  rule?: string; // "route-pattern": express 5 yol kalıbı sözdizimi
}

interface Found {
  key: number;
  file: string;
  line: number;
  column: number;
  snippet: string;
  via: string;
  certain: boolean;
  statement_line: number;
  receiver_type?: string;
  alternatives?: string[];
}

const SOURCE_EXT = /\.(?:[cm]?[jt]sx?)$/;
const SKIP_DIRS = new Set(["node_modules", "dist", "build", "out", "coverage", "lib-cov", "tmp"]);
const ROUTE_METHODS = new Set(["all", "get", "post", "put", "patch", "delete", "del", "options",
  "head", "use", "route"]);
// path-to-regexp 8 (express 5): '*' adlandırılmalı ('/*splat'), '?' yerine '{...}', düzenli
// ifade grupları '(...)' ve '+' artık yok
const OLD_ROUTE_SYNTAX = /\*(?![A-Za-z_$])|[()?+]/;

function projectFiles(root: string): string[] {
  const files: string[] = [];
  const walk = (dir: string): void => {
    for (const entry of ts.sys.readDirectory(dir, undefined, undefined, undefined, 1)) {
      if (SOURCE_EXT.test(entry) && !/\.d\.[cm]?ts$/.test(entry) && !/\.min\.js$/.test(entry)) {
        files.push(entry);
      }
    }
    for (const sub of ts.sys.getDirectories(dir)) {
      if (sub.startsWith(".") || SKIP_DIRS.has(sub)) continue;
      walk(path.join(dir, sub));
    }
  };
  walk(root);
  return files.sort();
}

function projectOptions(root: string): ts.CompilerOptions {
  const defaults: ts.CompilerOptions = {
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    esModuleInterop: true,
    jsx: ts.JsxEmit.Preserve,
  };
  let options = defaults;
  const config = ts.findConfigFile(root, ts.sys.fileExists, "tsconfig.json");
  if (config && path.dirname(config).startsWith(root)) {
    const read = ts.readConfigFile(config, ts.sys.readFile);
    if (!read.error) {
      options = ts.parseJsonConfigFileContent(read.config, ts.sys, path.dirname(config)).options;
    }
  }
  // Projeyi derlemiyoruz, sadece okuyoruz: JS dosyaları da dahil
  return { ...options, allowJs: true, checkJs: false, noEmit: true, skipLibCheck: true,
    composite: false, incremental: false, declaration: false };
}

function importsPackage(source: ts.SourceFile, pkg: string): boolean {
  const matches = (text: string) => text === pkg || text.startsWith(pkg + "/");
  let found = false;
  const visit = (node: ts.Node): void => {
    if (found) return;
    if ((ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) && node.moduleSpecifier &&
        ts.isStringLiteral(node.moduleSpecifier) && matches(node.moduleSpecifier.text)) {
      found = true;
    } else if (ts.isCallExpression(node) && node.arguments.length === 1 &&
        ts.isStringLiteralLike(node.arguments[0]) && matches(node.arguments[0].text) &&
        (node.expression.kind === ts.SyntaxKind.ImportKeyword ||
         (ts.isIdentifier(node.expression) && node.expression.text === "require"))) {
      found = true;
    } else if (ts.isExternalModuleReference(node) && ts.isStringLiteral(node.expression) &&
        matches(node.expression.text)) {
      found = true;
    }
    ts.forEachChild(node, visit);
  };
  visit(source);
  return found;
}

function isImportPart(node: ts.Node): boolean {
  for (let current: ts.Node | undefined = node; current; current = current.parent) {
    if (ts.isImportDeclaration(current) || ts.isImportEqualsDeclaration(current) ||
        ts.isExportDeclaration(current)) return true;
    if (ts.isVariableDeclaration(current)) {
      return !!current.initializer && (isRequire(current.initializer) ||
        (ts.isAwaitExpression(current.initializer) && ts.isCallExpression(current.initializer.expression) &&
         current.initializer.expression.expression.kind === ts.SyntaxKind.ImportKeyword));
    }
    if (ts.isStatement(current) || ts.isExpressionStatement(current)) return false;
  }
  return false;
}

function viaOf(node: ts.Node): string {
  if (isImportPart(node)) return "import";
  for (let current: ts.Node = node; current.parent; current = current.parent) {
    const parent = current.parent;
    if (ts.isHeritageClause(parent)) return "inheritance";
    if (ts.isDecorator(parent)) return "decorator";
    if (ts.isExpressionWithTypeArguments(parent)) continue; // extends X<T> / implements X
    if (ts.isTypeNode(parent)) return "reference";
    if (ts.isPropertyAccessExpression(parent) && parent.expression === current) continue;
    if ((ts.isCallExpression(parent) || ts.isNewExpression(parent)) && parent.expression === current) {
      return "call";
    }
    if (ts.isPropertyAccessExpression(parent) && parent.name === current) {
      const outer = parent.parent;
      if ((ts.isCallExpression(outer) || ts.isNewExpression(outer)) && outer.expression === parent) {
        return "call";
      }
      return "attribute";
    }
    if (ts.isQualifiedName(parent)) continue;
    return "reference";
  }
  return "reference";
}

function isRequire(node: ts.Expression): boolean {
  return ts.isCallExpression(node) && ts.isIdentifier(node.expression) &&
    node.expression.text === "require";
}

function statementLine(node: ts.Node, source: ts.SourceFile): number {
  let current: ts.Node = node;
  while (current.parent && !ts.isSourceFile(current.parent) && !ts.isBlock(current.parent) &&
         !ts.isModuleBlock(current.parent) && !ts.isCaseClause(current.parent) &&
         !ts.isDefaultClause(current.parent) && !ts.isClassLike(current.parent)) {
    current = current.parent;
  }
  return source.getLineAndCharacterOfPosition(current.getStart(source)).line + 1;
}

class ImpactFinder {
  readonly found: Found[] = [];
  private readonly seen = new Set<string>();
  private readonly byId = new Map<string, Target>();
  private readonly byName = new Map<string, Target[]>();
  private readonly byPath = new Map<string, Target>();
  private readonly routeRule: Target | undefined;

  constructor(private readonly checker: ts.TypeChecker, private readonly root: string,
              private readonly pkg: string, targets: Target[]) {
    for (const target of targets) {
      if (target.rule === "route-pattern") {
        this.routeRule = target;
        continue;
      }
      for (const id of target.ids) if (!this.byId.has(id)) this.byId.set(id, target);
      this.byPath.set(target.path, target);
      for (const name of [target.name, ...(target.member_names ?? [])]) {
        const list = this.byName.get(name) ?? [];
        if (!list.includes(target)) list.push(target);
        this.byName.set(name, list);
      }
    }
  }

  /** Kimliğe göre hedef; bulunamazsa silinen bir üst sembolün üyesi mi diye bakılır.
   *  Sembol projenin kendi sınıfında tanımlıysa (class Wrapper extends OpenAIApi içinde
   *  createEmbedding'i ezmek gibi) taban sınıftaki aynı adlı üyeye de bakılır. */
  private match(symbol: ts.Symbol | undefined, depth = 0): Target | undefined {
    if (!symbol || depth > 5) return undefined;
    const inherited = this.matchIds(symbolIds(symbol));
    if (inherited) return inherited;
    for (const decl of symbol.declarations ?? []) {
      const owner = decl.parent;
      if (!owner || !ts.isClassLike(owner) || !(ts.isClassElement(decl))) continue;
      const heritage = owner.heritageClauses?.find((h) => h.token === ts.SyntaxKind.ExtendsKeyword);
      if (!heritage?.types.length) continue;
      const base = this.checker.getTypeAtLocation(heritage.types[0]);
      const found = this.match(base.getProperty(symbol.name), depth + 1);
      if (found) return found;
    }
    return undefined;
  }

  /** Projede tanımlı bir sınıf silinen bir kütüphane sınıfından türüyorsa (class Wrapper
   *  extends OpenAIApi), o sınıfa yapılan her başvuru da etkilenir: new Wrapper(...),
   *  alan tipi 'openai: Wrapper'. */
  private baseClassTarget(symbol: ts.Symbol | undefined): Target | undefined {
    if (!symbol || !(symbol.flags & ts.SymbolFlags.Class)) return undefined;
    const decl = symbol.declarations?.[0];
    if (!decl || decl.getSourceFile().fileName.includes("node_modules")) return undefined;
    const pending = [this.checker.getDeclaredTypeOfSymbol(symbol)];
    for (let guard = 0; pending.length && guard < 10; guard++) {
      const type = pending.shift()!;
      if (!type.isClassOrInterface()) continue;
      for (const base of this.checker.getBaseTypes(type)) {
        const target = this.matchIds(base.symbol ? symbolIds(base.symbol) : []);
        if (target?.members) return target;
        pending.push(base);
      }
    }
    return undefined;
  }

  /** Paket kurulu değilse import edilen ad çözülemez; ama hangi addan geldiği bellidir:
   *  import { Configuration as C } from "openai" -> C her geçtiği yerde openai.Configuration. */
  private unresolvedImport(alias: ts.Symbol | undefined, resolved: ts.Symbol | undefined): Target | undefined {
    if (!alias || !(alias.flags & ts.SymbolFlags.Alias) || resolved?.declarations?.length) return undefined;
    const decl = alias.declarations?.[0];
    if (!decl || !ts.isImportSpecifier(decl)) return undefined;
    const module = decl.parent.parent.parent.moduleSpecifier;
    if (!ts.isStringLiteral(module) || module.text !== this.pkg) return undefined;
    return this.byPath.get(`${this.pkg}.${(decl.propertyName ?? decl.name).text}`);
  }

  private matchIds(ids: string[]): Target | undefined {
    for (const id of ids) {
      const direct = this.byId.get(id);
      if (direct) return direct;
      let [file, qualified] = id.split("#");
      while (qualified.includes(".")) {
        qualified = qualified.slice(0, qualified.lastIndexOf("."));
        const parent = this.byId.get(`${file}#${qualified}`);
        if (parent?.members) return parent;
      }
    }
    return undefined;
  }

  private resolve(symbol: ts.Symbol | undefined): ts.Symbol | undefined {
    if (symbol && symbol.flags & ts.SymbolFlags.Alias) {
      try {
        return this.checker.getAliasedSymbol(symbol);
      } catch {
        return symbol;
      }
    }
    return symbol;
  }

  private add(target: Target, node: ts.Node, source: ts.SourceFile, via: string,
              certain: boolean, extra: Partial<Found> = {}): void {
    const start = node.getStart(source);
    const position = source.getLineAndCharacterOfPosition(start);
    const key = `${target.key}:${source.fileName}:${position.line}:${position.character}`;
    if (this.seen.has(key)) return;
    this.seen.add(key);
    const lineText = source.text.split(/\r?\n/)[position.line] ?? "";
    this.found.push({
      key: target.key,
      file: path.relative(this.root, source.fileName).split(path.sep).join("/"),
      line: position.line + 1,
      column: position.character + 1,
      snippet: lineText.trim().slice(0, 200),
      via,
      certain,
      statement_line: statementLine(node, source),
      ...extra,
    });
  }

  private receiverType(node: ts.Identifier): string | undefined {
    const parent = node.parent;
    if (ts.isPropertyAccessExpression(parent) && parent.name === node) {
      const type = this.checker.getTypeAtLocation(parent.expression);
      return clean(this.checker.typeToString(type, undefined, ts.TypeFormatFlags.NoTruncation)).slice(0, 80);
    }
    return undefined;
  }

  private isUnresolvedReceiver(node: ts.Identifier): boolean {
    const parent = node.parent;
    if (!(ts.isPropertyAccessExpression(parent) && parent.name === node)) return false;
    const type = this.checker.getTypeAtLocation(parent.expression);
    return !!(type.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown));
  }

  scan(source: ts.SourceFile): void {
    const usesPackage = importsPackage(source, this.pkg);
    const visit = (node: ts.Node): void => {
      if (ts.isIdentifier(node)) this.identifier(node, source, usesPackage);
      else if (ts.isClassLike(node)) this.overrides(node, source);
      else if (ts.isObjectLiteralExpression(node)) this.objectLiteral(node, source);
      if ((ts.isCallExpression(node) || ts.isNewExpression(node)) && !node.expression.getText(source).startsWith("super")) {
        this.signature(node, source);
      }
      if (ts.isCallExpression(node) && this.routeRule) this.route(node, source, usesPackage);
      ts.forEachChild(node, visit);
    };
    visit(source);
  }

  private identifier(node: ts.Identifier, source: ts.SourceFile, usesPackage: boolean): void {
    let symbol = this.checker.getSymbolAtLocation(node);
    const parent = node.parent;
    // const { Configuration } = require("openai")  /  const { body } = req
    if (ts.isBindingElement(parent) && (parent.propertyName ?? parent.name) === node &&
        ts.isObjectBindingPattern(parent.parent)) {
      const type = this.checker.getTypeAtLocation(parent.parent);
      symbol = type.getProperty(node.text) ?? symbol;
    }
    const original = symbol;
    symbol = this.resolve(symbol);
    const target = this.match(symbol) ?? this.baseClassTarget(symbol) ?? this.unresolvedImport(original, symbol);
    if (target) {
      this.add(target, node, source, viaOf(node), true,
        { receiver_type: this.receiverType(node) });
      return;
    }
    if (!usesPackage) return;
    // Tip çözülemedi (paket kurulu değil, ya da alıcı 'any'): isimle eşleştirme
    const known = !!symbol?.declarations?.length;
    if (known && !this.isUnresolvedReceiver(node)) return;
    if (ts.isImportSpecifier(parent) && parent.parent.parent.parent &&
        ts.isImportDeclaration(parent.parent.parent.parent)) {
      const exact = this.byPath.get(`${this.pkg}.${(parent.propertyName ?? parent.name).text}`);
      if (exact && (parent.propertyName ?? parent.name) === node) {
        this.add(exact, node, source, "import", true);
      }
      return;
    }
    const isMemberName = ts.isPropertyAccessExpression(parent) && parent.name === node;
    if (!isMemberName) return;
    const candidates = this.byName.get(node.text) ?? [];
    if (candidates.length === 0) return;
    const alternatives = candidates.map((c) => c.path);
    this.add(candidates[0], node, source, viaOf(node), false,
      { alternatives: alternatives.length > 1 ? alternatives.slice(1) : undefined,
        receiver_type: this.receiverType(node) });
  }

  /** new Wrapper(config): Wrapper'ın kendi yapıcısı yoksa OpenAIApi'nin yapıcısı çağrılır;
   *  ya da kütüphane tipindeki bir değişken üzerinden çağrı. Çözülen imzanın bildirimi. */
  private signature(node: ts.CallExpression | ts.NewExpression, source: ts.SourceFile): void {
    let declaration: ts.Declaration | undefined;
    try {
      declaration = this.checker.getResolvedSignature(node)?.declaration as ts.Declaration | undefined;
    } catch {
      return;
    }
    if (!declaration || ts.isJSDocSignature(declaration) ||
        !declaration.getSourceFile().fileName.includes("node_modules")) return;
    const target = this.matchIds([declarationId(declaration)]);
    if (!target) return;
    const callee = node.expression;
    const anchor = ts.isPropertyAccessExpression(callee) ? callee.name : callee;
    this.add(target, anchor, source, "call", true);
  }

  /** class MyApi extends OpenAIApi { createCompletion() {...} }: değişen bir üyeyi ezme */
  private overrides(node: ts.ClassLikeDeclaration, source: ts.SourceFile): void {
    const heritage = node.heritageClauses?.find((h) => h.token === ts.SyntaxKind.ExtendsKeyword);
    if (!heritage || !heritage.types.length) return;
    const base = this.checker.getTypeAtLocation(heritage.types[0]);
    for (const member of node.members) {
      const name = member.name && declarationName(member);
      if (!name || !member.name) continue;
      const target = this.match(base.getProperty(name));
      if (target) this.add(target, member.name, source, "override", true);
    }
  }

  /** new Configuration({ apiKey }) : nesnenin özellikleri parametre tipinin özellikleri */
  private objectLiteral(node: ts.ObjectLiteralExpression, source: ts.SourceFile): void {
    const contextual = this.checker.getContextualType(node);
    if (!contextual) return;
    for (const property of node.properties) {
      if (!property.name) continue;
      const name = declarationName(property);
      if (!name) continue;
      const target = this.match(contextual.getProperty(name));
      if (target) this.add(target, property.name, source, "reference", true);
    }
  }

  /** app.get('*', ...): express 5'te yol kalıbı sözdizimi değişti */
  private route(node: ts.CallExpression, source: ts.SourceFile, usesPackage: boolean): void {
    const callee = node.expression;
    const first = node.arguments[0];
    if (!this.routeRule || !ts.isPropertyAccessExpression(callee) ||
        !ROUTE_METHODS.has(callee.name.text) || !first || !ts.isStringLiteralLike(first) ||
        !OLD_ROUTE_SYNTAX.test(first.text)) return;
    const receiver = this.checker.getTypeAtLocation(callee.expression);
    const typeSymbol = receiver.getSymbol() ?? receiver.aliasSymbol;
    const ids = typeSymbol ? symbolIds(typeSymbol) : [];
    const isExpress = ids.some((id) => /^@types\/express(-serve-static-core)?\//.test(id) ||
                                       id.startsWith("express/") || id.startsWith("router/"));
    const unresolved = !!(receiver.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown));
    const looksLikeApp = /^(app|router|route|server|api)$/i.test(callee.expression.getText(source));
    if (isExpress || (unresolved && usesPackage && looksLikeApp)) {
      this.add(this.routeRule, first, source, "call", isExpress,
        { receiver_type: clean(this.checker.typeToString(receiver)).slice(0, 80) });
    }
  }
}

function impact(root: string, pkg: string, targets: Target[]) {
  const files = projectFiles(root);
  const options = projectOptions(root);
  const program = ts.createProgram(files, options);
  const checker = program.getTypeChecker();
  const finder = new ImpactFinder(checker, root, pkg, targets);
  const scanned: string[] = [];
  for (const file of files) {
    const source = program.getSourceFile(file);
    if (!source) continue;
    scanned.push(file);
    finder.scan(source);
  }
  const containing = path.join(root, "__code_update_bot_entry__.ts");
  const resolved = ts.resolveModuleName(pkg, containing, options, ts.sys).resolvedModule;
  return {
    files_scanned: scanned.length,
    package_types: resolved ? moduleRelative(resolved.resolvedFileName) : null,
    usages: finder.found,
  };
}

function option(args: string[], name: string): string | undefined {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : undefined;
}

function main(argv: string[]): number {
  const [command, ...args] = argv;
  if (command === "api-surface") {
    const root = option(args, "--root");
    const pkg = option(args, "--package");
    if (!root || !pkg) {
      console.log(JSON.stringify({ error: "kullanım: api-surface --root <klasör> --package <ad>" }));
      return 2;
    }
    const surface = apiSurface(path.resolve(root), pkg);
    if (!surface) {
      console.log(JSON.stringify({ error: "no-types", package: pkg }));
      return 3;
    }
    console.log(JSON.stringify(surface));
    return 0;
  }
  if (command === "impact") {
    const project = option(args, "--project");
    const pkg = option(args, "--package");
    const targetsFile = option(args, "--targets");
    if (!project || !pkg || !targetsFile) {
      console.log(JSON.stringify({ error: "kullanım: impact --project <klasör> --package <ad> --targets <json>" }));
      return 2;
    }
    const targets = JSON.parse(ts.sys.readFile(targetsFile) ?? "[]") as Target[];
    console.log(JSON.stringify(impact(path.resolve(project), pkg, targets)));
    return 0;
  }
  console.log(JSON.stringify({ error: `bilinmeyen komut: ${command ?? "komut yok"}` }));
  return 2;
}

process.exitCode = main(process.argv.slice(2));
