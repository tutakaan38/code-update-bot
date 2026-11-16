"""Node.js/TypeScript ekosistemi.

ts-morph ve TypeScript Compiler API JavaScript kütüphaneleri olduğu için
asıl analiz js/ klasöründeki küçük Node programında yapılır. Buradaki Python
sınıfları o programı alt süreç olarak çalıştırıp JSON çıktısını modele çevirir.
"""

from ...interfaces import Ecosystem
from .api_diff import NodeApiDiffer
from .codemod import NodeCodemodGenerator
from .detector import NodeDetector
from .impact import NodeImpactAnalyzer
from .verifier import NodeVerifier

NODE = Ecosystem(
    name="node",
    detector=NodeDetector(),
    differ=NodeApiDiffer(),
    analyzer=NodeImpactAnalyzer(),
    codemods=NodeCodemodGenerator(),
    verifier=NodeVerifier(),
)
