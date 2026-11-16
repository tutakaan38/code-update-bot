"""Yeni sürümün kurulu olduğu ayrı bir venv'de pyright + pytest çalıştırır.

Plan: Hafta 2, Salı.
"""

from pathlib import Path

from ...interfaces import Verifier
from ...models import VerificationResult


class PythonVerifier(Verifier):
    def verify(self, project: Path) -> VerificationResult:
        raise NotImplementedError("Hafta 2 Salı: Python doğrulama")
