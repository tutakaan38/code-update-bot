"""Değişikliklerin Python projesinde kullanıldığı yerleri bulur.

Plan: Hafta 1, Perşembe-Cuma.
LibCST ile import/çağrı/kalıtım tespiti, pyright ile tip doğrulaması,
coverage.py ile test kapsamı.
"""

from pathlib import Path

from ...interfaces import ImpactAnalyzer
from ...models import Change, Usage


class PythonImpactAnalyzer(ImpactAnalyzer):
    def find_usages(self, project: Path, changes: list[Change]) -> list[Usage]:
        raise NotImplementedError("Hafta 1 Perşembe: Python etki analizi")
