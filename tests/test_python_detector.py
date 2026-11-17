"""Python bağımlılık tespiti testleri. İnternet kullanmaz: PyPI yerine sahte sürüm listeleri.

Test girdileri benchmark projelerindeki gerçek bağımlılık dosyalarından örneklendi.
"""

from pathlib import Path

import pytest
from packaging.version import Version

from code_update_bot.ecosystems.python.detector import (
    DeclaredDependency,
    PythonDetector,
    classify,
    parse_pypi_releases,
    poetry_to_specifiers,
    read_declared,
)
from code_update_bot.models import UpgradeStatus

# Sahte PyPI: paket adı -> yayınlanmış sürümler
FAKE_PYPI = {
    "pydantic": ["1.8", "1.9.0", "1.10.13", "2.0", "2.5.3"],
    "sqlalchemy": ["0.8.0", "1.0.0", "1.3.24", "1.4.52", "2.0.25"],
    "flask": ["0.10", "1.1.4", "2.1.3", "3.0.0"],
    "six": ["1.15.0", "1.16.0"],
    "autoflake": ["1.4", "1.7.8", "2.0.0", "2.2.0"],
    "httpx": ["0.20.0", "0.24.1", "0.25.0", "0.27.0"],
}


def fake_fetch(name: str) -> tuple[Version, ...]:
    if name not in FAKE_PYPI:
        raise OSError(f"{name} PyPI'da yok")
    return tuple(sorted(Version(v) for v in FAKE_PYPI[name]))


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def by_name(deps):
    return {d.name: d for d in deps}


# --- 1. OKU: dosya formatları ---------------------------------------------


def test_pep621_pyproject(tmp_path):
    # pydantic-yaml'daki gibi
    write(tmp_path / "pyproject.toml", """
[project]
name = "ornek"
dependencies = [
    "importlib_metadata",
    "pydantic>=1.8,<2",
    # "ruamel.yaml~=0.17.21",
    "deprecated~=1.2.5",
]
""")
    deps = by_name(read_declared(tmp_path))
    assert set(deps) == {"importlib-metadata", "pydantic", "deprecated"}
    assert deps["pydantic"].declared == ">=1.8,<2"  # dosyadaki haliyle
    assert deps["pydantic"].source == "pyproject.toml"


def test_poetry_pyproject(tmp_path):
    # openapi-python-client'taki gibi
    write(tmp_path / "pyproject.toml", """
[tool.poetry.dependencies]
python = "^3.8"
pydantic = "^1.6.1"
autoflake = "^1.4 || ^2.0.0"
typer = ">0.6, <0.10"
colorama = {version = "^0.4.3", markers = "sys_platform == 'nonexistent-os'"}
yerel = {path = "../yerel"}
""")
    deps = by_name(read_declared(tmp_path))
    assert "python" not in deps  # Python sürümü bağımlılık değil
    assert "colorama" not in deps  # işaretleyici bu ortamda geçerli değil
    assert "yerel" not in deps  # yerel yol: sürüm yok
    assert deps["pydantic"].declared == "^1.6.1"
    assert deps["pydantic"].allows(Version("1.10.13"))
    assert not deps["pydantic"].allows(Version("2.0"))
    assert deps["typer"].allows(Version("0.9.4"))


@pytest.mark.parametrize(("poetry", "standard"), [
    ("^1.6.1", [">=1.6.1,<2.0.0"]),
    ("^0.2.3", [">=0.2.3,<0.3.0"]),
    ("^0.0.3", [">=0.0.3,<0.0.4"]),
    ("~1.2.3", [">=1.2.3,<1.3.0"]),
    ("~1.2", [">=1.2,<1.3"]),
    ("^1.4 || ^2.0.0", [">=1.4,<2.0", ">=2.0.0,<3.0.0"]),
    (">0.6, <0.10", [">0.6,<0.10"]),
    ("1.2.3", ["==1.2.3"]),
    ("*", [""]),
])
def test_poetry_yazimi_standarda_cevrilir(poetry, standard):
    from packaging.specifiers import SpecifierSet

    assert poetry_to_specifiers(poetry) == [SpecifierSet(s) for s in standard]


def test_setup_py_calistirilmadan_okunur(tmp_path):
    # flask-sqlalchemy'deki gibi. Dosya çalıştırılsaydı hata verirdi.
    write(tmp_path / "setup.py", """
raise RuntimeError("bu dosya asla çalıştırılmamalı")
from setuptools import setup
setup(
    name="ornek",
    install_requires=["Flask>=0.10", "SQLAlchemy>=0.8.0"],
)
""")
    deps = by_name(read_declared(tmp_path))
    assert set(deps) == {"flask", "sqlalchemy"}
    assert deps["sqlalchemy"].source == "setup.py"


def test_setup_py_degiskenle_ve_setuptools_setup(tmp_path):
    write(tmp_path / "setup.py", """
import setuptools
REQUIREMENTS = ["six", "typing; python_version < '3.5'"]
setuptools.setup(name="ornek", install_requires=REQUIREMENTS)
""")
    deps = by_name(read_declared(tmp_path))
    assert set(deps) == {"six"}  # typing bu Python sürümünde geçerli değil


def test_requirements_txt(tmp_path):
    write(tmp_path / "requirements.txt", """
# yorum satırı
-r base.txt
-e .
--index-url https://ornek.com/simple
git+https://github.com/ornek/paket.git
pydantic[email]>=1.8,<2  # satır sonu yorumu
flask \\
    >=2.0
""")
    write(tmp_path / "base.txt", "SQLAlchemy==1.4.52\n")
    deps = by_name(read_declared(tmp_path))
    assert set(deps) == {"pydantic", "flask", "sqlalchemy"}
    assert deps["sqlalchemy"].source == "base.txt"
    assert deps["flask"].allows(Version("2.1.3"))


def test_ayni_paket_iki_dosyada_birlesir(tmp_path):
    # sqlalchemy-mixins'teki gibi: hem setup.py hem requirements.txt
    write(tmp_path / "setup.py", 'setup(install_requires=["SQLAlchemy >= 1.0", "six"])')
    write(tmp_path / "requirements.txt", "sqlalchemy<2\n")
    deps = by_name(read_declared(tmp_path))
    sa = deps["sqlalchemy"]
    assert sa.source == "setup.py, requirements.txt"
    assert sa.allows(Version("1.4.52"))
    assert not sa.allows(Version("2.0"))  # iki aralık birden geçerli


# --- 2. SOR: PyPI cevabı ----------------------------------------------------


def test_pypi_cevabindan_on_surum_ve_geri_cekilenler_atilir():
    data = {"releases": {
        "1.10.13": [{"yanked": False}],
        "1.10.3": [{"yanked": True}],  # geri çekilmiş
        "2.0b1": [{"yanked": False}],  # ön sürüm
        "2.0": [{"yanked": False}],
        "2.1": [],  # dosyası yok
        "gecersiz": [{"yanked": False}],
    }}
    assert parse_pypi_releases(data) == (Version("1.10.13"), Version("2.0"))


# --- 3. KARŞILAŞTIR ---------------------------------------------------------


def dep(name: str, spec: str) -> DeclaredDependency:
    from packaging.specifiers import SpecifierSet

    return DeclaredDependency(name, spec, "test", [SpecifierSet(spec)])


def test_sabitlenmis():
    result = classify(dep("pydantic", "==1.10.13"), fake_fetch("pydantic"))
    assert result.status == UpgradeStatus.PINNED
    assert (result.current, result.latest) == ("1.10.13", "2.5.3")
    assert result.is_major


def test_aralik_engelliyor():
    result = classify(dep("pydantic", ">=1.8,<2"), fake_fetch("pydantic"))
    assert result.status == UpgradeStatus.BLOCKED
    assert result.current == "1.10.13"  # aralığa uyan en yüksek sürüm


def test_korumasiz_aralik():
    result = classify(dep("sqlalchemy", ">=0.8.0"), fake_fetch("sqlalchemy"))
    assert result.status == UpgradeStatus.UNBOUNDED
    assert (result.current, result.latest) == ("0.8.0", "2.0.25")


def test_guncel_olanlar_raporlanmaz():
    assert classify(dep("pydantic", "==2.5.3"), fake_fetch("pydantic")) is None
    assert classify(dep("six", ">=1.15"), fake_fetch("six")) is None  # aynı major
    assert classify(dep("six", ""), fake_fetch("six")) is None  # sürüm yazılmamış


def test_bilincli_iki_major_izni_korumasiz_sayilmaz():
    # openapi-python-client: autoflake = "^1.4 || ^2.0.0" -> üst sınır var (<3)
    autoflake = DeclaredDependency(
        "autoflake", "^1.4 || ^2.0.0", "test", poetry_to_specifiers("^1.4 || ^2.0.0")
    )
    assert classify(autoflake, fake_fetch("autoflake")) is None


def test_0x_surumde_minor_artis_major_sayilir():
    result = classify(dep("httpx", ">=0.20.0,<0.25.0"), fake_fetch("httpx"))
    assert result.status == UpgradeStatus.BLOCKED
    assert (result.current, result.latest) == ("0.24.1", "0.27.0")
    assert result.is_major


# --- Uçtan uca ---------------------------------------------------------------


def test_detector_uctan_uca(tmp_path):
    write(tmp_path / "setup.py", 'setup(install_requires=["Flask>=0.10", "SQLAlchemy>=0.8.0"])')
    write(tmp_path / "requirements.txt", "pydantic==1.10.13\nozel-sirket-paketi==1.0\n")
    result = PythonDetector(fetch=fake_fetch).find_outdated(tmp_path)
    # PyPI'da olmayan paket (OSError) sessizce atlanır
    assert [(d.package, d.status) for d in result] == [
        ("flask", UpgradeStatus.UNBOUNDED),
        ("pydantic", UpgradeStatus.PINNED),
        ("sqlalchemy", UpgradeStatus.UNBOUNDED),
    ]


def test_olmayan_klasor():
    with pytest.raises(FileNotFoundError):
        PythonDetector(fetch=fake_fetch).find_outdated(Path("/yok/boyle/bir/klasor"))
