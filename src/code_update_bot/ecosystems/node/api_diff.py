"""İki paket sürümünün .d.ts dosyalarını karşılaştırır.

Plan: Hafta 3, Salı.
js/analyze.ts programını `api-diff` komutuyla çalıştırır, JSON çıktısını
Change listesine çevirir.
"""

from ...interfaces import ApiDiffer
from ...models import Change


class NodeApiDiffer(ApiDiffer):
    def diff(self, package: str, old: str, new: str) -> list[Change]:
        raise NotImplementedError("Hafta 3 Salı: Node API diff")
