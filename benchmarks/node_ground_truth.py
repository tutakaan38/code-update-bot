"""Node benchmark projeleri için doğru cevap listelerini (ground_truth/<proje>.json) üretir.

Kullanım (repo kök dizininden, önce: uv run python benchmarks/run.py --ecosystem node):
    uv run python benchmarks/node_ground_truth.py
    uv run python benchmarks/node_ground_truth.py --only job-radar

İki yöntem (proje başına aşağıdaki RULES tablosunda):

  upstream  Projenin kendi geliştiricilerinin geçiş commit'i (projects.toml: commit ->
            upstream_after) inceleniyor: eski dosyada değişen ya da silinen her blok bir
            madde ([line, end_line] aralığı). Sadece satır EKLENEN yerlerde eklemenin hemen üstündeki satır alınıyor
            (ör. `const app = express();` satırından sonra eklenen sorgu ayrıştırıcı ayarı).
            Testler, kilit dosyaları ve package.json hariç: bot bunları ayrıca ele alıyor.
  pattern   Geçiş rehberindeki kaldırılan API adları eski kodda aranıyor. Upstream geçişi
            ilgisiz büyük bir yeniden düzenlemeyle birlikte yapıldıysa (opencommit v3.1.0)
            commit'in tamamı doğru cevap olamaz.

Dosya yolları projenin package.json klasörüne (subdir) göre: bot o klasörü analiz ediyor.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

from run import REPOS, ROOT, load_projects

GROUND_TRUTH = ROOT / "ground_truth"
SOURCE = re.compile(r"\.(ts|tsx|mts|cts|js|jsx|mjs|cjs)$")
TEST = re.compile(r"(^|/)(tests?|__tests__|__mocks__)/|\.(test|spec)\.[cm]?[jt]sx?$")

# openai-node v3 -> v4 geçiş rehberi (openai/openai-node #217): kaldırılan sınıflar, tipler ve
# metotlar. v4'te istemci tek bir OpenAI sınıfı; cevaplar .data sarmalayıcısı olmadan geliyor.
OPENAI_V3 = re.compile(
    r"\b(OpenAIApi|ConfigurationParameters|ChatCompletionRequestMessage(RoleEnum)?|"
    r"ChatCompletionResponseMessage(RoleEnum)?|CreateChatCompletionRequest|"
    r"CreateChatCompletionResponse|CreateCompletionRequest|CreateCompletionResponse|"
    r"CreateEmbeddingRequest|CreateEmbeddingResponse|ChatCompletionFunctions|"
    r"createChatCompletion|createCompletion|createEmbedding|createImage|"
    r"createTranscription|createModeration)\b"
    r"|\bConfiguration\b(?=.*\bopenai\b)|\bConfiguration\s+as\s+\w+"
)

RULES = {
    # express 4 -> 5: yol kalıbı sözdizimi, req.body, hata işleyici, app.listen: çalışma anı
    # davranışı (tiplerden görünmüyor) -> "behavior"
    "agent-viewer": {"method": "upstream", "paths": ["server/"], "kind": "behavior"},
    "job-radar": {"method": "upstream", "paths": ["backend/src/"], "kind": "behavior"},
    "llamaindex-ts": {"method": "upstream", "paths": ["packages/core/src/"], "kind": "removed",
                      # v3'ün axios'u yerine fetch kullanmak için yazılmış adaptör: geçişte
                      # dosya bütünüyle silindi; 250 satırın her biri ayrı madde olmasın
                      "exclude": ["packages/core/src/llm/fetchAdapter"]},
    "opencommit": {"method": "pattern", "paths": ["src/"], "pattern": OPENAI_V3,
                   "api": "openai v3 API'si (Configuration, OpenAIApi, ChatCompletion... tipleri)"},
}

# Hafta 3 Çarşamba: botun bulduğu ama yukarıdaki yöntemin kaçırdığı satırlar, elle incelenip
# doğru cevaba eklendi (source = "inceleme"). Etkilenmeyen bot satırları için "reviewed"
# etiketleri (U: doğru API ama satır etkilenmiyor, N: yanlış eşleşme) de burada tutulur.
EXTRA_ITEMS = {
    "opencommit": [
        {"file": "src/engine/openAi.ts", "line": 68, "api": "Configuration", "kind": "removed",
         "note": "new OpenAiApiConfiguration(  (Configuration'ın takma adı: kalıp bunu "
                 "göremiyor)", "source": "inceleme"},
        {"file": "src/engine/openAi.ts", "line": 75, "api": "Configuration", "kind": "removed",
         "note": "this.openAiApiConfiguration.basePath = basePath;  (silinen sınıfın üyesi)",
         "source": "inceleme"},
        {"file": "test/unit/gemini.test.ts", "line": 2, "api": "ChatCompletionRequestMessage",
         "kind": "removed", "note": "import { ChatCompletionRequestMessage } from 'openai';  "
         "(test dosyası: kalıp testleri kapsamıyordu)", "source": "inceleme"},
        {"file": "test/unit/gemini.test.ts", "line": 93, "api": "ChatCompletionRequestMessage",
         "kind": "removed", "note": "const messages: ChatCompletionRequestMessage[] = [",
         "source": "inceleme"},
    ],
}
REVIEWED: dict[str, list[dict]] = {}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True).stdout


def ensure_commit(repo: Path, url: str, sha: str) -> None:
    try:
        git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    except subprocess.CalledProcessError:
        git(repo, "fetch", "--quiet", "--depth", "2", url, sha)


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def upstream_items(repo: Path, project: dict, rule: dict) -> list[dict]:
    ensure_commit(repo, project["repo"], project["upstream_after"])
    subdir = project.get("subdir", "")
    prefix = subdir + "/" if subdir else ""
    diff = git(repo, "diff", "--unified=0", "--no-color", project["commit"],
               project["upstream_after"], "--", *rule["paths"])
    items, file, old_lines = [], None, []
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[4:].removeprefix("a/")
            keep = (path != "/dev/null" and SOURCE.search(path) and not TEST.search(path)
                    and not any(path.startswith(e) for e in rule.get("exclude", [])))
            file = path if keep else None
            if file:
                old_lines = (repo / file).read_text(encoding="utf-8").splitlines()
            continue
        match = HUNK.match(line)
        if not match or file is None:
            continue
        start, count = int(match.group(1)), int(match.group(2) or 1)
        lines = range(start, start + count) if count else [max(start, 1)]
        # Bir değişiklik bloğu (hunk) = bir madde: silinen 40 satırlık yardımcı fonksiyon 40
        # madde değil. Bot bloğun herhangi bir satırını bulursa madde bulunmuş sayılır.
        meaningful = [n for n in lines if n <= len(old_lines) and _code(old_lines[n - 1])]
        if not meaningful:
            continue  # sadece boş satır / yorum değişmiş
        note = old_lines[meaningful[0] - 1].strip()[:120]
        item = {"file": file.removeprefix(prefix), "line": meaningful[0],
                "api": project["library"], "kind": rule["kind"],
                "note": note if count else f"[altına satır eklendi] {note}",
                "source": "upstream"}
        if meaningful[-1] != meaningful[0]:
            item["end_line"] = meaningful[-1]
        items.append(item)
    return items


def _code(line: str) -> bool:
    """Boş ya da yorum satırı değil mi? (yorum değişikliği davranışı değiştirmez)"""
    text = line.strip()
    return bool(text) and not text.startswith(("//", "/*", "*", "- http"))


def pattern_items(repo: Path, project: dict, rule: dict) -> list[dict]:
    subdir = repo / project.get("subdir", "")
    items = []
    for folder in rule["paths"]:
        for path in sorted((subdir / folder).rglob("*")):
            relative = path.relative_to(subdir).as_posix()
            if not SOURCE.search(path.name) or TEST.search(relative) \
                    or "node_modules" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "openai" not in text:
                continue  # kalıplar bu kütüphanenin API'si; ilgisiz dosyalardaki aynı adlar değil
            for number, line in enumerate(text.splitlines(), 1):
                if match := rule["pattern"].search(line):
                    items.append({"file": relative, "line": number,
                                  "api": match.group(0).strip(), "kind": "removed",
                                  "note": line.strip()[:120], "source": "pattern"})
    return items


METHOD_TEXT = {
    "upstream": ("Upstream geçiş commit'i ({commit} -> {after}): eski dosyada değişen/silinen "
                 "her blok bir madde (line-end_line); sadece ekleme yapılan yerlerde bir üstteki "
                 "satır. Testler, kilit "
                 "dosyaları, package.json ve yorum satırları hariç."),
    "pattern": ("Geçiş rehberi kalıpları: {api} eski kodda arandı (openai'ı import eden "
                "kaynak dosyaları, testler hariç). Upstream geçişi ilgisiz bir yeniden "
                "düzenlemeyle birlikte yapıldığı için commit'in tamamı kullanılmadı."),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="sadece bu proje")
    args = parser.parse_args()
    for project in load_projects():
        name = project["name"]
        if project["ecosystem"] != "node" or args.only not in (None, name) or name not in RULES:
            continue
        repo = REPOS / name
        if not repo.exists():
            print(f"{name}: indirilmemiş; önce: uv run python benchmarks/run.py --only {name}")
            continue
        rule = RULES[name]
        items = (upstream_items if rule["method"] == "upstream" else pattern_items)(
            repo, project, rule)
        items += EXTRA_ITEMS.get(name, [])
        unique = {(i["file"], i["line"]): i for i in items}
        data = {
            "project": name, "library": project["library"],
            "from": project["from_version"], "to": project["to_version"],
            "method": METHOD_TEXT[rule["method"]].format(
                commit=project["commit"][:10], after=project["upstream_after"][:10],
                api=rule.get("api", "")),
            "items": sorted(unique.values(), key=lambda i: (i["file"], i["line"])),
            "reviewed": REVIEWED.get(name, []),
        }
        GROUND_TRUTH.mkdir(exist_ok=True)
        (GROUND_TRUTH / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        files = len({i["file"] for i in data["items"]})
        print(f"{name}: {len(data['items'])} madde, {files} dosya ({rule['method']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
