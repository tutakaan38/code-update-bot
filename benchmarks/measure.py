"""Etki analizinin doğruluğunu benchmark projelerinde ölçer.

Kullanım (repo kök dizininden, önce: uv run python benchmarks/run.py):
    uv run python benchmarks/measure.py
    uv run python benchmarks/measure.py --only pydantic-yaml --show-all
    uv run python benchmarks/measure.py --changes-dir notlar/     # --notes çıktılarıyla
    uv run python benchmarks/measure.py --json olcum.json

Doğru cevap listeleri benchmarks/ground_truth/<proje>.json dosyalarında. Her madde
"bu satır yükseltmeden etkileniyor (kırılıyor ya da deprecated bir API kullanıyor)" demek.
Nasıl hazırlandıkları dosyanın "method" alanında yazıyor.

Ölçütler:
    recall              doğru cevaptaki maddelerin ne kadarı bulundu (HEDEF: >= %90)
    recall (API)        davranış maddeleri hariç: koda bakarak bulunabilecek olanlar
    precision (kesin)   botun bulduğu satırların ne kadarı gerçekten etkileniyor
    precision (geniş)   + doğru API'yi gösteren ama etkilenmeyen satırlar ("U" etiketi)

Bir madde, bot aynı dosyada [line, end_line] aralığında herhangi bir satır bulduysa bulunmuş
sayılır. Maddede "symbols" listesi varsa, o satırdaki kaydın sembolü bunlardan birini içermeli. Elle incelenmemiş (ne doğru cevapta ne "reviewed" listesinde olan) bot satırları ayrıca
listelenir; precision bu satırlar hariç hesaplanır ve sayıları raporda belirtilir.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from run import BIN, REPOS, ROOT, VENVS, load_projects

GROUND_TRUTH = ROOT / "ground_truth"
TARGET_RECALL = 0.90


@dataclass
class Result:
    name: str
    items: int = 0
    found: int = 0
    api_items: int = 0
    api_found: int = 0
    lines: int = 0  # botun bulduğu farklı satır sayısı
    correct: int = 0  # doğru cevapta
    unaffected: int = 0  # "U": doğru API, etkilenmiyor
    wrong: int = 0  # "N": yanlış eşleşme
    unreviewed: int = 0
    certain_lines: int = 0
    certain_correct: int = 0
    certain_wrong: int = 0
    missed: list[dict] = field(default_factory=list)
    unreviewed_lines: list[tuple] = field(default_factory=list)
    wrong_lines: list[tuple] = field(default_factory=list)

    @staticmethod
    def ratio(a: int, b: int) -> float | None:
        return a / b if b else None

    @property
    def recall(self):
        return self.ratio(self.found, self.items)

    @property
    def recall_api(self):
        return self.ratio(self.api_found, self.api_items)

    @property
    def precision(self):
        return self.ratio(self.correct, self.correct + self.unaffected + self.wrong)

    @property
    def precision_lenient(self):
        return self.ratio(self.correct + self.unaffected, self.correct + self.unaffected + self.wrong)

    @property
    def precision_certain(self):
        return self.ratio(self.certain_correct, self.certain_lines)


def analyze(project: dict, changes_dir: Path | None, pyright: bool) -> list[dict]:
    """Botu gerçek kullanımdaki gibi komut satırından çalıştırır."""
    name = project["name"]
    folder = REPOS / name / project.get("subdir", "")
    cmd = ["code-update-bot", "analyze", str(folder), project["library"],
           project["from_version"], project["to_version"], "--json"]
    if project["ecosystem"] == "node":
        # Node: tipler projenin kendi node_modules'undan okunur (önce run.py ile eski sürüm
        # kurulmuş olmalı; --upgrade'den sonra yeniden 'run.py --only <proje>' çalıştırın)
        cmd += ["--ecosystem", "node"]
    else:
        cmd += ["--python", str(VENVS / name / BIN / "python")]
    if changes_dir is not None:
        cmd += ["--changes", str(changes_dir / f"{name}.json")]
    if not pyright:
        cmd.append("--no-pyright")
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{name}: analyze başarısız\n{proc.stderr[-500:]}")
    return json.loads(proc.stdout)["usages"]


def measure(name: str, truth: dict, usages: list[dict]) -> Result:
    result = Result(name)
    found_lines: dict[str, set[int]] = {}
    symbols_at: dict[tuple[str, int], list[str]] = {}
    certain_lines: set[tuple[str, int]] = set()
    for usage in usages:
        found_lines.setdefault(usage["file"], set()).add(usage["line"])
        symbols_at.setdefault((usage["file"], usage["line"]), []).extend(
            [usage["change"]["symbol"], *usage.get("alternatives", [])])
        if usage["certain"]:
            certain_lines.add((usage["file"], usage["line"]))

    covered: set[tuple[str, int]] = set()
    for item in truth["items"]:
        span = range(item["line"], (item.get("end_line") or item["line"]) + 1)
        covered |= {(item["file"], line) for line in span}
        hit = any(line in found_lines.get(item["file"], ()) for line in span)
        if hit and item.get("symbols"):
            # Bu maddede sadece doğru API'yi gösteren bir kayıt sayılır (aynı satırdaki başka
            # bir eşleşme şans eseridir)
            hit = any(wanted in symbol for line in span
                      for symbol in symbols_at.get((item["file"], line), [])
                      for wanted in item["symbols"])
        result.items += 1
        result.found += hit
        if item["kind"] != "behavior":
            result.api_items += 1
            result.api_found += hit
        if not hit:
            result.missed.append(item)

    labels = {(r["file"], r["line"]): r for r in truth.get("reviewed", [])}
    snippets = {(u["file"], u["line"]): u for u in usages}
    for key in sorted({(u["file"], u["line"]) for u in usages}):
        result.lines += 1
        is_certain = key in certain_lines
        result.certain_lines += is_certain
        if key in covered:
            result.correct += 1
            result.certain_correct += is_certain
        elif key in labels:
            label = labels[key]["label"]
            if label == "U":
                result.unaffected += 1
            else:
                result.wrong += 1
                result.certain_wrong += is_certain
                result.wrong_lines.append((*key, snippets[key]["change"]["symbol"],
                                           labels[key]["reason"]))
        else:
            result.unreviewed += 1
            usage = snippets[key]
            result.unreviewed_lines.append((*key, usage["change"]["kind"],
                                            usage["change"]["symbol"], usage["certain"],
                                            usage["snippet"]))
    # incelenmemiş kesin satırlar precision(kesin) paydasından çıkarılır
    result.certain_lines -= sum(1 for line in result.unreviewed_lines if line[4])
    return result


def percent(value: float | None) -> str:
    return "   -  " if value is None else f"{100 * value:5.1f}%"


def report(results: list[Result], show_all: bool) -> None:
    print(f"\n{'proje':24} {'recall':>8} {'(API)':>8} {'prec.':>8} {'(geniş)':>8} "
          f"{'(kesin)':>8}  madde  satır  incelenmemiş")
    for r in results:
        status = "✓" if r.recall is not None and r.recall >= TARGET_RECALL else "✗"
        print(f"{status} {r.name:22} {percent(r.recall):>8} {percent(r.recall_api):>8} "
              f"{percent(r.precision):>8} {percent(r.precision_lenient):>8} "
              f"{percent(r.precision_certain):>8}  {r.found:>3}/{r.items:<3} {r.lines:>5}  "
              f"{r.unreviewed:>5}")
    total = Result("TOPLAM")
    for r in results:
        for name in ("items", "found", "api_items", "api_found", "lines", "correct",
                     "unaffected", "wrong", "unreviewed", "certain_lines", "certain_correct"):
            setattr(total, name, getattr(total, name) + getattr(r, name))
    print(f"  {'TOPLAM':22} {percent(total.recall):>8} {percent(total.recall_api):>8} "
          f"{percent(total.precision):>8} {percent(total.precision_lenient):>8} "
          f"{percent(total.precision_certain):>8}  {total.found:>3}/{total.items:<3} "
          f"{total.lines:>5}  {total.unreviewed:>5}")

    for r in results:
        if r.missed:
            print(f"\n{r.name}: kaçırılan {len(r.missed)} madde")
            for item in r.missed[: None if show_all else 15]:
                print(f"  {item['file']}:{item['line']}  [{item['kind']}] {item['api']}"
                      f"  {item.get('note', '')[:70]}")
        if r.unreviewed_lines:
            print(f"\n{r.name}: elle incelenmemiş {len(r.unreviewed_lines)} satır "
                  f"(ground_truth dosyasının 'reviewed' listesine eklenmeli)")
            for file, line, kind, symbol, certain, snippet in \
                    r.unreviewed_lines[: None if show_all else 15]:
                mark = "kesin" if certain else "olası"
                print(f"  {file}:{line}  {mark} {kind} {symbol}  | {snippet[:60]}")
        if show_all and r.wrong_lines:
            print(f"\n{r.name}: yanlış eşleşmeler ({len(r.wrong_lines)})")
            for file, line, symbol, reason in r.wrong_lines:
                print(f"  {file}:{line}  {symbol}  | {reason}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="sadece bu proje")
    parser.add_argument("--changes-dir", type=Path,
                        help="her proje için <proje>.json değişiklik listesi ('diff --output')")
    parser.add_argument("--no-pyright", action="store_true")
    parser.add_argument("--show-all", action="store_true", help="bütün listeleri göster")
    parser.add_argument("--json", type=Path, help="sonuçları JSON olarak kaydet")
    args = parser.parse_args()

    results = []
    for project in load_projects():
        name = project["name"]
        truth_file = GROUND_TRUTH / f"{name}.json"
        if (args.only and name != args.only) or not truth_file.exists():
            continue
        if not (REPOS / name).exists():
            print(f"{name}: proje indirilmemiş; önce: uv run python benchmarks/run.py --only {name}")
            continue
        print(f"{name} analiz ediliyor...", file=sys.stderr)
        truth = json.loads(truth_file.read_text(encoding="utf-8"))
        results.append(measure(name, truth, analyze(project, args.changes_dir,
                                                    not args.no_pyright)))
    report(results, args.show_all)
    if args.json:
        args.json.write_text(json.dumps([{
            "project": r.name, "recall": r.recall, "recall_api": r.recall_api,
            "precision": r.precision, "precision_lenient": r.precision_lenient,
            "precision_certain": r.precision_certain, "items": r.items, "found": r.found,
            "lines": r.lines, "unreviewed": r.unreviewed,
            "missed": [f"{m['file']}:{m['line']}" for m in r.missed],
        } for r in results], indent=2, ensure_ascii=False), encoding="utf-8")
    return 0 if all(r.recall is not None and r.recall >= TARGET_RECALL for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
