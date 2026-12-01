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
//   node dist/analyze.js impact ...   (Hafta 3 Çarşamba)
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
    const decl = symbol.declarations?.[0];
    const file = decl ? path.relative(this.root, decl.getSourceFile().fileName) : "?";
    const qualified = this.checker.getFullyQualifiedName(symbol).replace(/^".*?"\./, "");
    return `${file}#${qualified.replace(/['"]/g, "")}`;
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
  console.log(JSON.stringify({ error: `henüz hazır değil: ${command ?? "komut yok"}` }));
  return 2;
}

process.exitCode = main(process.argv.slice(2));
