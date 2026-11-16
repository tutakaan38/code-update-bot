"""Dile özel uygulamalar. Her alt klasör bir Ecosystem nesnesi sunar."""

from ..interfaces import Ecosystem
from .node import NODE
from .python import PYTHON

ECOSYSTEMS: dict[str, Ecosystem] = {
    PYTHON.name: PYTHON,
    NODE.name: NODE,
}
