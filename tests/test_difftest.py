"""Perşembe: diferansiyel test (aynı girdiler, eski ve yeni sürüm, sonuçların karşılaştırılması)."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from test_verify import sahte_ortam

from code_update_bot.ecosystems.python import difftest, verifier
from code_update_bot.ecosystems.python.difftest import (
    HARNESS,
    Candidate,
    InputPlan,
    PythonDifferentialTester,
    UnsafeStrategy,
    annotation_strategy,
    check_expression,
    compare_outputs,
    eval_strategy,
    find_candidates,
    generate_inputs,
    plan_from_annotations,
    plan_from_llm,
)
from code_update_bot.ecosystems.python.environment import NewEnvironment
from code_update_bot.models import Change, ChangeKind, Usage

# --- adaylar --------------------------------------------------------------------------------

KAYNAK = textwrap.dedent('''\
    import random
    from dataclasses import dataclass
    from pathlib import Path

    import kutuphane


    def saf(x: int, y: str = "a"):
        return kutuphane.islem(x)


    def dosya_yazar(x):
        kutuphane.islem(x)
        Path("x").write_text("1")


    def yazdirir(x):
        print(kutuphane.islem(x))


    def rastgele():
        return kutuphane.islem(random.random())


    def veritabani(session):
        session.commit()
        return kutuphane.islem(1)


    def yildizli(*args):
        return kutuphane.islem(args)


    def etkilenmemis(x):
        return x


    @dataclass
    class Nokta:
        x: int = kutuphane.VARSAYILAN
        y: int = 0


    class Servis:
        def metod(self, x):
            return kutuphane.islem(x)

        @classmethod
        def olustur(cls, x: int):
            return kutuphane.islem(x)

        @staticmethod
        def statik(x: int):
            return kutuphane.islem(x)


    class KarisikMixin:
        @classmethod
        def yardim(cls, x):
            return kutuphane.islem(x)
    ''')


def degisiklik(symbol="kutuphane.islem"):
    return Change("kutuphane", "1.0", "2.0", ChangeKind.BEHAVIOR, symbol, None, "", "changelog")


def satirlar_icin_kullanimlar(kaynak: str, dosya: str, aranan: str) -> list[Usage]:
    return [Usage(dosya, i, line.index(aranan) + 1, line.strip(), degisiklik(), via="call")
            for i, line in enumerate(kaynak.splitlines(), start=1) if aranan in line]


@pytest.fixture
def proje(tmp_path):
    (tmp_path / "proje" / "pkg").mkdir(parents=True)
    (tmp_path / "proje" / "pkg" / "__init__.py").write_text("")
    (tmp_path / "proje" / "pkg" / "mod.py").write_text(KAYNAK)
    (tmp_path / "proje" / "tests").mkdir()
    (tmp_path / "proje" / "tests" / "test_mod.py").write_text("import kutuphane\nkutuphane.islem(1)\n")
    return tmp_path / "proje"


def test_adaylar_saf_ve_etkilenenler(proje):
    kullanimlar = satirlar_icin_kullanimlar(KAYNAK, "pkg/mod.py", "kutuphane.")
    kullanimlar += [Usage("tests/test_mod.py", 2, 1, "", degisiklik(), via="call")]
    adaylar, atlananlar = find_candidates(proje, kullanimlar)
    adlar = {c.name: c for c in adaylar}
    assert set(adlar) == {"pkg.mod.saf", "pkg.mod.Nokta", "pkg.mod.Servis.olustur",
                          "pkg.mod.Servis.statik"}
    assert adlar["pkg.mod.saf"].params == [("x", "int", False), ("y", "str", True)]
    assert adlar["pkg.mod.Nokta"].kind == "class"
    assert adlar["pkg.mod.Nokta"].params == [("x", "int", True), ("y", "int", True)]
    assert adlar["pkg.mod.Servis.olustur"].params == [("x", "int", False)]  # cls atlandı
    assert adlar["pkg.mod.saf"].root == ""
    metin = "\n".join(atlananlar)
    for beklenen in ("dosya_yazar: saf değil: .write_text()", "yazdirir: saf değil: print()",
                     "rastgele: saf değil: random.random()", "veritabani: saf değil: .commit()",
                     "yildizli: *args", "Servis.metod: örnek (self)", "KarisikMixin.yardim: mixin"):
        assert beklenen in metin, beklenen
    assert "etkilenmemis" not in metin and "test_mod" not in metin


# --- girdi stratejileri -------------------------------------------------------------------


@pytest.mark.parametrize(("aciklama", "var"), [
    ("int", True), ("Optional[str]", True), ("List[Dict[str, int]]", True),
    ("Literal['a', 'b']", True), ("int | None", True), ("Any", True), ("", True),
    ("Dict[str, Union[Reference, Schema]]", False), ("StrBytes", False), ("Path", False),
])
def test_tip_aciklamasindan_strateji(aciklama, var):
    assert (annotation_strategy(aciklama) is not None) is var


def test_istege_bagli_bilinmeyen_tip_none_olur():
    assert repr(annotation_strategy("Optional[Schema]")) == "none()"


@pytest.mark.parametrize("ifade", [
    '__import__("os")', 'open("/etc/passwd")', "st.integers().map(str)", "st._internal()",
    "lambda: 1", "st.integers() + st.text()", "[x for x in st.integers()]", "x",
    "st.integers(" + "1, " * 1000 + ")",
])
def test_tehlikeli_strateji_reddedilir(ifade):
    with pytest.raises(UnsafeStrategy):
        check_expression(ifade)


def test_gecerli_strateji_calisir():
    strateji = eval_strategy('st.fixed_dictionaries({"a": st.integers(0, 3)}) | st.none()')
    assert "fixed_dictionaries" in repr(strateji)


def test_girdiler_deterministik_ve_zorunlular_hep_var():
    plan = InputPlan("annotations", {"x": annotation_strategy("int"),
                                     "y": annotation_strategy("Optional[str]")})
    ilk = generate_inputs(plan, 20, required={"x"})
    assert ilk == generate_inputs(plan, 20, required={"x"})
    assert all("x" in girdi for girdi in ilk)
    assert any("y" not in girdi for girdi in ilk) and any("y" in girdi for girdi in ilk)
    assert len({json.dumps(g, sort_keys=True) for g in ilk}) == len(ilk)  # tekrarsız


class FakeLLM:
    provider, model = "sahte", "model"

    def __init__(self, cevap):
        self.cevap = cevap
        self.istemler = []

    def extract(self, system, prompt, schema, **kwargs):
        self.istemler.append((prompt, kwargs))
        return self.cevap


def aday(**kwargs):
    varsayilan = {"module": "pkg.mod", "qualname": "Model", "file": "pkg/mod.py", "line": 1,
                  "source": "class Model: ...", "params": [("ad", "", False), ("n", "int", True)],
                  "root": "", "kind": "class", "changes": ["kutuphane.Model.Config"]}
    varsayilan.update(kwargs)
    return Candidate(**varsayilan)


def test_llm_stratejisi_onbellekle(tmp_path):
    llm = FakeLLM({"testable": True, "reason": "",
                   "strategies": {"ad": 'st.sampled_from(["a", "B"])', "n": "open('x')",
                                  "olmayan": "st.none()"}})
    plan = plan_from_llm(aday(), llm, tmp_path, "kutuphane", "1.0", "2.0")
    assert plan.source == "llm" and set(plan.strategies) == {"ad", "n"}
    assert "n:" in plan.reason  # tehlikeli ifade reddedildi, tip açıklamasına düştü
    istem, ayarlar = llm.istemler[0]
    assert ayarlar["tool"] == "write_strategies" and "Class(**values)" in istem
    # ikinci kez: LLM'e sorulmaz
    assert plan_from_llm(aday(), None, tmp_path, "kutuphane", "1.0", "2.0").source == "llm"


def test_llm_denenemez_derse(tmp_path):
    llm = FakeLLM({"testable": False, "reason": "veritabanı oturumu gerekiyor"})
    plan = plan_from_llm(aday(), llm, tmp_path, "kutuphane", "1.0", "2.0")
    assert plan.source == "none" and "veritabanı" in plan.reason


def test_llm_olmadan_tip_aciklamasi():
    plan = plan_from_annotations(aday(params=[("x", "int", False), ("s", "Schema", True)]))
    assert plan.source == "annotations" and set(plan.strategies) == {"x"}
    plan = plan_from_annotations(aday(params=[("s", "Schema", False)]))
    assert plan.source == "none" and "s: Schema" in plan.reason


# --- karşılaştırma ---------------------------------------------------------------------------


@pytest.mark.parametrize(("eski", "yeni", "tur"), [
    ({"ok": 1}, {"ok": 1}, None),
    ({"ok": {"a": 1}}, {"ok": {"a": 2}}, "result_changed"),
    ({"ok": 1}, {"error": "ValidationError", "message": "x"}, "now_raises"),
    ({"error": "ValueError", "message": "x"}, {"ok": 1}, "no_longer_raises"),
    ({"error": "ValueError", "message": "a"}, {"error": "TypeError", "message": "a"},
     "exception_changed"),
    ({"error": "ValidationError", "message": "v1 metni"},
     {"error": "ValidationError", "message": "v2 metni"}, None),  # mesaj karşılaştırılmaz
])
def test_ciktilar_karsilastirilir(eski, yeni, tur):
    assert compare_outputs(eski, yeni) == tur


def test_calistirma_betigi(tmp_path):
    (tmp_path / "paket").mkdir()
    (tmp_path / "paket" / "__init__.py").write_text(textwrap.dedent('''\
        import dataclasses, enum, itertools
        sayac = itertools.count()
        class Renk(enum.Enum):
            KIRMIZI = 1
        @dataclasses.dataclass
        class Nokta:
            x: int
            renk: Renk = Renk.KIRMIZI
        def nokta(x):
            return Nokta(x)
        def kume(x):
            return {3, 1, x}
        def sayan():
            return next(sayac)
        def sonsuz():
            while True:
                pass
        def hata(x):
            raise ValueError(f"kötü {x}")
        '''))
    fonksiyonlar = [{"id": str(i), "module": "paket", "qualname": ad, "inputs": girdiler}
                    for i, (ad, girdiler) in enumerate([
                        ("nokta", [{"x": 1}]), ("kume", [{"x": 2}]), ("sayan", [{}]),
                        ("sonsuz", [{}]), ("hata", [{"x": 5}]), ("olmayan", [{}])])]
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"roots": [str(tmp_path)], "functions": fonksiyonlar,
                                "timeout": 0.5, "repeat": True}))
    (tmp_path / "betik.py").write_text(HARNESS)
    subprocess.run([sys.executable, str(tmp_path / "betik.py"), str(spec),
                    str(tmp_path / "sonuc.json")], check=True, timeout=60)
    sonuc = json.loads((tmp_path / "sonuc.json").read_text())
    assert sonuc["0"]["outputs"][0]["ok"] == {
        "__type__": "Nokta", "fields": {"x": 1, "renk": {"__enum__": "Renk", "value": 1}}}
    assert sonuc["1"]["outputs"][0]["ok"] == [1, 2, 3]
    assert sonuc["2"]["outputs"][0]["nondeterministic"] is True
    assert sonuc["3"]["outputs"][0]["error"] == "Timeout"
    assert sonuc["4"]["outputs"][0] == {"error": "ValueError", "message": "kötü 5"}
    assert sonuc["5"]["import_error"].startswith("AttributeError")


# --- uçtan uca: iki sahte ortam -----------------------------------------------------------------

ESKI = "def kare(x):\n    return x * x\n\nVARSAYILAN = 0\n"
YENI = "def kare(x):\n    return x * x if x >= 0 else -(x * x)\n\nVARSAYILAN = 0\n"
PROJE_KODU = textwrap.dedent('''\
    import kutuphane


    def alan(kenar: int):
        return kutuphane.kare(kenar)


    def toplam(a: int, b: int):
        return kutuphane.kare(a) + b * 0


    def ayni_kalan(x: int):
        return kutuphane.kare(abs(x))
    ''')


@pytest.fixture
def iki_ortam(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("POSIX venv düzeni")
    eski = sahte_ortam(tmp_path / "eski", ESKI, "1.0")
    yeni = sahte_ortam(tmp_path / "yeni", YENI, "2.0")
    monkeypatch.setattr(difftest_env(), "build_environment",
                        lambda *a, **k: NewEnvironment(yeni, yeni.parent.parent, True,
                                                       "kutuphane", "2.0"))
    proje = tmp_path / "proje"
    (proje / "hesap").mkdir(parents=True)
    (proje / "hesap" / "__init__.py").write_text("")
    (proje / "hesap" / "alan.py").write_text(PROJE_KODU)
    kullanimlar = satirlar_icin_kullanimlar(PROJE_KODU, "hesap/alan.py", "kutuphane.kare")
    return eski, proje, kullanimlar


def difftest_env():
    from code_update_bot.ecosystems.python import environment
    return environment


def test_davranis_farki_bulunur(iki_ortam, tmp_path):
    eski, proje, kullanimlar = iki_ortam
    sonuc = PythonDifferentialTester(cache=tmp_path / "onbellek").compare(
        proje, kullanimlar, {}, python=eski, package="kutuphane", old_version="1.0",
        new_version="2.0", examples=30)

    durumlar = {f.function.rsplit(".", 1)[-1]: f for f in sonuc.functions}
    assert set(durumlar) == {"alan", "toplam", "ayni_kalan"}, sonuc.notes
    alan = durumlar["alan"]
    assert alan.status == "different" and alan.strategy == "annotations"
    assert set(alan.kinds) == {"result_changed"} and 0 < alan.differences < alan.inputs
    ornek = alan.examples[0]
    girdi = json.loads(ornek.input)["kenar"]
    assert girdi < 0 and ornek.old == str(girdi * girdi) and ornek.new == str(-(girdi * girdi))
    assert durumlar["ayni_kalan"].status == "same"
    assert "kare(kenar)" in (proje / "hesap" / "alan.py").read_text()  # proje değişmedi


def test_duzeltilmis_kod_yeni_ortamda_kullanilir(iki_ortam, tmp_path):
    eski, proje, kullanimlar = iki_ortam
    duzeltilmis = PROJE_KODU.replace("return kutuphane.kare(kenar)",
                                     "return kutuphane.kare(abs(kenar))")
    sonuc = PythonDifferentialTester(cache=tmp_path).compare(
        proje, kullanimlar, {"hesap/alan.py": duzeltilmis}, python=eski, package="kutuphane",
        old_version="1.0", new_version="2.0", examples=30)
    alan = next(f for f in sonuc.functions if f.function.endswith(".alan"))
    assert alan.status == "same"  # düzeltme davranışı korudu


def test_eski_ortamda_yanlis_surum(iki_ortam, tmp_path):
    eski, proje, kullanimlar = iki_ortam
    sonuc = PythonDifferentialTester(cache=tmp_path).compare(
        proje, kullanimlar, {}, python=eski, package="kutuphane", old_version="0.9",
        new_version="2.0")
    assert sonuc.functions == [] and "kutuphane 1.0 kurulu" in sonuc.notes[0]


def test_codemod_difftest_komutu(iki_ortam, tmp_path, monkeypatch, capsys):
    from code_update_bot.cli import main
    from code_update_bot.core.cache import ENV_VAR

    eski, proje, kullanimlar = iki_ortam
    monkeypatch.setattr(verifier, "find_pyright", lambda: None)
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({"package": "kutuphane", "old_version": "1.0",
                                "new_version": "2.0",
                                "usages": [u.to_dict() for u in kullanimlar]}))
    kod = main(["codemod", str(proje), "kutuphane", "1.0", "2.0", "--usages", str(etki),
                "--no-llm", "--difftest", "--python", str(eski)])
    cikti = capsys.readouterr().out
    assert kod == 0
    assert "Davranış karşılaştırması" in cikti
    assert "[FARK] hesap.alan.alan (fonksiyon, hesap/alan.py:4)" in cikti
    assert "tanesinde sonuç değişti" in cikti and "[aynı] 1 fonksiyon/sınıf: ayni_kalan" in cikti


def test_aday_yoksa(tmp_path):
    (tmp_path / "p").mkdir()
    sonuc = PythonDifferentialTester(cache=tmp_path).compare(
        tmp_path / "p", [], {}, python=Path("/x/bin/python"), package="k", old_version="1",
        new_version="2")
    assert sonuc.functions == [] and "bulunamadı" in sonuc.notes[0]


def test_modul_kok_klasoru():
    assert difftest.import_root(Path("src/pkg/a.py"), Path("/yok")) == ("a", "src/pkg")


def test_hep_ayni_sonuc_uyarisi():
    from code_update_bot.ecosystems.python.difftest import compare_function

    girdiler = [{"x": 1}, {"x": 2}]
    ayni = {"outputs": [{"ok": None}, {"ok": None}]}
    sonuc = compare_function(aday(), girdiler, ayni, ayni, InputPlan("annotations"))
    assert sonuc.status == "same" and "ulaşılmamış olabilir" in sonuc.reason
    hata = {"outputs": [{"error": "E"}, {"error": "E"}]}
    sonuc = compare_function(aday(), girdiler, hata, hata, InputPlan("annotations"))
    assert "iki sürüm de hata verdi" in sonuc.reason
