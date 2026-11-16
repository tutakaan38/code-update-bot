"""Python ekosistemi: griffe, LibCST, pyright, pytest."""

from ...interfaces import Ecosystem
from .api_diff import PythonApiDiffer
from .codemod import PythonCodemodGenerator
from .detector import PythonDetector
from .impact import PythonImpactAnalyzer
from .verifier import PythonVerifier

PYTHON = Ecosystem(
    name="python",
    detector=PythonDetector(),
    differ=PythonApiDiffer(),
    analyzer=PythonImpactAnalyzer(),
    codemods=PythonCodemodGenerator(),
    verifier=PythonVerifier(),
)
