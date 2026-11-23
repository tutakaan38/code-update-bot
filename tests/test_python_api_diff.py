"""Python API diff testleri. İnternet kullanmaz: gerçek indirme yerine iki minik sahte
paket sürümü kullanılır. Her değişiklik türü sahte pakete bilerek konmuştur."""

import json
import shutil
from pathlib import Path

import pytest

from code_update_bot.ecosystems.python.api_diff import (
    CACHE_SCHEMA,
    PythonApiDiffer,
    download_command,
    import_names,
    is_private,
)
from code_update_bot.models import ChangeKind

# Her iki sürümün de ilk satırı: paket ÇALIŞTIRILSAYDI testler patlardı.
GUARD = 'raise RuntimeError("bu paket asla çalıştırılmamalı")\n'

V1 = {
    "kutuphane/__init__.py": GUARD + '''
from .cekirdek import Model, selam
from .yardimci import arac

__all__ = [  # paketin dışa açtığı isimler; griffe sadece bunları herkese açık sayar
    "Model", "selam", "arac", "silinecek", "imza", "eski_fonk", "kosullu", "ZAMAN_ASIMI",
]

ZAMAN_ASIMI = 30

def silinecek(): ...
def _gizli(): ...
def imza(a, b): ...
def eski_fonk(): ...
def kosullu(x=None): ...
''',
    "kutuphane/cekirdek.py": '''
class Model:
    def dict(self): ...
    def kaydet(self, zaman_asimi=30): ...

def selam(isim, dil="tr"): ...
''',
    "kutuphane/eski_yer.py": "def tasinan(): ...\n",
    "kutuphane/yardimci.py": "def arac(): ...\n",
    "kutuphane-1.0.dist-info/top_level.txt": "kutuphane\n",
}

V2 = {
    "kutuphane/__init__.py": GUARD + '''
import warnings
from .cekirdek import Model, selam

__all__ = ["Model", "selam", "imza", "eski_fonk", "kosullu", "ZAMAN_ASIMI"]  # arac yok

ZAMAN_ASIMI = 5

def imza(a, b, c): ...

def eski_fonk():
    warnings.warn("`eski_fonk` is deprecated, use `selam` instead", DeprecationWarning)

def kosullu(x=None):
    if x is not None:
        warnings.warn("x parametresi deprecated", DeprecationWarning)
''',
    "kutuphane/cekirdek.py": '''
from typing_extensions import deprecated

class Model:
    @deprecated("The `dict` method is deprecated; use `model_dump` instead.")
    def dict(self): ...
    def model_dump(self): ...
    def kaydet(self, zaman_asimi=5): ...

def selam(isim, dil="en"): ...
''',
    "kutuphane/yeni_yer.py": "def tasinan(): ...\n",
    "kutuphane/yardimci.py": "def arac(): ...\n",  # yerinde duruyor ama artık dışa açılmıyor
    # top_level.txt yok: import adı klasör yapısından bulunmalı
}


def build(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def sources(tmp_path):
    return {"1.0": build(tmp_path / "src-v1", V1), "2.0": build(tmp_path / "src-v2", V2)}


@pytest.fixture
def calls():
    return []


@pytest.fixture
def differ(tmp_path, sources, calls):
    def fake_download(distribution, version, target):
        calls.append((distribution, version))
        shutil.copytree(sources[version], target)

    return PythonApiDiffer(cache=tmp_path / "onbellek", downloader=fake_download)


def find(changes, symbol, kind=None):
    return [c for c in changes if c.symbol == symbol and (kind is None or c.kind == kind)]


# --- Değişiklik türleri -----------------------------------------------------


def test_silinen_fonksiyon(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    assert find(changes, "kutuphane.silinecek", ChangeKind.REMOVED)


def test_ozel_isimler_raporlanmaz(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    assert not find(changes, "kutuphane._gizli")


def test_yeni_zorunlu_parametre_imza_degisikligidir(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    [change] = find(changes, "kutuphane.imza", ChangeKind.SIGNATURE)
    assert "'c'" in change.description


def test_varsayilan_deger_degisikligi_davranis_degisikligidir(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    behavior = [c for c in changes if c.kind == ChangeKind.BEHAVIOR]
    descriptions = " | ".join(c.description for c in behavior)
    assert "'dil'" in descriptions and "'tr' -> 'en'" in descriptions
    assert "'zaman_asimi'" in descriptions and "30 -> 5" in descriptions


def test_sabit_degeri_degisikligi_davranis_degisikligidir(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    [change] = find(changes, "kutuphane.ZAMAN_ASIMI", ChangeKind.BEHAVIOR)
    assert "30 -> 5" in change.description


def test_tasinan_nesne(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    [change] = find(changes, "kutuphane.eski_yer.tasinan", ChangeKind.RENAMED)
    assert change.new_symbol == "kutuphane.yeni_yer.tasinan"
    assert change.confidence < 1.0  # isim eşleşmesine dayalı bir tahmin


def test_kisayol_import_kalkinca_asil_yer_onerilir(differ):
    # v1: from kutuphane import arac   v2: bu kısayol yok ama kutuphane.yardimci.arac duruyor
    changes = differ.diff("kutuphane", "1.0", "2.0")
    [change] = find(changes, "kutuphane.arac", ChangeKind.RENAMED)
    assert change.new_symbol == "kutuphane.yardimci.arac"


def test_dekoratorle_deprecated_ve_yerine_gecen(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    [change] = find(changes, "kutuphane.cekirdek.Model.dict", ChangeKind.DEPRECATED)
    assert change.new_symbol == "kutuphane.cekirdek.Model.model_dump"
    assert "model_dump" in change.description


def test_govdede_kosulsuz_warn_deprecated_sayilir(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    [change] = find(changes, "kutuphane.eski_fonk", ChangeKind.DEPRECATED)
    assert change.new_symbol == "kutuphane.selam"


def test_if_icindeki_warn_fonksiyonu_deprecated_yapmaz(differ):
    changes = differ.diff("kutuphane", "1.0", "2.0")
    assert not find(changes, "kutuphane.kosullu", ChangeKind.DEPRECATED)


# --- Önbellek ve JSON ---------------------------------------------------------


def test_her_surum_bir_kez_indirilir_ve_sonuc_onbellekten_gelir(differ, calls, tmp_path):
    first = differ.diff("kutuphane", "1.0", "2.0")
    assert sorted(calls) == [("kutuphane", "1.0"), ("kutuphane", "2.0")]

    cached = tmp_path / "onbellek" / "diffs" / "kutuphane-1.0-2.0.json"
    data = json.loads(cached.read_text(encoding="utf-8"))
    assert data["schema"] == CACHE_SCHEMA and len(data["changes"]) == len(first)

    second = differ.diff("kutuphane", "1.0", "2.0")
    assert len(calls) == 2  # tekrar indirilmedi
    assert second == first  # JSON'dan geri okunan sonuç aynı


def test_indirme_hatasi_anlasilir_mesaj_verir(tmp_path):
    def failing(distribution, version, target):
        raise RuntimeError(f"{distribution}=={version} indirilemedi")

    differ = PythonApiDiffer(cache=tmp_path, downloader=failing)
    with pytest.raises(RuntimeError, match="indirilemedi"):
        differ.diff("yok-boyle-paket", "1.0", "2.0")
    assert not (tmp_path / "packages" / "yok-boyle-paket" / "1.0").exists()  # yarım kayıt yok


# --- Yardımcılar -------------------------------------------------------------


def test_indirme_komutu_kod_calistirmaz():
    cmd = download_command("SQLAlchemy", "2.0.25", Path("/tmp/hedef"))
    assert "--no-deps" in cmd
    assert any("only-binary" in part for part in cmd)  # kaynak paket derlenmez
    assert cmd[-1] == "SQLAlchemy==2.0.25"


def test_import_adlari(tmp_path):
    build(tmp_path / "a", {"SQLAlchemy-2.0.dist-info/top_level.txt": "sqlalchemy\n",
                           "sqlalchemy/__init__.py": ""})
    assert import_names(tmp_path / "a", "SQLAlchemy") == ["sqlalchemy"]

    build(tmp_path / "b", {"pydantic_yaml/__init__.py": "", "tests/__init__.py": "",
                           "pydantic_yaml-1.0.dist-info/METADATA": ""})
    assert import_names(tmp_path / "b", "pydantic-yaml") == ["pydantic_yaml"]


@pytest.mark.parametrize(("path", "private"), [
    ("pydantic.main.BaseModel.dict", False),
    ("pydantic._internal._model_construction", True),
    ("pydantic.main.BaseModel._gizli", True),
    ("pydantic.main.BaseModel.__fields__", False),  # dunder: kullanıcı kodu kullanır
])
def test_ozel_isim_kurali(path, private):
    assert is_private(path) is private


# --- Sürüm notu sembollerini çözme -----------------------------------------------


def test_cozucu_kisa_sembolu_tam_yola_cevirir(differ):
    resolver = differ.resolver("kutuphane", "1.0", "2.0")
    # kullanıcının gördüğü yol ve nesnenin asıl yeri birlikte döner
    assert resolver.old("Model.dict") == ("kutuphane.Model.dict", "kutuphane.cekirdek.Model.dict")
    assert resolver.old("kutuphane.silinecek") == ("kutuphane.silinecek", "kutuphane.silinecek")
    assert resolver.old("tasinan") == ("kutuphane.eski_yer.tasinan", "kutuphane.eski_yer.tasinan")
    assert resolver.old("yok_boyle_bir_sey") is None
    assert resolver.new("Model.model_dump") == "kutuphane.Model.model_dump"
    assert resolver.new("silinecek") is None  # yeni sürümde yok


# --- Cumartesi: benchmark ölçümünde bulunan eksikler ------------------------------------

V1_EK = {
    "ek/__init__.py": GUARD + '''
from .model import Model
from .alt import fonk

def __go(lcls):
    global __all__
    __all__ = sorted(k for k in lcls if not k.startswith("_"))  # SQLAlchemy 1.4 gibi dinamik

__go(locals())
''',
    "ek/model.py": GUARD + '''
class Model:
    __fields__ = {}

    def ayar(self, ad=None, tekrar=None, gorunum=True):
        pass
''',
    "ek/alt.py": GUARD + "def fonk():\n    pass\n",
}
V2_EK = {
    "ek/__init__.py": GUARD + "from .model import Model\nfrom .alt import fonk\n",
    "ek/model.py": GUARD + '''
import typing_extensions

class _Unset:
    pass

class Model:
    @property
    @typing_extensions.deprecated("The `__fields__` attribute is deprecated, use `model_fields` instead.")
    def __fields__(self):
        return self.model_fields

    @property
    def model_fields(self):
        return {}

    def ayar(self, ad=_Unset, tekrar=None, gorunum=_Unset):
        pass
''',
    "ek/alt.py": GUARD + "def fonk():\n    pass\n",
}


@pytest.fixture
def ek_changes(tmp_path):
    sources = {"1.0": build(tmp_path / "e1", V1_EK), "2.0": build(tmp_path / "e2", V2_EK)}

    def fake_download(distribution, version, target):
        shutil.copytree(sources[version], target)

    return PythonApiDiffer(cache=tmp_path / "c", downloader=fake_download).diff("ek", "1.0", "2.0")


def test_property_uzerindeki_deprecated_bulunur(ek_changes):
    """griffe @property metodlarının dekoratörlerini atıyor; kaynaktan okunmalı."""
    [change] = find(ek_changes, "ek.model.Model.__fields__", ChangeKind.DEPRECATED)
    assert change.new_symbol == "ek.model.Model.model_fields"


def test_dinamik_all_listesinin_kaldirilmasi(ek_changes):
    assert find(ek_changes, "ek.__all__", ChangeKind.REMOVED)


def test_isaret_degeri_degisikligi_gurultu_sayilmaz(ek_changes):
    behavior = [c.description for c in find(ek_changes, "ek.model.Model.ayar", ChangeKind.BEHAVIOR)]
    # None -> _Unset ve True -> _Unset: "verilmedi" anlamı değişmedi
    assert behavior == []
