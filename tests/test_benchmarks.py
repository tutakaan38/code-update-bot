"""benchmarks/projects.toml dosyasının yapısı doğru mu?"""

import json
import sys
import tomllib
from pathlib import Path

import pytest

PROJECTS_FILE = Path(__file__).resolve().parent.parent / "benchmarks" / "projects.toml"
REQUIRED = {
    "name", "ecosystem", "library", "from_version", "to_version", "repo", "ref", "commit",
    "upstream_after", "upgrade", "expected",
}
REQUIRED_PYTHON = {"python", "requirements", "install_mode", "test_args", "deselect"}
REQUIRED_NODE = {"subdir", "install", "tests"}


def load() -> list[dict]:
    with open(PROJECTS_FILE, "rb") as f:
        return tomllib.load(f)["project"]


def test_dort_python_dort_node_projesi_var():
    projects = load()
    python = [p for p in projects if p["ecosystem"] == "python"]
    node = [p for p in projects if p["ecosystem"] == "node"]
    assert len(python) == 4 and len(node) == 4
    assert sorted(p["library"] for p in python) == ["pydantic", "pydantic", "sqlalchemy",
                                                    "sqlalchemy"]
    assert sorted(p["library"] for p in node) == ["express", "express", "openai", "openai"]


@pytest.mark.parametrize("project", load(), ids=lambda p: p["name"])
def test_proje_kaydi_eksiksiz(project):
    assert REQUIRED <= project.keys()
    assert len(project["commit"]) == 40
    assert project["expected"]["passed"] > 0
    if project["ecosystem"] == "python":
        assert REQUIRED_PYTHON <= project.keys()
        assert project["install_mode"] in {"uv", "pip-legacy"}
    else:
        assert REQUIRED_NODE <= project.keys()
        # indirilen paketlerin kurulum betikleri çalıştırılmaz
        assert "--ignore-scripts" in project["install"]
        assert "--ignore-scripts" in project["upgrade"]
        assert all(isinstance(command, list) for command in project["tests"])


# --- Doğru cevap listeleri (ground_truth) ve ölçüm ------------------------------------------


BENCHMARKS = PROJECTS_FILE.parent
TRUTH_FILES = sorted((BENCHMARKS / "ground_truth").glob("*.json"))
KINDS = {"removed", "renamed", "signature", "deprecated", "behavior"}


def test_her_proje_icin_dogru_cevap_listesi_var():
    assert sorted(p.stem for p in TRUTH_FILES) == sorted(p["name"] for p in load())


@pytest.mark.parametrize("path", TRUTH_FILES, ids=lambda p: p.stem)
def test_dogru_cevap_dosyasi_gecerli(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["method"] and data["items"]
    seen = set()
    for item in data["items"]:
        assert {"file", "line", "api", "kind", "source"} <= item.keys()
        assert item["kind"] in KINDS
        assert item.get("end_line") is None or item["end_line"] >= item["line"]
        key = (item["file"], item["line"])
        assert key not in seen, f"aynı madde iki kez: {key}"
        seen.add(key)
    for review in data.get("reviewed", []):
        assert review["label"] in {"U", "N"} and review["reason"]
        assert (review["file"], review["line"]) not in seen, "hem doğru cevap hem inceleme etiketi"


def test_olcum_hesabi():
    # benchmarks/ bir paket değil; betiğin klasörü çalışma anında yola ekleniyor
    sys.path.insert(0, str(BENCHMARKS))
    from measure import measure

    truth = {"items": [
        {"file": "a.py", "line": 1, "api": "x", "kind": "removed"},
        {"file": "a.py", "line": 5, "end_line": 7, "api": "y", "kind": "deprecated"},
        {"file": "a.py", "line": 10, "api": "z", "kind": "behavior"},
        {"file": "a.py", "line": 20, "api": "w", "kind": "removed", "symbols": ["dogru"]},
    ], "reviewed": [{"file": "a.py", "line": 30, "label": "U", "reason": "-"},
                    {"file": "a.py", "line": 31, "label": "N", "reason": "-"}]}

    def usage(line, symbol="s", certain=True):
        return {"file": "a.py", "line": line, "certain": certain, "snippet": "",
                "change": {"kind": "removed", "symbol": symbol}, "alternatives": []}

    result = measure("p", truth, [usage(1), usage(6), usage(20, "yanlis"), usage(30),
                                  usage(31, certain=False), usage(40)])
    assert (result.found, result.items) == (2, 4)  # 1 ve 5-7 aralığı; 20'de sembol tutmuyor
    assert (result.api_found, result.api_items) == (2, 3)
    assert result.unreviewed == 1  # 40. satır hiçbir listede yok
    # 1, 6, 20 (aralıkta) doğru; 30 U; 31 N -> kesin precision: 1,6,20 / (1,6,20,30)
    assert (result.correct, result.unaffected, result.wrong) == (3, 1, 1)
    assert result.precision_certain == 3 / 4
