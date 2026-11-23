"""Codemod'u ayrı, izole ve kısıtlı bir Python sürecinde çalıştırır.

Neden ayrı süreç? Codemod kodu LLM'den geliyor. codemod_safety.py kodu çalıştırmadan önce
denetliyor (1. katman); burası 2. katman:

  - python -I -B: izole mod (ortam değişkenleri ve kullanıcı site-packages okunmaz),
    .pyc yazılmaz
  - boş ortam değişkenleri, geçici ve boş bir çalışma klasörü, zaman aşımı
  - POSIX'te işletim sistemi sınırları: yeni süreç oluşturamaz (RLIMIT_NPROC=0), dosyaya
    yazamaz (RLIMIT_FSIZE=0), CPU süresi ve bellek sınırlı
  - kod kısıtlı builtin'lerle çalışır: open/eval/exec/__import__ yok; import sadece izin
    listesindeki modüllerden
  - girdi ve çıktı sadece stdin/stdout üzerinden JSON: süreç proje dosyalarını görmez,
    kaynak kodu metin olarak alır ve metin olarak döner

Codemod'un yaptığı değişiklik ayrıca KAPSAM denetiminden geçer: sadece hedef kullanımları
içeren deyimler ve dosyanın başındaki import bölümü değişebilir. Dışına taşan değişiklik reddedilir.

Bu dosya iki tarafta da kullanılır:
  - ana süreç: run_codemod() alt süreci başlatır ve sonucu okur
  - alt süreç: python -m code_update_bot.ecosystems.python.codemod_runner (main())
"""

from __future__ import annotations

import ast
import builtins
import difflib
import importlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from types import ModuleType

import libcst as cst
import libcst.helpers
import libcst.matchers
from libcst.codemod import CodemodContext
from libcst.codemod.visitors import AddImportsVisitor, RemoveImportsVisitor
from libcst.metadata import MetadataWrapper, PositionProvider

from .codemod_safety import ALLOWED_MODULES, check_code

RUN_TIMEOUT = 60  # saniye (ana süreç tarafı)
CPU_SECONDS = 30
MEMORY_BYTES = 4 * 1024**3

Target = tuple[int, int]  # (satır, sütun), ikisi de 1'den başlar


# --------------------------------------------------------------------------------------
# Codemod'ların taban sınıfı (LLM'in yazdığı kod bundan türer)
# --------------------------------------------------------------------------------------


class TargetedTransformer(cst.CSTTransformer):
    """Sadece verilen hedef konumlarda değişiklik yapan dönüştürücü.

    Codemod yazarı için:
        self.is_target(node)        düğüm (veya adı / özniteliği / çağrılan fonksiyonu) tam
                                    olarak bir hedef konumda mı başlıyor?
        self.contains_target(node)  düğümün içinde bir hedef var mı?
        self.on_target_line(node)   düğüm bir hedef satırında mı başlıyor?
        self.add_import(module, name=None, asname=None)     gerekli import'u ekle
        self.remove_import(module, name=None, asname=None)  kullanılmıyorsa kaldır
    Konum bilgisi sadece ORİJİNAL düğümler için vardır: leave_X metodlarında original_node
    kullanılmalı, updated_node değil.
    """

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, targets: list[Target]):
        super().__init__()
        self.targets = frozenset((int(line), int(col)) for line, col in targets)
        self.target_lines = frozenset(line for line, _ in self.targets)
        self.required_imports: list[tuple[str, str | None, str | None]] = []
        self.unused_imports: list[tuple[str, str | None, str | None]] = []

    def _start(self, node: cst.CSTNode) -> Target | None:
        try:
            start = self.get_metadata(PositionProvider, node).start
        except KeyError:
            return None  # yeni oluşturulmuş düğüm: konumu yok
        return start.line, start.column + 1

    def is_target(self, node: cst.CSTNode) -> bool:
        candidates = [node]
        for name in ("attr", "name", "func", "value"):
            child = getattr(node, name, None)
            if isinstance(child, cst.CSTNode):
                candidates.append(child)
                if isinstance(child, cst.Attribute):
                    candidates.append(child.attr)
        return any(self._start(c) in self.targets for c in candidates)

    def contains_target(self, node: cst.CSTNode) -> bool:
        try:
            code_range = self.get_metadata(PositionProvider, node)
        except KeyError:
            return False
        start = (code_range.start.line, code_range.start.column + 1)
        end = (code_range.end.line, code_range.end.column + 1)
        return any(start <= target <= end for target in self.targets)

    def on_target_line(self, node: cst.CSTNode) -> bool:
        start = self._start(node)
        return start is not None and start[0] in self.target_lines

    def add_import(self, module: str, name: str | None = None, asname: str | None = None) -> None:
        self.required_imports.append((module, name, asname))

    def remove_import(self, module: str, name: str | None = None,
                      asname: str | None = None) -> None:
        self.unused_imports.append((module, name, asname))


# --------------------------------------------------------------------------------------
# Kapsam denetimi: değişiklik sadece hedeflerin deyimlerinde ve import bölümünde mi?
# --------------------------------------------------------------------------------------

# Kapsam birimleri. Decorator deyim değildir ama LibCST'de FunctionDef/ClassDef'in konumu
# 'def'/'class' satırından başlar: @pytest.mark.parametrize(...) içindeki bir hedef için
# izinli bölge decorator'ün kendisidir.
STATEMENTS = (cst.SimpleStatementLine, cst.FunctionDef, cst.ClassDef, cst.If, cst.For,
              cst.While, cst.With, cst.Try, cst.Decorator)


@dataclass
class Scope:
    allowed: set[int] = field(default_factory=set)  # değişebilecek satırlar
    imports: set[int] = field(default_factory=set)  # en üst seviyedeki import satırları
    header_end: int = 0  # bu satıra kadar yeni import eklenebilir


class _ScopeCollector(cst.CSTVisitor):
    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, targets: frozenset[Target], scope: Scope):
        super().__init__()
        self.targets = targets
        self.scope = scope
        self.depth = 0
        self.in_header = True  # dosyanın başındaki docstring + import bölümündeyiz

    def _range(self, node: cst.CSTNode) -> tuple[int, int, Target, Target]:
        r = self.get_metadata(PositionProvider, node)
        return (r.start.line, r.end.line, (r.start.line, r.start.column + 1),
                (r.end.line, r.end.column + 1))

    def on_visit(self, node: cst.CSTNode) -> bool:
        if isinstance(node, STATEMENTS):
            first, last, start, end = self._range(node)
            inside = [t for t in self.targets if start <= t <= end]
            if inside and not self._has_inner_statement(node, inside):
                self.scope.allowed |= set(range(first, last + 1))
            if self.depth == 0:
                simple = isinstance(node, cst.SimpleStatementLine)
                is_import = simple and all(
                    isinstance(s, (cst.Import, cst.ImportFrom)) for s in node.body)
                is_docstring = simple and len(node.body) == 1 and isinstance(
                    node.body[0], cst.Expr) and isinstance(node.body[0].value, cst.SimpleString)
                if is_import:
                    self.scope.imports |= set(range(first, last + 1))
                if self.in_header and (is_import or is_docstring):
                    self.scope.header_end = last
                else:
                    self.in_header = False
            self.depth += 1
        return True

    def on_leave(self, original_node: cst.CSTNode) -> None:
        if isinstance(original_node, STATEMENTS):
            self.depth -= 1

    def _has_inner_statement(self, node: cst.CSTNode, inside: list[Target]) -> bool:
        """Hedefi içeren daha içte bir deyim var mı? (en içteki deyim izinli bölgedir)"""
        found = False

        class Inner(cst.CSTVisitor):
            def on_visit(inner, child: cst.CSTNode) -> bool:
                nonlocal found
                if child is not node and isinstance(child, STATEMENTS):
                    _, _, start, end = self._range(child)
                    if any(start <= t <= end for t in inside):
                        found = True
                return not found

        node.visit(Inner())
        return found


def scope_of(wrapper: MetadataWrapper, targets: frozenset[Target]) -> Scope:
    scope = Scope()
    wrapper.visit(_ScopeCollector(targets, scope))
    return scope


def outside_changes(old: str, new: str, scope: Scope) -> list[int]:
    """İzin verilen bölgenin dışında değişen (eski dosyadaki) satır numaraları."""
    old_lines, new_lines = old.splitlines(), new.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    bad: list[int] = []
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            # i1. satırdan sonra ekleme: import bölümünde veya izinli bir satırın yanında olmalı
            if not (i1 <= scope.header_end or i1 in scope.allowed or i1 + 1 in scope.allowed):
                bad.append(i1 + 1)
            continue
        bad += [n for n in range(i1 + 1, i2 + 1)
                if n not in scope.allowed and n not in scope.imports]
    return bad


# --------------------------------------------------------------------------------------
# Alt süreç: kısıtlı ortamda çalıştırma
# --------------------------------------------------------------------------------------

# print yok: alt sürecin stdout'u ana sürece giden JSON cevabı
SAFE_BUILTINS = (
    "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float", "frozenset", "int",
    "isinstance", "issubclass", "len", "list", "map", "max", "min", "next", "object", "range",
    "repr", "reversed", "set", "slice", "sorted", "str", "sum", "super", "tuple", "zip",
    "classmethod", "staticmethod", "property", "hasattr", "callable", "iter", "divmod",
    "round", "Exception", "ValueError", "TypeError", "KeyError", "IndexError",
    "NotImplementedError", "RuntimeError", "AttributeError", "StopIteration", "AssertionError",
    "True", "False", "None",
)


def _restricted_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name not in ALLOWED_MODULES:
        raise ImportError(f"'{name}' import edilemez (izin listesinde değil)")
    module = importlib.import_module(name)
    for item in fromlist or ():
        value = getattr(module, item, None)
        if isinstance(value, ModuleType) and f"{name}.{item}" not in ALLOWED_MODULES:
            raise ImportError(f"'{name}.{item}' import edilemez")
    return module if fromlist else importlib.import_module(name.split(".")[0])


def _limit_resources() -> None:
    """POSIX'te işletim sistemi sınırları; desteklenmeyen sistemde sessizce atlanır."""
    try:
        import resource  # Windows'ta yok
        import signal
    except ImportError:
        return
    if hasattr(signal, "SIGXFSZ"):
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # dosya yazma girişimi hata versin
    limits = [("RLIMIT_CPU", CPU_SECONDS), ("RLIMIT_AS", MEMORY_BYTES),
              ("RLIMIT_FSIZE", 0), ("RLIMIT_NPROC", 0)]
    for name, value in limits:
        if hasattr(resource, name):
            try:
                resource.setrlimit(getattr(resource, name), (value, value))
            except (ValueError, OSError):
                pass  # (macOS'ta RLIMIT_AS gibi) desteklenmeyen sınır


def load_codemod_class(code: str) -> type[TargetedTransformer]:
    check_code(code)  # alt süreçte de: ana süreç atlanmış olsa bile
    safe = {name: getattr(builtins, name) for name in SAFE_BUILTINS if hasattr(builtins, name)}
    safe["__build_class__"] = builtins.__build_class__
    safe["__import__"] = _restricted_import
    namespace = {"__builtins__": safe, "__name__": "codemod", "cst": cst,
                 "TargetedTransformer": TargetedTransformer}
    # exec bilerek kullanılıyor: kod check_code ile denetlendi, builtin'ler kısıtlı,
    # süreç izole ve sınırlı (bkz. modül açıklaması)
    exec(compile(code, "<codemod>", "exec"), namespace)  # noqa: S102
    codemod = namespace.get("Codemod")
    if not (isinstance(codemod, type) and issubclass(codemod, TargetedTransformer)):
        raise TypeError("'Codemod' sınıfı TargetedTransformer'dan türemeli")
    return codemod


def apply_codemod(code: str, source: str, targets: list[Target]) -> dict:
    """Codemod'u kaynağa uygular; sonucu ve kapsam denetimini döner (alt süreçte çalışır)."""
    codemod = load_codemod_class(code)
    wrapper = MetadataWrapper(cst.parse_module(source))
    transformer = codemod([tuple(t) for t in targets])
    new_module = wrapper.visit(transformer)
    if transformer.required_imports or transformer.unused_imports:
        context = CodemodContext()
        for module, name, asname in transformer.required_imports:
            AddImportsVisitor.add_needed_import(context, module, name, asname)
        new_module = AddImportsVisitor(context).transform_module(new_module)
        for module, name, asname in transformer.unused_imports:
            RemoveImportsVisitor.remove_unused_import(context, module, name, asname)
        new_module = RemoveImportsVisitor(context).transform_module(new_module)
    new_source = new_module.code
    ast.parse(new_source)  # sonuç geçerli Python olmalı
    scope = scope_of(wrapper, transformer.targets)
    return {"ok": True, "source": new_source, "changed": new_source != source,
            "outside": outside_changes(source, new_source, scope)}


def main() -> None:
    request = json.loads(sys.stdin.read())
    _limit_resources()
    try:
        result = apply_codemod(request["code"], request["source"], request["targets"])
    except Exception as e:  # noqa: BLE001 (her hata ana sürece metin olarak dönmeli)
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"[:2000]}
    sys.stdout.write(json.dumps(result))


# --------------------------------------------------------------------------------------
# Ana süreç tarafı
# --------------------------------------------------------------------------------------


@dataclass
class RunResult:
    ok: bool
    source: str = ""
    changed: bool = False
    error: str = ""


def run_codemod(code: str, source: str, targets: list[Target],
                timeout: float = RUN_TIMEOUT) -> RunResult:
    """Codemod'u ayrı süreçte kaynağa uygular. Kapsam dışına taşan değişiklik hata sayılır."""
    check_code(code)  # 1. katman: çalıştırmadan önce
    request = json.dumps({"code": code, "source": source, "targets": targets})
    env = {"PATH": os.defpath, "PYTHONHASHSEED": "0", "LANG": "C.UTF-8"}
    with tempfile.TemporaryDirectory(prefix="cub-codemod-") as tmp:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-m", __name__], input=request, text=True,
                capture_output=True, timeout=timeout, cwd=tmp, env=env, check=False,
            )
        except subprocess.TimeoutExpired:
            return RunResult(False, error=f"Codemod {timeout:.0f} sn içinde bitmedi")
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError:
        if proc.returncode < 0:  # sinyalle durduruldu: CPU/bellek sınırı
            return RunResult(False, error=f"Codemod süreci durduruldu (sinyal {-proc.returncode}; "
                                          f"büyük olasılıkla CPU veya bellek sınırı aşıldı)")
        detail = (proc.stderr or proc.stdout).strip()[-800:]
        return RunResult(False, error=f"Codemod süreci beklenmedik şekilde bitti: {detail}")
    if not result.get("ok"):
        return RunResult(False, error=result.get("error", "bilinmeyen hata"))
    if result["outside"]:
        lines = ", ".join(map(str, result["outside"][:10]))
        return RunResult(False, error=f"Codemod hedef dışındaki satırları değiştirdi: {lines}")
    return RunResult(True, result["source"], result["changed"])


if __name__ == "__main__":
    main()
