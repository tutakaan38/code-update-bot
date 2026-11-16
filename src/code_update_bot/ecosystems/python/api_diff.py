"""İki paket sürümü arasındaki API farkını griffe ile çıkarır.

Plan: Hafta 1, Salı.
Adımlar: iki sürümü ayrı klasörlere indir -> griffe ile statik yükle
(allow_inspection=False) -> find_breaking_changes -> gürültüyü filtrele ->
deprecation'ları ayrıca tespit et -> taşınan nesneleri eşleştir.
"""

from ...interfaces import ApiDiffer
from ...models import Change


class PythonApiDiffer(ApiDiffer):
    def diff(self, package: str, old: str, new: str) -> list[Change]:
        raise NotImplementedError("Hafta 1 Salı: Python API diff")
