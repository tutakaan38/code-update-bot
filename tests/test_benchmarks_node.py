"""benchmarks/run.py: Node test çalıştırıcılarının özet satırları (jest, vitest, node:test)."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "benchmarks"


def run_modulu():
    spec = importlib.util.spec_from_file_location("bench_run", ROOT / "run.py")
    modul = importlib.util.module_from_spec(spec)
    sys.modules["bench_run"] = modul
    spec.loader.exec_module(modul)
    return modul


def test_jest_ozeti_calisamayan_dosyalar_hata():
    r = run_modulu().parse_node_output(
        "FAIL src/tests/Embedding.test.ts\n  ● Test suite failed to run\n"
        "Test Suites: 3 failed, 3 passed, 6 total\nTests:       21 passed, 21 total\n")
    assert (r.passed, r.failed, r.errors) == (21, 0, 3)
    r = run_modulu().parse_node_output("Test Suites: 1 failed, 1 total\n"
                                       "Tests:       1 failed, 6 passed, 7 total\n")
    assert (r.passed, r.failed, r.errors) == (6, 1, 0)  # dosya, testi başarısız olduğu için


def test_vitest_ozeti():
    r = run_modulu().parse_node_output(
        "\x1b[31m FAIL \x1b[39m test/seo.test.ts\n Test Files  2 failed | 8 passed (10)\n"
        "      Tests  169 passed | 15 skipped (184)\n")
    assert (r.passed, r.failed, r.errors, r.skipped) == (169, 0, 2, 15)


def test_node_test_ozeti():
    r = run_modulu().parse_node_output("not ok 5 - x\n# tests 40\n# suites 0\n# pass 34\n"
                                       "# fail 6\n# cancelled 0\n# skipped 0\n")
    assert (r.passed, r.failed) == (34, 6)


def test_node_test_spec_ozeti():
    """Node 23+: node --test çıktısı borulu olsa da 'spec' biçiminde."""
    r = run_modulu().parse_node_output("✔ says hi (0.8ms)\n✖ tests/x.test.mjs (36ms)\n"
                                       "ℹ tests 56\nℹ suites 0\nℹ pass 55\nℹ fail 1\n"
                                       "ℹ skipped 0\n")
    assert (r.passed, r.failed) == (55, 1)
