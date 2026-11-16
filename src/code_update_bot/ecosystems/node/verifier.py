"""`tsc --noEmit` ve `npm test` çalıştırır.

Plan: Hafta 3, Perşembe.
"""

from pathlib import Path

from ...interfaces import Verifier
from ...models import VerificationResult


class NodeVerifier(Verifier):
    def verify(self, project: Path) -> VerificationResult:
        raise NotImplementedError("Hafta 3 Perşembe: Node doğrulama")
