"""Codemod Generator: her değişiklik için bir LibCST codemod'u üretir ve kullanımlara uygular.

Akış:
  1. PLANLA      Kullanımlar değişikliklere göre gruplanır. Sadece KESİN kullanımlar düzeltilir
                 (olasılar ve davranış değişiklikleri risk raporuna kalır).
  2. CODEMOD     Her grup için:
                   a. önbellekte varsa oradan (aynı yükseltme başka projede yapıldıysa)
                   b. hazır şablon uyuyorsa şablon (ad değişikliği, import taşıma): LLM yok
                   c. yoksa LLM'e sorulur: örnek kullanımlar + değişiklik + sözleşme
                      -> LLM ya kod yazar ya da "otomatik düzeltilemez" der (gerekçesiyle)
                      -> kod güvenlik denetiminden geçer ve örnek dosyalarda denenir (öz-test);
                         başarısızsa hata LLM'e geri verilip bir kez daha istenir
                      -> sonuç (düzeltilemez cevabı dahil) önbelleğe yazılır
  3. UYGULA      Her dosyada codemod'lar sırayla, ayrı ve kısıtlı bir süreçte uygulanır
                 (codemod_runner.py). Bir codemod satırları kaydırırsa sonraki codemod'ların
                 hedef konumları yeniden eşlenir. Sonuç diff olarak döner; proje dosyaları
                 DEĞİŞTİRİLMEZ (Salı: izole kopyada uygulama ve doğrulama).
"""

from __future__ import annotations

import difflib
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ...core.cache import cache_root
from ...core.codemod_store import CodemodStore, StoredCodemod
from ...core.llm import LLMClient, LLMError
from ...interfaces import CodemodGenerator
from ...models import Change, ChangeKind, Fix, Usage
from .codemod_runner import RunResult, Target, run_codemod
from .codemod_safety import UnsafeCodemod, check_code
from .codemod_templates import (
    TEMPLATE_VERSION,
    Template,
    choose_template,
    needs_no_change,
)

PROMPT_VERSION = 1
MAX_ATTEMPTS = 2  # ilk deneme + öz-test hatasıyla bir düzeltme (Çarşamba: doğrulama döngüsü)
MAX_EXAMPLES = 4
CONTEXT_LINES = 3
SELF_TEST_FILES = 3

SYSTEM_PROMPT = """You write LibCST codemods that migrate Python code to a new version of a \
library. You only write code that transforms syntax trees: never read or write files, run \
commands or access the network. If a change cannot be migrated mechanically and safely, say so."""

PROMPT_TEMPLATE = """Library: {package} {old} -> {new}
Change: {kind} `{symbol}`
Replacement: {replacement}
Description: {description}
Evidence: {evidence}

Usages of `{symbol}` in the user's project. The target position (line, column; both 1-based) \
points at the token on the line marked with ">>".

{examples}

Write a LibCST codemod that rewrites these usages for {package} {new}.

Contract:
- Define `class Codemod(TargetedTransformer)`. `TargetedTransformer` (a libcst.CSTTransformer \
subclass) and `cst` (the libcst module) already exist: do not import or redefine them.
- The transformer receives the target positions. Only change nodes that belong to a target:
    self.is_target(original_node)        node (or its .attr / .name / .func) starts at a target
    self.contains_target(original_node)  a target is inside the node
    self.on_target_line(original_node)   node starts on a target line
  Positions exist only for ORIGINAL nodes: in leave_* methods test original_node and return a \
modified updated_node.
- Imports: self.add_import(module, name=None, asname=None) adds an import; \
self.remove_import(module, name=None, asname=None) removes it if it becomes unused. Do not edit \
import statements by hand unless the import itself is the target.
- Changes outside the statements that contain the targets (and the import block) are rejected.
- Allowed imports: libcst, libcst.matchers, libcst.metadata, libcst.helpers, typing, re. No \
file/OS/network access, no eval/exec/getattr/open, no dunder attributes except __init__.
- Keep the user's formatting: prefer updated_node.with_changes(...). cst.parse_expression and \
cst.parse_statement are fine for new fragments.
- The codemod must handle every usage shown and other usages of the same API written the same way.

Set can_fix=false (and leave code empty) if the change needs a human decision, depends on \
runtime behavior, or the API was removed without a replacement.

Example of a valid codemod (method rename):

class Codemod(TargetedTransformer):
    def leave_Attribute(self, original_node, updated_node):
        if original_node.attr.value == "dict" and self.is_target(original_node):
            return updated_node.with_changes(attr=cst.Name("model_dump"))
        return updated_node

Return can_fix, code (complete Python source, no markdown fences) and explanation (one or two \
sentences in TURKISH: what the codemod does, or why it cannot be fixed automatically).{feedback}"""

FEEDBACK_TEMPLATE = """

Your previous codemod FAILED when it was run on the user's files:
{error}

Previous code:
{code}

Fix the problem and return the complete corrected codemod."""

SCHEMA = {
    "type": "object",
    "properties": {
        "can_fix": {"type": "boolean"},
        "code": {"type": "string"},
        "explanation": {"type": "string"},
    },
    "required": ["can_fix", "explanation"],
}

FENCE_RE = re.compile(r"^```(?:python)?\s*\n(.*?)\n```\s*$", re.DOTALL)
IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")


# --------------------------------------------------------------------------------------
# 1. PLANLA
# --------------------------------------------------------------------------------------


@dataclass
class Unit:
    """Tek bir codemod'un sorumlu olduğu kullanımlar: bir değişiklik + yöntem."""

    change: Change
    method: str  # "template" | "llm"
    usages: list[Usage]
    template: Template | None = None


def _identity(change: Change) -> tuple:
    return change.symbol, change.kind, change.new_symbol


BEHAVIOR_REASON = "davranış değişikliği: kod değişikliğiyle değil testle doğrulanmalı (risk raporu)"


def plan_units(usages: list[Usage]) -> tuple[list[Unit], list[tuple[Usage, str]]]:
    """Kullanımları codemod birimlerine ayırır. Düzeltilmeyecekleri gerekçesiyle döner."""
    skipped: list[tuple[Usage, str]] = []
    groups: dict[tuple, list[Usage]] = defaultdict(list)
    for usage in usages:
        if not usage.certain:
            skipped.append((usage, "olası kullanım: alıcının tipi kesin değil"))
        elif usage.change.kind == ChangeKind.BEHAVIOR:
            skipped.append((usage, BEHAVIOR_REASON))
        else:
            groups[_identity(usage.change)].append(usage)

    units: list[Unit] = []
    for group in groups.values():
        change = group[0].change
        template = choose_template(change)
        by_template, by_llm = [], []
        for usage in group:
            if template and usage.via in template.vias:
                by_template.append(usage)
            elif template and needs_no_change(change, template, usage):
                skipped.append((usage, "değişiklik gerekmiyor: import taşınınca yerel ad aynı"))
            else:
                by_llm.append(usage)
        if by_template:
            units.append(Unit(change, "template", by_template, template))
        if by_llm:
            units.append(Unit(change, "llm", by_llm))
    # Önce şablonlar (ucuz, kesin), sonra LLM; her grupta sembole göre
    units.sort(key=lambda u: (u.method != "template", u.change.symbol))
    return units, skipped


# --------------------------------------------------------------------------------------
# 2. CODEMOD: istem, LLM, öz-test
# --------------------------------------------------------------------------------------


def _read_lines(project: Path, file: str) -> list[str]:
    return (project / file).read_text(encoding="utf-8", errors="replace").splitlines()


def build_examples(project: Path, usages: list[Usage]) -> str:
    """LLM'e gösterilecek örnekler: farklı dosya ve kullanım türlerinden, bağlamıyla."""
    chosen: list[Usage] = []
    seen: set[tuple[str, str]] = set()
    for usage in sorted(usages, key=lambda u: (u.file, u.line)):
        if (usage.file, usage.via) not in seen:
            chosen.append(usage)
            seen.add((usage.file, usage.via))
    for usage in usages:  # yer kaldıysa aynı dosyadan başka örnekler
        if len(chosen) >= MAX_EXAMPLES:
            break
        if usage not in chosen:
            chosen.append(usage)
    blocks = []
    for number, usage in enumerate(chosen[:MAX_EXAMPLES], start=1):
        lines = _read_lines(project, usage.file)
        start, end = max(1, usage.line - CONTEXT_LINES), min(len(lines), usage.line + CONTEXT_LINES)
        body = "\n".join(f"{'>>' if n == usage.line else '  '} {n:4} | {lines[n - 1]}"
                         for n in range(start, end + 1))
        blocks.append(f"Example {number}: {usage.file}  target ({usage.line}, {usage.column}), "
                      f"usage kind: {usage.via}\n```python\n{body}\n```")
    return "\n\n".join(blocks)


def build_prompt(change: Change, examples: str, feedback: str = "") -> str:
    return PROMPT_TEMPLATE.format(
        package=change.package, old=change.old_version, new=change.new_version,
        kind=change.kind.value, symbol=change.symbol,
        replacement=f"`{change.new_symbol}`" if change.new_symbol else "not stated",
        description=" ".join(change.description.split())[:600] or "-",
        evidence=" ".join(change.evidence.split())[:400] or "-",
        examples=examples, feedback=feedback,
    )


def clean_code(code: str) -> str:
    """LLM kodu markdown bloğu içinde gönderdiyse bloğu açar."""
    code = code.strip()
    match = FENCE_RE.match(code)
    return (match.group(1) if match else code).strip() + "\n"


class _LazyLLM:
    """LLM istemcisini sadece gerçekten gerektiğinde oluşturur (şablonla biten bir işte anahtar
    sorulmaz). Oluşturulamazsa hatayı bir kez saklar."""

    def __init__(self, factory: Callable[[], LLMClient] | None):
        self.factory = factory
        self.client: LLMClient | None = None
        self.error = "" if factory else "LLM kapalı (sadece hazır şablonlar kullanıldı)"

    def get(self) -> LLMClient | None:
        if self.client is None and not self.error:
            try:
                self.client = self.factory()
            except LLMError as e:
                self.error = str(e).splitlines()[0]
        return self.client


@dataclass
class UnitResult:
    """Bir codemod biriminin sonucu (rapor için)."""

    change: Change
    method: str
    status: str  # ready | manual | needs_llm | failed
    origin: str = ""  # template | llm | user
    cached: bool = False
    explanation: str = ""
    codemod_path: str = ""
    error: str = ""
    usages: int = 0
    applied: int = 0
    conflicts: int = 0
    errors: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------------------
# 3. UYGULA: hedef konumların yeniden eşlenmesi
# --------------------------------------------------------------------------------------


def token_at(lines: list[str], line: int, column: int) -> str:
    """Kullanımın gösterdiği tanımlayıcı: 'dict', 'load_file', 'Config'..."""
    if not 1 <= line <= len(lines):
        return ""
    match = IDENTIFIER_RE.match(lines[line - 1], column - 1)
    return match.group(0) if match else ""


def remap_positions(old: str, new: str,
                    positions: dict[int, tuple[int, int, str]]) -> dict[int, tuple | None]:
    """Bir codemod dosyayı değiştirdikten sonra diğer hedeflerin yeni konumları.

    Değişmeyen satırlar kayar (üste import eklendiyse +1 gibi). Değişen ama satır sayısı aynı
    kalan bölgelerde hedefin tanımlayıcısı aynı satırda, eski sütuna en yakın yerde aranır
    (aynı satırda .json() ve .dict() varsa ikisi de bulunur). Bulunamazsa None: çakışma.
    """
    old_lines, new_lines = old.splitlines(), new.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    line_map: dict[int, int] = {}
    modified: set[int] = set()
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            for k in range(i2 - i1):
                line_map[i1 + k + 1] = j1 + k + 1
                if tag == "replace":
                    modified.add(i1 + k + 1)
    result: dict[int, tuple | None] = {}
    for key, (line, column, token) in positions.items():
        new_line = line_map.get(line)
        if new_line is None:
            result[key] = None
        elif line not in modified:
            result[key] = (new_line, column, token)
        else:
            columns = [m.start() + 1 for m in re.finditer(rf"\b{re.escape(token)}\b",
                                                          new_lines[new_line - 1])] if token else []
            best = min(columns, key=lambda c: abs(c - column), default=None)
            result[key] = (new_line, best, token) if best else None
    return result


def unified_diff(before: str, after: str, file: str) -> str:
    return "".join(difflib.unified_diff(before.splitlines(keepends=True),
                                        after.splitlines(keepends=True),
                                        fromfile=f"a/{file}", tofile=f"b/{file}"))


# --------------------------------------------------------------------------------------
# Üretici
# --------------------------------------------------------------------------------------


class PythonCodemodGenerator(CodemodGenerator):
    def __init__(self, cache: Path | None = None,
                 runner: Callable[[str, str, list[Target]], RunResult] = run_codemod):
        # cache=None: core/cache.py'deki kurala göre bulunur
        # runner: testlerde ayrı süreç yerine sahte bir çalıştırıcı verilebilir
        self._cache = cache
        self._runner = runner
        self.results: list[UnitResult] = []
        self.skipped: list[tuple[Usage, str]] = []
        self.sources: dict[str, tuple[str, str]] = {}  # dosya -> (önce, sonra)

    # --- 2. codemod ---------------------------------------------------------------------

    def _self_test(self, code: str, project: Path, unit: Unit) -> str | None:
        """Kodu güvenlik denetiminden geçirip örnek dosyalarda dener. Hata metni ya da None."""
        try:
            check_code(code)
        except UnsafeCodemod as e:
            return str(e)
        changed = False
        files = sorted({u.file for u in unit.usages})[:SELF_TEST_FILES]
        for file in files:
            source = (project / file).read_text(encoding="utf-8", errors="replace")
            targets = [(u.line, u.column) for u in unit.usages if u.file == file]
            result = self._runner(code, source, targets)
            if not result.ok:
                return f"{file}: {result.error}"
            changed |= result.changed
        return None if changed else "Kod hedef kullanımlarda hiçbir değişiklik yapmadı."

    def _ask_llm(self, unit: Unit, project: Path, client: LLMClient,
                 store: CodemodStore) -> tuple[StoredCodemod | None, str]:
        examples = build_examples(project, unit.usages)
        feedback, error = "", ""
        for _ in range(MAX_ATTEMPTS):
            try:
                answer = client.extract(SYSTEM_PROMPT, build_prompt(unit.change, examples, feedback),
                                        SCHEMA, tool="write_codemod",
                                        description="Return the LibCST codemod for this change.")
            except LLMError as e:
                return None, str(e)
            explanation = " ".join(str(answer.get("explanation", "")).split())
            model = f"{client.provider}/{client.model} istem v{PROMPT_VERSION}"
            if not answer.get("can_fix"):
                return store.save(unit.change, "llm", origin="llm", can_fix=False,
                                  explanation=explanation or "LLM gerekçe vermedi",
                                  model=model), ""
            code = clean_code(str(answer.get("code", "")))
            error = self._self_test(code, project, unit)
            if error is None:
                return store.save(unit.change, "llm", origin="llm", can_fix=True,
                                  explanation=explanation, code=code, model=model), ""
            feedback = FEEDBACK_TEMPLATE.format(error=error[:1500], code=code)
        return None, f"LLM'in codemod'u {MAX_ATTEMPTS} denemede de çalışmadı: {error}"

    def _codemod_for(self, unit: Unit, project: Path, store: CodemodStore, llm: _LazyLLM,
                     refresh: bool) -> tuple[StoredCodemod | None, UnitResult]:
        result = UnitResult(unit.change, unit.method, "failed", usages=len(unit.usages))
        stored = None if refresh else store.load(unit.change, unit.method)
        result.cached = stored is not None
        if stored is None and unit.template is not None:
            stored = store.save(unit.change, "template", origin="template", can_fix=True,
                                explanation=f"Hazır şablon: {unit.template.name}",
                                code=unit.template.code,
                                model=f"{unit.template.name} v{TEMPLATE_VERSION}")
        if stored is None:
            client = llm.get()
            if client is None:
                result.status, result.error = "needs_llm", llm.error
                return None, result
            stored, error = self._ask_llm(unit, project, client, store)
            if stored is None:
                result.error = error
                return None, result
        result.origin, result.explanation = stored.origin, stored.explanation
        result.codemod_path = stored.path
        result.status = "ready" if stored.can_fix else "manual"
        return (stored if stored.can_fix else None), result

    # --- 3. uygula ----------------------------------------------------------------------

    def _apply(self, project: Path, units: list[tuple[Unit, StoredCodemod, UnitResult]]
               ) -> list[Fix]:
        fixes: list[Fix] = []
        by_file: dict[str, list[tuple[Unit, StoredCodemod, UnitResult]]] = defaultdict(list)
        for item in units:
            for file in sorted({u.file for u in item[0].usages}):
                by_file[file].append(item)

        for file, items in sorted(by_file.items()):
            original = (project / file).read_text(encoding="utf-8", errors="replace")
            lines = original.splitlines()
            # Bütün hedefler orijinal koordinatlarla; her adımdan sonra yeniden eşlenir
            pending: dict[int, tuple | None] = {
                id(u): (u.line, u.column, token_at(lines, u.line, u.column))
                for unit, _, _ in items for u in unit.usages if u.file == file
            }
            current = original
            for unit, stored, result in items:
                mine = [u for u in unit.usages if u.file == file]
                located = [(u, pending[id(u)]) for u in mine if pending[id(u)]]
                result.conflicts += len(mine) - len(located)
                if not located:
                    continue
                run = self._runner(stored.code, current,
                                   [(position[0], position[1]) for _, position in located])
                if not run.ok:
                    result.errors.append(f"{file}: {run.error}")
                    continue
                for usage, _ in located:
                    pending[id(usage)] = None  # bu kullanım işlendi
                if not run.changed:
                    continue
                result.applied += len(located)
                fixes.append(Fix(usages=[u for u, _ in located], codemod_path=stored.path,
                                 diff=unified_diff(current, run.source, file),
                                 change=unit.change, file=file, origin=stored.origin))
                others = {k: v for k, v in pending.items() if v is not None}
                pending.update(remap_positions(current, run.source, others))
                current = run.source
            if current != original:
                self.sources[file] = (original, current)
        return fixes

    # --- dış arayüz ---------------------------------------------------------------------

    def generate_and_apply(self, project: Path, usages: list[Usage], *, llm=None,
                           refresh: bool = False, progress=None) -> list[Fix]:
        project = project.resolve()
        store = CodemodStore(self._cache or cache_root())
        lazy = _LazyLLM(llm)
        units, self.skipped = plan_units(usages)
        self.results, self.sources = [], {}
        ready = []
        for index, unit in enumerate(units, start=1):
            if progress:
                progress(index, len(units), unit)
            stored, result = self._codemod_for(unit, project, store, lazy, refresh)
            self.results.append(result)
            if stored is not None:
                ready.append((unit, stored, result))
        fixes = self._apply(project, ready)
        for result in self.results:
            if result.status == "ready" and result.errors and not result.applied:
                result.status = "failed"
                result.error = result.errors[0]
        return fixes

    def patch(self) -> str:
        """Bütün dosyaların birleşik diff'i ('git apply' ile uygulanabilir)."""
        return "".join(unified_diff(before, after, file)
                       for file, (before, after) in sorted(self.sources.items()))
