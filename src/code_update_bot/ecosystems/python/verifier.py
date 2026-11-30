"""Düzeltmeyi projenin izole bir kopyasında, kütüphanenin YENİ sürümüyle doğrular.

Proje dosyalarına ve projenin kendi sanal ortamına dokunulmaz. Akış:

  1. KOPYALA     Proje geçici bir klasöre kopyalanır (.git, .venv, önbellekler hariç).
  2. ESKİ        Testler projenin bugünkü ortamıyla çalışır. Burada zaten kırık olan testler
                 yükseltmeyle ilgili değildir; değerlendirme dışı kalır.
  3. YENİ ORTAM  Aynı paketler + kütüphanenin yeni sürümü, ayrı bir venv'de (environment.py).
  4. ÖNCE        Testler ve pyright yeni sürümle, düzeltme UYGULANMADAN: neyin kırıldığı.
  5. UYGULA      Düzeltmeler kopyaya yazılır.
  6. SONRA       Testler ve pyright yeni sürümle, düzeltmeyle.
  7. KARŞILAŞTIR Test bazında: düzelenler, kırık kalanlar, düzeltmenin bozdukları.
                 pyright: düzeltmenin getirdiği yeni hatalar.

Testler proje kodunu ve yeni kütüphaneyi ÇALIŞTIRIR (coverage gibi). Sadece güvenilen
projelerde kullanılmalı. Alt süreçlere API anahtarı gibi gizli ortam değişkenleri geçmez.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from ...core import newlines
from ...core.cache import cache_root
from ...interfaces import Verifier
from ...models import TestRun, VerificationResult
from .environment import (
    EnvironmentSetupError,
    build_environment,
    find_project_install,
    link_project,
    version_mismatch,
)
from .typecheck import find_pyright, run_pyright

TEST_TIMEOUT = 1800  # saniye, tek bir test çalıştırması
MAX_OUTPUT_CHARS = 6000
MAX_MESSAGE_CHARS = 800

IGNORED_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", ".tox", ".nox", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".pytype", "node_modules", ".eggs", ".coverage",
}
SECRET_RE = re.compile(r"API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY", re.IGNORECASE)
SUMMARY_RE = re.compile(r"\d+ (passed|failed|errors?|skipped|warnings?|deselected|xfailed)")
WARNINGS_RE = re.compile(r"(\d+) warnings?")

STARTUP_ERROR = "<pytest başlatılamadı>"

LABELS = {"baseline": "eski sürüm", "before": "yeni sürüm", "after": "yeni sürüm + düzeltme"}


# --------------------------------------------------------------------------------------
# 1. Kopya
# --------------------------------------------------------------------------------------


def git_files(project: Path) -> list[str] | None:
    """Git'in bildiği dosyalar: takip edilenler + takip edilmeyen ama .gitignore'da olmayanlar.

    Çalışma klasöründe testlerin bıraktığı artıklar, build klasörleri, sanal ortamlar
    genelde .gitignore'dadır; kopya CI'ın göreceği hâle böylece yaklaşır.
    Git deposu değilse (veya git yoksa) None.
    """
    git = shutil.which("git")
    if git is None:
        return None
    proc = subprocess.run([git, "-C", str(project), "ls-files", "-z", "--cached", "--others",
                           "--exclude-standard"], capture_output=True, check=False)
    if proc.returncode != 0:
        return None
    return sorted({f for f in proc.stdout.decode("utf-8", "replace").split("\0") if f})


def copy_project(project: Path, destination: Path, skip: list[Path]) -> None:
    """Projeyi kopyalar. skip: kopyalanmayacak klasörler (projenin içindeki eski venv gibi)."""
    skip_resolved = {p.resolve() for p in skip}

    def skipped(path: Path) -> bool:
        return any(part in IGNORED_DIRS for part in path.relative_to(project).parts) or \
            any(s == path.resolve() or s in path.resolve().parents for s in skip_resolved)

    files = git_files(project)
    if files is not None:
        for relative in files:
            source = project / relative
            if not (source.exists() or source.is_symlink()) or skipped(source):
                continue  # silinmiş ama henüz commit edilmemiş dosya
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                target.symlink_to(os.readlink(source))
            elif source.is_dir():  # git alt modülü
                shutil.copytree(source, target, symlinks=True,
                                ignore=shutil.ignore_patterns(*IGNORED_DIRS))
            else:
                shutil.copy2(source, target)
        return

    def ignore(directory: str, names: list[str]) -> set[str]:
        ignored = {n for n in names if n in IGNORED_DIRS or n.endswith(".pyc")}
        ignored |= {n for n in names if (Path(directory) / n).resolve() in skip_resolved}
        return ignored

    shutil.copytree(project, destination, ignore=ignore, symlinks=True)


def apply_changes(copy: Path, changes: dict[str, str]) -> None:
    for relative, content in changes.items():
        target = (copy / relative).resolve()
        if copy.resolve() not in target.parents:
            raise ValueError(f"Proje dışına yazma girişimi: {relative}")
        newlines.write(target, content)  # kopyadaki (orijinal) dosyanın satır sonu korunur


# --------------------------------------------------------------------------------------
# 2/4/6. Testler
# --------------------------------------------------------------------------------------


def clean_environment(python: Path) -> dict[str, str]:
    """Alt süreç için ortam değişkenleri: gizli değerler ve Python yolu ayarları çıkarılır."""
    env = {k: v for k, v in os.environ.items()
           if not SECRET_RE.search(k) and k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    venv = python.parent.parent
    env["VIRTUAL_ENV"] = str(venv)
    env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


FRAME_RE = re.compile(
    r'^\s*File "(?P<p1>[^"]+)", line (?P<l1>\d+)'      # Python'un kendi traceback biçimi
    r"|^(?P<p2>[^\s:\"<>][^:\n\"<>]*\.py):(?P<l2>\d+):",  # pytest: "pkg/x.py:21: in Header"
    re.MULTILINE)
ADDRESS_RE = re.compile(r" at 0x[0-9a-fA-F]+")


def project_frames(text: str) -> list[tuple[str, int]]:
    """Traceback'teki PROJE dosyası çerçeveleri (dıştan içe).

    pytest yolları test klasörüne (kopyanın köküne) göre yazar: proje dosyaları göreli
    ("pkg/x.py"), kütüphaneler kurulu oldukları yerden ("/.../site-packages/..." veya
    "../../.cache/.../site-packages/...").
    """
    frames = []
    for match in FRAME_RE.finditer(text):
        path = match.group("p1") or match.group("p2")
        line = int(match.group("l1") or match.group("l2"))
        if path.startswith(("/", "..", "<")) or "site-packages" in path or ":\\" in path:
            continue
        frame = (path.replace("\\", "/"), line)
        if not frames or frames[-1] != frame:
            frames.append(frame)
    return frames


def error_line(text: str, fallback: str = "") -> str:
    """Hatanın özeti: son 'E ...' bloğunun ilk dolu satırı (yoksa JUnit mesajının ilk satırı).

    pytest bloğun içine boş 'E' satırları koyabilir:
        E   pydantic.errors.PydanticUserError: `const` is removed, use `Literal` instead
        E
        E   For further information visit https://errors.pydantic.dev/...
    Bunlar bloğu bölmez; özet ilk satırdır.
    """
    blocks: list[list[str]] = []
    previous_was_e = False
    for line in text.splitlines():
        is_e = line == "E" or line.startswith(("E ", "E\t"))
        if is_e:
            if not previous_was_e:
                blocks.append([])
            content = line[1:].strip()
            if content:
                blocks[-1].append(content)
        previous_was_e = is_e
    filled = [block for block in blocks if block]
    summary = filled[-1][0] if filled else (fallback.strip().splitlines() or [""])[0]
    return ADDRESS_RE.sub("", summary).strip()[:300]


def parse_junit(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """pytest --junitxml çıktısı -> (test kimliği -> sonuç, başarısız test -> kısa hata)."""
    outcomes, messages, _, _ = parse_junit_details(path)
    return outcomes, messages


def parse_junit_details(path: Path):
    """(sonuçlar, kısa mesajlar, hata satırları, proje çerçeveleri)."""
    outcomes: dict[str, str] = {}
    messages: dict[str, str] = {}
    error_lines: dict[str, str] = {}
    frames: dict[str, list[tuple[str, int]]] = {}
    root = ET.parse(path).getroot()
    for case in root.iter("testcase"):
        classname, name = case.get("classname", ""), case.get("name", "")
        test_id = f"{classname}::{name}" if classname else name
        outcome = "passed"
        detail = None
        for child in case:
            if child.tag in ("failure", "error"):
                outcome = "failed" if child.tag == "failure" else "error"
                detail = child
                break
            if child.tag == "skipped":
                outcome = "skipped"
        outcomes[test_id] = outcome
        if detail is not None:
            text = detail.text or ""
            messages[test_id] = _short_message(detail.get("message", ""), text)
            error_lines[test_id] = error_line(text, detail.get("message", ""))
            frames[test_id] = project_frames(text)
    return outcomes, messages, error_lines, frames


def _short_message(message: str, text: str) -> str:
    """Hata mesajı + traceback'in son satırları (LLM'e ve rapora)."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    tail = "\n".join(lines[-12:])
    combined = message.strip()
    if tail and tail not in combined:
        combined = f"{combined}\n{tail}" if combined else tail
    return combined[:MAX_MESSAGE_CHARS]


def run_tests(python: Path, cwd: Path, args: list[str], label: str,
              timeout: int = TEST_TIMEOUT) -> TestRun:
    junit = Path(tempfile.mkstemp(prefix="cub-junit-", suffix=".xml")[1])
    junit.unlink()
    cmd = [str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider",
           f"--junitxml={junit}", *args]
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=clean_environment(python), capture_output=True,
                              text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return TestRun(label, started=False, returncode=-1,
                       summary=f"testler {timeout} sn içinde bitmedi")
    run = TestRun(label, returncode=proc.returncode, duration=time.monotonic() - started)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    run.summary = next((ln.strip(" =") for ln in reversed(lines) if SUMMARY_RE.search(ln)), "")
    if match := WARNINGS_RE.search(run.summary):
        run.warnings = int(match.group(1))
    try:
        if not junit.exists():
            raise FileNotFoundError(junit)
        run.outcomes, run.messages, run.error_lines, run.frames = parse_junit_details(junit)
    except (OSError, ET.ParseError):
        # pytest hiç başlayamadı (pytest kurulu değil, conftest import hatası...)
        run.started = False
        detail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()
        run.summary = run.summary or ("testler başlayamadı: " + (detail[-1] if detail else
                                                                   "çıktı yok"))
        run.messages[STARTUP_ERROR] = "\n".join(detail[-25:])[-MAX_MESSAGE_CHARS * 2:]
        _startup_details(run, proc.stdout + "\n" + proc.stderr)
        return run
    finally:
        junit.unlink(missing_ok=True)
    counts = Counter(run.outcomes.values())
    run.passed, run.failed = counts["passed"], counts["failed"]
    run.errors, run.skipped = counts["error"], counts["skipped"]
    if proc.returncode in (3, 4) or (not run.outcomes and proc.returncode != 5):
        run.started = False  # iç hata / kullanım hatası (ör. conftest import edilemedi)
        detail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()
        run.messages[STARTUP_ERROR] = "\n".join(detail[-25:])[-MAX_MESSAGE_CHARS * 2:]
        _startup_details(run, proc.stdout + "\n" + proc.stderr)
    return run


def _startup_details(run: TestRun, output: str) -> None:
    run.error_lines[STARTUP_ERROR] = error_line(output, run.summary)
    run.frames[STARTUP_ERROR] = project_frames(output)
    if run.summary.startswith("testler başlayamadı") or not run.summary:
        run.summary = f"testler başlayamadı: {run.error_lines[STARTUP_ERROR]}"


# --------------------------------------------------------------------------------------
# 4/6. pyright
# --------------------------------------------------------------------------------------


def pyright_errors(python: Path, cwd: Path, files: list[str]) -> list[tuple[str, int, str, str]]:
    """(dosya, satır, kural, mesaj) listesi; sadece 'error' önem derecesi."""
    pyright = find_pyright()
    if pyright is None:
        raise FileNotFoundError("pyright bulunamadı (kurulum: uv add pyright)")
    report = run_pyright(pyright, cwd, files, python)
    errors = []
    for diag in report.get("generalDiagnostics", []):
        if diag.get("severity") != "error":
            continue
        path = Path(diag.get("file", ""))
        try:
            relative = str(path.resolve().relative_to(cwd.resolve()))
        except ValueError:
            relative = str(path)
        line = diag.get("range", {}).get("start", {}).get("line", 0) + 1
        message = " ".join(diag.get("message", "").split())
        errors.append((relative, line, diag.get("rule", ""), message))
    return errors


def compare_type_errors(before: list[tuple], after: list[tuple]) -> tuple[list[str], int]:
    """Satır numaraları düzeltmeyle kayabilir: (dosya, kural, mesaj) üzerinden karşılaştırılır."""
    def key(error):
        return error[0], error[2], error[3]

    remaining = Counter(key(e) for e in before)
    added = []
    for error in after:
        if remaining[key(error)] > 0:
            remaining[key(error)] -= 1
        else:
            file, line, rule, message = error
            added.append(f"{file}:{line}: {message}" + (f" ({rule})" if rule else ""))
    removed = sum(remaining.values())
    return added, removed


# --------------------------------------------------------------------------------------
# 7. Karşılaştırma
# --------------------------------------------------------------------------------------


def _inside(test_id: str, groups: set[str]) -> bool:
    """test_id, kümedeki bir modülün/sınıfın içinde mi? (toplama hatası modül düzeyinde
    raporlanır: "paket.test_x" hatası, "paket.test_x::test_a" testini de kapsar)"""
    return any(test_id.startswith((group + "::", group + "."))
               for group in groups)


def classify_tests(baseline: TestRun, before: TestRun, after: TestRun,
                   result: VerificationResult) -> None:
    """Düzeltmeden sonraki her testi sınıflandırır.

    Düzeltmesiz çalıştırmada hiç görünmeyen bir test, içinde bulunduğu modül o çalıştırmada
    toplanamadıysa (import hatası) o zaman da çalışamamıştı: kırıksa "hâlâ kırık", geçiyorsa
    "düzelen". Yoksa import hatasını gideren bir codemod, ilk kez çalışabilen testlerin
    başarısız olanları yüzünden "test bozdu" görünür ve döngü en iyi denemeyi yanlış seçerdi
    (pydantic-yaml, 30 Kasım). Düzeltmeden sonra ortaya çıkan YENİ bir toplama hatası ise hâlâ
    "düzeltmenin bozduğu" sayılır.
    """
    base_failing, before_failing = baseline.failing(), before.failing()
    if not before.started:
        # Yeni sürümde testler hiç başlayamadı (ör. conftest import hatası): hepsi yükseltme
        # yüzünden kırık sayılır.
        before_failing = set(baseline.outcomes) | set(after.outcomes)
    uncollected = {t for t in before_failing if t not in after.outcomes}
    # Düzeltmeden sonra toplanamayan modüllerin testleri sonuçta hiç görünmez: kırık say.
    # Yoksa bir test modülünü import edilemez yapan deneme "daha az kırık test" gösterir ve
    # en iyi deneme sanılır (openapi-python-client, 30 Kasım: 306 düzelen -> 0).
    outcomes = dict(after.outcomes)
    broken_modules = {t for t, o in after.outcomes.items() if o == "error" and "::" not in t}
    for test_id in baseline.outcomes:
        if test_id not in outcomes and _inside(test_id, broken_modules):
            outcomes[test_id] = "error"
    for test_id in sorted(outcomes):
        outcome = outcomes[test_id]
        was_failing = test_id in before_failing or (
            test_id not in before.outcomes and _inside(test_id, uncollected))
        if outcome in ("failed", "error"):
            if test_id in base_failing:
                result.preexisting.append(test_id)
            elif was_failing:
                result.still_failing.append(test_id)
            else:
                result.regressions.append(test_id)
        elif outcome == "passed" and was_failing and test_id not in base_failing:
            result.fixed.append(test_id)


def feedback_text(result: VerificationResult) -> str:
    """LLM'e (Çarşamba: doğrulama döngüsü) geri verilecek, kısa ve somut hata özeti."""
    after = result.after
    parts = []
    if after is not None and not after.started:
        parts.append(f"Tests could not start with the fix applied: {after.summary}")
        if STARTUP_ERROR in after.messages:
            parts.append(after.messages[STARTUP_ERROR])
    for title, tests in (("Tests BROKEN BY THE FIX (they passed before it):", result.regressions),
                         ("Tests still failing after the fix:", result.still_failing)):
        if tests:
            parts.append(title)
            for test_id in tests[:10]:
                message = after.messages.get(test_id, "") if after else ""
                parts.append(f"- {test_id}\n  " + message.replace("\n", "\n  "))
            if len(tests) > 10:
                parts.append(f"  ... and {len(tests) - 10} more")
    if result.type_errors_added:
        parts.append("New pyright errors introduced by the fix:")
        parts += [f"- {e}" for e in result.type_errors_added[:20]]
    return "\n".join(parts)[:MAX_OUTPUT_CHARS]


# --------------------------------------------------------------------------------------
# Doğrulayıcı
# --------------------------------------------------------------------------------------


class PythonVerifier(Verifier):
    def __init__(self, cache: Path | None = None):
        self._cache = cache

    def verify(self, project: Path, changes: dict[str, str], *, python: Path | None,
               package: str, new_version: str, old_version: str | None = None,
               test_args: list[str] | None = None, keep: bool = False,
               progress=None, previous: VerificationResult | None = None
               ) -> VerificationResult:
        """previous: aynı proje için önceki doğrulama (döngünün sonraki denemeleri). Eski
        sürüm ve düzeltmesiz yeni sürüm sonuçları değişmez; tekrar çalıştırılmaz."""
        log = progress or (lambda message: None)
        project = project.resolve()
        if python is None:
            raise FileNotFoundError(
                "Doğrulama için projenin sanal ortamı gerekli (--python veya proje/.venv).")
        if old_version is not None:
            # "Eski sürüm" çalıştırması gerçekten eski sürümle mi? Ortam daha önce yükseltilip
            # öyle kaldıysa bütün karşılaştırma anlamsız olur (her şey "zaten kırıktı" görünür).
            try:
                problem = version_mismatch(python, package, old_version)
            except EnvironmentSetupError as e:
                problem = str(e)
            if problem:
                result = VerificationResult(success=False, output=problem)
                result.notes.append(f"Ortamı eski sürüme döndürmek için: uv pip install "
                                    f"--python {python} {package}=={old_version}")
                return result
        args = list(test_args or [])
        workdir = Path(tempfile.mkdtemp(prefix="cub-verify-"))
        copy = workdir / project.name
        result = VerificationResult(success=False, output="", workdir=str(copy))
        try:
            # 1. kopya
            old_venv = python.parent.parent
            copy_project(project, copy, skip=[old_venv] if project in old_venv.absolute().parents else [])
            log(f"İzole kopya: {copy}")

            # 2. eski sürüm
            reuse = previous is not None and previous.baseline is not None \
                and previous.before is not None
            if reuse:
                result.baseline = previous.baseline
            else:
                log("Testler: eski sürüm (projenin bugünkü ortamı)")
                result.baseline = run_tests(python, copy, args, LABELS["baseline"])
            if not result.baseline.started:
                result.output = ("Testler projenin kendi ortamında bile çalışmadı: "
                                 f"{result.baseline.summary}")
                result.notes.append("--python doğru ortamı mı gösteriyor? Testler için ek "
                                    "argüman gerekiyorsa --test-args.")
                return result

            # 3. yeni ortam
            env = build_environment(python, project, package, new_version,
                                    self._cache or cache_root(), progress=log)
            link_project(env, find_project_install(python, project), project, copy)

            # 4. önce
            if reuse:
                result.before = previous.before
            else:
                log(f"Testler: {package} {new_version} (düzeltmesiz)")
                result.before = run_tests(env.python, copy, args, LABELS["before"])
            files = sorted(f for f in changes if f.endswith(".py"))
            type_before = self._typecheck(env.python, copy, files, result)

            # 5-6. uygula, sonra
            apply_changes(copy, changes)
            log(f"Testler: {package} {new_version} + düzeltme")
            result.after = run_tests(env.python, copy, args, LABELS["after"])
            if type_before is not None:
                type_after = self._typecheck(env.python, copy, files, result)
                if type_after is not None:
                    result.type_errors_added, result.type_errors_removed = \
                        compare_type_errors(type_before, type_after)
                    result.typecheck = "tamam"

            # 7. karşılaştır
            if result.after.started:
                classify_tests(result.baseline, result.before, result.after, result)
            result.success = (result.after.started and not result.regressions
                              and not result.still_failing and not result.type_errors_added)
            result.output = feedback_text(result)
            return result
        except EnvironmentSetupError as e:
            result.output = str(e)
            result.notes.append("Yeni sürümle ortam kurulamadı; ağ bağlantısını ve sürüm "
                                "numarasını kontrol edin.")
            return result
        finally:
            if not keep:
                shutil.rmtree(workdir, ignore_errors=True)
                result.workdir = ""

    @staticmethod
    def _typecheck(python: Path, copy: Path, files: list[str], result: VerificationResult):
        if not files:
            result.typecheck = "atlandı: değişen Python dosyası yok"
            return None
        try:
            return pyright_errors(python, copy, files)
        except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired) as e:
            result.typecheck = f"atlandı: {e}"
            return None
