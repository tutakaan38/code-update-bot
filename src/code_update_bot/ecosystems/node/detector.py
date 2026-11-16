"""Node projelerinde güncel olmayan bağımlılıkları bulur.

Plan: Hafta 3, Pazartesi.
package.json okunur, npm registry'den son sürüm alınır.
"""

from pathlib import Path

from ...interfaces import DependencyDetector
from ...models import OutdatedDependency


class NodeDetector(DependencyDetector):
    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        raise NotImplementedError("Hafta 3 Pazartesi: Node bağımlılık tespiti")
