"""Değişikliklerin Node projesinde kullanıldığı yerleri bulur.

Python'daki impact.py'nin (LibCST + pyright) karşılığı. İş js/analyze.ts'in `impact`
komutunda yapılır (TypeScript Compiler API):

  1. Projenin bütün .ts/.tsx/.js/.jsx/.mjs/.cjs dosyalarıyla (node_modules, dist, build ve
     gizli klasörler hariç) bir TypeScript programı kurulur. Projenin tsconfig.json'u varsa
     ayarları kullanılır; JS dosyaları her durumda dahildir (allowJs).
  2. Tip denetleyicisi projenin KENDİ node_modules'undaki paketi görür. Her tanımlayıcı
     (import, require, çağrı, new, tip, extends, özellik erişimi) bildirimine kadar çözülür:
        req.param('id')  ->  @types/express-serve-static-core/index.d.ts#Request.param
     Bu kimlik API farkındaki (api_diff.py) değişikliğin kimliğiyle aynıysa kullanımdır.
     Böylece takma adlar, yeniden dışa aktarmalar ve değişkene atanmış nesneler de bulunur;
     tip çıkarımı sayesinde sadece isim benzerliği yetmez (Python'daki pyright adımının işini
     burada derleyicinin kendisi yapar).
  3. Silinen bir sınıfın (OpenAIApi) üyelerine erişim (openai.createChatCompletion(...)) de o
     silinmenin kullanımı sayılır.
  4. Alt sınıfta değişen bir üyeyi ezme (override) ve parametre tipine göre nesne
     özelliklerinin eşleştirilmesi (new Configuration({ apiKey })) de aranır.
  5. Tip çözülemezse (paket kurulu değil ya da alıcı 'any'), paketi içe aktaran dosyalarda
     isimle eşleştirilir ve kullanım "olası" (certain=False) işaretlenir.

Güvenlik: proje kodu çalıştırılmaz, sadece derleyici tarafından okunur.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from ...core.cache import cache_root
from ...interfaces import ImpactAnalyzer
from ...models import Change, ChangeKind, Usage
from .api_diff import NodeSymbolResolver, _require, analyzer_script, node_environment
from .known import rule_for

# Silinen/taşınan bu türlerin üyelerine erişim de kullanım sayılır: openai.createChatCompletion()
# (OpenAIApi silindi). Arayüz/tip silindiğinde ise sadece adın geçtiği yerler kırılır;
# msg.content gibi üye erişimleri tip adı değiştirilince çalışmaya devam eder.
CONTAINER_KINDS = {"class", "namespace", "enum"}


def build_targets(changes: list[Change], resolver: NodeSymbolResolver | None) -> list[dict]:
    """Değişiklik listesi -> analizcinin aradığı hedefler (kimlik, isim, üye adları)."""
    targets = []
    for index, change in enumerate(changes):
        target: dict = {"key": index, "path": change.symbol, "ids": [], "members": False,
                        "name": change.symbol.rsplit(".", 1)[-1]}
        rule = rule_for(change)
        if rule:
            target["rule"] = rule
            targets.append(target)
            continue
        entry = resolver.old_entry(change.symbol) if resolver is not None else None
        if entry is not None:
            path, data = entry
            target["path"] = path
            target["name"] = path.rsplit(".", 1)[-1]
            if data.get("id"):
                target["ids"] = [data["id"]]
            if change.kind in (ChangeKind.REMOVED, ChangeKind.RENAMED) and \
                    data.get("kind") in CONTAINER_KINDS:
                target["members"] = True
                target["member_names"] = resolver.member_names(path)
        targets.append(target)
    return targets


class NodeImpactAnalyzer(ImpactAnalyzer):
    def __init__(self, cache: Path | None = None):
        self._cache = cache
        self.context = SimpleNamespace(
            files_scanned=None, parse_errors=[], index=None,
            uncertain_hint="OLASI: alıcının tipi çözülemedi ('any' ya da paket projede kurulu "
                           "değil); isim eşleşmesi.")
        self.messages: list[str] = []

    def run_analyzer(self, project: Path, package: str, targets: list[dict]) -> dict:
        script = analyzer_script(self._cache or cache_root())
        with tempfile.TemporaryDirectory(prefix="code-update-bot-") as temp:
            targets_file = Path(temp) / "hedefler.json"
            targets_file.write_text(json.dumps(targets), encoding="utf-8")
            result = subprocess.run(
                [_require("node"), "--max-old-space-size=4096", str(script), "impact",
                 "--project", str(project), "--package", package,
                 "--targets", str(targets_file)],
                env=node_environment(), capture_output=True, text=True, timeout=1800,
                check=False,
            )
        try:
            data = json.loads(result.stdout)
        except ValueError:
            raise RuntimeError("Node analizcisi okunamayan bir çıktı verdi:\n"
                               f"{(result.stderr or result.stdout)[-2000:]}") from None
        if result.returncode != 0 or "error" in data:
            raise RuntimeError(f"Node analizcisi hata verdi: {data.get('error', result.stderr)}")
        return data

    def find_usages(self, project: Path, changes: list[Change],
                    resolver=None) -> list[Usage]:
        self.messages = []
        if not changes:
            self.context.files_scanned = 0
            return []
        usages: list[Usage] = []
        for package in sorted({c.package for c in changes}):
            subset = [c for c in changes if c.package == package]
            targets = build_targets(subset, resolver if isinstance(resolver, NodeSymbolResolver)
                                    else None)
            data = self.run_analyzer(project, package, targets)
            self.context.files_scanned = data.get("files_scanned")
            if not data.get("package_types"):
                self.messages.append(
                    f"{package} paketinin tipleri projede bulunamadı (node_modules kurulu mu?). "
                    "Kullanımlar sadece isimle eşleştirildi ve 'olası' işaretlendi; daha kesin "
                    "sonuç için önce projede 'npm install --ignore-scripts' çalıştırın.")
            for item in data.get("usages", []):
                change = subset[item["key"]]
                usages.append(Usage(
                    file=item["file"], line=item["line"], column=item["column"],
                    snippet=item["snippet"], change=change, certain=item["certain"],
                    via=item["via"], statement_line=item.get("statement_line", item["line"]),
                    receiver_type=item.get("receiver_type") or "",
                    alternatives=item.get("alternatives") or [],
                ))
        usages.sort(key=lambda u: (u.file, u.line, u.column, u.change.symbol))
        return usages
