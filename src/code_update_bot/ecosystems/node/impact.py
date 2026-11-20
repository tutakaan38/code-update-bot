"""Değişikliklerin Node projesinde kullanıldığı yerleri bulur.

Plan: Hafta 3, Çarşamba.
js/analyze.ts programını `impact` komutuyla çalıştırır (ts-morph).
"""

from pathlib import Path

from ...interfaces import ImpactAnalyzer
from ...models import Change, Usage


class NodeImpactAnalyzer(ImpactAnalyzer):
    def find_usages(self, project: Path, changes: list[Change],
                    resolver=None) -> list[Usage]:
        raise NotImplementedError("Hafta 3 Çarşamba: Node etki analizi")
