"""LLM'e LibCST transformer yazdırır ve projeye uygular.

Plan: Hafta 2, Pazartesi-Salı.
"""

from pathlib import Path

from ...interfaces import CodemodGenerator
from ...models import Fix, Usage


class PythonCodemodGenerator(CodemodGenerator):
    def generate_and_apply(self, project: Path, usages: list[Usage]) -> list[Fix]:
        raise NotImplementedError("Hafta 2 Pazartesi: Python codemod")
