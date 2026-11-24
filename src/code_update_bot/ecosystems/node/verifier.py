"""`tsc --noEmit` ve `npm test` çalıştırır.

Plan: Hafta 3, Perşembe.
"""

from pathlib import Path

from ...interfaces import Verifier
from ...models import VerificationResult


class NodeVerifier(Verifier):
    def verify(self, project: Path, changes: dict[str, str], *, python: Path | None,
               package: str, new_version: str, old_version: str | None = None,
               test_args: list[str] | None = None, keep: bool = False,
               progress=None) -> VerificationResult:
        raise NotImplementedError("Hafta 3 Perşembe: Node doğrulama")
