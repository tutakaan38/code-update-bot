"""Doğrulama döngüsü: doğrulamanın bulduğu hataları onarım işlerine çevirir.

Doğrulama başarısız olunca sorulacak soru: "Bu hata nereden geliyor ve kim düzeltmeli?"

  1. SORUNLAR    Kırık kalan / düzeltmenin bozduğu testler, testlerin hiç başlayamaması ve
                 pyright'ın yeni hataları -> (dosya, satır, hata satırı) grupları.
                 Satır: traceback'te PROJE dosyasındaki en derin çerçeve (hatanın projedeki
                 kaynağı; daha derindeki kütüphane çerçeveleri sebep değil sonuç). Test
                 dosyası olmayan bir proje çerçevesi varsa o seçilir: düzeltilecek yer testin
                 çağırdığı koddur, testin kendisi değil.
  2. EŞLE        Satır düzeltilmiş dosyadadır. Orijinal dosyaya geri eşlenir:
                   - satır değişmemişse: orijinal satır numarası
                   - satır bir codemod tarafından değiştirilmişse: o bölgenin orijinal aralığı
  3. KARAR       Satırdan sorumlu codemod birimi:
                   - değişmiş satır, LLM codemod'u   -> hata ile LLM'e yeniden sorulur
                   - değişmiş satır, hazır şablon    -> şablon bu turda çıkarılır (geri alınır)
                   - değişmemiş satır, bilinen kullanım (LLM gerekli / elle / başarısız)
                                                     -> hata ile LLM'e sorulur
                   - değişmemiş satır, kimsenin kullanımı değil (etki analizinin kaçırdığı)
                                                     -> hatadan YENİ bir birim: hedef bu satır
                 Aynı hata mesajı birden fazla satırda çıkıyorsa tek birimde toplanır.

Kararları uygulamak (LLM'e sormak, kodu yeniden uygulamak) üreticinin işidir
(codemod.py: PythonCodemodGenerator.repair).
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from ...models import VerificationResult
from .verifier import STARTUP_ERROR

TYPE_ERROR_RE = re.compile(r"^(?P<file>[^:]+\.py):(?P<line>\d+): (?P<message>.*)$")
MAX_DETAIL_CHARS = 900


@dataclass
class Problem:
    """Doğrulamanın bulduğu tek bir hata kaynağı."""

    kind: str  # "test" | "startup" | "type"
    error: str  # "sqlalchemy.exc.ArgumentError: Strings are not accepted ..."
    detail: str = ""  # traceback'ten kısa alıntı (LLM'e)
    file: str | None = None  # DÜZELTİLMİŞ dosyadaki yol (proje köküne göre)
    line: int | None = None  # düzeltilmiş dosyadaki satır
    tests: list[str] = field(default_factory=list)
    regression: bool = False  # düzeltmeden önce geçen bir testi düzeltme mi bozdu?

    def describe(self) -> str:
        where = f"{self.file}:{self.line}" if self.file else "konum bulunamadı"
        count = f", {len(self.tests)} test" if self.tests else ""
        return f"{where}{count}: {self.error[:140]}"


TEST_DIRS = {"test", "tests", "testing"}


def is_test_file(path: str) -> bool:
    """Test dosyası mı? (tests/ ya da test/ klasöründe, test_*.py, *_test.py, conftest.py)"""
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or any(part in TEST_DIRS for part in parts[:-1]))


def source_frame(frames: list[tuple[str, int]]) -> tuple[str | None, int | None]:
    """Hatanın projedeki kaynağı: traceback'teki en derin TEST OLMAYAN proje çerçevesi; yoksa
    en derin çerçeve (hata doğrudan testte, ör. assert). Hata testte görünse bile sebebi çoğu
    zaman testin çağırdığı proje kodundadır; LLM'e o satır gösterilmeli (flask-sqlalchemy)."""
    code = [frame for frame in frames if not is_test_file(frame[0])]
    if code:
        return code[-1]
    return frames[-1] if frames else (None, None)


def collect_problems(result: VerificationResult) -> list[Problem]:
    """Doğrulama sonucundaki hataları (dosya, satır, hata) gruplarına ayırır."""
    after = result.after
    problems: dict[tuple, Problem] = {}

    def add(kind: str, test: str | None, regression: bool) -> None:
        file, line = source_frame(after.frames.get(test or STARTUP_ERROR, []))
        error = after.error_lines.get(test or STARTUP_ERROR, "") or "bilinmeyen hata"
        key = (file, line, error)
        problem = problems.get(key)
        if problem is None:
            problem = problems[key] = Problem(
                kind, error, after.messages.get(test or STARTUP_ERROR, "")[-MAX_DETAIL_CHARS:],
                file, line)
        if test:
            problem.tests.append(test)
        problem.regression |= regression

    if after is None:
        return []
    if not after.started:
        add("startup", None, False)
    for test in result.regressions:
        add("test", test, True)
    for test in result.still_failing:
        add("test", test, False)
    ordered = sorted(problems.values(), key=lambda p: (not p.regression, -len(p.tests)))
    for text in result.type_errors_added:
        if match := TYPE_ERROR_RE.match(text):
            ordered.append(Problem("type", match.group("message"), text, match.group("file"),
                                   int(match.group("line")), regression=True))
    return ordered


@dataclass
class Location:
    """Düzeltilmiş dosyadaki bir satırın orijinal dosyadaki karşılığı."""

    file: str
    line: int | None = None  # satır değişmemişse orijinal satır
    changed: tuple[int, int] | None = None  # değişmişse orijinal aralık [ilk, son]


def original_location(file: str, line: int, sources: dict[str, tuple[str, str]],
                      exists) -> Location | None:
    """Düzeltilmiş dosyadaki satırı orijinal dosyaya eşler. exists(dosya) -> bool."""
    if not exists(file):
        return None
    if file not in sources:
        return Location(file, line)  # bu dosyaya dokunulmadı
    before, after = sources[file]
    matcher = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(),
                                      autojunk=False)
    index = line - 1
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if j1 <= index < j2:
            if tag == "equal":
                return Location(file, i1 + (index - j1) + 1)
            return Location(file, changed=(i1 + 1, max(i2, i1 + 1)))
    return None


def first_token_column(text: str) -> int:
    return len(text) - len(text.lstrip()) + 1


def problem_feedback(problems: list[Problem], package: str, version: str,
                     current_lines: dict[tuple[str, int], str]) -> str:
    """LLM'e geri verilecek doğrulama hatası (İngilizce, kısa ve somut)."""
    intro = (f"\n\nThe codemods were applied to a copy of the project and its tests were run "
             f"with {package} {version}. They FAIL:")
    parts = [intro]
    for problem in problems[:3]:
        tests = (f" ({len(problem.tests)} test{'s' if len(problem.tests) != 1 else ''}"
                 + (", these PASSED before the codemod: the codemod broke them"
                    if problem.regression else "") + ")") if problem.tests else ""
        where = f"{problem.file}:{problem.line}" if problem.file else "unknown location"
        parts.append(f"- {where}{tests}: {problem.error}")
        code = current_lines.get((problem.file, problem.line))
        if code is not None:
            parts.append(f"  Code at this line after the codemods: {code.strip()}")
        if problem.detail:
            excerpt = problem.detail[-600:]
            if len(problem.detail) > 600 and "\n" in excerpt:
                excerpt = excerpt.split("\n", 1)[1]  # yarım kalan ilk satırı atla
            parts.append("  Traceback excerpt:\n    " + excerpt.replace("\n", "\n    "))
    return "\n".join(parts)
