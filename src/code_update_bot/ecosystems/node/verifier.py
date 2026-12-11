"""Verifier (Node): düzeltmeyi izole kopyada `tsc --noEmit` ve `npm test` ile doğrular.

Python'daki verifier.py'nin karşılığı; aynı üç çalıştırma:
  1. KOPYA      Proje (monorepo'da çalışma alanı kökü: kilit dosyasının olduğu klasör) geçici
                bir klasöre kopyalanır: git'in bildiği dosyalar + node_modules klasörleri
                (cp -a; sembolik bağlar korunur, pnpm'in yapısı bozulmaz).
  2. ESKİ       Testler + tsc projenin bugünkü node_modules'u ile (eski sürüm).
  3. YENİ       Kopyada kütüphane yeni sürüme yükseltilir (npm / pnpm / yarn, --ignore-scripts;
                projede @types/<paket> varsa o da uygun sürüme). Testler + tsc düzeltmesiz.
  4. DÜZELTME   Codemod çıktısı kopyaya yazılır; testler + tsc tekrar.
  5. KARŞILAŞTIR Test bazında: düzelen / hâlâ kırık / düzeltmenin bozduğu / eski sürümde de
                kırık. tsc hataları: yükseltmenin getirip düzeltmeden sonra kalanlar "hâlâ
                kırık", düzeltmenin getirdikleri "yeni tip hatası".

Testler mümkünse test bazında okunur: `test` betiği doğrudan jest ya da vitest ise JSON
raporlayıcıyla çalıştırılır. Değilse `npm test` çıktısından dosya bazında (jest PASS/FAIL,
vitest ✓/❯) ve TAP satırlarından (node --test) okunur.

Güvenlik: testler proje kodunu çalıştırır (Python'daki gibi: sadece güvenilen projelerde).
Kurulumlar --ignore-scripts ile yapılır; alt süreçlere gizli ortam değişkenleri aktarılmaz.
Proje dosyaları DEĞİŞTİRİLMEZ.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from ...interfaces import Verifier
from ...models import TestRun, VerificationResult
from ..python.verifier import LABELS, apply_changes, classify_tests, copy_project
from .api_diff import node_environment, pick_types_version, types_package
from .detector import fetch_registry, find_lock, read_package_json
from .repair import source_files, stack_frames

TEST_TIMEOUT = 1800
INSTALL_TIMEOUT = 1200
MAX_MESSAGE_CHARS = 600
NO_TEST_SCRIPT = 'echo "Error: no test specified" && exit 1'

TSC_ERROR_RE = re.compile(r"^(.+?)\((\d+),(\d+)\): error (TS\d+): (.*)$", re.MULTILINE)
DIRECT_RUNNER_RE = re.compile(
    r"\s*((?:[A-Z_][A-Z0-9_]*=\S+\s+)*)(jest|vitest)((?:\s+[^\s&|;<>`$()]+)*)\s*")
JEST_FILE_RE = re.compile(r"^\s*(PASS|FAIL)\s+(\S+)", re.MULTILINE)
VITEST_FILE_RE = re.compile(r"^\s*([✓❯×✗])\s+(\S+\.[cm]?[jt]sx?)\s+\(\d+ tests?", re.MULTILINE)
TAP_RE = re.compile(r"^(\s*)(not ok|ok) \d+ - (.+?)(?:\s+#\s*(SKIP|TODO)\b.*)?$", re.MULTILINE)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


# --------------------------------------------------------------------------------------
# Paket yöneticisi
# --------------------------------------------------------------------------------------


def package_manager(lock: Path | None, root: Path) -> list[str]:
    """Kilit dosyasına göre komutun başı: ["npm"], ["npx", "-y", "pnpm@8"], ..."""
    if lock is None or lock.name in ("package-lock.json", "npm-shrinkwrap.json"):
        return ["npm"]
    declared = ""
    try:
        declared = str(read_package_json(root).get("packageManager", ""))
    except (FileNotFoundError, ValueError):
        pass
    if lock.name == "pnpm-lock.yaml":
        if declared.startswith("pnpm@"):
            # Sadece major: eski bir yama sürümü (llamaindex-ts: pnpm@7.15.0) yeni Node ile
            # registry isteklerinde ERR_INVALID_THIS veriyor; aynı major'un en yenisi düzeltilmiş
            return ["npx", "-y", "pnpm@" + declared[5:].split(".")[0]]
        head = lock.read_text(encoding="utf-8", errors="replace")[:200]
        match = re.search(r"lockfileVersion:\s*'?(\d+)", head)
        major = int(match.group(1)) if match else 9
        return ["npx", "-y", {5: "pnpm@7", 6: "pnpm@8"}.get(major, "pnpm@9")]
    if declared.startswith("yarn@") and not declared.startswith("yarn@1"):
        raise RuntimeError("Yarn 2+ (berry) projeleri henüz desteklenmiyor.")
    return ["npx", "-y", "yarn@1"]


def install_command(manager: list[str]) -> list[str]:
    tool = manager[-1].split("@")[0]
    if tool == "npm":
        return ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
    if tool == "pnpm":
        return [*manager, "install", "--frozen-lockfile", "--ignore-scripts"]
    return [*manager, "install", "--frozen-lockfile", "--ignore-scripts"]


def upgrade_command(manager: list[str], specs: list[str]) -> list[str]:
    tool = manager[-1].split("@")[0]
    if tool == "npm":
        return ["npm", "install", "--no-save", "--ignore-scripts", "--no-audit", "--no-fund",
                *specs]
    if tool == "pnpm":
        # --prefer-offline: önbellekteki meta veri kullanılır (pnpm 7, Node 20+ ile registry
        # isteklerinde ara sıra ERR_INVALID_THIS veriyor)
        return [*manager, "add", "--ignore-scripts", "--prefer-offline", *specs]
    return [*manager, "add", "--ignore-scripts", *specs]


def upgrade_specs(project: Path, package: str, new_version: str,
                  registry=fetch_registry) -> list[str]:
    """Yeni sürüm + projede tanımlıysa uygun @types paketi (express 5 -> @types/express 5)."""
    specs = [f"{package}@{new_version}"]
    try:
        data = read_package_json(project)
    except (FileNotFoundError, ValueError):
        return specs
    declared = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
    types = types_package(package)
    if types in declared:
        try:
            chosen = pick_types_version(registry(types).versions, new_version)
        except OSError:
            chosen = None
        if chosen:
            specs.append(f"{types}@{chosen}")
    return specs


def _run(command: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=cwd, env=node_environment(), capture_output=True,
                          text=True, timeout=timeout, check=False)


def _tail(proc: subprocess.CompletedProcess, lines: int = 12) -> str:
    return "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-lines:])


def find_bin(start: Path, root: Path, name: str) -> Path | None:
    folder = start
    while True:
        candidate = folder / "node_modules" / ".bin" / name
        if candidate.exists():
            return candidate
        if folder == root or folder.parent == folder:
            return None
        folder = folder.parent


def installed_package_version(project: Path, root: Path, package: str) -> str | None:
    folder = project
    while True:
        manifest = folder / "node_modules" / package / "package.json"
        if manifest.exists():
            try:
                return json.loads(manifest.read_text(encoding="utf-8")).get("version")
            except (OSError, ValueError):
                return None
        if folder == root or folder.parent == folder:
            return None
        folder = folder.parent


# --------------------------------------------------------------------------------------
# Kopya
# --------------------------------------------------------------------------------------


def node_modules_folders(root: Path) -> list[Path]:
    """Çalışma alanındaki bütün node_modules klasörleri (iç içe olanlar hariç). Monorepo'da
    diğer paketlerinkiler de gerekir: pnpm eksik gördüğü paketleri yeniden çözmeye kalkar."""
    found = []
    for folder, subfolders, _ in os.walk(root):
        if "node_modules" in subfolders:
            found.append(Path(folder) / "node_modules")
        subfolders[:] = [d for d in subfolders if d != "node_modules" and not d.startswith(".")]
    return sorted(found)


def copy_workspace(root: Path, project: Path, destination: Path) -> None:
    copy_project(root, destination, skip=[])  # git dosyaları; node_modules hariç
    folders = set(node_modules_folders(root)) | {project / "node_modules"}
    cp = shutil.which("cp")
    for folder in sorted(folders):
        if not folder.is_dir():
            continue
        target = destination / folder.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        if cp:
            subprocess.run([cp, "-a", str(folder), str(target)], check=True)
        else:
            shutil.copytree(folder, target, symlinks=True)


# --------------------------------------------------------------------------------------
# Testler
# --------------------------------------------------------------------------------------


def plan_tests(project: Path, root: Path, manager: list[str], extra: list[str],
              report: Path) -> tuple[list[str], str] | None:
    """(komut, okuma biçimi) ya da test betiği yoksa None. Biçim: jest-json | vitest-json | text"""
    try:
        script = str((read_package_json(project).get("scripts") or {}).get("test", "")).strip()
    except (FileNotFoundError, ValueError):
        return None
    if not script or script == NO_TEST_SCRIPT:
        return None
    match = DIRECT_RUNNER_RE.fullmatch(script)
    if match:
        runner, args = match.group(2), shlex.split(match.group(3) or "")
        binary = find_bin(project, root, runner)
        if binary is not None:
            if runner == "jest":
                return ([str(binary), *args, "--ci", "--json", f"--outputFile={report}",
                         *extra], "jest-json")
            if args[:1] != ["run"]:
                args = ["run", *args]
            return ([str(binary), *args, "--reporter=json", f"--outputFile={report}", *extra],
                    "vitest-json")
    tool = manager[-1].split("@")[0]
    command = ["npm", "test"] if tool == "npm" else [*manager, "test"]
    return ([*command, *(["--", *extra] if extra else [])], "text")


def parse_json_report(report: Path, project: Path, run: TestRun) -> bool:
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    for suite in data.get("testResults", []):
        file = suite.get("name", "")
        try:
            file = Path(file).resolve().relative_to(project.resolve()).as_posix()
        except ValueError:
            pass
        tests = suite.get("assertionResults") or []
        # Dosya başarısız ama hiçbir testi başarısız değil: dosya hiç çalışamadı (derleme,
        # import ya da beforeAll hatası). vitest içindeki testleri "skipped" yazar.
        crashed = suite.get("status") == "failed" and \
            not any(t.get("status") == "failed" for t in tests)
        if crashed:
            for test in tests:
                run.outcomes[f"{file}::{test.get('fullName') or test.get('title')}"] = "error"
            run.outcomes[file] = "error"
            message = ANSI_RE.sub("", suite.get("message", ""))
            run.messages[file] = message[:MAX_MESSAGE_CHARS]
            run.error_lines[file] = next((line.strip() for line in message.splitlines()
                                          if line.strip()), "")[:200]
            run.frames[file] = stack_frames(message, project)
            run.errors += max(1, len(tests))
            continue
        for test in tests:
            test_id = f"{file}::{test.get('fullName') or test.get('title')}"
            status = test.get("status")
            if status == "passed":
                run.outcomes[test_id] = "passed"
                run.passed += 1
            elif status == "failed":
                run.outcomes[test_id] = "failed"
                run.failed += 1
                message = ANSI_RE.sub("", "\n".join(test.get("failureMessages") or []))
                run.messages[test_id] = message[:MAX_MESSAGE_CHARS]
                run.error_lines[test_id] = next((line.strip() for line in message.splitlines()
                                                 if line.strip()), "")[:200]
                run.frames[test_id] = stack_frames(message, project)
            else:
                run.outcomes[test_id] = "skipped"
                run.skipped += 1
    return True


TEST_FILE_RE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$|(^|/)__tests__/|(^|/)tests?/")
VITEST_FAIL_RE = re.compile(r"^\s*(?:FAIL|×)\s+(\S+\.[cm]?[jt]sx?)\s+>\s+(.+?)\s*$", re.MULTILINE)
SUMMARY_RES = (
    # jest: "Tests:       1 failed, 28 passed, 29 total"
    (re.compile(r"^Tests:\s+(.*)$", re.MULTILINE), r"(\d+) (passed|failed|skipped|todo)"),
    # vitest: "      Tests  6 failed | 418 passed (424)"
    (re.compile(r"^\s*Tests\s+(\d+ .*)$", re.MULTILINE), r"(\d+) (passed|failed|skipped|todo)"),
)
TAP_COUNT_RE = re.compile(r"^(?:#|ℹ) (pass|fail|skipped|todo) (\d+)$", re.MULTILINE)
# node --test "spec" biçimi (Node 23+ varsayılanı, borulu çıktıda da):
#   ✔ says hi (0.8ms) / ✖ fails (1.0ms) / ﹣ skipped (0.1ms) # SKIP / ▶ grup (alt testler girintili)
SPEC_RE = re.compile(r"^( *)([✔✖﹣▶])\s+(.+?)(?:\s+\([\d.]+m?s\))?(?:\s+#\s*(SKIP|TODO)\b.*)?$",
                     re.MULTILINE)
VITEST_AGGREGATE = "vitest::(dosya ayrıntısı yok)"


def parse_text_output(text: str, run: TestRun) -> bool:
    """npm test çıktısı. Test kimlikleri: jest/vitest dosya satırları (PASS/FAIL, ✓/❯),
    vitest başarısız test satırları (FAIL dosya > test) ve node --test satırları (Node 22'ye
    kadar borulu çıktıda TAP, Node 23+ "spec": ✔/✖).
    Sayılar özet satırlarından (birden fazla test aracı zincirlenmişse toplanır)."""
    text = ANSI_RE.sub("", text)
    found = False
    for status, file in JEST_FILE_RE.findall(text):
        run.outcomes[file] = "passed" if status == "PASS" else "failed"
        found = True
    for mark, file in VITEST_FILE_RE.findall(text):
        run.outcomes[file] = "passed" if mark == "✓" else "failed"
        found = True
    for file, name in VITEST_FAIL_RE.findall(text):
        run.outcomes[f"{file}::{name}"] = "failed"
        found = True
    stack: list[str] = []
    for indent, status, name, directive in TAP_RE.findall(text):
        depth = len(indent) // 4
        stack[depth:] = [name]
        test_id = "node:test::" + " > ".join(stack[: depth + 1])
        if directive:
            run.outcomes[test_id] = "skipped"
        elif status == "ok":
            run.outcomes[test_id] = "passed"
        else:
            # "not ok 5 - tests/x.test.mjs": dosyanın kendisi çalışamadı
            run.outcomes[test_id] = "error" if TEST_FILE_RE.search(name) else "failed"
        found = True

    stack = []
    spec_text = text.split("✖ failing tests:")[0]  # sondaki özet bölümü tekrar
    for indent, mark, name, directive in SPEC_RE.findall(spec_text):
        depth = len(indent) // 2
        stack[depth:] = [name]
        if mark == "▶":
            continue  # grup başlığı; sonucu kapanışta ✔/✖ ile gelir
        test_id = "node:test::" + " > ".join(stack[: depth + 1])
        if directive or mark == "﹣":
            run.outcomes[test_id] = "skipped"
        elif mark == "✔":
            run.outcomes[test_id] = "passed"
        else:
            run.outcomes[test_id] = "error" if TEST_FILE_RE.search(name) else "failed"
        found = True

    counts: Counter = Counter()
    for pattern, item in SUMMARY_RES:
        for line in pattern.findall(text):
            for number, word in re.findall(item, line):
                counts[word] += int(number)
    for word, number in TAP_COUNT_RE.findall(text):
        counts[{"pass": "passed", "fail": "failed"}.get(word, word)] += int(number)
    vitest = re.search(r"^\s*Tests\s+(\d+ .*)$", text, re.MULTILINE)
    if vitest and not any(not k.startswith("node:test::") for k in run.outcomes):
        # vitest geçen dosyaları CI'da tek tek yazmıyor: tek bir toplu kayıt
        failed = re.search(r"(\d+) failed", vitest.group(1))
        run.outcomes[VITEST_AGGREGATE] = "failed" if failed else "passed"
        found = True
    if counts:
        run.passed, run.failed = counts["passed"], counts["failed"]
        run.skipped = counts["skipped"] + counts["todo"]  # çöken dosyalar "fail" içinde
    else:
        tally = Counter(run.outcomes.values())
        run.passed, run.failed, run.skipped = tally["passed"], tally["failed"], tally["skipped"]
        run.errors = tally["error"]
    return found or bool(counts)


def crashed_files(run: TestRun | None) -> set[str]:
    """Bütünüyle çalışamayan test dosyaları (içindeki testler sonuçta görünmez)."""
    if run is None:
        return set()
    return {t for t, o in run.outcomes.items() if o == "error"
            and TEST_FILE_RE.search(t.split("::")[-1])}


def reclassify_hidden(result: VerificationResult) -> None:
    """Düzeltmesiz çalıştırmada bir test dosyası bütünüyle çöktüyse içindeki testler o
    çalıştırmada görünmez. Bu testler 'düzeltmenin bozduğu' sayılmamalı: dosya düzeltmeden
    sonra da çöküyorsa ya da test kırıksa 'hâlâ kırık', geçiyorsa 'düzelen'.

    İki biçim: jest/vitest JSON'da çöken dosya 'dosya' kimliğiyle, testleri 'dosya::test'
    kimliğiyle; TAP'ta (node --test) sadece dosya adı görünür ve testlerin dosyası bilinmez."""
    before, after = result.before, result.after
    crashed = crashed_files(before)
    if after is None or not crashed:
        return
    files = {c for c in crashed if "::" not in c}

    def hidden(test_id: str) -> bool:
        return test_id.split("::")[0] in files or (
            test_id not in before.outcomes and test_id.startswith("node:test::"))

    for test_id in [t for t in result.regressions if hidden(t)]:
        result.regressions.remove(test_id)
        result.still_failing.append(test_id)
    base_failing = result.baseline.failing() if result.baseline else set()
    for test_id in sorted(t for t in after.outcomes if t not in before.outcomes and hidden(t)):
        if after.outcomes[test_id] == "passed" and test_id not in base_failing \
                and test_id not in result.fixed:
            result.fixed.append(test_id)


def run_tests(command: list[str], mode: str, cwd: Path, report: Path, label: str) -> TestRun:
    run = TestRun(label=label)
    report.unlink(missing_ok=True)
    start = time.monotonic()
    try:
        proc = _run(command, cwd, TEST_TIMEOUT)
    except subprocess.TimeoutExpired:
        run.started, run.summary = False, f"zaman aşımı ({TEST_TIMEOUT} sn)"
        return run
    run.duration = time.monotonic() - start
    run.returncode = proc.returncode
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    parsed = parse_json_report(report, cwd, run) if mode != "text" else False
    if not parsed:
        parsed = parse_text_output(output, run)
    if not parsed:
        run.started = proc.returncode == 0
        run.summary = "test sonucu okunamadı" if proc.returncode else "geçti (ayrıntı yok)"
        if proc.returncode:
            detail = ANSI_RE.sub("", output).strip().splitlines()[-25:]
            run.messages["<testler başlatılamadı>"] = "\n".join(detail)[-1200:]
            run.error_lines["<testler başlatılamadı>"] = next(
                (line for line in reversed(detail) if line.strip()), "")[:200]
            run.frames["<testler başlatılamadı>"] = stack_frames("\n".join(detail), cwd)
        return run
    parts = [f"{n} {word}" for n, word in ((run.failed, "failed"), (run.errors, "error"),
                                          (run.passed, "passed"), (run.skipped, "skipped")) if n]
    run.summary = ", ".join(parts) + f" ({run.duration:.1f} sn)"
    return run


# --------------------------------------------------------------------------------------
# tsc
# --------------------------------------------------------------------------------------


CHECK_CONFIG = "tsconfig.code-update-bot.json"


def importing_files(project: Path, package: str) -> list[str]:
    """Paketi import eden (ya da require eden) kaynak dosyalar. tsc bunları da denetlemeli:
    düzeltilemeyen kullanımlar da yeni sürümde kırılır (opencommit'te codemod'suz çalıştırmada
    tsconfig src/'yi kapsamadığı için doğrulama yanlışlıkla 'DOĞRULANDI' diyordu)."""
    pattern = re.compile(r"""(?:from\s+|import\s*\(\s*|require\s*\(\s*|import\s+)["']"""
                         + re.escape(package) + r"""(?:/[^"']*)?["']""")
    found = []
    for path in source_files(project):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pattern.search(text):
            found.append(path.relative_to(project).as_posix())
    return found


def typecheck_config(project: Path, root: Path, files: list[str]) -> str | None:
    """tsc'nin kullanacağı ayar dosyası ya da tsc / tsconfig yoksa None.

    Bazı projelerin tsconfig.json'u kaynak kodu kapsamıyor (opencommit: sadece
    test/jest-setup.ts). Düzeltilen dosyalar programda yoksa onları da içeren bir ayar dosyası
    kopyaya yazılır (projeninkinden türer; kullanılmayan değişken uyarıları kapalı).
    files: düzeltilen dosyalar + paketi import eden dosyalar."""
    tsc = find_bin(project, root, "tsc")
    if tsc is None or not (project / "tsconfig.json").exists():
        return None
    wanted = [f for f in files if re.search(r"\.[cm]?tsx?$", f)]
    if not wanted:
        return "tsconfig.json"
    proc = _run([str(tsc), "--listFilesOnly", "-p", "tsconfig.json"], project, TEST_TIMEOUT)
    listed = {Path(line.strip()).resolve() for line in proc.stdout.splitlines() if line.strip()}
    if all((project / f).resolve() in listed for f in wanted):
        return "tsconfig.json"
    try:
        original = json.loads((project / "tsconfig.json").read_text(encoding="utf-8"))
        include = list(original.get("include") or [])
    except (OSError, ValueError):
        include = []  # yorumlu JSON: projenin listesi okunamadı, sadece düzeltilen dosyalar
    config = {
        "extends": "./tsconfig.json",
        "include": include + sorted(wanted),
        "compilerOptions": {"noUnusedLocals": False, "noUnusedParameters": False},
    }
    (project / CHECK_CONFIG).write_text(json.dumps(config, indent=2), encoding="utf-8")
    return CHECK_CONFIG


def tsc_errors(project: Path, root: Path, config: str | None
               ) -> list[tuple[str, int, str, str]] | None:
    """[(dosya, satır, TSkod, mesaj)] ya da denetlenemiyorsa None."""
    tsc = find_bin(project, root, "tsc")
    if tsc is None or config is None:
        return None
    proc = _run([str(tsc), "--noEmit", "--pretty", "false", "-p", config], project,
                TEST_TIMEOUT)
    return [(file.strip(), int(line), code, message.strip())
            for file, line, _, code, message in TSC_ERROR_RE.findall(proc.stdout)]


def _key(error: tuple) -> tuple:
    return error[0], error[2], error[3]  # satır numarası düzeltmeyle kayar: hariç


def compare_errors(before: list[tuple], after: list[tuple]) -> tuple[list[str], int]:
    """(düzeltmenin getirdiği hatalar, giderdiği hata sayısı)"""
    old, new = Counter(map(_key, before)), Counter(map(_key, after))
    added = [f"{f}:{line}: {code} {message}" for f, line, code, message in after
             if new[_key((f, line, code, message))] > old[_key((f, line, code, message))]]
    removed = sum((old - new).values())
    return added, removed


# --------------------------------------------------------------------------------------
# Doğrulayıcı
# --------------------------------------------------------------------------------------


class NodeVerifier(Verifier):
    def __init__(self, registry=fetch_registry):
        self._registry = registry

    def verify(self, project: Path, changes: dict[str, str], *, python: Path | None,
               package: str, new_version: str, old_version: str | None = None,
               test_args: list[str] | None = None, keep: bool = False,
               progress=None, previous: VerificationResult | None = None
               ) -> VerificationResult:
        log = progress or (lambda message: None)
        project = project.resolve()
        if shutil.which("node") is None or shutil.which("npm") is None:
            raise RuntimeError("Node doğrulaması için node ve npm gerekli.")
        lock, root = find_lock(project)
        manager = package_manager(lock, root)
        relative = project.relative_to(root)
        workdir = Path(tempfile.mkdtemp(prefix="cub-verify-"))
        copy_root = workdir / root.name
        copy = copy_root / relative
        report = workdir / "test-raporu.json"
        result = VerificationResult(success=False, output="", workdir=str(copy),
                                    typechecker="tsc")
        extra = list(test_args or [])
        try:
            log(f"İzole kopya: {copy}")
            copy_workspace(root, project, copy_root)
            if not (copy / "node_modules").exists() and not (copy_root / "node_modules").exists():
                log("node_modules yok: kuruluyor (--ignore-scripts)")
                proc = _run(install_command(manager), copy_root, INSTALL_TIMEOUT)
                if proc.returncode != 0:
                    result.output = f"Bağımlılıklar kurulamadı:\n{_tail(proc)}"
                    return result
            installed = installed_package_version(copy, copy_root, package)
            if old_version and installed and installed.split(".")[0] != old_version.split(".")[0]:
                result.output = (f"Projede {package} {installed} kurulu, eski sürüm "
                                 f"({old_version}) bekleniyordu.")
                result.notes.append("Eski sürümü kurmak için projede: npm install "
                                    "--ignore-scripts (ya da pnpm/yarn install)")
                return result

            plan = plan_tests(copy, copy_root, manager, extra, report)
            config = typecheck_config(copy, copy_root,
                                      sorted(set(changes) | set(importing_files(copy, package))))
            if plan is None:
                result.notes.append("package.json'da test betiği yok: sadece tsc ile doğrulandı.")
            reuse = previous is not None and previous.baseline is not None
            type_baseline = None

            # 2. eski sürüm
            if reuse:
                result.baseline = previous.baseline
                type_baseline = getattr(previous, "_type_baseline", None)
            else:
                if plan:
                    log("Testler: eski sürüm (projenin bugünkü node_modules'u)")
                    result.baseline = run_tests(*plan, copy, report, LABELS["baseline"])
                else:
                    result.baseline = TestRun(LABELS["baseline"], summary="test betiği yok")
                type_baseline = tsc_errors(copy, copy_root, config)
            if plan and not result.baseline.started:
                result.output = ("Testler projenin kendi ortamında bile çalışmadı: "
                                 f"{result.baseline.summary}")
                result.notes.append("Testler için ek argüman gerekiyorsa --test-args.")
                return result

            # 3. yeni sürüm
            specs = upgrade_specs(copy, package, new_version, self._registry)
            log(f"Yükseltme (kopyada): {' '.join(specs)}")
            proc = _run(upgrade_command(manager, specs), copy, INSTALL_TIMEOUT)
            if proc.returncode != 0:  # geçici ağ hataları: bir kez daha
                log("Yükseltme başarısız, tekrar deneniyor")
                proc = _run(upgrade_command(manager, specs), copy, INSTALL_TIMEOUT)
            if proc.returncode != 0:
                result.output = f"{package} {new_version} kurulamadı:\n{_tail(proc)}"
                result.notes.append("Ağ bağlantısını ve sürüm numarasını kontrol edin.")
                return result
            if previous is not None and previous.before is not None:
                result.before = previous.before
            elif plan:
                log(f"Testler: {package} {new_version} (düzeltmesiz)")
                result.before = run_tests(*plan, copy, report, LABELS["before"])
            else:
                result.before = TestRun(LABELS["before"], summary="test betiği yok")
            type_before = tsc_errors(copy, copy_root, config)

            # 4. düzeltme
            apply_changes(copy, changes)
            if plan:
                log(f"Testler: {package} {new_version} + düzeltme")
                result.after = run_tests(*plan, copy, report, LABELS["after"])
            else:
                result.after = TestRun(LABELS["after"], summary="test betiği yok")
            type_after = tsc_errors(copy, copy_root, config)

            # 5. karşılaştır
            if type_after is None:
                result.typecheck = "atlandı: tsconfig.json ya da typescript yok"
            else:
                result.typecheck = "tamam"
                if config == CHECK_CONFIG:
                    result.notes.append("tsconfig.json düzeltilen dosyaları kapsamıyor; tsc onları "
                                        "da içeren bir ayar dosyasıyla çalıştırıldı.")
                result.type_errors_added, result.type_errors_removed = \
                    compare_errors(type_before or [], type_after)
                base = Counter(map(_key, type_baseline or []))
                remaining = Counter(map(_key, type_after)) - base
                for file, line, code, message in type_after:
                    key = (file, code, message)
                    if remaining[key] > 0 and f"{file}:{line}: {code} {message}" \
                            not in result.type_errors_added:
                        remaining[key] -= 1
                        result.still_failing.append(f"tsc: {file}:{line}: {code} {message}")
            if result.after.started and plan:
                classify_tests(result.baseline, result.before, result.after, result)
                reclassify_hidden(result)
            result.success = (result.after.started and not result.regressions
                              and not result.still_failing and not result.type_errors_added)
            result.output = feedback_text(result)
            result._type_baseline = type_baseline  # sonraki denemeler için
            return result
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            result.output = f"Doğrulama yapılamadı: {e}"
            return result
        finally:
            if not keep:
                shutil.rmtree(workdir, ignore_errors=True)
                result.workdir = ""


def feedback_text(result: VerificationResult) -> str:
    after = result.after
    parts = []
    if after is not None and not after.started:
        parts.append(f"Tests could not start with the fix applied: {after.summary}")
    for title, tests in (("Tests BROKEN BY THE FIX (they passed before it):", result.regressions),
                         ("Still failing after the fix (tests and tsc errors):",
                          result.still_failing)):
        if tests:
            parts.append(title)
            for test_id in tests[:15]:
                message = after.messages.get(test_id, "") if after else ""
                parts.append(f"- {test_id}" + (f"\n  {message[:300]}" if message else ""))
            if len(tests) > 15:
                parts.append(f"  ... and {len(tests) - 15} more")
    if result.type_errors_added:
        parts.append("New TypeScript errors introduced by the fix:")
        parts += [f"- {e}" for e in result.type_errors_added[:20]]
    return "\n".join(parts)[:6000]
