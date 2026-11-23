"""LLM'e ts-morph/jscodeshift dönüşümü yazdırır ve projeye uygular.

Plan: Hafta 3, Perşembe.
"""

from pathlib import Path

from ...interfaces import CodemodGenerator
from ...models import Fix, Usage


class NodeCodemodGenerator(CodemodGenerator):
    def generate_and_apply(self, project: Path, usages: list[Usage], *, llm=None,
                           refresh: bool = False, progress=None) -> list[Fix]:
        raise NotImplementedError("Hafta 3 Perşembe: Node codemod")
