"""Node projelerinde güncel olmayan bağımlılıkları bulur.

Plan: Hafta 3, Pazartesi.
package.json okunur, npm registry'den son sürüm alınır.
"""

from pathlib import Path

from ...interfaces import DependencyDetector
from ...models import DependencyUpdate, OutdatedDependency


class NodeDetector(DependencyDetector):
    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        raise NotImplementedError("Hafta 3 Pazartesi: Node bağımlılık tespiti")

    def update_declarations(self, project: Path, package: str,
                            version: str) -> DependencyUpdate:
        raise NotImplementedError("Hafta 3 Pazartesi: package.json güncelleme")
