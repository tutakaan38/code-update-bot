"""Tip tanımlarında görünmeyen ama kesin bilinen davranış değişiklikleri.

API farkı (.d.ts karşılaştırması) imzaları görür, davranışı göremez. express 5'te
`app.get('*', ...)` imzası aynı kaldı ama '*' yol kalıbı artık geçersiz (path-to-regexp 8)
ve uygulama açılırken hata veriyor. Bu tür değişiklikler resmi geçiş rehberinden alınıp
burada kural olarak tutulur; etki analizi (js/analyze.ts) kuralı koda uygular.

Her kural: hangi paketin hangi major sürümünde başladığı, değişiklik kaydı ve
analyze.ts'teki eşleştirme kuralının adı.
"""

from __future__ import annotations

from dataclasses import dataclass

import nodesemver

from ...models import Change, ChangeKind


@dataclass(frozen=True)
class KnownChange:
    package: str
    major: int  # bu major sürüme geçerken başlıyor
    symbol: str
    kind: ChangeKind
    description: str
    rule: str  # analyze.ts'teki eşleştirme kuralı
    new_symbol: str | None = None


KNOWN = [
    KnownChange(
        package="express", major=5, symbol="express.route-path", kind=ChangeKind.BEHAVIOR,
        rule="route-pattern",
        description=(
            "yol kalıbı sözdizimi değişti (path-to-regexp 8): '*' adlandırılmalı ('/*splat'), "
            "isteğe bağlı parça için '?' yerine '{...}' kullanılır ('/:file{.:ext}'), düzenli "
            "ifade grupları '(...)' ve '+' artık yok. Eski kalıp uygulama açılırken hata verir."
        ),
    ),
]


def _major(version: str) -> int | None:
    try:
        return nodesemver.make_semver(version, False).major
    except (ValueError, TypeError):
        return None


def known_changes(package: str, old: str, new: str) -> list[Change]:
    """old -> new geçişinde başlayan bilinen davranış değişiklikleri."""
    old_major, new_major = _major(old), _major(new)
    if old_major is None or new_major is None:
        return []
    return [
        Change(package=package, old_version=old, new_version=new, kind=k.kind, symbol=k.symbol,
               new_symbol=k.new_symbol, description=k.description, source="known",
               confidence=1.0)
        for k in KNOWN if k.package == package and old_major < k.major <= new_major
    ]


def rule_for(change: Change) -> str | None:
    for known in KNOWN:
        if known.package == change.package and known.symbol == change.symbol:
            return known.rule
    return None


# Silinen ama birebir karşılığı olan üyeler: hazır "rename-member" şablonuyla düzeltilir
# (LLM gerekmez). Anahtar: API farkındaki sembol; değer: yeni üye adı.
KNOWN_RENAMES = {
    ("express", "express.Response.sendfile"): "sendFile",
    ("express", "express.Application.del"): "delete",
    ("express", "express.Router.del"): "delete",
}


def rename_for(change: Change) -> str | None:
    return KNOWN_RENAMES.get((change.package, change.symbol))
