"""Her kullanımın projenin testlerinde çalışıp çalışmadığını bulur (coverage.py).

Neden önemli: testlerin hiç çalıştırmadığı bir satırdaki kullanım, düzeltme yanlış olsa bile
testleri kırmaz. Yani CI yeşil yansa da o satır güvende değildir. Risk raporu bu satırları
öne çıkaracak; diferansiyel test (Hafta 2) önce bunlar için üretilecek.

İki yol:
  --coverage           : testleri coverage.py altında çalıştırır (projenin kendi Python'uyla)
  --coverage-file X    : CI'da zaten üretilmiş 'coverage json' çıktısını okur

Dikkat: --coverage projenin testlerini, yani projenin kendi kodunu çalıştırır. Bu yüzden
isteğe bağlıdır ve sadece güvendiğiniz projelerde kullanılmalıdır.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ...models import Usage

TEST_TIMEOUT = 1800


@dataclass
class FileCoverage:
    executed: set[int]
    missing: set[int]


@dataclass
class CoverageData:
    files: dict[str, FileCoverage]  # proje köküne göre yol -> satırlar
    # True: ölçümü biz --source=proje ile yaptık; raporda olmayan dosya hiç çalışmamıştır.
    # False: dışarıdan gelen dosya; neyin ölçüldüğünü bilmiyoruz.
    complete: bool = False


def default_python(project: Path) -> Path | None:
    """Projenin kendi sanal ortamı (.venv / venv) varsa onun Python'u."""
    for folder in (".venv", "venv", "env"):
        for candidate in (project / folder / "bin" / "python",
                          project / folder / "Scripts" / "python.exe"):
            if candidate.exists():
                return candidate
    return None


def parse_coverage_json(data: dict, project: Path, base: Path,
                        complete: bool = False) -> CoverageData:
    """'coverage json' çıktısını proje köküne göre yollara çevirir.
    base: dosyadaki göreli yolların neye göre yazıldığı (coverage'ın çalıştığı klasör)."""
    result: dict[str, FileCoverage] = {}
    for name, info in data.get("files", {}).items():
        path = Path(name)
        path = (path if path.is_absolute() else base / path).resolve()
        try:
            relative = path.relative_to(project).as_posix()
        except ValueError:
            continue  # proje dışı dosya
        result[relative] = FileCoverage(set(info.get("executed_lines", [])),
                                        set(info.get("missing_lines", [])))
    return CoverageData(result, complete)


def load_coverage_json(path: Path, project: Path) -> CoverageData:
    if not path.is_file():
        raise FileNotFoundError(f"Kapsam dosyası bulunamadı: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{path} bir 'coverage json' çıktısı değil: {e}") from e
    if "files" not in data:
        raise RuntimeError(f"{path} bir 'coverage json' çıktısı değil ('files' alanı yok). "
                           f"Üretmek için: coverage json -o coverage.json")
    return parse_coverage_json(data, project, project)


def _has_coverage(python: Path) -> bool:
    result = subprocess.run([str(python), "-c", "import coverage"], capture_output=True,
                            check=False)
    return result.returncode == 0


def _install_coverage(python: Path, target: Path) -> None:
    """coverage projenin ortamında yoksa, ortamı değiştirmeden geçici bir klasöre kurulur."""
    if shutil.which("uv"):
        cmd = ["uv", "pip", "install", "--quiet", "--python", str(python), "--target",
               str(target), "coverage"]
    else:
        cmd = [str(python), "-m", "pip", "install", "--quiet", "--target", str(target),
               "coverage"]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"coverage kurulamadı: {(result.stderr or result.stdout)[-300:]}")


def run_coverage(project: Path, python: Path | None, test_args: list[str]) -> CoverageData:
    """Projenin testlerini coverage altında çalıştırır ve satır bilgisini döner."""
    python = python or default_python(project) or Path(sys.executable)
    with tempfile.TemporaryDirectory(prefix="cub-coverage-") as tmp:
        workdir = Path(tmp)
        env = {**os.environ, "COVERAGE_FILE": str(workdir / ".coverage")}
        env.pop("PYTHONPATH", None)
        if not _has_coverage(python):
            _install_coverage(python, workdir / "lib")
            env["PYTHONPATH"] = str(workdir / "lib")
        print(f"Testler coverage ile çalıştırılıyor ({python})...", file=sys.stderr)
        run = subprocess.run(
            [str(python), "-m", "coverage", "run", f"--source={project}", "-m", "pytest", "-q",
             "-p", "no:cacheprovider", *test_args],
            cwd=project, env=env, capture_output=True, text=True, timeout=TEST_TIMEOUT,
            check=False,
        )
        summary = (run.stdout.strip().splitlines() or [""])[-1]
        if run.returncode not in (0, 1):  # 1 = bazı testler başarısız; kapsam yine geçerli
            hint = ""
            if run.returncode in (2, 4, 5):  # toplama hatası / kullanım hatası / test yok
                hint = ("\n  Hangi testlerin çalışacağını --test-args ile verebilirsiniz, "
                        "ör. --test-args \"tests --deselect tests/test_x.py::test_y\"")
            raise RuntimeError(f"Testler çalıştırılamadı (pytest çıkış kodu {run.returncode}): "
                               f"{summary or run.stderr.strip()[-300:]}{hint}")
        print(f"  pytest: {summary}", file=sys.stderr)
        output = workdir / "coverage.json"
        report = subprocess.run([str(python), "-m", "coverage", "json", "-q", "-i", "-o", str(output)],
                                cwd=project, env=env, capture_output=True, text=True,
                                check=False)
        if report.returncode != 0 or not output.exists():
            detail = (report.stderr or report.stdout).strip()[-300:]
            raise RuntimeError(f"coverage json üretilemedi: {detail}")
        return parse_coverage_json(json.loads(output.read_text(encoding="utf-8")), project,
                                   project, complete=True)


def is_covered(usage: Usage, data: CoverageData) -> bool | None:
    """Kullanımın bulunduğu deyim testlerde çalıştı mı?

    coverage bir deyimi ilk satırıyla kaydeder; çok satırlı bir çağrının 3. satırındaki kullanım
    için deyimin başlangıcından kullanım satırına kadar olan aralığa bakılır.
    """
    lines = data.files.get(usage.file)
    if lines is None:
        # Kendi ölçümümüzde dosya hiç görünmediyse testler onu hiç import etmemiştir
        return False if data.complete else None
    span = range(min(usage.statement_line or usage.line, usage.line), usage.line + 1)
    if any(line in lines.executed for line in span):
        return True
    if any(line in lines.missing for line in span):
        return False
    return None


def attach_coverage(usages: list[Usage], data: CoverageData) -> list[Usage]:
    for usage in usages:
        usage.covered_by_tests = is_covered(usage, data)
    return usages
