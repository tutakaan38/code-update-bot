"""Benchmark projelerini indirir, kurar ve testlerini çalıştırır.

Python projeleri benchmarks/.venvs/ altında kendi sanal ortamlarına, Node projeleri kendi
klasörlerindeki node_modules'e kurulur (npm/pnpm, kurulum betikleri ÇALIŞTIRILMADAN).

Kullanım (repo kök dizininden):
    uv run python benchmarks/run.py                 # eski kütüphaneyle (testler geçmeli)
    uv run python benchmarks/run.py --upgrade       # yeni kütüphaneyle (testler kırılmalı)
    uv run python benchmarks/run.py --only pydantic-yaml
    uv run python benchmarks/run.py --fresh         # ortamları sıfırdan kurar
    uv run python benchmarks/run.py --ecosystem node  # sadece Node projeleri

Projeler benchmarks/repos/ altına indirilir, her biri benchmarks/.venvs/ altında kendi
sanal ortamına kurulur. İki klasör de .gitignore'da; repoya girmez.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPOS = ROOT / "repos"
VENVS = ROOT / ".venvs"
BIN = "Scripts" if os.name == "nt" else "bin"
SUMMARY_RE = re.compile(r"\d+ (passed|failed|errors?|skipped|deselected)")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TS_ERROR_RE = re.compile(r"error TS\d+:")


@dataclass
class TestResult:
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    xfailed: int = 0
    returncode: int = 0
    summary: str = ""
    type_errors: int | None = None  # Node: tip denetimi hata sayısı (tsc)


def load_projects() -> list[dict]:
    with open(ROOT / "projects.toml", "rb") as f:
        return tomllib.load(f)["project"]


def run(cmd: list, cwd: Path | None = None, env: dict | None = None) -> None:
    """Komutu çalıştırır; hata olursa çıktısını gösterip durur."""
    cmd = [str(c) for c in cmd]
    result = subprocess.run(cmd, check=False, cwd=cwd, env=env, text=True,
                            capture_output=True)
    if result.returncode != 0:
        print(f"\n  HATA: {' '.join(cmd)}\n{result.stdout}{result.stderr}")
        raise SystemExit(1)


def clone(project: dict) -> Path:
    """Projeyi sabit commit'te indirir (zaten varsa ve doğru commit'teyse atlar)."""
    dest = REPOS / project["name"]
    if dest.exists():
        head = subprocess.run(
            ["git", "-C", str(dest), "rev-parse", "HEAD"], check=False, text=True,
            capture_output=True
        ).stdout.strip()
        if head == project["commit"]:
            return dest
        shutil.rmtree(dest)
    REPOS.mkdir(exist_ok=True)
    print(f"  indiriliyor: {project['repo']} @ {project['ref'][:12]}")
    if SHA_RE.match(project["ref"]):
        # Etiketi olmayan commit: sadece o commit indirilir (GitHub SHA ile fetch'e izin verir)
        run(["git", "init", "--quiet", dest])
        run(["git", "-C", dest, "fetch", "--quiet", "--depth", "1", project["repo"],
             project["ref"]])
        run(["git", "-C", dest, "-c", "advice.detachedHead=false", "checkout", "--quiet",
             "FETCH_HEAD"])
    else:
        run(["git", "-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1",
             "--branch", project["ref"], project["repo"], dest])
    head = subprocess.run(
        ["git", "-C", str(dest), "rev-parse", "HEAD"], check=False, text=True,
            capture_output=True
    ).stdout.strip()
    if head != project["commit"]:
        raise SystemExit(f"  HATA: {project['ref']} beklenen commit'i göstermiyor ({head})")
    return dest


def setup_env(project: dict, repo: Path, upgrade: bool, fresh: bool) -> Path:
    """Projeye özel sanal ortamı kurar ve Python yolunu döner."""
    if shutil.which("uv") is None:
        raise SystemExit("  HATA: Python projeleri için uv gerekli")
    venv = VENVS / project["name"]
    python = venv / BIN / "python"
    if fresh and venv.exists():
        shutil.rmtree(venv)
    if not python.exists():
        print(f"  sanal ortam: Python {project['python']}")
        run(["uv", "venv", "--quiet", "--python", project["python"], venv])

    # Kurulum her seferinde yapılır; --upgrade sonrası eski sürüme geri dönmeyi de sağlar.
    if project["install_mode"] == "uv":
        # Proje, sabitlenen sürümlerle birlikte tek seferde çözülür: projenin kendi
        # bağımlılıkları da gelir ama requirements'taki sürümler korunur.
        run(["uv", "pip", "install", "--quiet", "--python", python,
             *project["requirements"], "-e", repo])
    elif project["install_mode"] == "pip-legacy":
        # Bağımlılıkların hepsi requirements'ta (projenin kilit dosyasından); proje
        # dönemin poetry-core sürümüyle, bağımlılıksız kurulur.
        run(["uv", "pip", "install", "--quiet", "--python", python,
             *project["requirements"], "pip", "poetry-core==1.4.0"])
        run([python, "-m", "pip", "install", "--quiet", "--no-build-isolation", "--no-deps",
             "-e", repo])
    else:
        raise SystemExit(f"  HATA: bilinmeyen install_mode: {project['install_mode']}")

    if upgrade:
        print(f"  yükseltiliyor: {' '.join(project['upgrade'])}")
        run(["uv", "pip", "install", "--quiet", "--python", python, *project["upgrade"]])
    return python


def run_tests(project: dict, repo: Path, python: Path) -> TestResult:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["VIRTUAL_ENV"] = str(python.parent.parent)
    env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
    cmd = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *project["test_args"]]
    for test_id in project["deselect"]:
        cmd += ["--deselect", test_id]
    proc = subprocess.run([str(c) for c in cmd], check=False, cwd=repo, env=env, text=True,
                          capture_output=True)
    # pytest'in özet satırı: "12 passed, 2 skipped in 0.3s" gibi
    out_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    summary = next((ln for ln in reversed(out_lines) if SUMMARY_RE.search(ln)), None)
    if summary is None:
        # Testler hiç başlayamadı (ör. import sırasında hata). Bu durumda pytest hatayı
        # stderr'e yazar; son hata satırı gösterilir.
        all_lines = out_lines + [ln for ln in proc.stderr.splitlines() if ln.strip()]
        errors = [ln[1:].strip() for ln in all_lines if ln.startswith("E ") and "Error" in ln]
        last = errors[-1] if errors else (all_lines[-1] if all_lines else "çıktı yok")
        summary = f"testler başlayamadı: {last}"
    result = TestResult(returncode=proc.returncode, summary=summary)
    for count, word in re.findall(r"(\d+) (passed|failed|errors?|skipped|xfailed)", summary):
        field = "errors" if word.startswith("error") else word
        setattr(result, field, int(count))
    return result


# --------------------------------------------------------------------------------------
# Node.js
# --------------------------------------------------------------------------------------


def node_command(command: list[str], repo: Path) -> list[str]:
    return [c.replace("{repo}", str(repo)).replace("{bench}", str(ROOT)) for c in command]


def node_env() -> dict:
    env = dict(os.environ)
    env["CI"] = "1"  # vitest/jest izleme kipine girmesin, renkler kapalı
    env["FORCE_COLOR"] = "0"
    env.pop("NODE_OPTIONS", None)
    return env


def setup_node(project: dict, repo: Path, upgrade: bool, fresh: bool) -> Path:
    """Bağımlılıkları kurar (kurulum betikleri çalışmadan) ve proje klasörünü döner."""
    workdir = repo / project.get("subdir", "")
    if shutil.which("node") is None or shutil.which("npm") is None:
        raise SystemExit("  HATA: Node projeleri için node ve npm gerekli")
    # Bir önceki --upgrade (ör. pnpm add) package.json'ı değiştirmiş olabilir
    run(["git", "-C", repo, "checkout", "--quiet", "--", "."])
    if fresh:
        for modules in repo.rglob("node_modules"):
            if modules.is_dir() and "node_modules" not in modules.parent.parts:
                shutil.rmtree(modules, ignore_errors=True)
    print(f"  kurulum: {' '.join(project['install'][:3])} ...")
    run(node_command(project["install"], repo), cwd=workdir, env=node_env())
    if upgrade:
        print(f"  yükseltiliyor: {' '.join(a for a in project['upgrade'] if '@' in a)}")
        run(node_command(project["upgrade"], repo), cwd=workdir, env=node_env())
    return workdir


def parse_node_output(text: str) -> TestResult:
    """jest, vitest ve node:test özetlerini okur. Çalışamayan test dosyaları (derleme ya da
    import hatası) "errors" sayılır."""
    result = TestResult()
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    jest = re.search(r"^Tests:\s+(.*)$", text, re.MULTILINE)
    suites = re.search(r"^Test Suites:\s+(.*)$", text, re.MULTILINE)
    vitest = re.search(r"^\s*Tests\s+(\d+ .*)$", text, re.MULTILINE)
    files = re.search(r"^\s*Test Files\s+(\d+ .*)$", text, re.MULTILINE)
    if jest or suites:
        for count, word in re.findall(r"(\d+) (passed|failed|skipped|todo)", jest.group(1)
                                      if jest else ""):
            if word in ("passed", "failed", "skipped"):
                setattr(result, word, getattr(result, word) + int(count))
        if suites and (m := re.search(r"(\d+) failed", suites.group(1))):
            # Çalışamayan dosyalar (ör. ts-jest derleme hatası) testlerde görünmez
            result.errors += max(0, int(m.group(1)) - result.failed)
    elif vitest or files:
        for count, word in re.findall(r"(\d+) (passed|failed|skipped)", vitest.group(1)
                                      if vitest else ""):
            setattr(result, word, getattr(result, word) + int(count))
        if files and (m := re.search(r"(\d+) failed", files.group(1))):
            result.errors += max(0, int(m.group(1)) - result.failed)
    else:
        # node --test: Node 22'ye kadar TAP ("# pass 55"), Node 23+ spec ("ℹ pass 55")
        for word, field in (("pass", "passed"), ("fail", "failed"), ("skipped", "skipped")):
            if m := re.search(rf"^(?:#|ℹ) {word} (\d+)$", text, re.MULTILINE):
                setattr(result, field, int(m.group(1)))
    return result


def run_node_tests(project: dict, repo: Path, workdir: Path) -> TestResult:
    total = TestResult()
    for command in project["tests"]:
        proc = subprocess.run(node_command(command, repo), check=False, cwd=workdir,
                              env=node_env(), text=True, capture_output=True)
        part = parse_node_output(proc.stdout + "\n" + proc.stderr)
        if not any((part.passed, part.failed, part.errors, part.skipped)):
            # Test çalıştırıcısı hiç başlayamadı
            part.errors = 1
        for field in ("passed", "failed", "errors", "skipped"):
            setattr(total, field, getattr(total, field) + getattr(part, field))
        total.returncode = total.returncode or proc.returncode
    if project.get("typecheck"):
        proc = subprocess.run(node_command(project["typecheck"], repo), check=False,
                              cwd=workdir, env=node_env(), text=True, capture_output=True)
        total.type_errors = len(TS_ERROR_RE.findall(proc.stdout + proc.stderr))
    parts = [f"{getattr(total, f)} {w}" for f, w in (("passed", "passed"),
             ("failed", "failed"), ("errors", "test dosyası çalışamadı"),
             ("skipped", "skipped")) if getattr(total, f)]
    if total.type_errors is not None:
        parts.append(f"{total.type_errors} tip hatası")
    total.summary = ", ".join(parts) or "test yok"
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upgrade", action="store_true", help="yeni kütüphane sürümüyle çalıştır")
    parser.add_argument("--only", help="sadece bu projeyi çalıştır")
    parser.add_argument("--fresh", action="store_true", help="sanal ortamları sıfırdan kur")
    parser.add_argument("--ecosystem", choices=["python", "node"],
                        help="sadece bu ekosistemin projeleri")
    args = parser.parse_args()

    if shutil.which("git") is None:
        print("Bu betik için git gerekli (Python projeleri için uv, Node projeleri için node).")
        return 1

    projects = [p for p in load_projects() if args.only in (None, p["name"])
                and args.ecosystem in (None, p["ecosystem"])]
    if not projects:
        print(f"Proje bulunamadı: {args.only}")
        return 1

    mode = "YENİ sürüm (kırılmalı)" if args.upgrade else "ESKİ sürüm (geçmeli)"
    rows = []
    for project in projects:
        print(f"\n== {project['name']} ({project['library']}) - {mode}")
        repo = clone(project)
        if project["ecosystem"] == "node":
            workdir = setup_node(project, repo, args.upgrade, args.fresh)
            result = run_node_tests(project, repo, workdir)
        else:
            python = setup_env(project, repo, args.upgrade, args.fresh)
            result = run_tests(project, repo, python)
        print(f"  sonuç: {result.summary}")

        expected_types = project["expected"].get("type_errors", 0)
        broken = bool(result.returncode != 0 or result.failed or result.errors or (
            result.type_errors is not None and result.type_errors > expected_types))
        if args.upgrade:
            ok = broken
        else:
            ok = not (result.failed or result.errors) and all(
                getattr(result, k) == v for k, v in project["expected"].items()
            )
        rows.append((project["name"], result, ok))

    print(f"\n{'=' * 72}\nÖZET - {mode}\n{'=' * 72}")
    for name, result, ok in rows:
        mark = "OK " if ok else "!! "
        print(f"{mark} {name:24} {result.summary}")
    if args.upgrade:
        print("\nOK = proje yeni sürümle kırılıyor (botun düzeltmesi gereken durum).")
    else:
        print("\nOK = testler beklenen sayıda geçti (projects.toml -> expected).")
    return 0 if all(ok for _, _, ok in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
