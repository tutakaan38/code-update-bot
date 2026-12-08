"""Differential Tester (Node): etkilenen saf fonksiyonların ve değerlerin eski / yeni sürümdeki
davranışını karşılaştırır.

Python'daki difftest.py'nin karşılığı. Testler her şeyi yakalamaz: bir fonksiyonun testi yoksa
ya da testler sadece birkaç girdiyi deniyorsa yükseltme fonksiyonun SONUCUNU sessizce
değiştirebilir. Örnek: openai v3'te `ChatCompletionRequestMessageRoleEnum.User` bir enum
değeriydi; codemod onu `'user'` dizesine çeviriyor. Fonksiyonun döndürdüğü nesne gerçekten
aynı mı?

Akış:
  1. ADAYLAR   Kesin kullanımları içeren, dosyanın en üst düzeyinde tanımlı ve DIŞA AÇIK
               (export) fonksiyonlar ve sabit değerler (export const X = {...}). Sadece "saf
               görünenler": await, process, console, Date, Math.random, fetch, fs / http / axios
               gibi modüller yok. Sınıflar ve metotlar örnek gerektirdiği için aday değil.
  2. GİRDİLER  Parametre tiplerinden (TypeScript tip denetleyicisi) fast-check ile: string,
               number, boolean, birlik tipleri ('a' | 'b'), diziler, demetler, nesne tipleri,
               Record<string, T>, isteğe bağlı parametreler. Sabit tohum; girdiler JSON'dur ve
               iki ortamda birebir aynıdır. Tipi olmayan JS parametreleri: any -> JSON değeri.
  3. ÇALIŞTIR  Proje iki kez kopyalanır: eski kopya projenin bugünkü node_modules'uyla, yeni
               kopyada kütüphane yükseltilir ve düzeltme uygulanır (iki ayrı node_modules).
               Aday dosyalar her kopyada esbuild ile paketlenir; npm paketleri paketin DIŞINDA
               kalır ve o kopyanın node_modules'undan yüklenir. Eski kopyada her girdi iki kez
               çağrılır: sonuç farklıysa fonksiyon deterministik değildir.
  4. KARŞILAŞTIR Sonuçlar normalleştirilir (sınıf örneği -> türü + alanları, Map/Set/Date ...)
               ve Python'la aynı kurallarla karşılaştırılır: sonuç değişti / artık hata veriyor /
               artık hata vermiyor / hata türü değişti.

Proje kodu ÇALIŞIR (testler gibi): sadece güvenilen projelerde. Gizli ortam değişkenleri alt
süreçlere geçmez. Proje dosyaları DEĞİŞTİRİLMEZ.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from ...interfaces import DifferentialTester
from ...models import DifferentialResult, Usage
from ..python.difftest import compare_function
from ..python.verifier import apply_changes
from .api_diff import _require, analyzer_script, node_environment
from .detector import find_lock
from .verifier import (
    INSTALL_TIMEOUT,
    _run,
    _tail,
    copy_workspace,
    installed_package_version,
    package_manager,
    upgrade_command,
    upgrade_specs,
)

MAX_FUNCTIONS = 20
CALL_TIMEOUT_MS = 2000
RUN_TIMEOUT = 300
BUNDLE_DIR = ".code-update-bot-difftest"
ORDER = {"different": 0, "error": 1, "nondeterministic": 2, "same": 3, "untestable": 4}


@dataclass
class NodeCandidate:
    """compare_function'ın beklediği alanlar (Python'daki Candidate ile aynı adlar)."""

    id: str
    file: str
    line: int
    export: str
    kind: str  # function | value
    params: list[str]
    inputs: list[list]
    changes: list[str] = field(default_factory=list)

    @property
    def module(self) -> str:
        return self.file.rsplit(".", 1)[0]

    @property
    def qualname(self) -> str:
        return self.export

    @property
    def name(self) -> str:
        return f"{self.module}.{self.export}"

    def named_inputs(self) -> list[dict]:
        """Rapordaki örnekler için: konumsal argümanlar -> {parametre: değer}."""
        return [dict(zip(self.params, values, strict=False)) for values in self.inputs]


def _node_script(name: str, cache: Path | None) -> Path:
    from ...core.cache import cache_root

    return analyzer_script(cache or cache_root()).with_name(name)


def run_json(command: list[str], cwd: Path, timeout: int = RUN_TIMEOUT) -> dict:
    proc = subprocess.run(command, cwd=cwd, env=node_environment(), capture_output=True,
                          text=True, timeout=timeout, check=False)
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise RuntimeError(f"{Path(command[1]).name} çıktısı okunamadı: "
                           + " | ".join((proc.stderr or proc.stdout).strip().splitlines()[-3:]))\
            from None


def plan_candidates(project: Path, usages: list[Usage], examples: int, workdir: Path,
                    cache: Path | None = None) -> tuple[list[NodeCandidate], list[str]]:
    targets = [{"file": u.file, "line": u.line, "column": u.column, "symbol": u.change.symbol}
               for u in usages if u.certain]
    usages_file, out_file = workdir / "kullanimlar.json", workdir / "plan.json"
    usages_file.write_text(json.dumps(targets), encoding="utf-8")
    proc = subprocess.run(
        [_require("node"), str(_node_script("difftest.js", cache)), "plan", "--project",
         str(project), "--usages", str(usages_file), "--examples", str(examples),
         "--out", str(out_file)],
        cwd=project, env=node_environment(), capture_output=True, text=True,
        timeout=RUN_TIMEOUT, check=False)
    if proc.returncode != 0 or not out_file.exists():
        raise RuntimeError("aday fonksiyonlar bulunamadı: "
                           + " | ".join((proc.stderr or proc.stdout).strip().splitlines()[-3:]))
    data = json.loads(out_file.read_text(encoding="utf-8"))
    candidates = [NodeCandidate(c["id"], c["file"], c["line"], c["export"], c["kind"],
                                c["params"], c["inputs"], c["changes"])
                  for c in data["candidates"]][:MAX_FUNCTIONS]
    skipped = [f"{s['file']}:{s['line']} {s['name']}: {s['reason']}" for s in data["skipped"]]
    return candidates, skipped


def run_copy(copy: Path, candidates: list[NodeCandidate], workdir: Path, label: str,
             repeat: bool, cache: Path | None = None) -> dict:
    """Bir kopyada aday dosyaları paketler ve betiği çalıştırır."""
    outdir = copy / BUNDLE_DIR
    entries = sorted({c.file for c in candidates})
    bundles = run_json([_require("node"), str(_node_script("difftest.js", cache)), "bundle",
                        "--project", str(copy), "--entries", ",".join(entries),
                        "--outdir", str(outdir)], copy)
    results: dict = {}
    functions = []
    for candidate in candidates:
        built = bundles.get(candidate.file, {})
        if not built.get("bundle"):
            results[candidate.id] = {"import_error": f"paketlenemedi: {built.get('error', '?')}"}
            continue
        functions.append({"id": candidate.id, "bundle": built["bundle"],
                          "export": candidate.export, "kind": candidate.kind,
                          "inputs": candidate.inputs})
    if functions:
        spec, out = workdir / f"spec-{label}.json", workdir / f"sonuc-{label}.json"
        spec.write_text(json.dumps({"functions": functions, "timeout": CALL_TIMEOUT_MS,
                                    "repeat": repeat}), encoding="utf-8")
        try:
            proc = subprocess.run(
                [_require("node"), str(_node_script("difftest-harness.js", cache)), str(spec),
                 str(out)], cwd=copy, env=node_environment(), capture_output=True, text=True,
                timeout=RUN_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"{label}: {RUN_TIMEOUT} sn içinde bitmedi") from e
        if proc.returncode != 0 or not out.exists():
            tail = (proc.stderr or proc.stdout or "çıktı yok").strip().splitlines()[-3:]
            raise RuntimeError(f"{label}: karşılaştırma betiği çalışmadı: " + " | ".join(tail))
        results.update(json.loads(out.read_text(encoding="utf-8")))
    return results


class NodeDifferentialTester(DifferentialTester):
    def __init__(self, cache: Path | None = None):
        self._cache = cache

    def compare(self, project: Path, usages: list[Usage], changes: dict[str, str], *,
                python: Path | None, package: str, old_version: str, new_version: str,
                llm=None, examples: int = 30, keep: bool = False,
                progress=None) -> DifferentialResult:
        log = progress or (lambda message: None)
        project = project.resolve()
        result = DifferentialResult()
        if shutil.which("node") is None or shutil.which("npm") is None:
            result.notes.append("node ve npm gerekli")
            return result
        workdir = Path(tempfile.mkdtemp(prefix="cub-difftest-"))
        try:
            try:
                candidates, result.skipped = plan_candidates(project, usages, examples,
                                                             workdir, self._cache)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                result.notes.append(str(e))
                return result
            if not candidates:
                result.notes.append("karşılaştırılabilecek dışa açık saf fonksiyon ya da değer "
                                    "bulunamadı")
                return result
            for candidate in candidates:
                log(f"  {candidate.name}: {len(candidate.inputs)} girdi"
                    + (" (değer)" if candidate.kind == "value" else " (fast-check)"))

            lock, root = find_lock(project)
            manager = package_manager(lock, root)
            relative = project.relative_to(root)
            old_root, new_root = workdir / "eski" / root.name, workdir / "yeni" / root.name
            old_copy, new_copy = old_root / relative, new_root / relative
            log("Diferansiyel test: iki kopya (iki ayrı node_modules)")
            copy_workspace(root, project, old_root)
            copy_workspace(root, project, new_root)
            installed = installed_package_version(old_copy, old_root, package)
            if installed and installed.split(".")[0] != old_version.split(".")[0]:
                result.notes.append(f"projede {package} {installed} kurulu, eski sürüm "
                                    f"({old_version}) bekleniyordu")
                return result
            specs = upgrade_specs(new_copy, package, new_version)
            proc = _run(upgrade_command(manager, specs), new_copy, INSTALL_TIMEOUT)
            if proc.returncode != 0:
                proc = _run(upgrade_command(manager, specs), new_copy, INSTALL_TIMEOUT)
            if proc.returncode != 0:
                result.notes.append(f"{package} {new_version} kurulamadı: {_tail(proc, 3)}")
                return result
            apply_changes(new_copy, changes)

            log(f"Diferansiyel test: {len(candidates)} fonksiyon/değer, eski sürüm")
            old = run_copy(old_copy, candidates, workdir, "eski", True, self._cache)
            log(f"Diferansiyel test: {package} {new_version} + düzeltme")
            new = run_copy(new_copy, candidates, workdir, "yeni", False, self._cache)
            for candidate in candidates:
                plan = SimpleNamespace(source="değer" if candidate.kind == "value"
                                       else "fast-check")
                result.functions.append(compare_function(
                    candidate, candidate.named_inputs(), old.get(candidate.id, {}),
                    new.get(candidate.id, {}), plan))
            if keep:
                result.workdir = str(workdir)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            result.notes.append(f"Diferansiyel test çalıştırılamadı: {e}")
        finally:
            if not keep:
                shutil.rmtree(workdir, ignore_errors=True)
        result.functions.sort(key=lambda f: (ORDER.get(f.status, 9), f.function))
        return result

