"""Uçtan uca deneme: botu (`fix`) 4 benchmark projesinde çalıştırır, pydantic projelerinde
sonucu `bump-pydantic` ile kıyaslar.

Kullanım (repo kök dizininden; önce `uv run python benchmarks/run.py` ile ortamlar kurulmalı):
    uv run python benchmarks/compare.py                      # 4 proje, LLM'siz
    uv run python benchmarks/compare.py --only pydantic-yaml
    uv run python benchmarks/compare.py --llm                # ANTHROPIC_API_KEY ile
    uv run python benchmarks/compare.py --llm --max-attempts 5  # döngüde 5 deneme
    uv run python benchmarks/compare.py --skip-bot           # sadece bump-pydantic

Her proje için iki araç AYNI şekilde ölçülür: değişiklikler projenin izole kopyasına uygulanır,
yeni kütüphanenin kurulu olduğu ayrı ortamda testler çalışır (botun Verifier'ı) ve sonuç
eski sürüm / yeni sürüm (düzeltmesiz) çalıştırmalarıyla test bazında karşılaştırılır.

Ölçütler:
  değişen dosya / satır     aracın dokunduğu kod (botun ürettiği test dosyası ve bağımlılık
                            satırı hariç: bump-pydantic bunları yapmıyor)
  doğru cevap satırı        ground_truth/<proje>.json'daki "yükseltmeden etkilenen" satırlardan
                            araçların değiştirdiği
  düzelen / hâlâ kırık /    Verifier'ın test bazında sınıflandırması
  bozulan

Sonuçlar benchmarks/sonuclar/ altına yazılır (JSON + Markdown tablo; repoya girmez).
Proje kodu ve yeni kütüphane ÇALIŞIR (testler gibi).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPOS = ROOT / "repos"
VENVS = ROOT / ".venvs"
RESULTS = ROOT / "sonuclar"
BIN = "Scripts" if os.name == "nt" else "bin"
BUMP_PYDANTIC = "uvx --from bump-pydantic==0.8.0 bump-pydantic"
GENERATED_PREFIX = "test_code_update_bot_"
BOT_ENTRY = "import sys; from code_update_bot.cli import main; sys.exit(main(sys.argv[1:]))"


def load_projects() -> list[dict]:
    with open(ROOT / "projects.toml", "rb") as f:
        return tomllib.load(f)["project"]


def test_args(project: dict) -> list[str]:
    args = list(project.get("test_args", []))
    for test in project.get("deselect", []):
        args += ["--deselect", test]
    return args


def changed_lines(before: str, after: str) -> tuple[int, set[int]]:
    """(değişen satır sayısı: eklenen + silinen, orijinalde değişen/silinen satır numaraları)."""
    a, b = before.splitlines(), after.splitlines()
    count, touched = 0, set()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        count += (i2 - i1) + (j2 - j1)
        touched.update(range(i1 + 1, i2 + 1))
        if tag == "insert":
            touched.add(i1)  # eklenen satırın hemen üstü (ör. import eklendi)
    return count, touched


def code_metrics(repo: Path, changes: dict[str, str], truth: list[dict]) -> dict:
    files = {f: t for f, t in changes.items()
             if f.endswith(".py") and not Path(f).name.startswith(GENERATED_PREFIX)}
    lines, touched = 0, {}
    for file, after in files.items():
        before = (repo / file).read_text(encoding="utf-8") if (repo / file).exists() else ""
        count, numbers = changed_lines(before, after)
        lines += count
        touched[file] = numbers
    hit = [t for t in truth if t["line"] in touched.get(t["file"], set())]
    return {"files": len(files), "lines": lines, "truth_total": len(truth),
            "truth_hit": len(hit), "truth_hit_items": [f"{t['file']}:{t['line']}" for t in hit]}


def verification_metrics(v: dict | None) -> dict:
    if not v:
        return {"started": False, "summary": "doğrulanmadı"}
    after = v.get("after") or {}
    return {
        "started": bool(after.get("started")), "success": v.get("success", False),
        "summary": after.get("summary", "") or (v.get("output", "").splitlines() or [""])[0],
        "fixed": len(v.get("fixed", [])), "still_failing": len(v.get("still_failing", [])),
        "regressions": len(v.get("regressions", [])),
        "before": (v.get("before") or {}).get("summary", ""),
        "error": next(iter((after.get("error_lines") or {}).values()), "")[:200],
    }


# --------------------------------------------------------------------------------------
# Araçlar
# --------------------------------------------------------------------------------------


def run_bot(project: dict, repo: Path, python: Path, out: Path, llm: bool,
            max_attempts: int = 3) -> dict:
    cmd = [sys.executable, "-c", BOT_ENTRY, "fix", str(repo),
           "--package", project["library"], "--from", project["from_version"],
           "--to", project["to_version"], "--python", str(python), "--output-dir", str(out),
           "--test-args", shlex.join(test_args(project))]
    cmd += ["--max-attempts", str(max_attempts)]
    if not llm:
        cmd.append("--no-llm")
    started = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    seconds = time.monotonic() - started
    (out / "cikti.txt").write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr,
                                   encoding="utf-8")
    result_file = out / "sonuc.json"
    if not result_file.exists():
        raise RuntimeError(f"bot çalışmadı:\n{proc.stdout[-2000:]}{proc.stderr[-2000:]}")
    data = json.loads(result_file.read_text(encoding="utf-8"))
    changes = _changes_from_patch(repo, data.get("patch", ""))
    # Bağımlılık satırı (setup.py da olabilir) kod düzeltmesi değil: bump-pydantic bunu yapmıyor
    for file in ((data.get("dependencies") or {}).get("files") or {}):
        changes.pop(file, None)
    generated = data.get("generated_tests") or {}
    return {"data": data, "changes": changes, "seconds": round(seconds),
            "risk": (data.get("risk") or {}).get("level", ""),
            "generated_tests": generated.get("same", 0) + generated.get("changed", 0),
            "units": _unit_counts(data)}


def _unit_counts(data: dict) -> dict:
    counts: dict[str, int] = {}
    for unit in data.get("codemods", []):
        key = unit["origin"] if unit["status"] == "ready" else unit["status"]
        counts[key] = counts.get(key, 0) + 1
    return counts


def _changes_from_patch(repo: Path, patch: str) -> dict[str, str]:
    """Yamayı geçici bir kopyaya uygulayıp değişen dosyaların son hâlini okur."""
    if not patch.strip():
        return {}
    with tempfile.TemporaryDirectory(prefix="cub-compare-") as tmp:
        copy = Path(tmp) / repo.name
        shutil.copytree(repo, copy, ignore=shutil.ignore_patterns(".git", ".venv"))
        patch_file = Path(tmp) / "p.patch"
        patch_file.write_text(patch, encoding="utf-8")
        proc = subprocess.run(["git", "apply", str(patch_file)], cwd=copy,
                              capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            proc = subprocess.run(["patch", "-p1", "-i", str(patch_file)], cwd=copy,
                                  capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"yama uygulanamadı: {proc.stderr or proc.stdout}")
        files = [line[6:] for line in patch.splitlines() if line.startswith("+++ b/")]
        return {f: (copy / f).read_text(encoding="utf-8") for f in files}


def run_bump_pydantic(project: dict, repo: Path, python: Path, command: str,
                      out: Path) -> dict:
    from code_update_bot.ecosystems.python.verifier import PythonVerifier, copy_project

    with tempfile.TemporaryDirectory(prefix="cub-bump-") as tmp:
        copy = Path(tmp) / repo.name
        copy_project(repo, copy, [])
        # bump-pydantic, ayrıştırılamayan TEK bir .py dosyasında (ör. Jinja şablonu) bütün
        # çalışmayı durduruyor; bot bu dosyaları atlıyor. Kıyas adil olsun diye onlar hariç
        # tutulur (sonuca not düşülür).
        unparsable = _unparsable(copy)
        ignore = [arg for f in unparsable for arg in ("--ignore", f)]
        started = time.monotonic()
        proc = subprocess.run([*shlex.split(command), "--log-file", str(Path(tmp) / "bump.log"),
                               *ignore, "."], capture_output=True, text=True, check=False,
                              cwd=copy)  # bump-pydantic göreli yol bekliyor
        seconds = time.monotonic() - started
        (out / "cikti.txt").write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr,
                                       encoding="utf-8")
        if proc.returncode != 0:
            raise RuntimeError(f"bump-pydantic çalışmadı: {proc.stderr[-1500:]}")
        changes = {}
        for path in copy.rglob("*.py"):
            relative = path.relative_to(copy).as_posix()
            original = repo / relative
            if original.exists() and original.read_bytes() != path.read_bytes():
                changes[relative] = path.read_text(encoding="utf-8")
        todos = sum(text.count("# TODO[pydantic]") for text in changes.values())
    patch = "".join("".join(difflib.unified_diff(
        (repo / f).read_text(encoding="utf-8").splitlines(keepends=True),
        t.splitlines(keepends=True), f"a/{f}", f"b/{f}")) for f, t in sorted(changes.items()))
    (out / "duzeltme.patch").write_text(patch, encoding="utf-8")
    verification = PythonVerifier().verify(
        repo, changes, python=python, package=project["library"],
        new_version=project["to_version"], old_version=project["from_version"],
        test_args=test_args(project), progress=lambda m: print(f"    {m}", file=sys.stderr))
    from dataclasses import asdict

    data = asdict(verification)
    (out / "dogrulama.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    return {"data": {"verification": data}, "changes": changes, "seconds": round(seconds),
            "todos": todos, "ignored": unparsable}


def _unparsable(root: Path) -> list[str]:
    import ast

    bad = []
    for path in root.rglob("*.py"):
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, ValueError):
            bad.append(path.relative_to(root).as_posix())
    return sorted(bad)


# --------------------------------------------------------------------------------------
# Rapor
# --------------------------------------------------------------------------------------


def row(name: str, tool: str, result: dict, truth: list[dict], repo: Path) -> dict:
    metrics = code_metrics(repo, result["changes"], truth)
    metrics.update(verification_metrics(result["data"].get("verification")))
    metrics.update({"project": name, "tool": tool, "seconds": result["seconds"]})
    for key in ("risk", "generated_tests", "units", "todos", "ignored"):
        if key in result:
            metrics[key] = result[key]
    return metrics


def safe_row(name: str, tool: str, run, truth: list[dict], repo: Path) -> dict:
    """Bir araç çalışamazsa diğerleri devam etsin; hata satırda görünsün."""
    try:
        return row(name, tool, run(), truth, repo)
    except (RuntimeError, OSError) as e:
        return {"project": name, "tool": tool, "files": 0, "lines": 0, "truth_hit": 0,
                "truth_total": len(truth), "started": False, "seconds": 0,
                "summary": f"çalışmadı: {str(e).splitlines()[0][:120]}"}


def tests_cell(m: dict) -> str:
    if m["summary"] == "doğrulanmadı" or m["summary"].startswith("çalışmadı"):
        return m["summary"]
    if not m["started"]:
        return "başlayamadı" + (f" (`{m['error'][:70]}`)" if m.get("error") else "")
    return m["summary"]


def markdown(rows: list[dict]) -> str:
    lines = [("| Proje | Araç | Dosya | Satır | Doğru cevap satırı | Yeni sürümde testler "
              "(düzeltmeyle) | Düzelen | Hâlâ kırık | Bozulan | Süre |"),
             "|---|---|---|---|---|---|---|---|---|---|"]
    for m in rows:
        truth = f"{m['truth_hit']}/{m['truth_total']}" if m["truth_total"] else "-"
        started = m["started"]
        lines.append(
            f"| {m['project']} | {m['tool']} | {m['files']} | {m['lines']} | {truth} | "
            f"{tests_cell(m)} | {m.get('fixed', 0) if started else '-'} | "
            f"{m.get('still_failing', 0) if started else '-'} | "
            f"{m.get('regressions', 0) if started else '-'} | {m['seconds']} sn |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", action="append", help="sadece bu proje (tekrarlanabilir)")
    parser.add_argument("--llm", action="store_true",
                        help="botta LLM'i kullan (ANTHROPIC_API_KEY gerekir)")
    parser.add_argument("--bump-pydantic", default=BUMP_PYDANTIC, metavar="KOMUT",
                        help=f"bump-pydantic komutu (varsayılan: {BUMP_PYDANTIC})")
    parser.add_argument("--max-attempts", type=int, default=3, metavar="N",
                        help="botun doğrulama döngüsünde en fazla deneme (varsayılan 3)")
    parser.add_argument("--skip-bot", action="store_true")
    parser.add_argument("--skip-bump", action="store_true")
    args = parser.parse_args()

    rows = []
    stamp = time.strftime("%Y-%m-%d")
    for project in load_projects():
        if project["ecosystem"] != "python" or (args.only and project["name"] not in args.only):
            continue
        name = project["name"]
        repo, python = REPOS / name, VENVS / name / BIN / "python"
        if not python.exists():
            print(f"{name}: ortam yok; önce: uv run python benchmarks/run.py --only {name}")
            continue
        truth_file = ROOT / "ground_truth" / f"{name}.json"
        truth = json.loads(truth_file.read_text(encoding="utf-8"))["items"] \
            if truth_file.exists() else []
        if not args.skip_bot:
            print(f"{name}: bot (fix{'' if args.llm else ' --no-llm'})", flush=True)
            out = RESULTS / stamp / name / "bot"
            out.mkdir(parents=True, exist_ok=True)
            rows.append(safe_row(name, "bot" + ("" if args.llm else " (LLM'siz)"),
                                 partial(run_bot, project, repo, python, out, args.llm,
                                         args.max_attempts),
                                 truth, repo))
            print(f"  {tests_cell(rows[-1])}", flush=True)
        if project["library"] == "pydantic" and not args.skip_bump:
            print(f"{name}: bump-pydantic", flush=True)
            out = RESULTS / stamp / name / "bump-pydantic"
            out.mkdir(parents=True, exist_ok=True)
            rows.append(safe_row(name, "bump-pydantic",
                                 partial(run_bump_pydantic, project, repo, python,
                                         args.bump_pydantic, out),
                                 truth, repo))
            print(f"  {tests_cell(rows[-1])}", flush=True)
    if not rows:
        return 1
    RESULTS.joinpath(stamp).mkdir(parents=True, exist_ok=True)
    (RESULTS / stamp / "ozet.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
    table = markdown(rows)
    (RESULTS / stamp / "ozet.md").write_text(table, encoding="utf-8")
    print("\n" + table)
    print(f"Ayrıntılar: {RESULTS / stamp}/<proje>/<araç>/ (rapor.md, duzeltme.patch, ...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
