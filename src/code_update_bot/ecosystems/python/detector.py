"""Python projelerinde güncel olmayan bağımlılıkları bulur.

Plan: Hafta 1, Salı.
requirements.txt / pyproject.toml okunur, PyPI'dan son sürüm alınır.
"""

from pathlib import Path

from ...interfaces import DependencyDetector
from ...models import OutdatedDependency


class PythonDetector(DependencyDetector):
    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        raise NotImplementedError("Hafta 1 Salı: Python bağımlılık tespiti")
