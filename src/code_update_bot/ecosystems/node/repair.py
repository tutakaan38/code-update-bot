"""Doğrulama döngüsü (Node): doğrulamanın bulduğu hataları onarım işlerine çevirir.

Python'daki repair.py'nin karşılığı; karar mantığı aynıdır ve ortaktır (python/codemod.py:
RepairLoop). Burada sadece Node'a özgü kısım var: hataların (dosya, satır) konumu.

  - tsc hataları      verifier "tsc: src/a.ts:12: TS2345 mesaj" (yükseltmenin getirip
                      düzeltmenin gideremediği) ve "src/a.ts:12: TS2345 mesaj" (düzeltmenin
                      getirdiği, regression) yazar: konum doğrudan bellidir.
  - test hataları     jest/vitest hata mesajındaki yığın izi ("at f (/kopya/src/a.ts:12:5)");
                      verifier bunu proje köküne göre göreli (dosya, satır) çerçevelerine
                      çevirir (TestRun.frames). Test dosyası olmayan en derin proje çerçevesi
                      seçilir: düzeltilecek yer testin çağırdığı koddur.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...models import VerificationResult
from ..python.repair import MAX_DETAIL_CHARS, Problem

STARTUP_ERROR = "<testler başlatılamadı>"
TSC_PROBLEM_RE = re.compile(r"^(?:tsc: )?(?P<file>[^:]+):(?P<line>\d+): (?P<message>TS\d+ .*)$")
TEST_FILE_RE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$|(^|/)(__tests__|__mocks__|tests?)/")
SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
SKIP_DIRS = {"node_modules", "dist", "build", "out", "coverage", "lib-cov", "vendor"}

# Yığın izi çerçevesi: "at f (/a/b.ts:12:5)", "at /a/b.ts:12:5", "file:///a/b.mjs:3:1"
STACK_RE = re.compile(r"(?:\(|\bat |\s)(?:file://)?(?P<path>/[^\s():]+\.[cm]?[jt]sx?):"
                      r"(?P<line>\d+):\d+")
# ts-jest tanı mesajı: "src/a.ts:12:5 - error TS2345: ..."
TS_DIAGNOSTIC_RE = re.compile(r"(?P<path>[\w./@-]+\.[cm]?tsx?):(?P<line>\d+):\d+ - error TS")


def is_test_file(path: str) -> bool:
    """*.test.ts, *.spec.js, __tests__/, test/ ya da tests/ klasöründe."""
    return bool(TEST_FILE_RE.search(path.replace("\\", "/")))


def source_files(project: Path) -> list[Path]:
    """JS/TS kaynak dosyaları (node_modules, derleme çıktıları ve gizli klasörler hariç)."""
    files = []
    for path in sorted(project.rglob("*")):
        if not path.name.endswith(SOURCE_SUFFIXES) or path.name.endswith(".d.ts"):
            continue
        folders = path.relative_to(project).parts[:-1]
        if any(p in SKIP_DIRS or p.startswith(".") for p in folders) or not path.is_file():
            continue
        files.append(path)
    return files


def stack_frames(message: str, root: Path) -> list[tuple[str, int]]:
    """Hata mesajındaki proje çerçeveleri, dıştan içe (Python'daki gibi: sonuncusu en derin).
    Yığın izi içten dışa yazılır; node_modules ve proje dışı çerçeveler atlanır."""
    root = root.resolve()
    frames: list[tuple[str, int]] = []  # içten dışa
    # ts-jest derleme hataları en derindir; ilk tanı (dosyanın ilk hatası) en içte
    for match in TS_DIAGNOSTIC_RE.finditer(message):
        relative = match.group("path").removeprefix("./")
        frame = (relative, int(match.group("line")))
        if "node_modules/" not in relative and frame not in frames:
            frames.append(frame)
    for match in STACK_RE.finditer(message):
        try:
            relative = Path(match.group("path")).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            continue
        if "node_modules/" in relative or relative.startswith("node_modules"):
            continue
        frame = (relative, int(match.group("line")))
        if frame not in frames:
            frames.append(frame)
    frames.reverse()
    return frames


def source_frame(frames: list[tuple[str, int]]) -> tuple[str | None, int | None]:
    code = [frame for frame in frames if not is_test_file(frame[0])]
    if code:
        return code[-1]
    return frames[-1] if frames else (None, None)


def collect_problems(result: VerificationResult) -> list[Problem]:
    """Kırık kalan / düzeltmenin bozduğu testler, testlerin başlayamaması ve tsc hataları."""
    after = result.after
    problems: dict[tuple, Problem] = {}
    types: list[Problem] = []

    def add(kind: str, test: str | None, regression: bool) -> None:
        key_name = test or STARTUP_ERROR
        if key_name not in after.error_lines and "::" in key_name:
            # Çöken dosyanın testleri (derleme / import hatası): hata dosyanın kaydında
            key_name = key_name.split("::")[0]
        file, line = source_frame(after.frames.get(key_name, []))
        error = after.error_lines.get(key_name, "") or "bilinmeyen hata"
        key = (file, line, error)
        problem = problems.get(key)
        if problem is None:
            problem = problems[key] = Problem(
                kind, error, after.messages.get(key_name, "")[-MAX_DETAIL_CHARS:], file, line)
        if test:
            problem.tests.append(test)
        problem.regression |= regression

    def add_type(text: str, regression: bool) -> None:
        if match := TSC_PROBLEM_RE.match(text):
            types.append(Problem("type", match.group("message"), text, match.group("file"),
                                 int(match.group("line")), regression=regression))

    if after is None:
        return []
    if not after.started:
        add("startup", None, False)
    for test in result.regressions:
        add("test", test, True)
    for test in result.still_failing:
        if test.startswith("tsc: "):
            add_type(test, False)
        else:
            add("test", test, False)
    ordered = sorted(problems.values(), key=lambda p: (not p.regression, -len(p.tests)))
    for text in result.type_errors_added:
        add_type(text, True)
    # Önce düzeltmenin bozdukları, sonra testler, sonra tip hataları (sırasıyla)
    types.sort(key=lambda p: not p.regression)
    return ordered + types
