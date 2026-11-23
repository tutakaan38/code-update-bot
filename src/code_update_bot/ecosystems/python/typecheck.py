"""Belirsiz kullanımları pyright ile doğrular.

LibCST tek başına x.dict() ifadesindeki x'in ne olduğunu her zaman bilemez (fonksiyon
dönüş değeri, sınıf özniteliği, döngü değişkeni...). Bu kullanımlar "olası" işaretlenir.
Burada pyright'a bu alıcıların tipini soruyoruz:

  1. Projenin .py dosyalarını geçici bir klasöre kopyala (asıl projeye dokunulmaz).
  2. Olası kullanımlardaki alıcıyı reveal_type(...) ile sar:
         veri = x.dict()   ->   veri = reveal_type(x).dict()
     reveal_type değeri aynen döndürür; sadece pyright'a "bunun tipini söyle" der.
  3. pyright --outputjson çalıştır; her reveal_type için 'Type of "x" is "User"' mesajı gelir.
  4. Tipe göre karar ver:
       User (BaseModel'den türüyor)  -> kesin kullanım
       dict[str, int], str, ...       -> pydantic ile ilgisi yok, kullanım listeden çıkar
       Unknown / Any                  -> pyright da bilemedi, "olası" olarak kalır

pyright'ın kütüphanenin tiplerini görebilmesi için projenin sanal ortamındaki Python
(--python) verilmelidir; verilmezse çoğu tip Unknown çıkar ve kullanımlar olası kalır.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

from ...models import Usage
from .impact import AnalysisContext, project_files

PYRIGHT_TIMEOUT = 900
REVEAL_RE = re.compile(r'^Type of "(?:.*)" is "(?P<type>.*)"$', re.DOTALL)
UNKNOWN = {"Unknown", "Any"}
CONFIG_FILES = ("pyproject.toml", "pyrightconfig.json")


def find_pyright() -> str | None:
    """Önce botun kendi ortamındaki pyright, sonra PATH."""
    local = Path(sys.executable).with_name("pyright")
    return str(local) if local.exists() else shutil.which("pyright")


# --------------------------------------------------------------------------------------
# reveal_type ile sarma
# --------------------------------------------------------------------------------------


class RevealWrapper(cst.CSTTransformer):
    """Verilen konumlardaki x.attr ifadelerinin alıcısını reveal_type(x) ile sarar."""

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, targets: set[tuple[int, int, str]]):
        super().__init__()
        self.targets = targets  # (satır, sütun, öznitelik adı)
        self.wrapped: list[tuple[int, int, str]] = []

    def leave_Attribute(self, original_node: cst.Attribute,
                        updated_node: cst.Attribute) -> cst.Attribute:
        start = self.get_metadata(PositionProvider, original_node.attr).start  # bkz. impact._add
        key = (start.line, start.column + 1, original_node.attr.value)
        if key not in self.targets:
            return updated_node
        self.wrapped.append(key)
        call = cst.Call(func=cst.Name("reveal_type"), args=[cst.Arg(updated_node.value)])
        return updated_node.with_changes(value=call)


def _target(usage: Usage) -> tuple[int, int, str]:
    return usage.line, usage.column, usage.change.symbol.rpartition(".")[2]


def prepare_copy(project: Path, usages: list[Usage], workdir: Path) -> dict[str, list]:
    """Projeyi kopyalar, belirsiz kullanımları sarar. Döner: dosya -> sarılan konumlar."""
    for path in project_files(project):
        destination = workdir / path.relative_to(project)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    for name in CONFIG_FILES:
        if (project / name).is_file():
            shutil.copyfile(project / name, workdir / name)

    by_file: dict[str, set] = defaultdict(set)
    for usage in usages:
        if not usage.certain:
            by_file[usage.file].add(_target(usage))
    wrapped: dict[str, list] = {}
    for relative, targets in by_file.items():
        path = workdir / relative
        module = cst.parse_module(path.read_text(encoding="utf-8", errors="replace"))
        transformer = RevealWrapper(targets)
        new_module = MetadataWrapper(module).visit(transformer)
        path.write_text(new_module.code, encoding="utf-8")
        wrapped[relative] = sorted(transformer.wrapped)
    return wrapped


# --------------------------------------------------------------------------------------
# pyright çıktısı
# --------------------------------------------------------------------------------------


def run_pyright(pyright: str, workdir: Path, files: list[str], python: Path | None) -> dict:
    cmd = [pyright, "--outputjson"]
    if python is not None:
        cmd += ["--pythonpath", str(python)]
    result = subprocess.run([*cmd, *files], cwd=workdir, capture_output=True, text=True,
                            timeout=PYRIGHT_TIMEOUT, check=False)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as e:
        detail = (result.stderr or result.stdout).strip()[-300:]
        raise RuntimeError(f"pyright çıktısı okunamadı: {detail}") from e


def revealed_types(report: dict, workdir: Path,
                   wrapped: dict[str, list]) -> dict[tuple[str, int, int, str], str]:
    """pyright mesajlarını sarılan konumlarla eşleştirir.

    Sarma satırdaki sütunları kaydırdığı için eşleştirme satır içindeki SIRAYA göre yapılır:
    satırdaki 1. reveal_type mesajı satırdaki 1. sarılan konuma aittir.
    """
    messages: dict[tuple[str, int], list[tuple[int, str]]] = defaultdict(list)
    for diagnostic in report.get("generalDiagnostics", []):
        if diagnostic.get("severity") != "information":
            continue
        match = REVEAL_RE.match(diagnostic.get("message", ""))
        if not match:
            continue
        try:
            relative = Path(diagnostic["file"]).resolve().relative_to(workdir.resolve())
        except ValueError:
            continue
        start = diagnostic["range"]["start"]
        messages[(relative.as_posix(), start["line"] + 1)].append(
            (start["character"], match["type"]))

    result = {}
    for relative, targets in wrapped.items():
        lines: dict[int, list] = defaultdict(list)
        for target in targets:
            lines[target[0]].append(target)
        for line, line_targets in lines.items():
            found = sorted(messages.get((relative, line), []))
            for target, (_, type_text) in zip(sorted(line_targets), found, strict=False):
                result[(relative, *target)] = type_text
    return result


# --------------------------------------------------------------------------------------
# Karar
# --------------------------------------------------------------------------------------


def _split_union(text: str) -> list[str]:
    """'User | None' -> ['User', 'None']; köşeli parantez içindeki | bölünmez."""
    parts, depth, current = [], 0, ""
    for char in text:
        depth += char == "["
        depth -= char == "]"
        if char == "|" and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    parts.append(current.strip())
    return [p for p in parts if p]


def _base_name(part: str) -> str:
    """'type[User]' -> 'User', 'list[User]' -> 'list', 'Query[Any]' -> 'Query'."""
    if part.startswith("type[") and part.endswith("]"):
        part = part[5:-1]
    part = part.removeprefix("Self@")  # metot içindeki self: 'Self@YamlModelMixin'

    return part.split("[")[0].rpartition(".")[2]


def accepted_names(context: AnalysisContext, symbol: str) -> set[str]:
    """symbol (Query.get) gerçekten kullanılıyorsa alıcının tipi ne olabilir? Değişen üyenin
    sahibi olan kütüphane sınıfının adı ve projede ondan türeyen sınıfların adları."""
    owner, _, member = symbol.rpartition(".")
    owners = set(context.index.keys(owner))
    names = {o.rpartition(".")[2] for o in owners}
    hierarchy = context.hierarchy
    for cls in hierarchy.table:
        if hierarchy.defines(cls, member):
            continue  # üyeyi proje kendisi tanımlıyor (mixin'deki parse_file): kütüphaneninki değil
        bases = hierarchy.effective_bases(cls) or []
        if any(set(context.index.keys(b)) & owners for b in bases):
            names.add(cls.rpartition(".")[2])
    return names


def decide(type_text: str, accepted: set[str]) -> bool | None:
    """True: gerçek kullanım, False: değil, None: pyright da bilemedi."""
    parts = [p for p in _split_union(type_text) if p != "None"]
    if not parts or all(_base_name(p) in UNKNOWN for p in parts):
        return None
    return any(_base_name(p) in accepted for p in parts)


def confirm(context: AnalysisContext, usage: Usage, type_text: str) -> bool | None:
    """Adaylardan (usage.change + alternatives) hangisi alıcının tipine uyuyor?
    Uyan bulunursa kullanım o değişikliğe bağlanır ve True döner."""
    verdicts = []
    for symbol in [usage.change.symbol, *usage.alternatives]:
        verdict = decide(type_text, accepted_names(context, symbol))
        if verdict:
            changes = context.index.exact.get(symbol)
            if changes and symbol != usage.change.symbol:
                usage.change = min(changes, key=lambda c: (c.symbol != symbol,))
            usage.alternatives = []
            return True
        verdicts.append(verdict)
    return None if None in verdicts else False


def verify_with_pyright(context: AnalysisContext, usages: list[Usage],
                        python: Path | None) -> list[Usage]:
    pyright = find_pyright()
    uncertain = [u for u in usages if not u.certain]
    if pyright is None:
        print("pyright bulunamadı; olası kullanımlar doğrulanmadan bırakıldı "
              "(kurulum: uv add pyright).", file=sys.stderr)
        return usages

    with tempfile.TemporaryDirectory(prefix="cub-pyright-") as tmp:
        workdir = Path(tmp)
        wrapped = prepare_copy(context.project, uncertain, workdir)
        report = run_pyright(pyright, workdir, sorted(wrapped), python)
        types = revealed_types(report, workdir, wrapped)

    kept, confirmed, dropped = [], 0, 0
    for usage in usages:
        if usage.certain:
            kept.append(usage)
            continue
        type_text = types.get((usage.file, *_target(usage)))
        verdict = confirm(context, usage, type_text) if type_text else None
        if verdict is False:
            dropped += 1
            continue
        if verdict:
            usage.certain = True
            confirmed += 1
        usage.receiver_type = type_text or ""
        kept.append(usage)
    print(f"pyright: {len(uncertain)} olası kullanımdan {confirmed} doğrulandı, {dropped} elendi, "
          f"{len(uncertain) - confirmed - dropped} belirsiz kaldı.", file=sys.stderr)
    if python is None:
        print("  İpucu: --python ile projenin sanal ortamını verirseniz pyright kütüphane "
              "tiplerini görür ve daha az belirsiz kalır.", file=sys.stderr)
    return kept
