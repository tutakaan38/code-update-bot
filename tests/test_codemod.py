"""Codemod Generator: güvenlik denetimi, ayrı süreçte çalıştırma, şablonlar, önbellek, üretici."""

import json
import textwrap
from pathlib import Path

import pytest

from code_update_bot.core.cache import ENV_VAR
from code_update_bot.core.codemod_store import CodemodStore
from code_update_bot.ecosystems.python.codemod import (
    PythonCodemodGenerator,
    build_examples,
    clean_code,
    plan_units,
    remap_positions,
)
from code_update_bot.ecosystems.python.codemod_runner import run_codemod
from code_update_bot.ecosystems.python.codemod_safety import UnsafeCodemod, check_code
from code_update_bot.ecosystems.python.codemod_templates import choose_template
from code_update_bot.models import Change, ChangeKind, Usage


def degisiklik(symbol, kind="deprecated", new=None):
    return Change("pydantic", "1.10.13", "2.5.3", ChangeKind(kind), symbol, new,
                  "açıklama", "api_diff")


DICT = degisiklik("pydantic.main.BaseModel.dict", new="pydantic.main.BaseModel.model_dump")
JSON = degisiklik("pydantic.main.BaseModel.json", new="pydantic.main.BaseModel.model_dump_json")
PARSE_OBJ_AS = degisiklik("pydantic.tools.parse_obj_as", new="pydantic.type_adapter.TypeAdapter")

KAYNAK = textwrap.dedent("""\
    from pydantic import BaseModel, parse_obj_as


    class User(BaseModel):
        name: str


    def f(u: User):
        data = u.dict(); j = u.json()
        return parse_obj_as(User, data), j
    """)

LLM_KODU = textwrap.dedent('''\
    ```python
    class Codemod(TargetedTransformer):
        def leave_Call(self, original_node, updated_node):
            if self.is_target(original_node) and isinstance(updated_node.func, cst.Name):
                tip, deger = updated_node.args[0].value, updated_node.args[1].value
                self.add_import("pydantic", "TypeAdapter")
                self.remove_import("pydantic", "parse_obj_as")
                adapter = cst.Call(func=cst.Name("TypeAdapter"), args=[cst.Arg(tip)])
                return cst.Call(func=cst.Attribute(value=adapter, attr=cst.Name("validate_python")),
                                args=[cst.Arg(deger)])
            return updated_node
    ```''')


def sutun(satir: str, parca: str) -> int:
    return satir.index(parca) + 1


@pytest.fixture
def proje(tmp_path):
    (tmp_path / "proje" / "app").mkdir(parents=True)
    (tmp_path / "proje" / "app" / "m.py").write_text(KAYNAK)
    return tmp_path / "proje"


def kullanimlar():
    satirlar = KAYNAK.splitlines()
    return [
        Usage("app/m.py", 9, sutun(satirlar[8], "dict"), "", DICT, via="call"),
        Usage("app/m.py", 9, sutun(satirlar[8], "json"), "", JSON, via="call"),
        Usage("app/m.py", 10, sutun(satirlar[9], "parse_obj_as"), "", PARSE_OBJ_AS, via="call"),
        Usage("app/m.py", 1, sutun(satirlar[0], "parse_obj_as"), "", PARSE_OBJ_AS, via="import"),
    ]


class FakeLLM:
    provider, model = "sahte", "model"

    def __init__(self, *cevaplar):
        self.cevaplar = list(cevaplar)
        self.istemler = []

    def extract(self, system, prompt, schema, **kwargs):
        self.istemler.append((prompt, kwargs))
        return self.cevaplar.pop(0)


# --- 1. güvenlik denetimi --------------------------------------------------------------

GUVENLI = "class Codemod(TargetedTransformer):\n    pass\n"


@pytest.mark.parametrize("kod", [
    "import os\n" + GUVENLI,
    "import subprocess\n" + GUVENLI,
    "from libcst import _nodes\n" + GUVENLI,
    "from typing import *\n" + GUVENLI,
    GUVENLI + "x = open('/etc/passwd')\n",
    GUVENLI + "x = eval('1')\n",
    GUVENLI + "x = getattr(cst, 'x')\n",
    GUVENLI + "x = ().__class__.__bases__\n",
    GUVENLI + "x = cst._private\n",
    "class Baska:\n    pass\n",
    "def (:\n",
])
def test_guvenlik_tehlikeli_kodu_reddeder(kod):
    with pytest.raises(UnsafeCodemod):
        check_code(kod)


def test_guvenlik_normal_codemodu_kabul_eder():
    check_code(clean_code(LLM_KODU))
    check_code("import re\nimport libcst.matchers as m\n" + GUVENLI +
               "    def __init__(self, targets):\n        super().__init__(targets)\n"
               "        self._sayac = 0\n")


def test_clean_code_markdown_blogunu_acar():
    assert clean_code(LLM_KODU).startswith("class Codemod")
    assert clean_code("x = 1") == "x = 1\n"


# --- 2. ayrı süreçte çalıştırma ----------------------------------------------------------

def test_runner_sadece_hedefi_degistirir():
    sablon = choose_template(DICT)
    kaynak = "a = u.dict()\nb = v.dict()\n"
    sonuc = run_codemod(sablon.code, kaynak, [(1, 7)])
    assert sonuc.ok and sonuc.changed
    assert sonuc.source == "a = u.model_dump()\nb = v.dict()\n"


def test_runner_kapsam_disina_tasan_codemodu_reddeder():
    kod = GUVENLI.replace("pass", textwrap.dedent("""\
        def leave_Name(self, original_node, updated_node):
                return updated_node.with_changes(value="degisti") \\
                    if original_node.value == "b" else updated_node"""))
    sonuc = run_codemod(kod, "a = u.dict()\nb = 1\n", [(1, 7)])
    assert not sonuc.ok
    assert "hedef dışındaki satırları" in sonuc.error


def test_runner_decorator_icindeki_hedef_kapsamda():
    kaynak = textwrap.dedent("""\
        class TestX:
            @pytest.mark.parametrize("a", [Schema.construct()])
            def test_a(self, a):
                assert Schema.construct()
        """)
    sablon = choose_template(degisiklik("pydantic.main.BaseModel.construct",
                                        new="pydantic.main.BaseModel.model_construct"))
    sonuc = run_codemod(sablon.code, kaynak, [(2, 43), (4, 23)])
    assert sonuc.ok, sonuc.error
    assert sonuc.source.count("model_construct()") == 2


def test_runner_sonsuz_donguyu_durdurur():
    kod = GUVENLI.replace("pass", "def visit_Module(self, node):\n        while True:\n"
                                  "            pass")
    sonuc = run_codemod(kod, "x = 1\n", [(1, 1)], timeout=5)
    assert not sonuc.ok
    assert "durduruldu" in sonuc.error or "bitmedi" in sonuc.error


def test_runner_calisma_aninda_hata():
    kod = GUVENLI.replace("pass", "def visit_Module(self, node):\n        return 1 / 0")
    sonuc = run_codemod(kod, "x = 1\n", [(1, 1)])
    assert not sonuc.ok
    assert "ZeroDivisionError" in sonuc.error


# --- 3. şablonlar --------------------------------------------------------------------

def test_sablon_secimi():
    assert choose_template(DICT).name == "rename_member"
    tasima = degisiklik("pydantic.config.Extra", "renamed", "pydantic.deprecated.config.Extra")
    assert choose_template(tasima).name == "move_import"
    assert choose_template(PARSE_OBJ_AS) is None  # farklı ad, farklı yer: LLM
    assert choose_template(degisiklik("pydantic.main.BaseModel.dict", "signature")) is None


def test_import_tasima_sablonu():
    tasima = degisiklik("pydantic.config.Extra", "renamed", "pydantic.deprecated.config.Extra")
    kaynak = "from pydantic.config import BaseConfig, Extra as E\n\nx = E.forbid\n"
    sonuc = run_codemod(choose_template(tasima).code, kaynak, [(1, 41)])
    assert sonuc.ok, sonuc.error
    assert "from pydantic.config import BaseConfig\n" in sonuc.source
    assert "from pydantic.deprecated.config import Extra as E" in sonuc.source
    assert "x = E.forbid" in sonuc.source


# --- 4. önbellek ---------------------------------------------------------------------

def test_onbellek_kaydeder_ve_elle_duzenlemeyi_tanir(tmp_path):
    store = CodemodStore(tmp_path)
    kayit = store.save(DICT, "template", origin="template", can_fix=True,
                       explanation="şablon", code=GUVENLI)
    assert kayit.path.endswith(".py") and "BaseModel_dict-" in kayit.path
    assert store.load(DICT, "template").origin == "template"
    assert store.load(JSON, "template") is None  # farklı değişiklik, farklı dosya

    with open(kayit.path, "a") as dosya:
        dosya.write("# kullanıcı düzenledi\n")
    assert store.load(DICT, "template").origin == "user"


def test_onbellek_olumsuz_cevabi_da_saklar(tmp_path):
    store = CodemodStore(tmp_path)
    store.save(PARSE_OBJ_AS, "llm", origin="llm", can_fix=False, explanation="elle")
    kayit = store.load(PARSE_OBJ_AS, "llm")
    assert kayit is not None and not kayit.can_fix and kayit.path == ""


# --- 5. üretici ----------------------------------------------------------------------

def test_plan_olasi_ve_davranis_degisikliklerini_atlar():
    davranis = degisiklik("pydantic.main.BaseModel.copy", "behavior")
    us = kullanimlar() + [
        Usage("app/m.py", 9, 14, "", DICT, certain=False, via="call"),
        Usage("app/m.py", 9, 14, "", davranis, via="call"),
    ]
    birimler, atlanan = plan_units(us)
    assert [(b.change.symbol.rsplit(".", 1)[1], b.method) for b in birimler] == [
        ("dict", "template"), ("json", "template"), ("parse_obj_as", "llm")]
    assert len(atlanan) == 2


def test_ornekler_hedef_satirini_isaretler(proje):
    metin = build_examples(proje, kullanimlar()[2:])
    assert ">>   10 |     return parse_obj_as(User, data), j" in metin
    assert "usage kind: import" in metin and "usage kind: call" in metin


def test_remap_ayni_satirdaki_ikinci_hedef():
    eski = "    data = u.dict(); j = u.json()\nx = 1\n"
    yeni = "import y\n    data = u.model_dump(); j = u.json()\nx = 1\n"
    # satır eklendi + aynı satır değişti: satır sayısı farklı -> eşleşen blok yok, çakışma
    assert remap_positions(eski, yeni, {1: (1, 28, "json")})[1] is None
    yeni = "    data = u.model_dump(); j = u.json()\nx = 1\n"
    assert remap_positions(eski, yeni, {1: (1, 28, "json"), 2: (2, 1, "x")}) == {
        1: (1, 34, "json"), 2: (2, 1, "x")}


def test_uretici_sablon_ve_llm(proje, tmp_path):
    llm = FakeLLM({"can_fix": True, "code": LLM_KODU, "explanation": "TypeAdapter kullanır."})
    uretici = PythonCodemodGenerator(cache=tmp_path / "onbellek")
    fixes = uretici.generate_and_apply(proje, kullanimlar(), llm=lambda: llm)

    assert [r.status for r in uretici.results] == ["ready"] * 3
    assert [r.origin for r in uretici.results] == ["template", "template", "llm"]
    assert len(fixes) == 3
    _, sonra = uretici.sources["app/m.py"]
    assert "data = u.model_dump(); j = u.model_dump_json()" in sonra
    assert "return TypeAdapter(User).validate_python(data), j" in sonra
    assert "from pydantic import TypeAdapter, BaseModel" in sonra
    assert (proje / "app" / "m.py").read_text() == KAYNAK  # proje dosyası değişmedi
    assert uretici.patch().startswith("--- a/app/m.py\n+++ b/app/m.py\n")

    istem, ayarlar = llm.istemler[0]
    assert ayarlar["tool"] == "write_codemod"
    assert "pydantic.tools.parse_obj_as" in istem and ">>" in istem

    # ikinci çalıştırma: LLM hiç çağrılmaz, hepsi önbellekten
    tekrar = PythonCodemodGenerator(cache=tmp_path / "onbellek")
    tekrar.generate_and_apply(proje, kullanimlar(), llm=lambda: pytest.fail("LLM çağrıldı"))
    assert all(r.cached for r in tekrar.results)
    assert tekrar.patch() == uretici.patch()


def test_uretici_hatali_kodu_geri_bildirimle_duzeltir(proje, tmp_path):
    bozuk = {"can_fix": True, "code": GUVENLI, "explanation": "hiçbir şey yapmaz"}
    iyi = {"can_fix": True, "code": LLM_KODU, "explanation": "düzeltildi"}
    llm = FakeLLM(bozuk, iyi)
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, kullanimlar()[2:], llm=lambda: llm)
    assert uretici.results[0].status == "ready"
    assert len(llm.istemler) == 2
    assert "FAILED" in llm.istemler[1][0] and "hiçbir değişiklik yapmadı" in llm.istemler[1][0]


def test_uretici_iki_denemede_de_basarisiz(proje, tmp_path):
    tehlikeli = {"can_fix": True, "code": "import os\n" + GUVENLI, "explanation": "-"}
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, kullanimlar()[2:], llm=lambda: FakeLLM(tehlikeli, tehlikeli))
    sonuc = uretici.results[0]
    assert sonuc.status == "failed" and "2 denemede" in sonuc.error
    assert CodemodStore(tmp_path).load(PARSE_OBJ_AS, "llm") is None  # başarısız kod saklanmaz


def test_uretici_elle_duzeltilecek_degisiklik(proje, tmp_path):
    hayir = {"can_fix": False, "explanation": "Davranış değişikliği, elle bakılmalı."}
    uretici = PythonCodemodGenerator(cache=tmp_path)
    llm = FakeLLM(hayir, hayir)  # ilk red sorgulanır, ikinci red kabul edilir
    fixes = uretici.generate_and_apply(proje, kullanimlar()[2:], llm=lambda: llm)
    assert fixes == [] and uretici.results[0].status == "manual"
    assert "elle bakılmalı" in uretici.results[0].explanation
    assert len(llm.istemler) == 2 and "Reconsider" in llm.istemler[1][0]
    assert "Davranış değişikliği, elle bakılmalı." in llm.istemler[1][0]


def test_red_sorgulaninca_codemod_yazilir(proje, tmp_path):
    hayir = {"can_fix": False, "explanation": "Yerine bir şey yok."}
    evet = {"can_fix": True, "code": LLM_KODU, "explanation": "TypeAdapter kullanır."}
    uretici = PythonCodemodGenerator(cache=tmp_path)
    fixes = uretici.generate_and_apply(proje, kullanimlar()[2:], llm=lambda: FakeLLM(hayir, evet))
    assert uretici.results[0].status == "ready" and len(fixes) == 1


def test_eski_istemin_reddi_onbellekten_okunmaz(proje, tmp_path):
    from code_update_bot.ecosystems.python.codemod import PROMPT_VERSION, load_current

    store = CodemodStore(tmp_path)
    store.save(PARSE_OBJ_AS, "llm", origin="llm", can_fix=False, explanation="elle",
               model="anthropic/claude-haiku-5-5 istem v1")
    assert load_current(store, PARSE_OBJ_AS, "llm") is None  # yeni istemle tekrar sorulur
    store.save(PARSE_OBJ_AS, "llm", origin="llm", can_fix=False, explanation="elle",
               model=f"anthropic/claude-sonnet-5-5 istem v{PROMPT_VERSION}")
    assert load_current(store, PARSE_OBJ_AS, "llm") is not None
    store.save(PARSE_OBJ_AS, "llm", origin="llm", can_fix=True, explanation="-", code=GUVENLI,
               model="anthropic/claude-haiku-5-5 istem v1")
    assert load_current(store, PARSE_OBJ_AS, "llm") is not None  # çalışan codemod korunur


def test_uretici_llm_olmadan_sadece_sablon(proje, tmp_path):
    uretici = PythonCodemodGenerator(cache=tmp_path)
    fixes = uretici.generate_and_apply(proje, kullanimlar(), llm=None)
    assert [r.status for r in uretici.results] == ["ready", "ready", "needs_llm"]
    assert len(fixes) == 2


# --- 6. komut satırı -----------------------------------------------------------------

def test_codemod_komutu(proje, tmp_path, monkeypatch, capsys):
    from code_update_bot.cli import main

    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({
        "package": "pydantic", "old_version": "1.10.13", "new_version": "2.5.3",
        "usages": [u.to_dict() for u in kullanimlar()],
    }))
    yama = tmp_path / "duzeltme.patch"
    # --cache-dir ortam değişkenini ayarlar; monkeypatch test bitince eski hâline döndürür
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    kod = main(["codemod", str(proje), "pydantic", "1.10.13", "2.5.3", "--usages", str(etki),
                "--no-llm", "--patch", str(yama), "--cache-dir", str(tmp_path / "onbellek")])
    assert kod == 0
    cikti = capsys.readouterr().out
    assert "[hazır] pydantic.main.BaseModel.dict  (şablon)" in cikti
    assert "[LLM gerekli] pydantic.tools.parse_obj_as" in cikti
    assert "Proje dosyaları DEĞİŞTİRİLMEDİ" in cikti
    assert "+    data = u.model_dump(); j = u.model_dump_json()" in yama.read_text()


def test_codemod_komutu_yanlis_kullanim_dosyasi(proje, tmp_path, capsys):
    from code_update_bot.cli import main

    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({"package": "SQLAlchemy", "old_version": "1.4", "new_version": "2.0",
                                "usages": []}))
    assert main(["codemod", str(proje), "pydantic", "1.10.13", "2.5.3",
                 "--usages", str(etki)]) == 1
    assert "aynı paket ve sürümlerle" in capsys.readouterr().out


# --- Cumartesi: bilinen geçiş şablonu (pydantic Config -> model_config) -------------------------

CONFIG_KAYNAK = '''from pydantic import BaseModel, Extra


class A(BaseModel):
    class Config:  # yorum
        extra = Extra.allow
        allow_population_by_field_name = True
        schema_extra = {
            "examples": [1],
        }


class B(BaseModel):
    class Config:
        """Belge."""
        allow_mutation = False


class C(BaseModel):
    class Config:
        fields = {"a": "b"}


class E(BaseModel):
    class Config:
        min_version = "1.0"


class D(BaseModel):
    class Config:
        @staticmethod
        def schema_extra(schema):
            pass
'''


def test_config_sablonu():
    from code_update_bot.ecosystems.python.codemod_runner import run_codemod
    from code_update_bot.ecosystems.python.codemod_templates import choose_template

    sablon = choose_template(Change("pydantic", "1.10", "2.5", ChangeKind.REMOVED,
                                    "pydantic.main.BaseModel.Config", None, "", "api_diff"))
    assert sablon is not None and sablon.name == "config_dict" and sablon.vias == {"override"}
    hedefler = [(i, satir.index("Config") + 1)
                for i, satir in enumerate(CONFIG_KAYNAK.splitlines(), 1) if "class Config" in satir]
    sonuc = run_codemod(sablon.code, CONFIG_KAYNAK, hedefler)
    assert sonuc.ok, sonuc.error
    yeni = sonuc.source
    assert "from pydantic import ConfigDict, BaseModel\n" in yeni  # Extra artık kullanılmıyor
    assert ('    model_config = ConfigDict(\n        extra="allow",\n        populate_by_name=True,\n'
            '        json_schema_extra={\n            "examples": [1],\n        },\n    )\n') in yeni
    assert "    model_config = ConfigDict(frozen=True)\n" in yeni  # allow_mutation tersine döner
    # kaldırılmış anahtar (fields) ve metot içeren Config'lere dokunulmaz
    assert 'class C(BaseModel):\n    class Config:\n        fields = {"a": "b"}' in yeni
    assert "def schema_extra(schema):" in yeni
    assert 'min_version = "1.0"' in yeni  # projenin kendi anahtarı: ConfigDict tip hatası verir
    compile(yeni, "a.py", "exec")


def test_sablon_degisince_onbellek_yenilenir(tmp_path):
    from code_update_bot.core.codemod_store import CodemodStore
    from code_update_bot.ecosystems.python.codemod import Unit

    degisiklik = Change("pydantic", "1.10", "2.5", ChangeKind.REMOVED,
                        "pydantic.main.BaseModel.Config", None, "", "api_diff")
    store = CodemodStore(tmp_path)
    store.save(degisiklik, "template", origin="template", can_fix=True, explanation="eski",
               code="class Codemod(TargetedTransformer):\n    pass\n", model="eski")
    sablon = choose_template(degisiklik)
    kayit, sonuc = PythonCodemodGenerator(cache=tmp_path)._codemod_for(
        Unit(degisiklik, "template", [], sablon), tmp_path, store, None, refresh=False)
    assert sablon.code.strip() in kayit.code and not sonuc.cached


def test_bos_kod_geri_bildirimle_tekrar_istenir(proje, tmp_path):
    bos = {"can_fix": True, "code": "", "explanation": "-"}
    evet = {"can_fix": True, "code": "Açıklama:\n" + LLM_KODU + "\nbitti",
            "explanation": "TypeAdapter kullanır."}
    llm = FakeLLM(bos, evet)
    uretici = PythonCodemodGenerator(cache=tmp_path)
    fixes = uretici.generate_and_apply(proje, kullanimlar()[2:], llm=lambda: llm)
    assert uretici.results[0].status == "ready" and len(fixes) == 1  # blok metnin içinden alındı
    assert "`code` field was EMPTY" in llm.istemler[1][0]


def test_calismayan_son_kod_incelemek_icin_saklanir(proje, tmp_path):
    tehlikeli = {"can_fix": True, "code": "import os\n" + GUVENLI, "explanation": "-"}
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, kullanimlar()[2:], llm=lambda: FakeLLM(tehlikeli, tehlikeli))
    hata = uretici.results[0].error
    assert "son kod:" in hata
    yol = Path(hata.split("son kod: ")[1].rstrip(")"))
    assert yol.exists() and "import os" in yol.read_text()


def test_modul_all_sablonu():
    """sqlalchemy.__all__ kaldırıldı (2.0): flask-sqlalchemy'de bütün testleri düşüren satır."""
    sablon = choose_template(degisiklik("sqlalchemy.__all__", "removed"))
    assert sablon.name == "module_all"
    kaynak = "for key in module.__all__:\n    pass\nx = other.__all__\n"
    sonuc = run_codemod(sablon.code, kaynak, [(1, 19)])
    assert sonuc.ok and sonuc.changed, sonuc.error
    satir = sonuc.source.splitlines()[0]
    assert satir == ('for key in [_n for _n in dir(module) if not _n.startswith("_") and '
                     'type(getattr(module, _n)).__name__ != "module"]:')
    assert sonuc.source.splitlines()[2] == "x = other.__all__"  # hedef değil
    # Üretilen ifade çalışır: genel adlar, alt modüller hariç
    import json as module  # noqa: F401 - ifadenin içinde kullanılıyor

    adlar = eval(satir.removeprefix("for key in ").rstrip(":"))
    assert "dumps" in adlar and "decoder" not in adlar and "_default_encoder" not in adlar
    assert choose_template(degisiklik("sqlalchemy.__all__", "signature")) is None


def test_uretilen_kod_okunabilir_olmali():
    """sqlalchemy-mixins'te LLM, eksik kök sınıfı sys._getframe ile yığından arayan 800
    karakterlik satırlar yazmıştı; testler geçse bile birleştirilemez."""
    from code_update_bot.ecosystems.python.codemod import output_problem

    once = "result.append(joinedload(path))\n"
    hile = "result.append(f(sys._getframe()))\n"
    assert "call stack" in output_problem(once, hile)
    uzun = "result.append(" + "x" * 250 + ")\n"
    assert "characters long" in output_problem(once, uzun)
    assert output_problem(once, "result.append(defaultload(A.b).joinedload(B.c))\n") is None
    # projede zaten olan satırlar sayılmaz
    assert output_problem(hile, hile + "y = 1\n") is None


def test_istemde_okunabilirlik_ve_sqlalchemy_yol_kurali():
    from code_update_bot.ecosystems.python.codemod import build_prompt

    istem = build_prompt(degisiklik("sqlalchemy.orm.joinedload", "signature"), "örnek")
    assert "defaultload(Root.a).joinedload(A.b)" in istem
    assert "sys._getframe" in istem and "at most 200 characters" in istem
