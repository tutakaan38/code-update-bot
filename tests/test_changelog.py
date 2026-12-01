"""Sürüm notu sınıflandırma ve birleştirme testleri. Gerçek LLM yerine sahte LLM kullanılır."""

from typing import ClassVar

from code_update_bot.core.changelog import (
    analyze_documents,
    chunk_text,
    evidence_found,
    merge,
)
from code_update_bot.core.notes import NoteDocument
from code_update_bot.models import Change, ChangeKind

MIGRATION = """# Pydantic V2'ye geçiş

## BaseModel değişiklikleri

The `dict` method has been deprecated in favor of `model_dump`.

## Doğrulama

Pydantic V2 no longer coerces integers to strings by default.
"""


class FakeLLM:
    provider, model = "sahte", "test"

    def __init__(self, items):
        self.items = items
        self.calls = 0

    def extract(self, system, prompt, schema):
        self.calls += 1
        assert schema["required"] == ["changes"]
        return {"changes": self.items}


GOOD = [
    {"kind": "deprecated", "symbol": "BaseModel.dict", "new_symbol": "BaseModel.model_dump",
     "description": "dict yerine model_dump", "evidence": "The `dict` method has been deprecated"},
    {"kind": "behavior", "symbol": "pydantic.BaseModel", "new_symbol": None,
     "description": "int artık str'e dönüştürülmüyor",
     "evidence": "no longer coerces integers to strings by default"},
]
FABRICATED = {"kind": "removed", "symbol": "BaseModel.uydurma", "new_symbol": None,
              "description": "uydurma", "evidence": "This method was removed in version 9"}


# --- Bölme ----------------------------------------------------------------------


def test_metin_basliklardan_bolunur_ve_sinir_asilmaz():
    text = "".join(f"## Bölüm {i}\n" + "x" * 300 + "\n" for i in range(10))
    chunks = chunk_text(text, limit=1000)
    assert all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks) == text  # hiçbir şey kaybolmaz
    assert all(c.startswith("## Bölüm") for c in chunks)  # parçalar başlıkta başlar


def test_tek_basina_buyuk_bolum_de_bolunur():
    text = "## Dev bölüm\n" + ("paragraf " * 50 + "\n\n") * 20
    chunks = chunk_text(text, limit=800)
    assert all(len(c) <= 800 for c in chunks) and "".join(chunks) == text


# --- Alıntı doğrulama -------------------------------------------------------------


def test_alinti_dogrulama():
    assert evidence_found("The `dict` method has been deprecated", MIGRATION)
    # biçimlendirme farkları yok sayılır (`x`, büyük/küçük harf, boşluk)
    assert evidence_found("the dict method  has been DEPRECATED", MIGRATION)
    # "..." ile kısaltılmış alıntı: her parça metinde olmalı
    assert evidence_found("Pydantic V2 no longer ... strings by default", MIGRATION)
    assert not evidence_found("This method was removed in version 9", MIGRATION)
    assert not evidence_found("dict", MIGRATION)  # çok kısa alıntı kanıt sayılmaz


# --- LLM ile analiz ----------------------------------------------------------------


def test_uydurma_kayitlar_atilir(tmp_path):
    llm = FakeLLM([*GOOD, FABRICATED, {"kind": "gecersiz", "symbol": "x", "evidence": "y"}])
    changes, rejected = analyze_documents(
        "pydantic", "1.10.13", "2.5.3", [NoteDocument("docs/migration.md", "migration", MIGRATION)],
        llm, tmp_path,
    )
    assert [c.symbol for c in changes] == ["BaseModel.dict", "pydantic.BaseModel"]
    assert rejected == 2
    assert all(c.source == "changelog" and c.evidence for c in changes)
    assert changes[0].description.endswith("[docs/migration.md]")  # kaynak belge belli


def test_ayni_metin_ikinci_kez_ucretlendirilmez(tmp_path):
    docs = [NoteDocument("m", "migration", MIGRATION)]
    llm = FakeLLM(GOOD)
    first, _ = analyze_documents("pydantic", "1", "2", docs, llm, tmp_path)
    second, _ = analyze_documents("pydantic", "1", "2", docs, llm, tmp_path)
    assert llm.calls == 1 and first == second


class PromptLLM(FakeLLM):
    def extract(self, system, prompt, schema):
        self.prompt = prompt
        return {"changes": []}


def test_istem_ekosisteme_gore_sembol_yazimi(tmp_path):
    docs = [NoteDocument("m", "migration", MIGRATION)]
    python, node = PromptLLM([]), PromptLLM([])
    analyze_documents("pydantic", "1", "2", docs, python, tmp_path, import_name="pydantic")
    analyze_documents("express", "4", "5", docs, node, tmp_path / "n",
                      language="JavaScript/TypeScript", example="express.Router.use")
    # Python istemi önceki günlerdekiyle birebir aynı: önbellekteki cevaplar geçerli kalır
    assert ('as a dotted Python path, as fully qualified as the text allows '
            '(e.g. "pydantic.BaseModel.dict")') in python.prompt
    assert ('as a dotted JavaScript/TypeScript path, as fully qualified as the text allows '
            '(e.g. "express.Router.use")') in node.prompt

# --- Birleştirme ------------------------------------------------------------------


class FakeResolver:
    OLD: ClassVar[dict] = {
        "BaseModel.dict": ("pydantic.BaseModel.dict", "pydantic.main.BaseModel.dict"),
        "pydantic.BaseModel": ("pydantic.BaseModel", "pydantic.main.BaseModel"),
        "validator": ("pydantic.validator", "pydantic.class_validators.validator"),
        "pydantic.main.BaseModel.dict": ("pydantic.main.BaseModel.dict",
                                         "pydantic.main.BaseModel.dict"),
        "pydantic.validator": ("pydantic.validator", "pydantic.class_validators.validator"),
        "pydantic.class_validators.validator": ("pydantic.class_validators.validator",
                                                "pydantic.class_validators.validator"),
    }
    NEW: ClassVar[dict] = {"BaseModel.model_dump": "pydantic.BaseModel.model_dump",
           "field_validator": "pydantic.field_validator"}

    def old(self, symbol):
        return self.OLD.get(symbol)

    def new(self, symbol):
        return self.NEW.get(symbol)


def api(kind, symbol, new_symbol=None):
    return Change("pydantic", "1.10.13", "2.5.3", kind, symbol, new_symbol, "api", "api_diff")


def note(kind, symbol, new_symbol=None):
    return Change("pydantic", "1.10.13", "2.5.3", kind, symbol, new_symbol, "not", "changelog",
                  0.5, "alıntı")


def test_ayni_kayit_zenginlestirilir():
    merged, stats = merge(
        [api(ChangeKind.DEPRECATED, "pydantic.main.BaseModel.dict")],
        [note(ChangeKind.DEPRECATED, "BaseModel.dict", "BaseModel.model_dump")],
        FakeResolver(),
    )
    assert stats == {"enriched": 1, "added": 0, "unverified": 0}
    [change] = merged
    assert change.new_symbol == "pydantic.BaseModel.model_dump"  # notla dolduruldu
    assert change.source == "api_diff+changelog" and change.confidence == 1.0
    assert change.evidence == "alıntı" and "Sürüm notu: not" in change.description


def test_davranis_degisikligi_yeni_kayit_olarak_eklenir():
    merged, stats = merge([api(ChangeKind.SIGNATURE, "pydantic.main.BaseModel.dict")],
                          [note(ChangeKind.BEHAVIOR, "pydantic.BaseModel")], FakeResolver())
    assert stats["added"] == 1
    added = merged[-1]
    assert added.kind == ChangeKind.BEHAVIOR and added.confidence == 0.7
    assert added.symbol == "pydantic.BaseModel"


def test_ayni_turdeki_kayit_tercih_edilir():
    # 'validator' hem "taşındı" hem "deprecated" kaydıyla eşleşir; doğrusu deprecated olanı
    moved = api(ChangeKind.RENAMED, "pydantic.class_validators.validator", "pydantic.deprecated.x")
    deprecated = api(ChangeKind.DEPRECATED, "pydantic.validator")
    merged, _ = merge([moved, deprecated], [note(ChangeKind.DEPRECATED, "validator",
                                                 "field_validator")], FakeResolver())
    assert merged[1].new_symbol == "pydantic.field_validator"
    assert merged[1].source == "api_diff+changelog" and merged[0].source == "api_diff"


def test_dogrulanamayan_sembol_dusuk_guvenle_eklenir():
    merged, stats = merge([], [note(ChangeKind.REMOVED, "Config.allow_mutation")], FakeResolver())
    assert stats == {"enriched": 0, "added": 1, "unverified": 1}
    assert merged[0].confidence == 0.5 and "doğrulanamadı" in merged[0].description


def test_yeni_apide_olmayan_oneri_kabul_edilmez():
    merged, _ = merge([api(ChangeKind.DEPRECATED, "pydantic.main.BaseModel.dict")],
                      [note(ChangeKind.DEPRECATED, "BaseModel.dict", "BaseModel.olmayan")],
                      FakeResolver())
    assert merged[0].new_symbol is None
