"""Dilden bağımsız arayüzler (sözleşmeler).

Her ekosistem (ecosystems/python, ecosystems/node) bu sınıfları kendi
araçlarıyla uygular. Çekirdek kod sadece bu arayüzleri tanır.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from .models import Change, Fix, OutdatedDependency, Usage, VerificationResult


class DependencyDetector(ABC):
    @abstractmethod
    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        """Projedeki güncel olmayan bağımlılıkları döner."""


class ApiDiffer(ABC):
    @abstractmethod
    def diff(self, package: str, old: str, new: str) -> list[Change]:
        """İki sürüm arasındaki API değişikliklerini döner."""


class ImpactAnalyzer(ABC):
    @abstractmethod
    def find_usages(self, project: Path, changes: list[Change]) -> list[Usage]:
        """Değişikliklerin projede kullanıldığı yerleri döner."""


class CodemodGenerator(ABC):
    @abstractmethod
    def generate_and_apply(self, project: Path, usages: list[Usage]) -> list[Fix]:
        """Codemod üretir, uygular ve yapılan düzeltmeleri döner."""


class Verifier(ABC):
    @abstractmethod
    def verify(self, project: Path) -> VerificationResult:
        """Tip kontrolü ve testleri çalıştırır."""


@dataclass(frozen=True)
class Ecosystem:
    """Bir dilin (Python, Node) bütün bileşenlerini bir arada tutar."""

    name: str
    detector: DependencyDetector
    differ: ApiDiffer
    analyzer: ImpactAnalyzer
    codemods: CodemodGenerator
    verifier: Verifier
