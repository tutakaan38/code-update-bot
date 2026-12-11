"""Dilden bağımsız arayüzler (sözleşmeler).

Her ekosistem (ecosystems/python, ecosystems/node) bu sınıfları kendi
araçlarıyla uygular. Çekirdek kod sadece bu arayüzleri tanır.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .models import (
    Change,
    DependencyUpdate,
    DifferentialResult,
    Fix,
    OutdatedDependency,
    Usage,
    VerificationResult,
)

if TYPE_CHECKING:
    from .core.changelog import SymbolResolver


class DependencyDetector(ABC):
    @abstractmethod
    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        """Projedeki güncel olmayan bağımlılıkları döner."""

    @abstractmethod
    def update_declarations(self, project: Path, package: str,
                            version: str) -> DependencyUpdate:
        """Paketin bağımlılık dosyalarındaki aralığını yeni sürüme taşır (dosyaya YAZMAZ)."""

    def latest_version(self, package: str) -> str:
        """Paketin en son kararlı sürümü (fix komutu, --to verilmediğinde)."""
        raise NotImplementedError("Bu ekosistemde en son sürümü bulma henüz yok")

    def installed_version(self, python: Path | None, project: Path, package: str) -> str | None:
        """Projenin ortamında kurulu sürüm (fix komutu, --from verilmediğinde)."""
        raise NotImplementedError("Bu ekosistemde kurulu sürümü okuma henüz yok")


class NoTypeInformation(RuntimeError):
    """Paketin karşılaştırılabilir API bilgisi yok (ör. tip tanımı olmayan bir npm paketi).
    CLI bu durumda sürüm notlarına (changelog + LLM) düşer."""


class ApiDiffer(ABC):
    # Sürüm notu isteminde sembollerin nasıl yazılacağı (core/changelog.py)
    path_language = "Python"

    @abstractmethod
    def diff(self, package: str, old: str, new: str) -> list[Change]:
        """İki sürüm arasındaki API değişikliklerini döner."""

    # Sürüm notlarıyla birleştirme için (core/changelog.py). Zorunlu değil: bir ekosistem
    # bunları uygulamazsa --notes seçeneği o ekosistemde "henüz hazır değil" der.

    def resolver(self, package: str, old: str, new: str) -> SymbolResolver:
        """Sürüm notlarındaki sembolleri gerçek API yollarına çeviren nesne."""
        raise NotImplementedError("Bu ekosistemde sürüm notu birleştirme henüz yok")

    def import_name(self, package: str, version: str) -> str:
        """Paketin kodda kullanılan adı (SQLAlchemy -> sqlalchemy)."""
        return package

    def path_example(self, import_name: str) -> str:
        """Sürüm notu isteminde örnek sembol yolu."""
        return f"{import_name}.BaseModel.dict"

    def repository_url(self, package: str) -> str | None:
        """Paketin kaynak deposu (sürüm notlarını bulmak için); bilinmiyorsa None."""
        return None


class ImpactAnalyzer(ABC):
    @abstractmethod
    def find_usages(self, project: Path, changes: list[Change],
                    resolver: SymbolResolver | None = None) -> list[Usage]:
        """Değişikliklerin projede kullanıldığı yerleri döner.

        resolver: takma ad yollarını asıl yollara çevirir (pydantic.BaseModel ->
        pydantic.main.BaseModel). Verilmezse sadece birebir aynı yollar eşleşir.
        """

    # Aşağıdakiler zorunlu değil; uygulanmayan ekosistemde atlanır / "henüz yok" der.

    def verify_types(self, project: Path, usages: list[Usage],
                     python: Path | None = None) -> list[Usage]:
        """Belirsiz kullanımları tip denetleyicisiyle doğrular veya eler."""
        return usages

    def add_coverage(self, project: Path, usages: list[Usage], *, python: Path | None = None,
                     coverage_file: Path | None = None,
                     test_args: list[str] | None = None) -> list[Usage]:
        """Her kullanımın testlerde çalışıp çalışmadığını (covered_by_tests) doldurur."""
        raise NotImplementedError("Bu ekosistemde test kapsamı henüz yok")


class CodemodGenerator(ABC):
    @abstractmethod
    def generate_and_apply(self, project: Path, usages: list[Usage], *, llm=None,
                           refresh: bool = False, progress=None) -> list[Fix]:
        """Her değişiklik için codemod üretir (veya önbellekten alır), kullanımlara uygular ve
        düzeltmeleri diff olarak döner. Proje dosyalarına YAZMAZ.

        llm: LLM istemcisi döndüren fonksiyon (gerektiğinde çağrılır) ya da None (sadece hazır
        şablonlar). refresh: önbelleği yok say, yeniden üret.
        """


class Verifier(ABC):
    @abstractmethod
    def verify(self, project: Path, changes: dict[str, str], *, python: Path | None,
               package: str, new_version: str, old_version: str | None = None,
               test_args: list[str] | None = None, keep: bool = False,
               progress=None) -> VerificationResult:
        """Projenin izole bir kopyasında, kütüphanenin yeni sürümüyle tip kontrolü ve testleri
        çalıştırır; sonucu düzeltmesiz hâliyle karşılaştırır. Proje dosyalarına YAZMAZ.

        changes: proje köküne göre yol -> düzeltilmiş içerik. python: projenin bugünkü
        ortamı (eski sürüm). old_version: verilirse ortamda gerçekten bu sürümün kurulu
        olduğu kontrol edilir. keep: izole kopyayı silme (incelemek için).
        """


class DifferentialTester(ABC):
    @abstractmethod
    def compare(self, project: Path, usages: list[Usage], changes: dict[str, str], *,
                python: Path | None, package: str, old_version: str, new_version: str,
                llm=None, examples: int = 30, keep: bool = False,
                progress=None) -> DifferentialResult:
        """Etkilenen saf fonksiyonları aynı girdilerle eski sürüm (orijinal kod) ve yeni sürüm
        (düzeltilmiş kod) altında çağırıp sonuçları karşılaştırır. Proje dosyalarına YAZMAZ.

        changes: düzeltilmiş dosyalar (yol -> içerik). llm: girdi stratejileri için LLM
        istemcisi döndüren fonksiyon (None: tip açıklamalarından)."""


@dataclass(frozen=True)
class Ecosystem:
    """Bir dilin (Python, Node) bütün bileşenlerini bir arada tutar."""

    name: str
    detector: DependencyDetector
    differ: ApiDiffer
    analyzer: ImpactAnalyzer
    codemods: CodemodGenerator
    verifier: Verifier
    difftester: DifferentialTester | None = None
    # Kilit dosyasını yeni bağımlılık satırına göre günceller (PR için):
    # (proje klasörü, paket, sürüm) -> (değişen dosyalar, not). Yoksa PR'da elle yapılacak iş.
    lockfile: Callable[[Path, str, str], tuple[list[Path], str]] | None = None
