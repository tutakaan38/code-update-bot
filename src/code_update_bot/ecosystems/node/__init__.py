"""Node.js/TypeScript ekosistemi.

TypeScript Compiler API bir JavaScript kütüphanesi olduğu için asıl analiz
js/ klasöründeki küçük Node programında (analyze.ts) yapılır. Buradaki Python
sınıfları o programı alt süreç olarak çalıştırıp JSON çıktısını modele çevirir.
"""

from ...interfaces import Ecosystem
from .api_diff import NodeApiDiffer
from .codemod import NodeCodemodGenerator
from .detector import NodeDetector
from .difftest import NodeDifferentialTester
from .impact import NodeImpactAnalyzer
from .lockfile import update_lockfile
from .verifier import NodeVerifier

NODE = Ecosystem(
    name="node",
    detector=NodeDetector(),
    differ=NodeApiDiffer(),
    analyzer=NodeImpactAnalyzer(),
    codemods=NodeCodemodGenerator(),
    verifier=NodeVerifier(),
    difftester=NodeDifferentialTester(),
    lockfile=update_lockfile,
)
