"""benchmarks/projects.toml dosyasının yapısı doğru mu?"""

import tomllib
from pathlib import Path

import pytest

PROJECTS_FILE = Path(__file__).resolve().parent.parent / "benchmarks" / "projects.toml"
REQUIRED = {
    "name", "ecosystem", "library", "from_version", "to_version", "repo", "ref", "commit",
    "upstream_after", "python", "requirements", "install_mode", "upgrade", "test_args",
    "deselect", "expected",
}


def load() -> list[dict]:
    with open(PROJECTS_FILE, "rb") as f:
        return tomllib.load(f)["project"]


def test_dort_python_projesi_var():
    projects = load()
    assert len(projects) == 4
    assert sorted(p["library"] for p in projects) == ["pydantic", "pydantic", "sqlalchemy", "sqlalchemy"]


@pytest.mark.parametrize("project", load(), ids=lambda p: p["name"])
def test_proje_kaydi_eksiksiz(project):
    assert REQUIRED <= project.keys()
    assert len(project["commit"]) == 40
    assert project["install_mode"] in {"uv", "pip-legacy"}
    assert project["expected"]["passed"] > 0
