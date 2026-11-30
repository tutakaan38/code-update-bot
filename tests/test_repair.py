"""Çarşamba: doğrulama döngüsü (hata çıktısı -> sorun -> LLM'e geri bildirim -> yeni düzeltme)."""

import textwrap
from pathlib import Path

import pytest

from code_update_bot.ecosystems.python.codemod import PythonCodemodGenerator
from code_update_bot.ecosystems.python.codemod_runner import RunResult
from code_update_bot.ecosystems.python.repair import (
    Problem,
    collect_problems,
    original_location,
    problem_feedback,
)
from code_update_bot.ecosystems.python.verifier import (
    STARTUP_ERROR,
    classify_tests,
    error_line,
    project_frames,
)
from code_update_bot.models import (
    Change,
    ChangeKind,
    TestRun,
    Usage,
    VerificationResult,
)

# --- traceback'ten konum ve hata ----------------------------------------------------------

TRACEBACK = """\
tests/test_a.py:12: in test_x
    app.f()
app/modul.py:7: in f
    return kutuphane.eski_ad()
../../.cache/code-update-bot/venvs/x/lib/python3.11/site-packages/kutuphane/__init__.py:3: in __getattr__
    raise AttributeError(name)
/usr/lib/python3.11/importlib/__init__.py:126: in import_module
E   pydantic.errors.PydanticUserError: `const` is removed, use `Literal` instead at 0x7f00
E
E   For further information visit https://errors.pydantic.dev/2.5/u/removed-kwargs
"""


def test_proje_cerceveleri_ve_hata_satiri():
    assert project_frames(TRACEBACK) == [("tests/test_a.py", 12), ("app/modul.py", 7)]
    assert error_line(TRACEBACK) == \
        "pydantic.errors.PydanticUserError: `const` is removed, use `Literal` instead"
    assert error_line("hiç E satırı yok", "AssertionError: x\nayrıntı") == "AssertionError: x"


def calisma(**kwargs):
    return TestRun("x", **kwargs)


def test_sorunlar_satira_ve_hataya_gore_gruplanir():
    after = calisma(
        outcomes={"t1": "failed", "t2": "failed", "t3": "failed", "t4": "error"},
        error_lines={"t1": "E1", "t2": "E1", "t3": "E2", "t4": "E3"},
        frames={"t1": [("tests/a.py", 3), ("app.py", 5)], "t2": [("app.py", 5)],
                "t3": [("app.py", 9)], "t4": []},
        messages={"t1": "iz1", "t2": "iz2", "t3": "iz3", "t4": "iz4"})
    sonuc = VerificationResult(success=False, output="", after=after,
                               still_failing=["t1", "t2", "t4"], regressions=["t3"],
                               type_errors_added=["app.py:12: \"x\" yok (reportAttributeAccessIssue)"])
    sorunlar = collect_problems(sonuc)
    assert [(p.file, p.line, p.error, p.tests, p.regression) for p in sorunlar] == [
        ("app.py", 9, "E2", ["t3"], True),            # önce düzeltmenin bozdukları
        ("app.py", 5, "E1", ["t1", "t2"], False),     # aynı satır + aynı hata: tek sorun
        (None, None, "E3", ["t4"], False),            # konumu yok
        ("app.py", 12, "\"x\" yok (reportAttributeAccessIssue)", [], True),  # pyright
    ]


def test_testler_baslayamazsa_tek_sorun():
    after = calisma(started=False, error_lines={STARTUP_ERROR: "ImportError: x"},
                    frames={STARTUP_ERROR: [("conftest.py", 1), ("pkg/m.py", 21)]})
    sorunlar = collect_problems(VerificationResult(success=False, output="", after=after))
    assert [(p.kind, p.file, p.line, p.error) for p in sorunlar] == \
        [("startup", "pkg/m.py", 21, "ImportError: x")]


def test_once_baslayamadiysa_kirik_testler_duzeltmenin_sucu_degil():
    eski = calisma(outcomes={"t1": "passed", "t2": "passed", "t3": "failed"})
    once = calisma(started=False)
    sonra = calisma(outcomes={"t1": "passed", "t2": "failed", "t3": "failed",
                              "t4": "skipped"})
    sonuc = VerificationResult(success=False, output="")
    classify_tests(eski, once, sonra, sonuc)
    assert sonuc.fixed == ["t1"] and sonuc.still_failing == ["t2"]
    assert sonuc.regressions == [] and sonuc.preexisting == ["t3"]


def test_duzeltilmis_satir_orijinale_eslenir():
    once = "a\nb\nc\nd\n"
    sonra = "yeni import\na\nB!\nc\nd\n"  # üste satır eklendi, b değişti
    kaynaklar = {"m.py": (once, sonra)}
    var = lambda f: True
    assert original_location("m.py", 4, kaynaklar, var).line == 3      # c: kaydı
    assert original_location("m.py", 3, kaynaklar, var).changed == (2, 2)  # b değişti
    assert original_location("baska.py", 7, kaynaklar, var).line == 7  # dokunulmamış dosya
    assert original_location("yok.py", 1, kaynaklar, lambda f: False) is None


def test_geri_bildirim_metni():
    sorun = Problem("test", "AttributeError: eski_ad", "Traceback ...", "app.py", 5,
                    ["t1", "t2"], regression=True)
    metin = problem_feedback([sorun], "kutuphane", "2.0", {("app.py", 5): "    x.eski_ad()"})
    assert "kutuphane 2.0" in metin and "app.py:5 (2 tests" in metin
    assert "the codemod broke them" in metin and "x.eski_ad()" in metin


# --- onarım turu ---------------------------------------------------------------------------

CONST_KODU = textwrap.dedent('''\
    class Codemod(TargetedTransformer):
        def leave_Call(self, original_node, updated_node):
            if not self.on_target_line(original_node):
                return updated_node
            args = [a for a in updated_node.args
                    if not (a.keyword is not None and a.keyword.value == "const")]
            if len(args) == len(updated_node.args):
                return updated_node
            args[-1] = args[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
            return updated_node.with_changes(args=args)
    ''')

KAYNAK = textwrap.dedent('''\
    from pydantic import BaseModel, Field


    class Header(BaseModel):
        name: str = Field(default="", const=True)
        kind: str = Field(default="h", const=True, alias="in")
        other: int = Field(default=1)
    ''')


class FakeLLM:
    provider, model = "sahte", "model"

    def __init__(self, *cevaplar):
        self.cevaplar = list(cevaplar)
        self.istemler = []

    def extract(self, system, prompt, schema, **kwargs):
        self.istemler.append(prompt)
        return self.cevaplar.pop(0)


@pytest.fixture
def proje(tmp_path):
    (tmp_path / "proje" / "pkg").mkdir(parents=True)
    (tmp_path / "proje" / "pkg" / "m.py").write_text(KAYNAK)
    return tmp_path / "proje"


def degisiklik(symbol, kind="deprecated", new=None):
    return Change("pydantic", "1.10", "2.5", ChangeKind(kind), symbol, new, "açıklama",
                  "api_diff")


def onar(uretici, sorunlar, attempt=2):
    return uretici.repair(sorunlar, attempt=attempt, package="pydantic", old_version="1.10",
                          new_version="2.5")


def test_kapsanmayan_satir_icin_yeni_codemod_ve_arama_kalibi(proje, tmp_path):
    llm = FakeLLM({"can_fix": True, "code": CONST_KODU, "explanation": "const kaldırılır",
                   "search_pattern": r"Field\(.*\bconst\s*="})
    uretici = PythonCodemodGenerator(cache=tmp_path / "onbellek")
    uretici.generate_and_apply(proje, [], llm=lambda: llm)  # etki analizi bir şey bulmadı
    sorun = Problem("startup", "PydanticUserError: `const` is removed", "iz", "pkg/m.py", 5)

    tur, _ = onar(uretici, [sorun])

    assert tur.changed and tur.actions[0].startswith("yeni: pydantic (doğrulama)")
    _, sonra = uretici.sources["pkg/m.py"]
    assert 'name: str = Field(default="")' in sonra
    assert 'kind: str = Field(default="h", alias="in")' in sonra  # kalıpla bulunan 2. satır
    assert "other: int = Field(default=1)" in sonra
    sonuc = uretici.results[-1]
    assert sonuc.status == "ready" and sonuc.attempt == 2 and sonuc.usages == 2
    assert "first token of the failing line".lower() in llm.istemler[0].lower()
    assert "PydanticUserError: `const` is removed" in llm.istemler[0]
    assert (proje / "pkg" / "m.py").read_text() == KAYNAK  # proje dosyası değişmedi

    # Aynı hata başka bir projede (veya sonraki çalıştırmada): LLM'e sorulmaz
    ikinci = PythonCodemodGenerator(cache=tmp_path / "onbellek")
    ikinci.generate_and_apply(proje, [], llm=lambda: pytest.fail("LLM çağrıldı"))
    tur, _ = onar(ikinci, [sorun])
    assert ikinci.results[-1].cached and 'kind: str = Field(default="h", alias="in")' in \
        ikinci.sources["pkg/m.py"][1]


def test_bozan_sablon_cikarilir(proje, tmp_path):
    (proje / "pkg" / "m.py").write_text("def f(u):\n    return u.dict()\n")
    dict_ = degisiklik("pydantic.main.BaseModel.dict", new="pydantic.main.BaseModel.model_dump")
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, [Usage("pkg/m.py", 2, 14, "", dict_, via="call")])
    assert "model_dump" in uretici.sources["pkg/m.py"][1]

    sorun = Problem("test", "AttributeError: model_dump", "", "pkg/m.py", 2, ["t1"],
                    regression=True)
    tur, _ = onar(uretici, [sorun])
    assert tur.changed and tur.actions[0].startswith("çıkarıldı: pydantic.main.BaseModel.dict")
    assert "pkg/m.py" not in uretici.sources  # düzeltmeden çıktı
    assert uretici.results[0].status == "failed" and "bozdu" in uretici.results[0].error


def test_llm_codemodu_hata_ile_yeniden_istenir(proje, tmp_path):
    (proje / "pkg" / "m.py").write_text("from pydantic import parse_obj_as\n\nx = parse_obj_as(int, 1)\n")
    degisen = degisiklik("pydantic.tools.parse_obj_as", new="pydantic.type_adapter.TypeAdapter")
    ilk = textwrap.dedent('''\
        class Codemod(TargetedTransformer):
            def leave_Name(self, original_node, updated_node):
                if self.is_target(original_node):
                    return updated_node.with_changes(value="yanlis")
                return updated_node
        ''')
    dogru = ilk.replace('"yanlis"', '"parse_obj_as2"')
    llm = FakeLLM({"can_fix": True, "code": ilk, "explanation": "ilk"},
                  {"can_fix": True, "code": dogru, "explanation": "onarıldı"})
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, [Usage("pkg/m.py", 3, 5, "", degisen, via="call")],
                               llm=lambda: llm)
    assert "yanlis(int, 1)" in uretici.sources["pkg/m.py"][1]

    sorun = Problem("test", "NameError: name 'yanlis' is not defined", "iz", "pkg/m.py", 3,
                    ["t1"], regression=True)
    tur, _ = onar(uretici, [sorun])
    assert tur.actions[0].startswith("onarıldı: pydantic.tools.parse_obj_as")
    assert "parse_obj_as2(int, 1)" in uretici.sources["pkg/m.py"][1]
    istem = llm.istemler[1]
    assert "NameError: name 'yanlis' is not defined" in istem
    assert "the codemod broke them" in istem and "Your previous codemod" in istem
    assert "yanlis(int, 1)" in istem  # satırın düzeltmeden sonraki hâli


def test_llm_yoksa_tur_degismez(proje, tmp_path):
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, [], llm=None)
    tur, _ = onar(uretici, [Problem("test", "E", "", "pkg/m.py", 5, ["t1"])])
    assert not tur.changed and "LLM kapalı" in tur.unresolved[0]


def test_konumu_bilinmeyen_sorun(proje, tmp_path):
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, [], llm=None)
    tur, _ = onar(uretici, [Problem("test", "E", "", "olmayan.py", 1, ["t1"]),
                            Problem("test", "E2", "")])
    assert not tur.changed and len(tur.unresolved) == 2
    assert all("konumu bulunamadı" in u for u in tur.unresolved)


def test_en_iyi_denemeye_donulur(proje, tmp_path):
    (proje / "pkg" / "m.py").write_text("def f(u):\n    return u.dict()\n")
    dict_ = degisiklik("pydantic.main.BaseModel.dict", new="pydantic.main.BaseModel.model_dump")
    uretici = PythonCodemodGenerator(cache=tmp_path)
    uretici.generate_and_apply(proje, [Usage("pkg/m.py", 2, 14, "", dict_, via="call")])
    kayit = uretici.snapshot()
    onar(uretici, [Problem("test", "E", "", "pkg/m.py", 2, ["t1"], regression=True)])
    assert "pkg/m.py" not in uretici.sources
    uretici.restore(kayit)
    assert "model_dump" in uretici.sources["pkg/m.py"][1]
    assert uretici.results[0].status == "ready"


def test_uretici_disaridan_calistirici_ile(proje, tmp_path):
    """Çalıştırıcı değiştirilebilir (alt süreç olmadan da test edilebilsin)."""
    calls = []

    def runner(code, source, targets):
        calls.append(targets)
        return RunResult(True, source.replace("const=True", "X"), True)

    llm = FakeLLM({"can_fix": True, "code": CONST_KODU, "explanation": "x"})
    uretici = PythonCodemodGenerator(cache=tmp_path, runner=runner)
    uretici.generate_and_apply(proje, [], llm=lambda: llm)
    onar(uretici, [Problem("test", "E", "", "pkg/m.py", 5, ["t1"])])
    assert calls and calls[-1] == [(5, 5)]
    assert Path(proje / "pkg" / "m.py").read_text() == KAYNAK


# --- 30 Kasım: doğrulama döngüsü testleri değiştirerek "düzeltemez" ------------------------------

TEST_KAYNAK = textwrap.dedent('''\
    from pkg.m import Header


    def test_header():
        assert Header(name="", kind="h").other == 1
    ''')

# Testteki satıra dokunan (testi değiştiren) codemod: kendi satırını siler gibi davranır
TESTI_DEGISTIREN = textwrap.dedent('''\
    class Codemod(TargetedTransformer):
        def leave_Assert(self, original_node, updated_node):
            if not self.on_target_line(original_node):
                return updated_node
            return updated_node.with_changes(test=cst.Name("True"))
    ''')


def test_test_dosyasi_ve_hata_kaynagi():
    from code_update_bot.ecosystems.python.repair import is_test_file, source_frame

    assert is_test_file("tests/test_a.py") and is_test_file("pkg/tests/yardimci.py")
    assert is_test_file("src/pkg/test/test_x.py") and is_test_file("conftest.py")
    assert is_test_file("pkg/m_test.py") and not is_test_file("pkg/testing_utils.py")
    assert not is_test_file("pkg/m.py") and not is_test_file("pkg/contest.py")
    # Hata testte görünse de kaynağı testin çağırdığı proje kodu
    assert source_frame([("tests/test_a.py", 12), ("app/modul.py", 7)]) == ("app/modul.py", 7)
    assert source_frame([("tests/test_a.py", 12), ("app/m.py", 3), ("tests/conftest.py", 4)]) \
        == ("app/m.py", 3)
    assert source_frame([("tests/test_a.py", 12)]) == ("tests/test_a.py", 12)  # sadece test
    assert source_frame([]) == (None, None)


def test_sorun_konumu_proje_kodu():
    after = calisma(outcomes={"t1": "failed"}, error_lines={"t1": "E"},
                    frames={"t1": [("tests/test_a.py", 12), ("app/modul.py", 7)]})
    sonuc = VerificationResult(success=False, output="", after=after, still_failing=["t1"])
    (sorun,) = collect_problems(sonuc)
    assert (sorun.file, sorun.line) == ("app/modul.py", 7)


def test_dogrulama_codemodu_testi_degistiremez(proje, tmp_path):
    (proje / "tests").mkdir()
    (proje / "tests" / "test_m.py").write_text(TEST_KAYNAK)
    # 1. cevap: sadece testteki satırı değiştiren codemod (kalıp yok) -> reddedilir
    # 2. cevap: kalıpla proje kodunu hedefleyen codemod -> kabul, sadece pkg/m.py değişir
    llm = FakeLLM({"can_fix": True, "code": TESTI_DEGISTIREN, "explanation": "assert kalkar",
                   "search_pattern": ""},
                  {"can_fix": True, "code": CONST_KODU, "explanation": "const kaldırılır",
                   "search_pattern": r"Field\(.*\bconst\s*="})
    uretici = PythonCodemodGenerator(cache=tmp_path / "onbellek")
    uretici.generate_and_apply(proje, [], llm=lambda: llm)
    sorun = Problem("test", "AssertionError: assert 2 == 1", "iz", "tests/test_m.py", 5,
                    tests=["tests.test_m::test_header"])

    onar(uretici, [sorun])

    assert "NEVER change test files" in llm.istemler[0]
    assert "test dosyalarında" in llm.istemler[1]  # ilk denemenin geri bildirimi
    assert "tests/test_m.py" not in uretici.sources  # test hiç değişmedi
    assert 'name: str = Field(default="")' in uretici.sources["pkg/m.py"][1]
    assert uretici.results[-1].status == "ready"


def test_api_birimi_testteki_kutuphane_kullanimini_duzeltebilir(tmp_path):
    from code_update_bot.ecosystems.python.codemod import Unit, editable_usages

    api = degisiklik("pydantic.main.BaseModel.dict")
    kullanim = Usage("tests/test_m.py", 3, 5, "x.dict()", api, certain=True, via="attribute")
    assert editable_usages(Unit(api, "llm", [kullanim])) == [kullanim]
    dogrulama = Change("pydantic", "1.10", "2.5", ChangeKind.SIGNATURE, "pydantic (doğrulama): E",
                       None, "", "verify")
    kod = Usage("pkg/m.py", 1, 1, "x", dogrulama, certain=True, via="verify")
    test = Usage("tests/test_m.py", 1, 1, "x", dogrulama, certain=True, via="verify")
    assert editable_usages(Unit(dogrulama, "llm", [test, kod])) == [kod]


def test_eski_kurallarla_yazilmis_dogrulama_codemodu_yenilenir(tmp_path):
    from code_update_bot.core.codemod_store import CodemodStore
    from code_update_bot.ecosystems.python.codemod import PROMPT_VERSION, load_current

    dogrulama = Change("pydantic", "1.10", "2.5", ChangeKind.SIGNATURE, "pydantic (doğrulama): E",
                       None, "", "verify")
    store = CodemodStore(tmp_path)
    store.save(dogrulama, "llm", origin="llm", can_fix=True, explanation="-", code=CONST_KODU,
               model="anthropic/claude-sonnet-5-5 istem v2")
    assert load_current(store, dogrulama, "llm") is None
    store.save(dogrulama, "llm", origin="llm", can_fix=True, explanation="-", code=CONST_KODU,
               model=f"anthropic/claude-sonnet-5-5 istem v{PROMPT_VERSION}")
    assert load_current(store, dogrulama, "llm") is not None
