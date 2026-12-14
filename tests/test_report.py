"""Cuma: risk raporu (değerlendirme kuralları ve Markdown)."""

import json

import pytest

from code_update_bot.core.risk_report import assess, render, to_markdown, usage_status
from code_update_bot.models import RiskLevel

LOW, MEDIUM, HIGH = RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH


def kullanim(symbol, kind, file="app/m.py", line=1, certain=True, covered=None, snippet="x"):
    return {"file": file, "line": line, "column": 1, "snippet": snippet, "certain": certain,
            "covered_by_tests": covered,
            "change": {"symbol": symbol, "kind": kind, "package": "pydantic"}}


def sonuc(**kwargs):
    veri = {"package": "pydantic", "old_version": "1.10", "new_version": "2.5",
            "project": "/p", "usages": [], "codemods": [], "skipped": [], "fixes": [],
            "dependencies": None, "verification": None, "attempts": [], "differential": None}
    veri.update(kwargs)
    return veri


def duzeltme(symbol, file, *lines):
    return {"symbol": symbol, "file": file, "lines": list(lines), "origin": "template"}


DICT, CONFIG = "pydantic.main.BaseModel.dict", "pydantic.main.BaseModel.Config"


# --- kullanım durumları ----------------------------------------------------------------------


@pytest.mark.parametrize(("durum", "ek", "seviye"), [
    ("fixed", {}, LOW),
    ("fixed_uncovered", {"covered": False}, MEDIUM),
    ("not_needed", {}, LOW),
    ("possible", {"certain": False}, MEDIUM),
    ("possible_deprecated", {"certain": False, "kind": "deprecated"}, LOW),
    ("behavior", {"kind": "behavior"}, HIGH),
    ("behavior_covered", {"kind": "behavior", "covered": True}, MEDIUM),
    ("manual", {}, HIGH),
    ("manual_deprecated", {"kind": "deprecated"}, MEDIUM),
])
def test_kullanim_riski(durum, ek, seviye):
    kind = ek.pop("kind", "removed")
    u = kullanim(DICT, kind, **ek)
    fixes = [duzeltme(DICT, "app/m.py", 1)] if durum.startswith("fixed") else []
    skipped = []
    if durum == "not_needed":
        skipped = [{"symbol": DICT, "file": "app/m.py", "line": 1,
                    "reason": "değişiklik gerekmiyor: import taşınınca yerel ad aynı"}]
    elif durum.startswith("behavior"):
        skipped = [{"symbol": DICT, "file": "app/m.py", "line": 1,
                    "reason": "davranış değişikliği: ..."}]
    satir = usage_status(sonuc(usages=[u], fixes=fixes, skipped=skipped))[0]
    assert satir["status"] == durum.split("_")[0] if durum != "not_needed" else "not_needed"
    assert satir["level"] == seviye


def test_elle_kalan_kullanimin_sebebi():
    u = kullanim(CONFIG, "removed")
    birimler = [{"symbol": CONFIG, "status": "needs_llm"}]
    assert usage_status(sonuc(usages=[u], codemods=birimler))[0]["reason"] == \
        "LLM gerekli (LLM kapalıydı)"
    birimler = [{"symbol": CONFIG, "status": "manual", "explanation": "tasarım kararı"}]
    assert usage_status(sonuc(usages=[u], codemods=birimler))[0]["reason"] == "tasarım kararı"


# --- genel değerlendirme ------------------------------------------------------------------------


def calisma(started=True, **kwargs):
    return {"started": started, "summary": "", "outcomes": {}, "messages": {}, "error_lines": {},
            "frames": {}, "passed": 0, "failed": 0, "errors": 0, **kwargs}


def dogrulama(**kwargs):
    v = {"success": False, "output": "", "baseline": calisma(passed=10), "before": calisma(),
         "after": calisma(), "fixed": [], "still_failing": [], "regressions": [],
         "preexisting": [], "type_errors_added": [], "type_errors_removed": 0, "typecheck": ""}
    v.update(kwargs)
    return v


def test_her_sey_duzeltildi_ve_testler_geciyor_dusuk():
    veri = sonuc(usages=[kullanim(DICT, "deprecated", covered=True)],
                 fixes=[duzeltme(DICT, "app/m.py", 1)],
                 verification=dogrulama(success=True, after=calisma(passed=10)))
    rapor = assess(veri)
    assert rapor.level == LOW and rapor.verified is True
    assert rapor.reasons == ["Testler yeni sürümle ve düzeltmeyle geçiyor."]
    assert "--difftest" in rapor.actions[-1]


def test_dogrulanmadiysa_orta():
    veri = sonuc(usages=[kullanim(DICT, "deprecated")], fixes=[duzeltme(DICT, "app/m.py", 1)])
    rapor = assess(veri)
    assert rapor.level == MEDIUM and rapor.verified is None
    assert any("doğrulanmadı" in r for r in rapor.reasons)
    assert any("--verify" in a for a in rapor.actions)


def test_kirik_testler_hata_mesajina_gore_gruplanir():
    after = calisma(
        error_lines={"t1": "ArgumentError: Strings", "t2": "ArgumentError: Strings",
                     "t3": "ArgumentError: Strings", "t4": "KeyError: x", "t5": "NameError"},
        frames={"t1": [["tests/a.py", 3], ["pkg/eager.py", 65]], "t2": [["pkg/eager.py", 63]],
                "t3": [["pkg/eager.py", 65]], "t4": [["pkg/b.py", 9]], "t5": [["pkg/c.py", 1]]})
    veri = sonuc(verification=dogrulama(after=after, still_failing=["t1", "t2", "t3", "t4"],
                                        regressions=["t5"]))
    rapor = assess(veri)
    testler = [i for i in rapor.items if i.category == "tests"]
    assert [i.title for i in testler] == ["Düzeltmenin bozduğu 1 test", "Kırık kalan 3 test",
                                          "Kırık kalan 1 test"]
    assert testler[1].locations == ["pkg/eager.py:65", "pkg/eager.py:63"]
    assert rapor.level == HIGH
    assert rapor.reasons[:2] == ["Düzeltme, önceden geçen testleri bozuyor.",
                                 "Düzeltmeye rağmen 4 test kırık."]
    assert rapor.actions[0].startswith("Düzeltmenin bozduğu 1 test (pkg/c.py:1): NameError")


def test_testler_baslayamadi():
    after = calisma(started=False, error_lines={"<pytest başlatılamadı>": "PydanticUserError: x"},
                    frames={"<pytest başlatılamadı>": [["pkg/h.py", 21]]})
    rapor = assess(sonuc(verification=dogrulama(after=after)))
    assert rapor.items[0].title == "Testler yeni sürümle başlayamıyor"
    assert rapor.items[0].locations == ["pkg/h.py:21"]
    assert "Testler yeni sürümle hiç başlayamıyor." in rapor.reasons


def test_davranis_farki_yuksek():
    fark = {"function": "pkg.m.Reference", "file": "pkg/m.py", "line": 4, "status": "different",
            "inputs": 30, "kinds": {"now_raises": 29}, "reason": "",
            "examples": [{"kind": "now_raises", "input": '{"ref": ""}', "old": "ok",
                          "new": "ValidationError | x"}]}
    ayni = {"function": "pkg.m.Info", "status": "same", "reason": ""}
    rapor = assess(sonuc(differential={"functions": [fark, ayni], "notes": []}))
    assert rapor.level == HIGH and rapor.behavior_diffs == ["pkg.m.Reference"]
    assert rapor.items[0].detail == "30 girdiden 29 tanesinde artık hata veriyor"
    assert any(a.startswith("Davranış farkını incele: pkg.m.Reference") for a in rapor.actions)


def test_kilit_dosyasi_orta():
    rapor = assess(sonuc(dependencies={"changes": ["pyproject.toml:3: ^1 -> ^2.5"],
                                       "manual": ["poetry.lock değişmedi: ..."], "files": {}}))
    assert rapor.level == MEDIUM
    assert rapor.actions == ["Bağımlılık dosyası: poetry.lock değişmedi: ..."]


def test_degisiklikler_riskten_ve_buyuklukten_siralanir():
    usages = ([kullanim(DICT, "deprecated", line=i) for i in range(1, 6)]
              + [kullanim(CONFIG, "removed", line=20)]
              + [kullanim("pydantic.Extra", "deprecated", line=30)])
    fixes = [duzeltme(DICT, "app/m.py", *range(1, 6))]
    rapor = assess(sonuc(usages=usages, fixes=fixes))
    degisiklikler = [(i.title, i.level) for i in rapor.items if i.category == "change"]
    assert degisiklikler == [(CONFIG, HIGH), ("pydantic.Extra", MEDIUM), (DICT, LOW)]
    config = next(i for i in rapor.items if i.title == CONFIG)
    assert config.locations == ["app/m.py:20"] and config.counts == {"manual": 1}


# --- Markdown ---------------------------------------------------------------------------------


def test_markdown_bolumleri_ve_kacislar():
    after = calisma(summary="1 failed, 9 passed", error_lines={"t1": "AssertionError: a | b"},
                    frames={"t1": [["pkg/x.py", 3]]}, passed=9, failed=1)
    veri = sonuc(
        usages=[kullanim(CONFIG, "removed", snippet="class Config:", covered=False),
                kullanim(DICT, "deprecated", line=2, covered=True)],
        fixes=[duzeltme(DICT, "app/m.py", 2)],
        codemods=[{"symbol": DICT, "method": "template", "origin": "template",
                   "status": "ready", "applied": 1, "usages": 1, "explanation": "şablon"}],
        verification=dogrulama(after=after, still_failing=["t1"], typecheck="tamam"),
        attempts=[{"attempt": 1, "summary": "hâlâ kırık 1", "actions": []},
                  {"attempt": 2, "summary": "hâlâ kırık 1", "actions": ["yeni: x | y"]}],
        dependencies={"changes": ["setup.py:3: >= 1.0 -> >= 2.5"], "manual": []})
    _, md = render(veri)
    for baslik in ("# Yükseltme risk raporu: pydantic 1.10 → 2.5", "## Özet",
                   "## Yapılması gerekenler", "## Değişiklik bazında", "## Testler",
                   "### Doğrulama döngüsü", "### Kırık testlerin sebepleri", "## Test kapsamı",
                   "## Codemod'lar", "## Bağımlılık dosyası", "## Yöntem"):
        assert baslik in md, baslik
    assert "🔴 **YÜKSEK**" in md
    assert "| 1 kullanım" not in md and "2 kullanım, 1 dosya" in md
    assert "a \\| b" in md and "x \\| y" in md  # tablo hücresinde | kaçırıldı
    assert "Etkilenen 2 satırın 1 tanesi testlerde çalışıyor, 1 tanesi hiç çalışmıyor" in md
    assert "`app/m.py:1` `class Config:` — elle düzeltilmeli" in md
    assert "pyright: düzeltme yeni hata getirmedi" in md
    assert "## Davranış farkları" not in md  # diferansiyel test yapılmadı


def test_kapsam_olculmediyse():
    md = to_markdown(assess(sonuc(usages=[kullanim(DICT, "deprecated")])),
                     sonuc(usages=[kullanim(DICT, "deprecated")]))
    assert "Kapsam ölçülmedi" in md and "analyze --coverage" in md


def test_bos_sonuc():
    rapor, md = render(sonuc())
    assert rapor.level == LOW and rapor.reasons == ["Riskli bir bulgu yok."]
    assert "0 kullanım, 0 dosya" in md and "doğrulanmadı" in md


# --- komut satırı -----------------------------------------------------------------------------


def test_report_komutu(tmp_path, capsys):
    from code_update_bot.cli import main

    dosya = tmp_path / "sonuc.json"
    dosya.write_text(json.dumps(sonuc(usages=[kullanim(CONFIG, "removed")])))
    assert main(["report", str(dosya), "--output", str(tmp_path / "rapor.md")]) == 0
    assert "genel risk: YÜKSEK" in capsys.readouterr().out
    assert "`pydantic.main.BaseModel.Config`" in (tmp_path / "rapor.md").read_text()

    assert main(["report", str(dosya)]) == 0  # --output yoksa ekrana
    assert capsys.readouterr().out.startswith("# Yükseltme risk raporu")

    (tmp_path / "bozuk.json").write_text("[1, 2]")
    assert main(["report", str(tmp_path / "bozuk.json")]) == 1
    assert "codemod ... --json" in capsys.readouterr().out


def test_codemod_report_secenegi(tmp_path, monkeypatch, capsys):
    from code_update_bot.cli import main
    from code_update_bot.core.cache import ENV_VAR
    from code_update_bot.models import Change, ChangeKind, Usage

    proje = tmp_path / "proje"
    proje.mkdir()
    (proje / "m.py").write_text("def f(u):\n    return u.dict()\n")
    degisiklik = Change("pydantic", "1.10", "2.5", ChangeKind.DEPRECATED, DICT,
                        "pydantic.main.BaseModel.model_dump", "", "api_diff")
    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({"package": "pydantic", "old_version": "1.10",
                                "new_version": "2.5", "usages": [
                                    Usage("m.py", 2, 14, "return u.dict()", degisiklik,
                                          via="call").to_dict()]}))
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    rapor = tmp_path / "rapor.md"
    kod = main(["codemod", str(proje), "pydantic", "1.10", "2.5", "--usages", str(etki),
                "--no-llm", "--report", str(rapor), "--json"])
    assert kod == 0
    veri = json.loads(capsys.readouterr().out)
    assert veri["risk"]["level"] == "medium"  # düzeltildi ama doğrulanmadı
    assert veri["usages"][0]["file"] == "m.py"
    md = rapor.read_text()
    assert "🟡 **ORTA**" in md and "1 düzeltildi" in md


# --- doğrulama döngüsünde eklenen düzeltmeler ve davranış karşılaştırması hataları ---------------


def _gecen_sonuc(**kwargs):
    u = kullanim(DICT, "removed", covered=True)
    v = {"success": True, "before": calisma(passed=7, outcomes={"t": "passed"}),
         "after": calisma(passed=7, outcomes={"t": "passed"}),
         "after_fix": calisma(passed=7, outcomes={"t": "passed"})}
    fixes = [duzeltme(DICT, "app/m.py", 1)] + kwargs.pop("fixes", [])
    return sonuc(usages=[u], fixes=fixes, verification=v, **kwargs)


def test_temel_durum_dusuk():
    assert assess(_gecen_sonuc()).level == LOW


def test_dogrulamada_eklenen_duzeltme_orta():
    ek = [duzeltme("pydantic (doğrulama): TS2345 ...", "app/a.py", 3),
          duzeltme("pydantic (doğrulama): TS2322 ...", "app/a.py", 9),
          duzeltme("pydantic (doğrulama): TS2339 ...", "app/b.py", 2)]
    rapor, metin = render(_gecen_sonuc(fixes=ek))
    assert rapor.level == MEDIUM
    assert any("2 dosyadaki düzeltme etki analizinin dışında" in r for r in rapor.reasons)
    assert any(a.startswith("Doğrulama döngüsünde eklenen 2 dosyadaki") and "app/a.py, app/b.py"
               in a for a in rapor.actions)
    assert "| Doğrulamadan eklenen düzeltme | 2 dosyada" in metin  # kayıt değil dosya sayısı


@pytest.mark.parametrize(("durum", "seviye"), [
    ("error", MEDIUM), ("same", LOW), ("untestable", LOW), ("nondeterministic", LOW),
])
def test_davranis_karsilastirmasi_hatasi(durum, seviye):
    fark = {"functions": [{"function": "app.f", "file": "app/m.py", "line": 1,
                           "status": durum, "reason": "eski sürümde yüklenemedi"}]}
    rapor = assess(_gecen_sonuc(differential=fark))
    assert rapor.level == seviye
    assert any("karşılaştırması 1 fonksiyon/değerde yapılamadı" in r
               for r in rapor.reasons) == (durum == "error")
