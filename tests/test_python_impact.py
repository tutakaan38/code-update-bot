"""Etki analizi (LibCST), pyright doğrulaması ve test kapsamı."""

import json
import sys
import textwrap
from pathlib import Path

import pytest

from code_update_bot.ecosystems.python.coverage_map import (
    CoverageData,
    FileCoverage,
    attach_coverage,
    is_covered,
    load_coverage_json,
    run_coverage,
)
from code_update_bot.ecosystems.python.impact import (
    PythonImpactAnalyzer,
    absolute_name,
    module_name,
    project_files,
)
from code_update_bot.ecosystems.python.typecheck import (
    _base_name,
    _split_union,
    decide,
    find_pyright,
    prepare_copy,
    revealed_types,
)
from code_update_bot.models import Change, ChangeKind, Usage


def change(kind, symbol, new=None, source="api_diff"):
    return Change("pydantic", "1.10.13", "2.5.3", kind, symbol, new, "açıklama", source)


CHANGES = [
    change(ChangeKind.DEPRECATED, "pydantic.BaseModel.dict", "pydantic.BaseModel.model_dump"),
    change(ChangeKind.DEPRECATED, "pydantic.BaseModel.json"),
    change(ChangeKind.DEPRECATED, "pydantic.BaseModel.parse_obj"),
    change(ChangeKind.DEPRECATED, "pydantic.BaseModel.parse_raw"),
    change(ChangeKind.DEPRECATED, "pydantic.BaseModel.copy"),
    change(ChangeKind.DEPRECATED, "pydantic.validator", "pydantic.field_validator"),
    change(ChangeKind.REMOVED, "pydantic.BaseModel.Config"),
    change(ChangeKind.REMOVED, "pydantic.parse"),  # bütün modül kaldırıldı
    change(ChangeKind.SIGNATURE, "pydantic.BaseModel"),  # kurucu imzası
    change(ChangeKind.REMOVED, "pydantic.BaseModel.__doc__"),  # griffe gürültüsü
]


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return root


PROJECT = {
    "app/__init__.py": """
        from .models import Kullanici
    """,
    "app/models.py": """
        from typing import Optional
        from pydantic import BaseModel, validator
        import pydantic.parse


        class Temel(BaseModel):
            class Config:
                orm_mode = True


        class Kullanici(Temel):
            ad: str

            @validator("ad")
            def kontrol(cls, v):
                return v

            def json(self):
                return "kendi metodum"

            def kaydet(self):
                return self.dict()

            def yazdir(self):
                return self.json()


        def isle(k: Kullanici, o: Optional["Kullanici"] = None):
            veri = k.dict()
            k2 = Kullanici.parse_obj(veri)
            k3 = Kullanici(ad="x")
            k3.copy()
            return pydantic.parse.load_file("x"), o.dict()


        def bilinmeyen(x):
            return x.dict(), {}.copy(), str.copy
    """,
    "app/views.py": """
        from app import Kullanici


        def goster(kimlik):
            return Kullanici.parse_raw(kimlik)
    """,
    "app/mixin.py": """
        from pydantic import BaseModel


        class YamlMixin:
            def parse_raw(cls, data):
                return cls.parse_obj(data)


        class YamlModel(YamlMixin, BaseModel):
            pass


        def test_fonksiyonu():
            class Yerel(YamlModel):
                class Config:
                    pass

            Yerel.parse_raw("x")
            Yerel.parse_obj({})
    """,
    ".venv/lib/pydantic/main.py": "x.dict()\n",  # sanal ortam taranmaz
}


@pytest.fixture
def usages(tmp_path):
    root = write(tmp_path, PROJECT)
    analyzer = PythonImpactAnalyzer()
    found = analyzer.find_usages(root, CHANGES)
    return {(u.file, u.line, u.change.symbol): u for u in found}, analyzer


def find(usages, file, snippet, symbol):
    for (f, _, s), u in usages.items():
        if f == file and snippet in u.snippet and s == symbol:
            return u
    return None


# ---------------------------------------------------------------- yardımcılar


def test_modul_adlari_ve_goreli_importlar():
    assert module_name(Path("src/app/models.py")) == "app.models"
    assert module_name(Path("app/__init__.py")) == "app"
    assert absolute_name(".models.Base", "app.views", False) == "app.models.Base"
    assert absolute_name(".models", "app", True) == "app.models"
    assert absolute_name("..x", "a.b.c", False) == "a.x"
    assert absolute_name("pydantic.BaseModel", "app", False) == "pydantic.BaseModel"


def test_sanal_ortam_ve_gizli_klasorler_taranmaz(tmp_path):
    write(tmp_path, {"a.py": "", ".venv/b.py": "", "build/c.py": "", "pkg.egg-info/d.py": ""})
    assert [p.name for p in project_files(tmp_path)] == ["a.py"]


# ---------------------------------------------------------------- LibCST analizi


def test_import_dekorator_ve_ezme(usages):
    found, _ = usages
    assert find(found, "app/models.py", "import BaseModel, validator", "pydantic.validator").via \
        == "import"
    assert find(found, "app/models.py", "@validator", "pydantic.validator").via == "decorator"
    assert find(found, "app/models.py", "class Config", "pydantic.BaseModel.Config").via \
        == "override"
    assert find(found, "app/models.py", "def json", "pydantic.BaseModel.json").via == "override"


def test_alici_tipi_cikarimi(usages):
    found, _ = usages
    for snippet, symbol in [
        ("return self.dict()", "pydantic.BaseModel.dict"),  # self, iki seviye kalıtım
        ("veri = k.dict()", "pydantic.BaseModel.dict"),  # parametre tip ipucu
        ("Kullanici.parse_obj(veri)", "pydantic.BaseModel.parse_obj"),  # sınıf erişimi
        ("k3.copy()", "pydantic.BaseModel.copy"),  # k3 = Kullanici(...)
        ('o.dict()', "pydantic.BaseModel.dict"),  # Optional["Kullanici"]
    ]:
        usage = find(found, "app/models.py", snippet, symbol)
        assert usage is not None and usage.certain, snippet


def test_kendi_metodu_kutuphane_sayilmaz(usages):
    found, _ = usages
    assert find(found, "app/models.py", "return self.json()", "pydantic.BaseModel.json") is None


def test_tipi_bilinmeyen_alici_olasi_degismezler_elenir(usages):
    found, _ = usages
    usage = find(found, "app/models.py", "x.dict()", "pydantic.BaseModel.dict")
    assert usage is not None and not usage.certain
    assert find(found, "app/models.py", "{}.copy()", "pydantic.BaseModel.copy") is None


def test_kaldirilan_modulun_uyeleri_ve_import_a_b(usages):
    found, _ = usages
    assert find(found, "app/models.py", "pydantic.parse.load_file", "pydantic.parse").via == "call"
    # 'import pydantic.parse' satırı: modül kaldırıldı -> import kullanımı, öznitelik değil
    usage = find(found, "app/models.py", "import pydantic.parse", "pydantic.parse")
    assert usage is not None and usage.via == "import"


def test_paketten_yeniden_disa_aktarilan_sinif(usages):
    found, _ = usages
    # views.py: 'from app import Kullanici' -> app/__init__.py -> app.models.Kullanici
    assert find(found, "app/views.py", "parse_raw", "pydantic.BaseModel.parse_raw") is not None


def test_mixin_ve_fonksiyon_icindeki_sinif(usages):
    found, _ = usages
    # Mixin BaseModel'den türemiyor ama YamlModel(YamlMixin, BaseModel) ile kullanılıyor
    assert find(found, "app/mixin.py", "def parse_raw", "pydantic.BaseModel.parse_raw").via \
        == "override"
    assert find(found, "app/mixin.py", "cls.parse_obj", "pydantic.BaseModel.parse_obj")
    # Test fonksiyonu içindeki sınıf da tabloda
    assert find(found, "app/mixin.py", "class Config", "pydantic.BaseModel.Config")
    assert find(found, "app/mixin.py", "Yerel.parse_obj", "pydantic.BaseModel.parse_obj")
    # Yerel.parse_raw projenin kendi (mixin) metodu: pydantic'in değil
    assert find(found, "app/mixin.py", "Yerel.parse_raw", "pydantic.BaseModel.parse_raw") is None


def test_imza_degisikligi_import_ve_kalitimda_raporlanmaz(usages):
    found, _ = usages
    assert not [u for u in found.values() if u.change.symbol == "pydantic.BaseModel"]
    assert not [u for u in found.values() if u.change.symbol.endswith("__doc__")]


def test_sanal_ortam_klasoru_atlanir(usages):
    found, analyzer = usages
    assert not [f for f, _, _ in found if f.startswith(".venv")]
    assert analyzer.context.files_scanned == 4


def test_deyim_satiri_dekoratorden_baslar(usages):
    found, _ = usages
    usage = find(found, "app/models.py", "@validator", "pydantic.validator")
    assert usage.statement_line == usage.line


def test_resolver_ile_takma_ad_yollari(tmp_path):
    """Kullanıcı pydantic.BaseModel yazar, değişiklik pydantic.main.BaseModel olarak kayıtlı."""

    class FakeResolver:
        def old(self, symbol):
            if symbol.startswith("pydantic.BaseModel"):
                return symbol, symbol.replace("pydantic.BaseModel", "pydantic.main.BaseModel")
            return None

        def new(self, symbol):
            return None

    write(tmp_path, {"m.py": """
        from pydantic import BaseModel
        class A(BaseModel):
            pass
        A.parse_obj({})
    """})
    changes = [change(ChangeKind.DEPRECATED, "pydantic.main.BaseModel.parse_obj")]
    found = PythonImpactAnalyzer().find_usages(tmp_path, changes, resolver=FakeResolver())
    assert [(u.line, u.change.symbol) for u in found] == [(4, "pydantic.main.BaseModel.parse_obj")]


def test_ayni_konumdaki_adaylar_tek_kullanim(tmp_path):
    write(tmp_path, {"m.py": """
        import sqlalchemy
        def f(x):
            return x.get(1)
    """})
    changes = [
        Change("SQLAlchemy", "1.4", "2.0", ChangeKind.DEPRECATED, "sqlalchemy.orm.Query.get",
               None, "", "api_diff"),
        Change("SQLAlchemy", "1.4", "2.0", ChangeKind.REMOVED, "sqlalchemy.util.Cache.get",
               None, "", "api_diff"),
    ]
    found = PythonImpactAnalyzer().find_usages(tmp_path, changes)
    assert len(found) == 1
    assert found[0].change.symbol == "sqlalchemy.util.Cache.get"  # en ciddi: silinen
    assert found[0].alternatives == ["sqlalchemy.orm.Query.get"]


def test_usage_json_gidis_donus(usages):
    found, _ = usages
    usage = next(iter(found.values()))
    data = json.loads(json.dumps(usage.to_dict()))
    assert Usage.from_dict(data) == usage


# ---------------------------------------------------------------- pyright


def test_union_ve_tip_adlari():
    assert _split_union("User | None") == ["User", "None"]
    assert _split_union("dict[str, int | None]") == ["dict[str, int | None]"]
    assert _base_name("type[User]") == "User"
    assert _base_name("Self@YamlMixin") == "YamlMixin"
    assert _base_name("list[User]") == "list"


def test_pyright_karari():
    assert decide("Kullanici", {"Kullanici", "BaseModel"}) is True
    assert decide("type[Kullanici] | None", {"Kullanici"}) is True
    assert decide("dict[Unknown, Unknown]", {"BaseModel"}) is False
    assert decide("Unknown", {"BaseModel"}) is None
    assert decide("Any | None", {"BaseModel"}) is None


def test_reveal_type_ile_sarma_ve_eslestirme(tmp_path):
    project = write(tmp_path / "p", {"m.py": "a = x.dict() + y.dict()\n"})
    dummy = change(ChangeKind.DEPRECATED, "pydantic.BaseModel.dict")
    # kullanım konumu metodun adı: 'dict' 7. ve 18. sütunda
    uncertain = [Usage("m.py", 1, 7, "", dummy, certain=False),
                 Usage("m.py", 1, 18, "", dummy, certain=False)]
    work = tmp_path / "w"
    work.mkdir()
    wrapped = prepare_copy(project, uncertain, work)
    assert (work / "m.py").read_text() == "a = reveal_type(x).dict() + reveal_type(y).dict()\n"
    assert (project / "m.py").read_text() == "a = x.dict() + y.dict()\n"  # asıl dosya aynı

    report = {"generalDiagnostics": [  # pyright --outputjson biçimi (satırlar 0'dan başlar)
        {"file": str(work / "m.py"), "severity": "information",
         "message": 'Type of "y" is "dict[str, int]"',
         "range": {"start": {"line": 0, "character": 40}}},
        {"file": str(work / "m.py"), "severity": "information",
         "message": 'Type of "x" is "Kullanici"',
         "range": {"start": {"line": 0, "character": 16}}},
    ]}
    types = revealed_types(report, work, wrapped)
    assert types[("m.py", 1, 7, "dict")] == "Kullanici"
    assert types[("m.py", 1, 18, "dict")] == "dict[str, int]"


@pytest.mark.skipif(find_pyright() is None, reason="pyright kurulu değil")
def test_pyright_gercek_calistirma(tmp_path):
    write(tmp_path, {"m.py": """
        import pydantic

        class Model:
            def dict(self):
                return {}

        def uret() -> Model:
            return Model()

        def gizemli(x):
            return x.dict()

        uret().dict()
        {"a": 1}.copy()
        gizemli(1)
    """})
    changes = [change(ChangeKind.DEPRECATED, "pydantic.BaseModel.dict"),
               change(ChangeKind.DEPRECATED, "pydantic.BaseModel.copy")]
    analyzer = PythonImpactAnalyzer()
    found = analyzer.find_usages(tmp_path, changes)
    assert {u.line for u in found} == {11, 13}  # ikisi de olası
    kept = analyzer.verify_types(tmp_path, found)
    # uret().dict(): pyright tipi 'Model' buldu (pydantic değil) -> elendi
    # x.dict(): tip Unknown -> olası kalır
    assert [(u.line, u.certain, u.receiver_type) for u in kept] == [(11, False, "Unknown")]


# ---------------------------------------------------------------- kapsam


def coverage_usage(line, statement_line=0, file="m.py"):
    return Usage(file, line, 1, "", change(ChangeKind.REMOVED, "pydantic.x"),
                 statement_line=statement_line)


def test_cok_satirli_deyimde_kapsam():
    data = CoverageData({"m.py": FileCoverage(executed={10}, missing={20})})
    assert is_covered(coverage_usage(12, statement_line=10), data) is True  # deyim 10'da başlıyor
    assert is_covered(coverage_usage(20), data) is False
    assert is_covered(coverage_usage(30), data) is None  # ölçülmeyen satır (TYPE_CHECKING)
    assert is_covered(coverage_usage(1, file="b.py"), data) is None
    assert is_covered(coverage_usage(1, file="b.py"), CoverageData({}, complete=True)) is False


def test_coverage_json_okuma(tmp_path):
    report = {"files": {"app/m.py": {"executed_lines": [1, 2], "missing_lines": [3]},
                        str(tmp_path.parent / "dis.py"): {"executed_lines": [1]}}}
    (tmp_path / "coverage.json").write_text(json.dumps(report))
    data = load_coverage_json(tmp_path / "coverage.json", tmp_path)
    assert set(data.files) == {"app/m.py"}  # proje dışındaki dosya alınmaz
    usages = attach_coverage([coverage_usage(3, file="app/m.py")], data)
    assert usages[0].covered_by_tests is False


def test_coverage_json_olmayan_dosya(tmp_path):
    (tmp_path / "x.json").write_text("{}")
    with pytest.raises(RuntimeError, match="coverage json"):
        load_coverage_json(tmp_path / "x.json", tmp_path)


def test_testleri_coverage_ile_calistirma(tmp_path):
    write(tmp_path, {
        "kod.py": """
            def kullanilan():
                return 1

            def kullanilmayan():
                return 2
        """,
        "test_kod.py": """
            from kod import kullanilan

            def test_bir():
                assert kullanilan() == 1
        """,
    })
    data = run_coverage(tmp_path, Path(sys.executable), [])
    assert 2 in data.files["kod.py"].executed  # 'return 1'
    assert 5 in data.files["kod.py"].missing  # 'return 2'


# ---------------------------------------------------------------- Cumartesi: ölçümde bulunanlar


def sa(kind, symbol):
    return Change("SQLAlchemy", "1.4", "2.0", kind, symbol, None, "", "api_diff")


def test_ic_ice_proje_koku(tmp_path):
    """examples/flaskr/ kendi başına bir proje kökü: 'from flaskr.models import User'."""
    write(tmp_path, {
        "examples/flaskr/flaskr/__init__.py": "",
        "examples/flaskr/flaskr/models.py": """
            from sqlalchemy.orm import Query
            class User(Query):
                pass
        """,
        "examples/flaskr/tests/test_x.py": """
            from flaskr.models import User
            User.get(1)
        """,
    })
    assert module_name(Path("examples/flaskr/flaskr/models.py"), tmp_path) == "flaskr.models"
    assert module_name(Path("examples/flaskr/tests/test_x.py"), tmp_path) == "test_x"
    found = PythonImpactAnalyzer().find_usages(
        tmp_path, [sa(ChangeKind.DEPRECATED, "sqlalchemy.orm.Query.get")])
    assert [(u.file, u.certain) for u in found] == [("examples/flaskr/tests/test_x.py", True)]


def test_degismez_deger_atanan_degisken_kutuphane_sayilmaz(tmp_path):
    write(tmp_path, {"m.py": """
        import sqlalchemy
        def f():
            secenekler = {}
            secenekler.update(a=1)
    """})
    found = PythonImpactAnalyzer().find_usages(
        tmp_path, [sa(ChangeKind.REMOVED, "sqlalchemy.orm.identity.IdentityMap.update")])
    assert found == []


def test_cok_satirli_zincirde_satir_metodun_satiri(tmp_path):
    write(tmp_path, {"m.py": """
        from sqlalchemy.orm import Query
        def f(q: Query):
            return q.filter(1) \\
                .options(2)
    """})
    [usage] = PythonImpactAnalyzer().find_usages(
        tmp_path, [sa(ChangeKind.DEPRECATED, "sqlalchemy.orm.Query.options")])
    assert (usage.line, usage.column) == (4, 10)  # '.options' satırı ve sütunu


def test_takma_ad_yolunun_kaldirilmasi_asil_nesneyi_etkilemez(tmp_path):
    """sqlalchemy.orm.query.aliased (takma ad) kalktı ama sqlalchemy.orm.aliased duruyor."""

    class Resolver:
        def old(self, symbol):
            table = {"sqlalchemy.orm.aliased": "sqlalchemy.orm.util.aliased",
                     "sqlalchemy.orm.query.aliased": "sqlalchemy.orm.util.aliased"}
            return (symbol, table[symbol]) if symbol in table else None

        def new(self, symbol):
            return None

    write(tmp_path, {"m.py": """
        from sqlalchemy.orm import aliased
        from sqlalchemy.orm.query import aliased as eski
        aliased(1), eski(2)
    """})
    found = PythonImpactAnalyzer().find_usages(
        tmp_path, [sa(ChangeKind.REMOVED, "sqlalchemy.orm.query.aliased")], resolver=Resolver())
    assert {u.line for u in found} == {2, 3}  # sadece eski yolu kullanan import ve çağrı
    assert all("eski" in u.snippet or "query" in u.snippet for u in found)


def test_modul_donen_dongu_degiskeni(tmp_path):
    """flask-sqlalchemy: for module in sqlalchemy, sqlalchemy.orm: module.__all__"""
    write(tmp_path, {"m.py": """
        import sqlalchemy
        import sqlalchemy.orm
        def f():
            for module in sqlalchemy, sqlalchemy.orm:
                for key in module.__all__:
                    pass
    """})
    found = PythonImpactAnalyzer().find_usages(
        tmp_path, [sa(ChangeKind.REMOVED, "sqlalchemy.__all__")])
    assert [(u.line, u.certain, u.via) for u in found] == [(5, True, "attribute")]
