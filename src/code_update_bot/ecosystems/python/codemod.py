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

from ...core import newlines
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
from .impact import project_files
from .repair import (
    Location,
    Problem,
    collect_problems,
    first_token_column,
    is_test_file,
    original_location,
    problem_feedback,
)

PROMPT_VERSION = 4  # 2: 'yerine bir şey yoksa reddet' kuralı kaldırıldı; red sorgulanıyor
#                    3: doğrulama codemod'ları test dosyalarını değiştiremez
#                    4: okunabilir çıktı kuralı (yığın incelemesi / dev tek satır yok) ve
#                       SQLAlchemy noktalı yükleyici yolları (sqlalchemy-mixins'te 14 test)
MAX_NEW_LINE_CHARS = 200  # codemod'un ürettiği yeni bir satır bundan uzunsa reddedilir
# Çağrı yığınını inceleyen kod: LLM, hedef dışına çıkamayınca eksik bilgiyi (ör. kök model
# sınıfı) yığından "bulmaya" çalışıyordu (sqlalchemy-mixins eagerload.py: sys._getframe)
FRAME_TRICKS = ("_getframe", "currentframe(", ".f_back", ".f_locals", ".f_globals",
                "inspect.stack(")
MAX_ATTEMPTS = 2  # ilk deneme + öz-test hatasıyla bir düzeltme
MAX_REPAIRS = 6  # doğrulama döngüsünün bir turunda en fazla kaç birim için LLM'e sorulur
MAX_PATTERN_CHARS = 300  # LLM'in arama kalıbı (aşırı geri izlemeye karşı kısa tutulur)
MAX_PATTERN_MATCHES = 300
MAX_EXAMPLES = 4
CONTEXT_LINES = 3
SELF_TEST_FILES = 3

SYSTEM_PROMPT = """You write LibCST codemods that migrate Python code to a new version of a \
library. You only write code that transforms syntax trees: never read or write files, run \
commands or access the network. You know the library's migration guides; use that knowledge. \
Every codemod you write is run on an isolated copy of the project and verified with the \
project's tests and a type checker; a codemod that breaks anything is rolled back \
automatically. So attempt the migration whenever a reasonable rewrite exists."""

PROMPT_TEMPLATE = """Library: {package} {old} -> {new}
Change: {kind} `{symbol}`
Replacement: {replacement}
Description: {description}
Evidence: {evidence}
{rules}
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
- The rewritten user code must read like code a maintainer would write: no call-stack \
inspection (sys._getframe, inspect.currentframe, f_locals/f_globals), no chains of nested \
lambdas or reduce one-liners; every new line at most {max_line} characters. If information is \
missing at the target (e.g. the root model class), use what the surrounding code has (a `cls` \
parameter, the model in the query) or set can_fix=false.

"Replacement: not stated" only means the API diff did not detect one. Find the \
replacement yourself from the library's migration guide and from the code shown, for example:
- pydantic `DictStrAny` -> `Dict[str, Any]` (add the `typing` imports)
- pydantic `Field("header", const=True)` on `x: str` -> annotate `x: Literal["header"]` and drop \
`const=True` (the value is in the code)
- SQLAlchemy `joinedload("rel")` -> `joinedload(Model.rel)` when the model is visible in the code
- SQLAlchemy dotted string paths: in 1.x `joinedload("a.b")` applied the strategy ONLY to the \
last segment. In 2.0 chain attributes and use `defaultload` for every segment except the last: \
`defaultload(Root.a).joinedload(A.b)`; get the related class with \
`Root.a.property.mapper.class_`. Using the requested strategy for every segment raises \
"Loader strategies ... conflict".
- a name that moved to another module -> import it from the new module

Set can_fix=false (and leave code empty) ONLY if no rewrite of the target statements can keep \
the code working: the fix needs information that is not in the code shown, a choice between \
behaviors the code does not determine, or a redesign far beyond the target statements. "The \
API was removed" or "the behavior might differ slightly" is not a reason: the tests will tell.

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

CHALLENGE_TEMPLATE = """

You answered can_fix=false: {explanation}

Reconsider. Your codemod will be verified with the project's tests and rolled back if it breaks \
anything, so a reasonable attempt costs nothing. If any rewrite of the target statements could \
make the code work with {package} {new} (from the migration guide or from the code shown), \
write it now. Keep can_fix=false only if the fix truly needs information that is not in the \
code, and say exactly what is missing."""

# Doğrulama döngüsünden doğan birimlerin kuralları. Açıklama alanı 600 karakterde kesildiği
# için ayrı bir blok (önceden arama kalıbı talimatının sonu kesiliyordu).
VERIFY_RULES = """
This change was found by running the project's tests, not by the API diff:
- The target position is the FIRST TOKEN of the failing line, not a specific node: select \
nodes with self.on_target_line(original_node) or self.contains_target(original_node).
- Tests stop at the first failure, so the same problem probably exists elsewhere in the \
project: also return search_pattern, a Python regular expression that matches every source line \
needing this fix (for example Field\\(.*\\bconst=). Your codemod is then also applied to those \
lines, so it must leave lines that do not need the fix unchanged.
- NEVER change test files (tests/, test_*.py, conftest.py): changing what a test checks hides \
the problem instead of fixing it. Fix the project code the test exercises. If a marked line is \
in a test file it is shown only as context and your codemod is NOT applied there: return a \
search_pattern that matches the project source lines to fix (for example a model's field \
definitions) and write the codemod for those lines.
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "can_fix": {"type": "boolean"},
        "code": {"type": "string"},
        "explanation": {"type": "string"},
        "search_pattern": {"type": "string"},
    },
    "required": ["can_fix", "explanation"],
}

FENCE_RE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)\n[ \t]*```", re.DOTALL)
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
        examples=examples, feedback=feedback, max_line=MAX_NEW_LINE_CHARS,
        rules=VERIFY_RULES if change.source == "verify" else "",
    )


def clean_code(code: str) -> str:
    """LLM kodu markdown bloğu içinde gönderdiyse bloğu açar."""
    code = code.strip()
    match = FENCE_RE.search(code)  # kod bloğunun önünde/arkasında açıklama da olabilir
    return (match.group(1) if match else code).strip() + "\n"


def _save_failed(store: CodemodStore, unit: Unit, code: str, error: str) -> str:
    """Çalışmayan son LLM kodunu incelemek için önbelleğe yazar (kullanılmaz). Yol ya da ''."""
    if not code.strip():
        return ""
    folder = store.root / "basarisiz"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^0-9A-Za-z]+", "_", unit.change.symbol)[:80].strip("_") or "codemod"
        path = folder / f"{name}.py"
        path.write_text(f"# HATA: {' '.join(error.split())[:500]}\n\n{code}", encoding="utf-8")
        return str(path)
    except OSError:
        return ""


def editable_usages(unit: Unit) -> list[Usage]:
    """Codemod'un değiştirebileceği hedefler. Doğrulama döngüsünün birimleri test dosyalarına
    dokunamaz: testteki satır LLM'e sadece bağlam olarak gösterilir. Yoksa LLM bir testi,
    kontrol ettiği şeyi zayıflatarak geçirebiliyordu (30 Kasım: pytest.warns kaldırıldı,
    kütüphane çağrısı elle yazılmış sorguya çevrildi, modele varsayılan eklemek yerine testteki
    çağrılara None verildi). API değişikliği birimleri testlerdeki kütüphane kullanımını
    düzeltebilir (ör. testteki .dict() -> .model_dump()): bu testi zayıflatmaz."""
    if unit.change.source != "verify":
        return unit.usages
    return [u for u in unit.usages if not is_test_file(u.file)]


def load_current(store: CodemodStore, change: Change, unit: str) -> StoredCodemod | None:
    """Önbellekten okur; eski bir istemle verilmiş "elle düzeltilmeli" cevabını ve eski
    kurallarla yazılmış doğrulama codemod'larını yok sayar. API değişikliği için yazılmış
    çalışan codemod'lar ve elle düzenlenenler korunur."""
    stored = store.load(change, unit)
    if stored is None or stored.origin != "llm" or f"istem v{PROMPT_VERSION}" in stored.model:
        return stored
    if not stored.can_fix or change.source == "verify":
        # Eski istemin "elle düzeltilmeli" cevabı ya da eski kurallarla (testleri
        # değiştirebilen) yazılmış doğrulama codemod'u: yeni istemle tekrar sor
        return None
    return stored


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
    attempt: int = 1  # doğrulama döngüsünün kaçıncı denemesinde üretildi/değişti
    trigger: str = ""  # döngüde neden ele alındı ("doğrulama: 22 test ...")


@dataclass
class RepairRound:
    """Doğrulama döngüsünün bir onarım turu."""

    attempt: int
    actions: list[str] = field(default_factory=list)  # yapılanlar (rapor için)
    unresolved: list[str] = field(default_factory=list)  # ele alınamayan sorunlar
    changed: bool = False  # düzeltme değişti mi? (değişmediyse yeniden doğrulamak boşuna)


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


def unified_diff(before: str, after: str, file: str, newline: str = "\n") -> str:
    """Birleşik diff. newline: dosyanın satır sonu (yama için; bkz. core/newlines.py)."""
    return newlines.unified_diff(before, after, file, newline)


# --------------------------------------------------------------------------------------
# Üretici
# --------------------------------------------------------------------------------------


# Doğrulamanın izole kopyasının yolu (tsc mesajlarında geçer): birim adına / rapora girmesin
TEMP_COPY_RE = re.compile(r"/[^\s\"'()]*?cub-verify-[^/\s]+/[^/\s\"']+/")


def output_problem(before: str, after: str) -> str | None:
    """Codemod'un ürettiği koddaki okunabilirlik / kırılganlık sorunları (yeni satırlarda).
    Testleri geçse bile birleştirilemeyecek kodu reddeder; hata LLM'e geri verilir."""
    old = set(before.splitlines())
    new_lines = [line for line in after.splitlines() if line not in old]
    for line in new_lines:
        trick = next((t for t in FRAME_TRICKS if t in line), None)
        if trick:
            return (f"The rewritten code inspects the call stack ({trick.strip('(.')}): this is "
                    f"fragile and unreadable. Use names available at the target (a `cls` "
                    f"parameter, the model in the query) or set can_fix=false.")
        if len(line) > MAX_NEW_LINE_CHARS:
            return (f"A rewritten line is {len(line)} characters long (limit "
                    f"{MAX_NEW_LINE_CHARS}): write readable code, not nested lambdas or reduce "
                    f"one-liners.")
    return None


class RepairLoop:
    """Doğrulama döngüsü (snapshot / restore / repair): Python ve Node üreticileri paylaşır.

    Alt sınıfın sağlaması gerekenler: self._project, self._store, self._lazy, self._refresh,
    self._ready, self._units, self.results, self.sources, _apply(), _ask_llm(..., verification)
    ve dile özgü kancalar (aşağıda Python varsayılanlarıyla)."""

    UNIT_CLASS = Unit

    def collect_problems(self, verification) -> list[Problem]:
        """Doğrulama sonucundaki hatalar (dile özgü: traceback / yığın izi / tip denetleyici)."""
        return collect_problems(verification)

    def _is_test_file(self, path: str) -> bool:
        return is_test_file(path)

    def _source_files(self) -> list[Path]:
        return project_files(self._project)

    def _load_current(self, store: CodemodStore, change: Change) -> StoredCodemod | None:
        return load_current(store, change, "llm")


    def _finish(self, fixes: list[Fix]) -> list[Fix]:
        for _, result in self._units:
            if result.status == "ready" and result.errors and not result.applied:
                result.status = "failed"
                result.error = result.errors[0]
        return fixes

    # --- doğrulama döngüsü ----------------------------------------------------------------

    def snapshot(self):
        """Şu anki düzeltmenin kaydı (döngü en iyi denemeye dönebilsin diye)."""
        return [(unit, stored, result, result.status, result.origin, result.explanation,
                 result.codemod_path, result.error) for unit, stored, result in self._ready], \
            [(unit, result, result.status, result.error) for unit, result in self._units]

    def restore(self, snapshot) -> list[Fix]:
        ready, units = snapshot
        self._ready = []
        for unit, stored, result, status, origin, explanation, path, error in ready:
            result.status, result.origin, result.explanation = status, origin, explanation
            result.codemod_path, result.error = path, error
            self._ready.append((unit, stored, result))
        self._units = []
        for unit, result, status, error in units:
            if all(result is not r for _, _, r in self._ready):
                result.status, result.error = status, error
            self._units.append((unit, result))
        self.results = [result for _, result in self._units]
        return self._finish(self._apply(self._project, self._ready))

    def repair(self, problems: list[Problem], *, attempt: int, package: str, old_version: str,
               new_version: str, progress=None) -> tuple[RepairRound, list[Fix]]:
        """Doğrulama hatalarına göre codemod'ları onarır ve düzeltmeyi yeniden üretir.

        Proje dosyalarına yine YAZILMAZ; sonuç yeni bir diff'tir (self.sources, patch()).
        """
        log = progress or (lambda message: None)
        project, store = self._project, self._store
        round_ = RepairRound(attempt)
        current_lines = {}
        for problem in problems:
            if problem.file and problem.file in self.sources:
                lines = self.sources[problem.file][1].splitlines()
                if problem.line and 0 < problem.line <= len(lines):
                    current_lines[(problem.file, problem.line)] = lines[problem.line - 1]

        # 1. Her sorunun sorumlusu
        to_repair: dict[int, tuple[Unit, UnitResult, list[Problem]]] = {}
        to_drop: dict[int, tuple[Unit, UnitResult, list[Problem]]] = {}
        new_units: dict[str, list[tuple[Problem, Location]]] = defaultdict(list)
        for problem in problems:
            location = None
            if problem.file and problem.line:
                location = original_location(problem.file, problem.line, self.sources,
                                             lambda f: (project / f).is_file())
            if location is None:
                round_.unresolved.append(f"{problem.describe()} (projede konumu bulunamadı)")
                continue
            lines = range(location.changed[0], location.changed[1] + 1) if location.changed \
                else range(location.line, location.line + 1)
            owners = [(u, r) for u, r in self._units
                      if any(x.file == location.file and x.line in lines for x in u.usages)]
            if location.changed:
                if not owners:
                    round_.unresolved.append(f"{problem.describe()} (değişen satırın sahibi "
                                             "bulunamadı)")
                for unit, result in owners:
                    target = to_drop if result.origin in ("template", "user") else to_repair
                    target.setdefault(id(unit), (unit, result, []))[2].append(problem)
            elif owners:
                for unit, result in owners:
                    if result.status == "ready" and result.origin in ("template", "user"):
                        # Şablon bu satırı düzeltemedi: hata yeni bir birime
                        new_units[problem.error].append((problem, location))
                        break
                    to_repair.setdefault(id(unit), (unit, result, []))[2].append(problem)
            else:
                new_units[problem.error].append((problem, location))

        # 2. Bozan şablonları / elle düzenlenmiş codemod'ları çıkar
        for unit, result, unit_problems in to_drop.values():
            if not any(p.regression for p in unit_problems):
                # Şablonun (veya elle düzenlenmiş codemod'un) değiştirdiği satır hâlâ kırık ama
                # bozan o değil (zaten kırıktı): codemod kalsın, hata yeni bir birime
                for problem in unit_problems:
                    loc = original_location(problem.file, problem.line, self.sources,
                                            lambda f: (project / f).is_file())
                    new_units[problem.error].append((problem, loc))
                continue
            self._ready = [item for item in self._ready if item[0] is not unit]
            result.status, result.attempt = "failed", attempt
            result.trigger = unit_problems[0].describe()
            broke = [p for p in unit_problems if p.regression]
            what = ("yeni tip hatası getirdi" if all(p.kind == "type" for p in broke)
                    else "testleri bozdu")
            result.error = (f"Doğrulamada {what}; bu düzeltmeden çıkarıldı"
                            if result.origin == "template" else
                            "Elle düzenlenmiş codemod doğrulamada başarısız; çıkarıldı")
            round_.actions.append(f"çıkarıldı: {unit.change.symbol} ({result.origin}) - "
                                  f"{unit_problems[0].describe()}")
            round_.changed = True

        # 3. LLM ile onar / yeni birim üret. İstemci sadece gerçekten soru sorulacaksa
        # oluşturulur: önbellekte cevabı olan hatalar için API anahtarı gerekmez.
        for unit, result, unit_problems in list(to_repair.values())[:MAX_REPAIRS]:
            client = self._lazy.get()
            if client is None:
                round_.unresolved.append(f"{unit.change.symbol}: {unit_problems[0].describe()}"
                                         f" ({self._lazy.error})")
                continue
            log(f"  Onarım: {unit.change.symbol} - {unit_problems[0].error[:80]}")
            previous = next((s for u, s, _ in self._ready if u is unit), None)
            feedback = problem_feedback(unit_problems, package, new_version, current_lines)
            if previous is not None and previous.code:
                feedback += f"\n\nYour previous codemod (it was applied):\n{previous.code}"
            stored, error = self._ask_llm(unit, project, client, store, feedback)
            self._update(unit, result, stored, error, attempt, unit_problems, round_,
                         "onarıldı")
        budget = MAX_REPAIRS - min(len(to_repair), MAX_REPAIRS)
        for index, (error, items) in enumerate(new_units.items()):
            if index >= budget:
                round_.unresolved.append(f"{items[0][0].describe()} (bu turun LLM sınırı)")
                continue
            problems_here = [p for p, _ in items]
            created = self._new_unit(items, package, old_version, new_version, attempt)
            if created is None:
                round_.unresolved.append(f"{items[0][0].describe()} (hedef satır yok)")
                continue
            unit, result = created
            stored = None if self._refresh else self._load_current(store, unit.change)
            result.cached = stored is not None
            err = ""
            if stored is None:
                client = self._lazy.get()
                if client is None:
                    self._units.remove((unit, result))
                    self.results.remove(result)
                    round_.unresolved.append(f"{items[0][0].describe()} ({self._lazy.error})")
                    continue
                log(f"  Yeni codemod: {error[:80]}")
                feedback = problem_feedback(problems_here, package, new_version, current_lines)
                stored, err = self._ask_llm(unit, project, client, store, feedback)
            elif stored.can_fix and stored.pattern:
                self._expand(unit, result, stored.pattern)
            if stored is not None and stored.can_fix and stored.pattern:
                result.usages = len(unit.usages)
                log(f"    Arama kalıbı {stored.pattern!r}: {len(unit.usages)} hedef satır")
            self._update(unit, result, stored, err, attempt, problems_here, round_, "yeni")

        fixes = self._finish(self._apply(project, self._ready))
        return round_, fixes

    def _new_unit(self, items, package: str, old_version: str, new_version: str, attempt: int):
        """Etki analizinin kaçırdığı bir hata için yeni birim: hedef, hatanın olduğu satır."""
        problem = items[0][0]
        error = TEMP_COPY_RE.sub("", problem.error)  # import("/tmp/cub-verify-x/proje/src/a")
        change = Change(
            package=package, old_version=old_version, new_version=new_version,
            kind=ChangeKind.SIGNATURE, symbol=f"{package} (doğrulama): {error[:150]}",
            new_symbol=None,
            description=(f"After upgrading to {package} {new_version}, the project's tests fail "
                         f"at the marked line(s) with: {problem.error}"),
            evidence="the project's test run (see the verification results below)",
            source="verify", confidence=0.5)
        usages = []
        seen = set()
        for prob, location in items:
            if location is None:
                continue
            # Satır bir codemod'un değiştirdiği bölgedeyse bölgenin ilk satırı
            line = location.line or location.changed[0]
            if (location.file, line) in seen:
                continue
            seen.add((location.file, line))
            text = _read_lines(self._project, location.file)[line - 1]
            usages.append(Usage(location.file, line, first_token_column(text), text.strip(),
                                change, certain=True, via="verify", statement_line=line))
        if not usages:
            return None
        unit = self.UNIT_CLASS(change, "llm", usages)
        result = UnitResult(change, "llm", "failed", usages=len(usages), attempt=attempt,
                            trigger=problem.describe())
        self._units.append((unit, result))
        self.results.append(result)
        return unit, result

    def _expand(self, unit: Unit, result: UnitResult | None, pattern: str) -> int:
        """LLM'in arama kalıbıyla projedeki aynı sorunlu satırları da hedefe ekler."""
        if len(pattern) > MAX_PATTERN_CHARS:
            return 0
        try:
            regex = re.compile(pattern)
        except re.error:
            return 0
        known = {(u.file, u.line) for u in unit.usages}
        added = 0
        for path in self._source_files():
            relative = path.relative_to(self._project).as_posix()
            if unit.change.source == "verify" and self._is_test_file(relative):
                continue  # doğrulama düzeltmeleri testleri değiştiremez
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for number, text in enumerate(lines, start=1):
                if len(text) > 1000 or (relative, number) in known or not regex.search(text):
                    continue
                unit.usages.append(Usage(relative, number, first_token_column(text),
                                         text.strip(), unit.change, certain=True,
                                         via="verify", statement_line=number))
                known.add((relative, number))
                added += 1
                if added >= MAX_PATTERN_MATCHES:
                    break
            if added >= MAX_PATTERN_MATCHES:
                break
        if result is not None:
            result.usages = len(unit.usages)
        return added

    def _update(self, unit, result, stored, error, attempt, problems, round_, verb) -> None:
        result.attempt, result.trigger = attempt, problems[0].describe()
        regression = any(p.regression for p in problems)
        self._ready = [item for item in self._ready if item[0] is not unit] \
            if (stored is not None or regression) else self._ready
        if stored is None:
            result.status, result.error = "failed", error
            round_.unresolved.append(f"{unit.change.symbol}: {error[:160]}")
            if regression:
                round_.actions.append(f"çıkarıldı: {unit.change.symbol} (testleri bozuyordu, "
                                      "onarılamadı)")
                round_.changed = True
            return
        result.origin, result.explanation = stored.origin, stored.explanation
        result.codemod_path = stored.path
        if not stored.can_fix:
            result.status, result.error = "manual", ""
            round_.unresolved.append(f"{unit.change.symbol}: LLM elle düzeltilmeli dedi - "
                                     f"{stored.explanation[:140]}")
            if regression:
                round_.changed = True
            return
        result.status, result.error = "ready", ""
        self._ready.append((unit, stored, result))
        round_.actions.append(f"{verb}: {unit.change.symbol} - {stored.explanation[:120]}")
        round_.changed = True



class PythonCodemodGenerator(RepairLoop, CodemodGenerator):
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
        usages = editable_usages(unit)
        if not usages:
            return ("Hedef satırların hepsi test dosyalarında ve doğrulama düzeltmeleri testleri "
                    "değiştiremez. Testin çağırdığı proje kodunu düzelt: search_pattern ile o "
                    "kod satırlarını hedefle.")
        files = sorted({u.file for u in usages})[:SELF_TEST_FILES]
        for file in files:
            source = (project / file).read_text(encoding="utf-8", errors="replace")
            targets = [(u.line, u.column) for u in usages if u.file == file]
            result = self._runner(code, source, targets)
            if not result.ok:
                return f"{file}: {result.error}"
            if result.changed and (problem := output_problem(source, result.source)):
                return f"{file}: {problem}"
            changed |= result.changed
        return None if changed else "Kod hedef kullanımlarda hiçbir değişiklik yapmadı."

    def _ask_llm(self, unit: Unit, project: Path, client: LLMClient, store: CodemodStore,
                 verification: str = "") -> tuple[StoredCodemod | None, str]:
        """verification: doğrulama döngüsünden gelen hata (istemin sonuna eklenir ve öz-test
        hatalarıyla birlikte her denemede kalır)."""
        examples = build_examples(project, unit.usages)
        feedback, error, challenged, tries, code = "", "", False, 0, ""
        while tries < MAX_ATTEMPTS:  # reddin sorgulanması deneme hakkından sayılmaz
            try:
                prompt = build_prompt(unit.change, examples, verification + feedback)
                answer = client.extract(SYSTEM_PROMPT, prompt,
                                        SCHEMA, tool="write_codemod",
                                        description="Return the LibCST codemod for this change.")
            except LLMError as e:
                return None, str(e)
            explanation = " ".join(str(answer.get("explanation", "")).split())
            model = f"{client.provider}/{client.model} istem v{PROMPT_VERSION}"
            if not answer.get("can_fix"):
                if not challenged:
                    # Model kolayca "elle düzeltilmeli" diyordu: bir kez gerekçesini sorgula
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
            # Doğrulamadan doğan birimde arama kalıbı: diğer sorunlu satırlar da hedef olur.
            # Öz-test bu hedeflerle yapılır (hatanın görüldüğü satır bir sınıf başlığı olabilir;
            # düzeltilecek satırlar kalıbın bulduklarıdır). Başarısız olursa geri alınır.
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
        saved = _save_failed(store, unit, code, error)
        return None, (f"LLM'in codemod'u {MAX_ATTEMPTS} denemede de çalışmadı: {error}"
                      + (f" (son kod: {saved})" if saved else ""))

    def _codemod_for(self, unit: Unit, project: Path, store: CodemodStore, llm: _LazyLLM,
                     refresh: bool) -> tuple[StoredCodemod | None, UnitResult]:
        result = UnitResult(unit.change, unit.method, "failed", usages=len(unit.usages))
        stored = None if refresh else load_current(store, unit.change, unit.method)
        if stored is not None and unit.template is not None and \
                stored.origin == "template" and unit.template.code.strip() not in stored.code:
            stored = None  # botun şablonu değişti (yeni sürüm); elle düzenlenmişse dokunulmaz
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
        """Birimleri ORİJİNAL dosyalara sırayla uygular (döngüde her denemede baştan)."""
        self.sources = {}
        for _, _, result in units:
            result.applied, result.conflicts, result.errors = 0, 0, []
        fixes: list[Fix] = []
        by_file: dict[str, list[tuple[Unit, StoredCodemod, UnitResult]]] = defaultdict(list)
        for item in units:
            for file in sorted({u.file for u in editable_usages(item[0])}):
                by_file[file].append(item)

        for file, items in sorted(by_file.items()):
            original = (project / file).read_text(encoding="utf-8", errors="replace")
            lines = original.splitlines()
            # Bütün hedefler orijinal koordinatlarla; her adımdan sonra yeniden eşlenir
            pending: dict[int, tuple | None] = {
                id(u): (u.line, u.column, token_at(lines, u.line, u.column))
                for unit, _, _ in items for u in editable_usages(unit) if u.file == file
            }
            current = original
            for unit, stored, result in items:
                mine = [u for u in editable_usages(unit) if u.file == file]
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

    def patch(self) -> str:
        """Bütün dosyaların birleşik diff'i ('git apply' ile uygulanabilir)."""
        return "".join(unified_diff(before, after, file)
                       for file, (before, after) in sorted(self.sources.items()))
