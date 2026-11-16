"""Her ekosistemin bütün bileşenleri doğru arayüzü uyguluyor mu?"""

import pytest

from code_update_bot.ecosystems import ECOSYSTEMS
from code_update_bot.interfaces import (
    ApiDiffer,
    CodemodGenerator,
    DependencyDetector,
    ImpactAnalyzer,
    Verifier,
)


def test_iki_ekosistem_de_kayitli():
    assert set(ECOSYSTEMS) == {"python", "node"}


@pytest.mark.parametrize("name", ["python", "node"])
def test_bilesenler_dogru_arayuzu_uyguluyor(name):
    eco = ECOSYSTEMS[name]
    assert isinstance(eco.detector, DependencyDetector)
    assert isinstance(eco.differ, ApiDiffer)
    assert isinstance(eco.analyzer, ImpactAnalyzer)
    assert isinstance(eco.codemods, CodemodGenerator)
    assert isinstance(eco.verifier, Verifier)
