"""Codemod Generator (Node): her değişiklik için bir ts-morph dönüşümü üretir ve uygular.

Python'daki codemod.py'nin (LibCST) karşılığı; akış aynı:
  1. PLANLA    Kesin kullanımlar değişikliklere göre gruplanır. Olası kullanımlar ve şablonu
               olmayan davranış değişiklikleri risk raporuna kalır.
  2. CODEMOD   Her grup için:
                 a. önbellekte varsa oradan (aynı yükseltme başka projede yapıldıysa)
                 b. hazır şablon uyuyorsa şablon (LLM yok):
                      route-pattern   express 5 yol kalıbı: '*' -> '/{*splat}', ':ad?' -> '{/:ad}'
                      rename-member   res.sendfile -> res.sendFile (known.py) ya da API
                                      farkındaki aynı yerde ad değişikliği
                 c. yoksa LLM'e sorulur: örnek kullanımlar + değişiklik + sözleşme
                      -> `function transform(file, ctx)` (ts-morph) ya da "otomatik
                         düzeltilemez" (gerekçesiyle)
                      -> statik güvenlik denetimi + örnek dosyalarda öz-test; başarısızsa
                         hata LLM'e geri verilip bir kez daha istenir
                      -> sonuç önbelleğe yazılır (~/.cache/code-update-bot/codemods/<paket>/)
  3. UYGULA    Her birim bütün dosyalarına tek bir alt süreçte uygulanır (js/codemod.ts).
               Süreç Node'un izin modeliyle başlar (dosya yazma / alt süreç yok), LLM kodu
               ayrıca vm bağlamında çalışır. Bir birim satırları kaydırırsa sonraki birimlerin
               hedefleri yeniden eşlenir. Hedef deyimlerin ve import bloğunun dışına taşan
               değişiklik reddedilir. Sonuç diff olarak döner; proje dosyaları DEĞİŞTİRİLMEZ.
"""

from __future__ import annotations

import difflib
import json
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from ...core.cache import cache_root
from ...core.codemod_store import CodemodStore, StoredCodemod
from ...core.llm import LLMClient, LLMError
from ...interfaces import CodemodGenerator
from ...models import Change, ChangeKind, Fix, Usage
from ..python.codemod import (
    CHALLENGE_TEMPLATE,
    SCHEMA,
    RepairLoop,
    UnitResult,
    _LazyLLM,
    remap_positions,
    token_at,
    unified_diff,
)
from .api_diff import _require, analyzer_script, node_environment
from .known import rename_for, rule_for
from .repair import collect_problems, is_test_file, source_files

PROMPT_VERSION = 1
TEMPLATE_VERSION = 1
MAX_ATTEMPTS = 2  # ilk deneme + öz-test hatasıyla bir düzeltme
MAX_EXAMPLES = 4
CONTEXT_LINES = 3
SELF_TEST_FILES = 3

SYSTEM_PROMPT = """You write ts-morph codemods that migrate JavaScript/TypeScript code to a new \
version of a library. You only write code that transforms syntax trees: never read or write \
files, run commands or access the network. You know the library's migration guides; use that \
knowledge. Every codemod you write is run on an isolated copy of the project and verified with \
the TypeScript compiler and the project's tests; a codemod that breaks anything is rolled back. \
So attempt the migration whenever a reasonable rewrite exists."""

PROMPT_TEMPLATE = """Library: {package} {old} -> {new}
Change: {kind} `{symbol}`
Replacement: {replacement}
Description: {description}

Usages of `{symbol}` in the user's project. The target position (line, column; both 1-based) \
points at the token on the line marked with ">>".

{examples}

Write a ts-morph codemod that rewrites these usages for {package} {new}.

Contract:
- Define `function transform(file, ctx) {{ ... }}` in plain JavaScript (no TypeScript types, no \
import/require, no other top-level code). `file` is a ts-morph SourceFile. Modify it in place.
- ctx.targets: the nodes at the target positions (usually an Identifier or a string literal).
  ctx.isTarget(node)       node starts at a target (for `a.b()` with target `b`: the call and \
`a.b` are targets too)
  ctx.containsTarget(node) a target is inside the node
  ctx.onTargetLine(node)   node starts on a target line
  ctx.SyntaxKind           ts-morph SyntaxKind; ctx.Node: type guards (ctx.Node.isCallExpression(n))
- Imports: ctx.addNamedImport(module, name), ctx.addDefaultImport(module, name), \
ctx.removeNamedImport(module, name) (removes only if no longer used). Do not edit import \
declarations by hand unless the import itself is a target.
- Only change the statements that contain the targets and the import declarations; other \
changes are rejected.
- Replacing a node "forgets" it and its descendants: collect nodes first \
(file.getDescendantsOfKind(...)), skip n.wasForgotten(), and prefer replacing the smallest node \
(node.replaceWithText(...)) to keep the user's formatting.
- Not allowed: require, import, process, globalThis, eval, Function, constructor, prototype, \
fetch, timers, computed property access with string keys (obj["x"]).
- The codemod must handle every usage shown and other usages written the same way. In .js \
files do not add TypeScript syntax.

"Replacement: not stated" only means the API diff did not detect one. Find the replacement \
yourself from the library's migration guide, for example:
- openai v3 -> v4: `new Configuration({{ apiKey }})` + `new OpenAIApi(configuration)` -> \
`new OpenAI({{ apiKey }})` (default import `OpenAI` from "openai"); `api.createChatCompletion(p)` \
-> `api.chat.completions.create(p)`; the result is no longer wrapped in `.data` \
(`res.data.choices` -> `res.choices`); type `ChatCompletionRequestMessage` -> \
`OpenAI.Chat.ChatCompletionMessageParam`.
- express 4 -> 5: `req.param(name)` -> `req.params[name] ?? req.body?.[name] ?? req.query[name]`.

Set can_fix=false (and leave code empty) ONLY if no rewrite of the target statements can keep \
the code working: the fix needs information that is not in the code shown or a redesign far \
beyond the target statements.

Example of a valid codemod (method rename):

function transform(file, ctx) {{
  for (const access of file.getDescendantsOfKind(ctx.SyntaxKind.PropertyAccessExpression)) {{
    if (access.wasForgotten() || !ctx.isTarget(access)) continue;
    if (access.getName() === "sendfile") access.getNameNode().replaceWithText("sendFile");
  }}
}}

{rules}Return can_fix, code (complete JavaScript source, no markdown fences) and explanation (one \
or two sentences in TURKISH: what the codemod does, or why it cannot be fixed automatically).\
{feedback}"""

# Doğrulama döngüsünden (tsc / testler) doğan birimlerin kuralları
VERIFY_RULES = """This change was found by verifying the upgraded project (TypeScript compiler \
and tests), not by the API diff:
- The target position is the FIRST TOKEN of the failing line, not a specific node: select nodes \
with ctx.onTargetLine(node) or ctx.containsTarget(node). The error may be caused by an earlier \
codemod's rewrite of that line: the examples show the ORIGINAL code, the error report shows the \
code after the earlier codemods. Your codemod runs AFTER them, on their output.
- The same problem probably exists elsewhere: also return search_pattern, a JavaScript-compatible \
regular expression (Python re syntax) that matches every source line needing this fix. Your \
codemod is then also applied to those lines, so it must leave lines that do not need the fix \
unchanged.
- NEVER change test files (*.test.ts, *.spec.js, __tests__/, test/): fix the project code the \
test exercises. Lines in test files are shown only as context.
- Prefer the smallest type-correct change (for example `content as string`, `?? ""`, a renamed \
option) over a redesign.

"""

FEEDBACK_TEMPLATE = """

Your previous codemod FAILED when it was run on the user's files:
{error}

Previous code:
{code}

Fix the problem and return the complete corrected codemod."""

FENCE_RE = re.compile(r"```(?:javascript|js|typescript|ts)?[ \t]*\n(.*?)\n[ \t]*```", re.DOTALL)

# LLM kodunda yasak adlar (dize ve yorumların dışında). Süreç ayrıca izin modeliyle kısıtlı.
FORBIDDEN = ("require", "import", "process", "globalThis", "global", "eval", "Function",
             "constructor", "prototype", "__proto__", "Reflect", "Proxy", "fetch",
             "WebAssembly", "getBuiltinModule", "XMLHttpRequest", "WebSocket", "setTimeout",
             "setInterval", "setImmediate", "queueMicrotask", "Atomics", "SharedArrayBuffer",
             "Buffer", "module", "exports", "__dirname", "__filename", "with")
# Özellik adı olarak da yasak (f.constructor.constructor("...") kaçışı)
FORBIDDEN_MEMBERS = ("constructor", "prototype", "__proto__", "__defineGetter__",
                     "__lookupGetter__", "getBuiltinModule", "mainModule", "binding")
FORBIDDEN_RE = re.compile(r"(?<![\w$.])(" + "|".join(FORBIDDEN) + r")(?![\w$])|"
                          r"(?<![\w$])(" + "|".join(FORBIDDEN_MEMBERS) + r")(?![\w$])")
# obj["x"] / obj['constr' + 'uctor']: dize anahtarlı ÖZELLİK erişimi. Dize dizileri
# (["user", "assistant"]) serbest: köşeli parantezden önce ad, ")" ya da "]" yoksa dizi.
COMPUTED_STRING_RE = re.compile(r"[\w$)\]]\s*\[\s*[`'\"]")
IMPORT_LINE_RE = re.compile(r"^\s*(import\b|export\s+.*\bfrom\b|(const|let|var)\s+.*=\s*"
                            r"require\s*\(|['\"]use strict['\"])")


class UnsafeCodemod(Exception):
    pass


def _strip_strings(code: str) -> str:
    """Dize içeriklerini ve yorumları siler; şablon dizelerindeki ${...} ifadeleri kalır
    (onların içi de kod)."""
    out, i, n = [], 0, len(code)
    while i < n:
        char = code[i]
        if code.startswith("//", i):
            i = code.find("\n", i)
            i = n if i < 0 else i
        elif code.startswith("/*", i):
            end = code.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif char in "'\"":
            i += 1
            while i < n and code[i] != char:
                i += 2 if code[i] == "\\" else 1
            out.append(char * 2)
            i += 1
        elif char == "`":
            i += 1
            out.append("``")
            while i < n and code[i] != "`":
                if code[i] == "\\":
                    i += 2
                elif code.startswith("${", i):
                    depth, i = 1, i + 2
                    start = i
                    while i < n and depth:
                        depth += {"{": 1, "}": -1}.get(code[i], 0)
                        i += 1
                    out.append(" " + code[start:i - 1] + " ")
                else:
                    i += 1
            i += 1
        else:
            out.append(char)
            i += 1
    return "".join(out)


def check_code(code: str) -> None:
    """LLM kodunun statik denetimi (Python'daki codemod_safety.py'nin karşılığı)."""
    if "function transform" not in code:
        raise UnsafeCodemod("Kod 'function transform(file, ctx)' tanımlamalı.")
    bare = _strip_strings(code)
    found = sorted({m.group(1) or m.group(2) for m in FORBIDDEN_RE.finditer(bare)})
    if found:
        raise UnsafeCodemod(f"İzin verilmeyen ad(lar): {', '.join(found)}")
    if COMPUTED_STRING_RE.search(bare):
        raise UnsafeCodemod("Dize anahtarlı özellik erişimi (obj[\"x\"]) izin verilmiyor; "
                            "obj.x yazın.")


def clean_code(code: str) -> str:
    code = code.strip()
    match = FENCE_RE.search(code)
    return (match.group(1) if match else code).strip() + "\n"


# --------------------------------------------------------------------------------------
# Çalıştırıcı (js/codemod.ts)
# --------------------------------------------------------------------------------------


@dataclass
class FileRun:
    path: str
    text: str
    error: str = ""
    allowed: list[tuple[int, int]] = field(default_factory=list)


_PERMISSION_FLAG: list[str] | None = None


def permission_flags() -> list[str]:
    """Node'un izin modeli: Node 22.13+ '--permission', 20-22 '--experimental-permission'."""
    global _PERMISSION_FLAG
    if _PERMISSION_FLAG is None:
        node = _require("node")
        _PERMISSION_FLAG = []
        for flag in ("--permission", "--experimental-permission"):
            probe = subprocess.run([node, flag, "-e", "0"], capture_output=True, text=True,
                                   check=False, timeout=30)
            if probe.returncode == 0:
                _PERMISSION_FLAG = [flag]
                break
    return _PERMISSION_FLAG


def run_codemod(files: list[dict], *, code: str = "", template: str = "",
                params: dict | None = None, cache: Path | None = None) -> list[FileRun]:
    """files: [{"path", "text", "targets": [[satır, sütun], ...]}]. Hata durumunda dosyanın
    metni değişmeden döner ve error dolar."""
    script = analyzer_script(cache or cache_root()).with_name("codemod.js")
    build = script.parent.parent
    flags = permission_flags()
    if flags:
        flags = [*flags, f"--allow-fs-read={build}"]
    payload = {"files": files}
    if template:
        payload.update(template=template, params=params or {})
    else:
        payload["code"] = code
    proc = subprocess.run([_require("node"), *flags, "--max-old-space-size=2048", str(script)],
                          input=json.dumps(payload), env=node_environment(),
                          capture_output=True, text=True, timeout=300, check=False)
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        error = (proc.stderr or proc.stdout or "çıktı yok").strip().splitlines()[-1:]
        return [FileRun(f["path"], f["text"], f"codemod çalıştırılamadı: {' '.join(error)}")
                for f in files]
    if data.get("error"):
        return [FileRun(f["path"], f["text"], data["error"]) for f in files]
    return [FileRun(item["path"], item["text"], item.get("error", ""),
                    [tuple(r) for r in item.get("allowed", [])]) for item in data["files"]]


def outside_changes(before: str, after: str, allowed: list[tuple[int, int]]) -> list[int]:
    """İzin verilen satırların (hedef deyimler + import bloğu) dışında değişen eski satırlar."""
    old_lines, new_lines = before.splitlines(), after.splitlines()
    permitted = {line for start, end in allowed for line in range(start, end + 1)}
    imports = [n for n, text in enumerate(old_lines, 1) if IMPORT_LINE_RE.match(text)]
    permitted |= set(imports)
    if imports:  # import bloğunun hemen altı (yeni import eklenebilir)
        permitted.add(max(imports) + 1)
    permitted.add(0)
    bad = []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        touched = range(i1 + 1, i2 + 1) if i2 > i1 else [i1]  # ekleme: üstteki satır
        if tag == "insert" and (i1 in permitted or i1 + 1 in permitted):
            continue
        # Boş satırlar (import silinince arkasındaki boşluk) zararsız
        bad += [line for line in touched if line not in permitted
                and not (1 <= line <= len(old_lines) and not old_lines[line - 1].strip())]
    return bad


# --------------------------------------------------------------------------------------
# 1. PLANLA
# --------------------------------------------------------------------------------------


@dataclass
class Unit:
    change: Change
    method: str  # "template" | "llm"
    usages: list[Usage]
    template: str = ""
    params: dict = field(default_factory=dict)


def choose_template(change: Change) -> tuple[str, dict] | None:
    if rule_for(change) == "route-pattern":
        return "route-pattern", {}
    old_leaf = change.symbol.rsplit(".", 1)[-1]
    renamed = rename_for(change)
    if renamed:
        return "rename-member", {"from": old_leaf, "to": renamed}
    if change.kind in (ChangeKind.RENAMED, ChangeKind.DEPRECATED) and change.new_symbol:
        old_parent, _, _ = change.symbol.rpartition(".")
        new_parent, _, new_leaf = change.new_symbol.rpartition(".")
        if old_parent == new_parent and new_leaf != old_leaf and "." in old_parent:
            return "rename-member", {"from": old_leaf, "to": new_leaf}  # Sınıf.eski -> Sınıf.yeni
    return None


BEHAVIOR_REASON = "davranış değişikliği: kod değişikliğiyle değil testle doğrulanmalı (risk raporu)"


def plan_units(usages: list[Usage]) -> tuple[list[Unit], list[tuple[Usage, str]]]:
    skipped: list[tuple[Usage, str]] = []
    groups: dict[tuple, list[Usage]] = defaultdict(list)
    for usage in usages:
        template = choose_template(usage.change)
        if not usage.certain and template is None:
            skipped.append((usage, "olası kullanım: alıcının tipi kesin değil"))
        elif usage.change.kind == ChangeKind.BEHAVIOR and template is None:
            skipped.append((usage, BEHAVIOR_REASON))
        else:
            change = usage.change
            groups[(change.symbol, change.kind, change.new_symbol)].append(usage)
    units = []
    for group in groups.values():
        change = group[0].change
        template = choose_template(change)
        if template:
            units.append(Unit(change, "template", group, template[0], template[1]))
        else:
            units.append(Unit(change, "llm", group))
    units.sort(key=lambda u: (u.method != "template", u.change.symbol))
    return units, skipped


# --------------------------------------------------------------------------------------
# 2. CODEMOD: istem, LLM, öz-test
# --------------------------------------------------------------------------------------


def build_examples(project: Path, usages: list[Usage]) -> str:
    chosen: list[Usage] = []
    seen: set[tuple[str, str]] = set()
    for usage in sorted(usages, key=lambda u: (u.file, u.line)):
        if (usage.file, usage.via) not in seen:
            chosen.append(usage)
            seen.add((usage.file, usage.via))
    for usage in usages:
        if len(chosen) >= MAX_EXAMPLES:
            break
        if usage not in chosen:
            chosen.append(usage)
    blocks = []
    for number, usage in enumerate(chosen[:MAX_EXAMPLES], start=1):
        lines = (project / usage.file).read_text(encoding="utf-8", errors="replace").splitlines()
        start, end = max(1, usage.line - CONTEXT_LINES), min(len(lines), usage.line + CONTEXT_LINES)
        body = "\n".join(f"{'>>' if n == usage.line else '  '} {n:4} | {lines[n - 1]}"
                         for n in range(start, end + 1))
        language = "ts" if usage.file.endswith((".ts", ".tsx", ".mts", ".cts")) else "js"
        blocks.append(f"Example {number}: {usage.file}  target ({usage.line}, {usage.column}), "
                      f"usage kind: {usage.via}\n```{language}\n{body}\n```")
    return "\n\n".join(blocks)


def build_prompt(change: Change, examples: str, feedback: str = "") -> str:
    return PROMPT_TEMPLATE.format(
        package=change.package, old=change.old_version, new=change.new_version,
        kind=change.kind.value, symbol=change.symbol,
        replacement=f"`{change.new_symbol}`" if change.new_symbol else "not stated",
        description=" ".join(change.description.split())[:600] or "-",
        examples=examples, feedback=feedback,
        rules=VERIFY_RULES if change.source == "verify" else "",
    )


# --------------------------------------------------------------------------------------
# Üretici
# --------------------------------------------------------------------------------------


def editable_usages(unit: Unit) -> list[Usage]:
    """Doğrulama döngüsünün birimleri test dosyalarına dokunamaz (python/codemod.py ile aynı)."""
    if unit.change.source != "verify":
        return unit.usages
    return [u for u in unit.usages if not is_test_file(u.file)]


def load_current(store: CodemodStore, change: Change) -> StoredCodemod | None:
    """Önbellekten okur; eski istemle üretilmiş LLM cevapları yok sayılır (elle düzenlenenler
    origin='user' olur ve korunur)."""
    stored = store.load(change, "llm")
    if stored is not None and stored.origin == "llm" and \
            f"istem v{PROMPT_VERSION}" not in stored.model:
        return None
    return stored


class NodeCodemodGenerator(RepairLoop, CodemodGenerator):
    UNIT_CLASS = Unit

    def collect_problems(self, verification) -> list:
        return collect_problems(verification)

    def _is_test_file(self, path: str) -> bool:
        return is_test_file(path)

    def _source_files(self) -> list[Path]:
        return source_files(self._project)

    def _load_current(self, store: CodemodStore, change: Change) -> StoredCodemod | None:
        return load_current(store, change)

    def __init__(self, cache: Path | None = None, runner=run_codemod):
        self._cache = cache
        self._runner = runner
        self.results: list[UnitResult] = []
        self.skipped: list[tuple[Usage, str]] = []
        self.sources: dict[str, tuple[str, str]] = {}

    def _run(self, files: list[dict], unit: Unit, stored: StoredCodemod | None) -> list[FileRun]:
        if unit.method == "template":
            return self._runner(files, template=unit.template, params=unit.params,
                                cache=self._cache)
        return self._runner(files, code=stored.code if stored else "", cache=self._cache)

    def _self_test(self, code: str, project: Path, unit: Unit) -> str | None:
        try:
            check_code(code)
        except UnsafeCodemod as e:
            return str(e)
        usages = editable_usages(unit)
        if not usages:
            return ("Hedef satırların hepsi test dosyalarında ve doğrulama düzeltmeleri testleri "
                    "değiştiremez. Testin çağırdığı proje kodunu düzelt: search_pattern ile o "
                    "kod satırlarını hedefle.")
        files = []
        for file in sorted({u.file for u in usages})[:SELF_TEST_FILES]:
            text = (project / file).read_text(encoding="utf-8", errors="replace")
            files.append({"path": file, "text": text,
                          "targets": [[u.line, u.column] for u in usages if u.file == file]})
        changed = False
        for item, run in zip(files, self._runner(files, code=code, cache=self._cache),
                             strict=False):
            if run.error:
                return f"{item['path']}: {run.error}"
            outside = outside_changes(item["text"], run.text, run.allowed)
            if outside:
                return (f"{item['path']}: hedef deyimlerin dışında değişiklik (satır "
                        f"{', '.join(map(str, outside[:5]))}). Sadece hedefleri içeren deyimleri "
                        "ve import'ları değiştir.")
            changed |= run.text != item["text"]
        return None if changed else "Kod hedef kullanımlarda hiçbir değişiklik yapmadı."

    def _ask_llm(self, unit: Unit, project: Path, client: LLMClient,
                 store: CodemodStore, verification: str = "") -> tuple[StoredCodemod | None, str]:
        """verification: doğrulama döngüsünden gelen hata (istemin sonuna eklenir)."""
        examples = build_examples(project, unit.usages)
        feedback, error, challenged, tries, code = "", "", False, 0, ""
        model = f"{client.provider}/{client.model} istem v{PROMPT_VERSION}"
        while tries < MAX_ATTEMPTS:
            try:
                answer = client.extract(SYSTEM_PROMPT,
                                        build_prompt(unit.change, examples,
                                                     verification + feedback),
                                        SCHEMA, tool="write_codemod",
                                        description="Return the ts-morph codemod for this change.")
            except LLMError as e:
                return None, str(e)
            explanation = " ".join(str(answer.get("explanation", "")).split())
            if not answer.get("can_fix"):
                if not challenged:
                    challenged = True
                    feedback = CHALLENGE_TEMPLATE.format(
                        explanation=explanation or "(gerekçe yok)",
                        package=unit.change.package, new=unit.change.new_version)
                    continue
                return store.save(unit.change, "llm", origin="llm", can_fix=False,
                                  explanation=explanation or "LLM gerekçe vermedi",
                                  model=model), ""
            tries += 1
            code = clean_code(str(answer.get("code", "")))
            if not code.strip():
                error = "can_fix=true verdin ama 'code' alanı boş."
                feedback = ("\n\nYour previous answer set can_fix=true but the `code` field was "
                            "EMPTY. Put the complete codemod source in `code`.")
                continue
            pattern = str(answer.get("search_pattern", "")) \
                if unit.change.source == "verify" else ""
            before = list(unit.usages)
            if pattern:
                self._expand(unit, None, pattern)
            error = self._self_test(code, project, unit)
            if error is None:
                return store.save(unit.change, "llm", origin="llm", can_fix=True,
                                  explanation=explanation, code=code, model=model,
                                  pattern=pattern), ""
            unit.usages[:] = before
            feedback = FEEDBACK_TEMPLATE.format(error=error[:1500], code=code)
        return None, f"LLM'in codemod'u {MAX_ATTEMPTS} denemede de çalışmadı: {error}"

    def _codemod_for(self, unit: Unit, project: Path, store: CodemodStore, llm: _LazyLLM,
                     refresh: bool) -> tuple[StoredCodemod | None, UnitResult]:
        result = UnitResult(unit.change, unit.method, "failed", usages=len(unit.usages))
        if unit.method == "template":
            # Şablonun kodu botun içinde (js/codemod.ts); önbelleğe sadece kayıt yazılır
            result.status, result.origin = "ready", "template"
            result.explanation = f"Hazır şablon: {unit.template}"
            return StoredCodemod("", "template", True, result.explanation,
                                 model=f"{unit.template} v{TEMPLATE_VERSION}"), result
        stored = None if refresh else load_current(store, unit.change)
        result.cached = stored is not None
        if stored is None:
            client = llm.get()
            if client is None:
                result.status, result.error = "needs_llm", llm.error
                return None, result
            stored, error = self._ask_llm(unit, project, client, store)
            if stored is None:
                result.error = error
                return None, result
        if stored.can_fix:
            try:
                check_code(stored.code)  # elle düzenlenmiş önbellek kodu da denetlenir
            except UnsafeCodemod as e:
                result.error = f"{stored.path}: {e}"
                return None, result
        result.origin, result.explanation = stored.origin, stored.explanation
        result.codemod_path = stored.path
        result.status = "ready" if stored.can_fix else "manual"
        return (stored if stored.can_fix else None), result

    # --- 3. uygula ----------------------------------------------------------------------

    def _apply(self, project: Path, ready: list[tuple[Unit, StoredCodemod, UnitResult]]
               ) -> list[Fix]:
        originals: dict[str, str] = {}
        current: dict[str, str] = {}
        pending: dict[int, tuple | None] = {}
        file_of: dict[int, str] = {}
        for unit, _, _ in ready:
            for usage in editable_usages(unit):
                file_of[id(usage)] = usage.file
                if usage.file not in originals:
                    text = (project / usage.file).read_text(encoding="utf-8", errors="replace")
                    originals[usage.file] = current[usage.file] = text
                lines = originals[usage.file].splitlines()
                pending[id(usage)] = (usage.line, usage.column,
                                      token_at(lines, usage.line, usage.column))
        fixes: list[Fix] = []
        for unit, stored, result in ready:
            result.applied, result.conflicts, result.errors = 0, 0, []
            by_file: dict[str, list[tuple[Usage, tuple]]] = defaultdict(list)
            for usage in editable_usages(unit):
                position = pending.get(id(usage))
                if position is None:
                    result.conflicts += 1
                else:
                    by_file[usage.file].append((usage, position))
            if not by_file:
                continue
            files = [{"path": file, "text": current[file],
                      "targets": [[p[0], p[1]] for _, p in located]}
                     for file, located in sorted(by_file.items())]
            for item, run in zip(files, self._run(files, unit, stored), strict=False):
                file = item["path"]
                located = by_file[file]
                if run.error:
                    result.errors.append(f"{file}: {run.error}")
                    continue
                outside = outside_changes(item["text"], run.text, run.allowed)
                if outside:
                    result.errors.append(f"{file}: hedef deyimlerin dışında değişiklik (satır "
                                         f"{', '.join(map(str, outside[:5]))}); uygulanmadı")
                    continue
                for usage, _ in located:
                    pending[id(usage)] = None
                if run.text == item["text"]:
                    continue
                result.applied += len(located)
                fixes.append(Fix(usages=[u for u, _ in located], codemod_path=stored.path,
                                 diff=unified_diff(item["text"], run.text, file),
                                 change=unit.change, file=file, origin=stored.origin))
                # Sadece BU dosyadaki hedefler yeniden eşlenir (diğer dosyaların satırları
                # bu değişiklikten etkilenmez; eskiden hepsi eşleniyor ve çakışma sanılıyordu)
                others = {k: v for k, v in pending.items()
                          if v is not None and file_of[k] == file}
                pending.update(remap_positions(item["text"], run.text, others))
                current[file] = run.text
        self.sources = {file: (originals[file], text) for file, text in current.items()
                        if text != originals[file]}
        for _, _, result in ready:
            if result.errors and not result.applied:
                result.status, result.error = "failed", result.errors[0]
        return fixes

    def generate_and_apply(self, project: Path, usages: list[Usage], *, llm=None,
                           refresh: bool = False, progress=None) -> list[Fix]:
        project = project.resolve()
        if shutil.which("node") is None:
            raise RuntimeError("Node codemod'ları için node gerekli (https://nodejs.org).")
        store = CodemodStore(self._cache or cache_root(), suffix=".js", comment="//")
        lazy = _LazyLLM(llm)
        units, self.skipped = plan_units(usages)
        self.results, self.sources = [], {}
        ready = []
        self._units = []
        for index, unit in enumerate(units, start=1):
            if progress:
                progress(index, len(units), unit)
            stored, result = self._codemod_for(unit, project, store, lazy, refresh)
            self.results.append(result)
            self._units.append((unit, result))
            if stored is not None:
                ready.append((unit, stored, result))
        # Doğrulama döngüsü için durum (repair)
        self._project, self._store, self._lazy, self._refresh = project, store, lazy, refresh
        self._ready = ready
        return self._finish(self._apply(project, ready))
