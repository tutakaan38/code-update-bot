// Code Update Bot - diferansiyel test betiği
//
//   node dist/difftest-harness.js spec.json sonuc.json
//
// Projenin bir kopyasında (eski ya da yeni node_modules ile) çalışır: paketlenmiş modülleri
// (difftest.js bundle) içe aktarır, her fonksiyonu aynı girdilerle çağırır ve sonucu
// karşılaştırılabilir bir biçime çevirir. Python'daki HARNESS'in karşılığı; çıktı biçimi aynı:
//   {id: {"outputs": [{"ok": ...} | {"error": "TypeError", "message": "..."}]} | {"import_error": "..."}}
//
// Proje kodu ÇALIŞIR (testler gibi): sadece güvenilen projelerde.

import { readFileSync, writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

interface FunctionSpec {
  id: string;
  bundle: string;
  export: string;
  kind: "function" | "value";
  inputs: unknown[][];
}

interface Spec {
  functions: FunctionSpec[];
  timeout: number; // ms, tek çağrı
  repeat: boolean; // eski ortamda iki kez çağır: deterministik mi?
}

type Output = { ok?: unknown; error?: string; message?: string; nondeterministic?: boolean };

const ADDRESS = /0x[0-9a-f]{6,}/gi;

function decode(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(decode);
  if (value && typeof value === "object") {
    if ((value as Record<string, unknown>).__undefined__ === true) return undefined;
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, decode(v)]));
  }
  return value;
}

export function normalize(value: unknown, depth = 0, seen = new WeakSet<object>()): unknown {
  if (depth > 8) return "<derin>";
  if (value === undefined) return { __undefined__: true };
  if (value === null || typeof value === "boolean" || typeof value === "string") return value;
  if (typeof value === "number") return Number.isFinite(value) ? (Object.is(value, -0) ? 0 : value) : String(value);
  if (typeof value === "bigint") return { __bigint__: value.toString() };
  if (typeof value === "function") return { __function__: value.name || "anonim" };
  if (typeof value === "symbol") return { __symbol__: String(value.description) };
  const object = value as object;
  if (seen.has(object)) return "<döngü>";
  seen.add(object);
  if (Array.isArray(object)) return object.slice(0, 50).map((v) => normalize(v, depth + 1, seen));
  if (object instanceof Date) return { __date__: Number.isNaN(object.getTime()) ? "Invalid" : object.toISOString() };
  if (object instanceof RegExp) return { __regexp__: String(object) };
  if (object instanceof Error) return { __error__: object.name, message: object.message.replace(ADDRESS, "") };
  if (object instanceof Map) {
    return { __map__: [...object.entries()].slice(0, 50).map(([k, v]) =>
      [normalize(k, depth + 1, seen), normalize(v, depth + 1, seen)]) };
  }
  if (object instanceof Set) {
    const items = [...object].slice(0, 50).map((v) => normalize(v, depth + 1, seen));
    return { __set__: items.sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b))) };
  }
  const fields: Record<string, unknown> = {};
  for (const key of Object.keys(object).sort().slice(0, 50)) {
    fields[key] = normalize((object as Record<string, unknown>)[key], depth + 1, seen);
  }
  const prototype = Object.getPrototypeOf(object);
  const type = prototype && prototype !== Object.prototype ? prototype.constructor?.name : undefined;
  return type ? { __type__: type, fields } : fields;
}

function failure(error: unknown): Output {
  const name = (error as Error)?.name ?? typeof error;
  const message = String((error as Error)?.message ?? error).replace(ADDRESS, "").slice(0, 300);
  return { error: name, message };
}

async function call(target: unknown, spec: FunctionSpec, args: unknown[], timeout: number): Promise<Output> {
  try {
    let value = spec.kind === "value" ? target : (target as (...a: unknown[]) => unknown)(...args);
    if (value && typeof (value as Promise<unknown>).then === "function") {
      let timer: NodeJS.Timeout | undefined;
      const limit = new Promise((_, reject) => {
        timer = setTimeout(() => reject(Object.assign(new Error("süre aşıldı"), { name: "Timeout" })), timeout);
      });
      try {
        value = await Promise.race([value, limit]);
      } finally {
        clearTimeout(timer);
      }
    }
    return { ok: normalize(value) };
  } catch (error) {
    return failure(error);
  }
}

/** Proje kodu (çoğu zaman modül yüklenirken: ayar doğrulaması gibi) process.exit çağırırsa
 *  betik ölmesin: hata olarak yakalanır ve o fonksiyon için "yüklenemedi" yazılır. */
class ExitAttempt extends Error {
  constructor(code: unknown) {
    super(`proje kodu process.exit(${code ?? ""}) çağırdı`);
    this.name = "ProcessExit";
  }
}

async function main(): Promise<void> {
  const [specFile, outFile] = process.argv.slice(2);
  const realExit = process.exit.bind(process);
  process.exit = ((code?: number) => { throw new ExitAttempt(code); }) as typeof process.exit;
  const spec = JSON.parse(readFileSync(specFile, "utf-8")) as Spec;
  const results: Record<string, unknown> = {};
  const modules = new Map<string, Record<string, unknown>>();
  for (const item of spec.functions) {
    let module = modules.get(item.bundle);
    try {
      if (!module) {
        module = (await import(pathToFileURL(item.bundle).href)) as Record<string, unknown>;
        modules.set(item.bundle, module);
      }
    } catch (error) {
      const { error: name, message } = failure(error);
      results[item.id] = { import_error: `${name}: ${message}` };
      continue;
    }
    // CommonJS kaynak ESM'e paketlenince dışa açılanlar default altında olur
    const fallback = module.default as Record<string, unknown> | undefined;
    const target = item.export in module ? module[item.export]
      : fallback && typeof fallback === "object" ? fallback[item.export] : undefined;
    if (target === undefined && !(item.export in module)) {
      results[item.id] = { import_error: `'${item.export}' dışa açılmamış` };
      continue;
    }
    const outputs: Output[] = [];
    for (const raw of item.inputs) {
      const args = decode(raw) as unknown[];
      const first = await call(target, item, args, spec.timeout);
      if (spec.repeat) {
        const second = await call(target, item, decode(raw) as unknown[], spec.timeout);
        if (JSON.stringify(first) !== JSON.stringify(second)) first.nondeterministic = true;
      }
      outputs.push(first);
    }
    results[item.id] = { outputs };
  }
  writeFileSync(outFile, JSON.stringify(results));
  realExit(0); // açık kalan zamanlayıcılar / bağlantılar beklenmesin
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
