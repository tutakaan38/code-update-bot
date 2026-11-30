"""Salı: izole kopyada doğrulama, yeni sürümlü ortam, bağımlılık satırı güncellemesi."""

import json
import shutil
import site
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from packaging.version import Version

from code_update_bot.ecosystems.python import environment, verifier
from code_update_bot.ecosystems.python.dependencies import (
    new_pep440,
    new_poetry,
    update_declarations,
)
from code_update_bot.ecosystems.python.environment import (
    NewEnvironment,
    find_project_install,
    requirements_for_new_env,
)
from code_update_bot.ecosystems.python.verifier import (
    PythonVerifier,
    classify_tests,
    clean_environment,
    compare_type_errors,
    copy_project,
    parse_junit,
)
from code_update_bot.models import TestRun, VerificationResult

# --- bağımlılık satırı ----------------------------------------------------------------


@pytest.mark.parametrize(("eski", "yeni"), [
    ("==1.10.13", "==2.5.3"),
    (">=1.8,<2", ">=2.5.3,<3"),
    (">=1.8, <2", ">=2.5.3, <3"),
    (">=0.8.0", ">=2.5.3"),
    (">= 1.0", ">= 2.5.3"),
    ("~=1.10", ">=2.5.3,<3"),
    ("==1.*", ">=2.5.3,<3"),
    ("!=1.5", None),
])
def test_pep440_yeni_aralik(eski, yeni):
    assert new_pep440(eski, Version("2.5.3")) == yeni


@pytest.mark.parametrize(("eski", "yeni"), [
    ("^1.6.1", "^2.5.3"),
    ("~1.4", "~2.5.3"),
    ("1.10.13", "2.5.3"),
    (">=1.8,<2", ">=2.5.3,<3"),
    ("^1.4 || ^2.0", None),
    ("*", None),
])
def test_poetry_yeni_aralik(eski, yeni):
    assert new_poetry(eski, Version("2.5.3")) == yeni


def test_sifirli_surumde_sonraki_minor():
    assert new_pep440(">=0.14,<0.15", Version("0.15.1")) == ">=0.15.1,<0.16"


def test_bagimlilik_dosyalari_guncellenir(tmp_path):
    (tmp_path / "pyproject.toml").write_text(textwrap.dedent("""\
        [project]
        keywords = ["pydantic", "yaml"]
        dependencies = [
            "pydantic[email]>=1.8,<2; python_version >= '3.8'",  # yorum kalmalı
            "pydantic-core>=1",
        ]

        [tool.poetry.dependencies]
        pydantic = {version = "^1.6.1", optional = true}

        [tool.mypy]
        plugins = ["pydantic.mypy"]
        """))
    (tmp_path / "setup.py").write_text('install_requires=["Flask>=0.10", "Pydantic==1.10.13"]\n')
    (tmp_path / "requirements.txt").write_text("pydantic >= 1.0\npyyaml\n")
    (tmp_path / "requirements-dev.txt").write_text("pydantic ^1.4 || ^2.0\n")
    (tmp_path / "poetry.lock").write_text("")

    guncelleme = update_declarations(tmp_path, "pydantic", "2.5.3")

    pyproject = guncelleme.files["pyproject.toml"]
    assert '"pydantic[email]>=2.5.3,<3; python_version >= \'3.8\'",  # yorum kalmalı' in pyproject
    assert '"pydantic-core>=1"' in pyproject  # başka paket
    assert 'pydantic = {version = "^2.5.3", optional = true}' in pyproject
    assert 'keywords = ["pydantic", "yaml"]' in pyproject
    assert 'plugins = ["pydantic.mypy"]' in pyproject
    assert guncelleme.files["setup.py"] == \
        'install_requires=["Flask>=0.10", "Pydantic==2.5.3"]\n'
    assert guncelleme.files["requirements.txt"] == "pydantic >= 2.5.3\npyyaml\n"
    assert "requirements-dev.txt" not in guncelleme.files
    assert len(guncelleme.changes) == 4
    assert any("poetry.lock" in m for m in guncelleme.manual)
    assert (tmp_path / "requirements.txt").read_text() == "pydantic >= 1.0\npyyaml\n"


# --- yeni sürümlü ortam ----------------------------------------------------------------


def test_freeze_listesinden_proje_ve_kutuphane_cikar(tmp_path):
    proje = tmp_path / "proje"
    satirlar = [
        "annotated-types==0.8.0",
        f"-e file://{proje}",
        f"benim-paketim @ file://{proje}/alt",
        "-e file:///baska/yerel/paket",
        "Pydantic==1.10.11",
        "pydantic-core==2.14.6",
        "# yorum",
    ]
    assert requirements_for_new_env(satirlar, proje, "pydantic") == [
        "annotated-types==0.8.0", "-e file:///baska/yerel/paket", "pydantic-core==2.14.6"]


def test_projenin_kurulumu_bulunur(tmp_path, monkeypatch):
    proje = tmp_path / "proje"
    (proje / "src").mkdir(parents=True)
    sp = tmp_path / "site-packages"
    dist = sp / "proje-1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "direct_url.json").write_text(json.dumps(
        {"url": f"file://{proje}", "dir_info": {"editable": True}}))
    (sp / "__editable__.proje-1.0.pth").write_text(f"{proje}/src\n")
    (sp / "__editable___diger_finder.py").write_text(
        f"MAPPING: dict[str, str] = {{'paket': '{proje}/paket'}}\n")
    (sp / "baska.pth").write_text("/baska/yol\nimport os\n")
    monkeypatch.setattr(environment, "site_packages", lambda python: sp)

    kurulum = find_project_install(Path("python"), proje)
    assert kurulum.dist_info == dist
    assert kurulum.roots == [(proje / "src").resolve(), proje.resolve()]


def test_kurulum_bulunamazsa_src_veya_kok(tmp_path, monkeypatch):
    monkeypatch.setattr(environment, "site_packages", lambda python: tmp_path / "bos")
    (tmp_path / "bos").mkdir()
    (tmp_path / "p1" / "src").mkdir(parents=True)
    (tmp_path / "p2").mkdir()
    assert find_project_install(Path("x"), tmp_path / "p1").roots == \
        [(tmp_path / "p1" / "src").resolve()]
    assert find_project_install(Path("x"), tmp_path / "p2").roots == \
        [(tmp_path / "p2").resolve()]


# --- doğrulayıcının parçaları -----------------------------------------------------------

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest">
  <testcase classname="tests.test_a" name="test_gecer" time="0.01"/>
  <testcase classname="tests.test_a" name="test_kalir" time="0.01">
    <failure message="AttributeError: 'User' object has no attribute 'dict'">trace
  satır 1
E   AttributeError: 'User' object has no attribute 'dict'</failure>
  </testcase>
  <testcase classname="tests.test_a" name="test_atlanir" time="0"><skipped message="x"/></testcase>
  <testcase classname="" name="tests.test_b" time="0"><error message="collection failure">ImportError</error></testcase>
</testsuite></testsuites>"""


def test_junit_okunur(tmp_path):
    dosya = tmp_path / "j.xml"
    dosya.write_text(JUNIT)
    sonuclar, mesajlar = parse_junit(dosya)
    assert sonuclar == {"tests.test_a::test_gecer": "passed", "tests.test_a::test_kalir": "failed",
                        "tests.test_a::test_atlanir": "skipped", "tests.test_b": "error"}
    assert mesajlar["tests.test_a::test_kalir"].startswith("AttributeError: 'User'")
    assert "satır 1" in mesajlar["tests.test_a::test_kalir"]


def test_testler_siniflandirilir():
    def calisma(**sonuclar):
        return TestRun("x", outcomes=sonuclar)

    eski = calisma(t1="passed", t2="passed", t3="passed", t4="failed", t5="passed")
    once = calisma(t1="failed", t2="failed", t3="passed", t4="failed", t5="passed")
    sonra = calisma(t1="passed", t2="failed", t3="error", t4="failed", t5="passed",
                    t6="error")  # t6: düzeltmeden sonra çıkan toplama hatası
    sonuc = VerificationResult(success=False, output="")
    classify_tests(eski, once, sonra, sonuc)
    assert sonuc.fixed == ["t1"]
    assert sonuc.still_failing == ["t2"]
    assert sonuc.regressions == ["t3", "t6"]
    assert sonuc.preexisting == ["t4"]


def test_pyright_karsilastirmasi_satir_kaymasina_dayanikli():
    once = [("a.py", 10, "reportAttributeAccessIssue", "x yok"), ("a.py", 20, "r", "eski hata")]
    sonra = [("a.py", 11, "reportAttributeAccessIssue", "x yok"), ("a.py", 30, "r2", "yeni")]
    eklenen, giderilen = compare_type_errors(once, sonra)
    assert eklenen == ["a.py:30: yeni (r2)"]
    assert giderilen == 1


def test_gizli_ortam_degiskenleri_gecmez(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-gizli")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-gizli")
    monkeypatch.setenv("PYTHONPATH", "/bir/yol")
    monkeypatch.setenv("DIGER", "kalir")
    ortam = clean_environment(Path("/venv/bin/python"))
    assert "ANTHROPIC_API_KEY" not in ortam and "GITHUB_TOKEN" not in ortam
    assert "PYTHONPATH" not in ortam
    assert ortam["DIGER"] == "kalir" and ortam["VIRTUAL_ENV"] == "/venv"
    assert ortam["PATH"].startswith("/venv/bin")


@pytest.mark.skipif(shutil.which("git") is None, reason="git yok")
def test_kopya_git_dosyalarini_alir(tmp_path):
    proje = tmp_path / "proje"
    (proje / "pkg").mkdir(parents=True)
    (proje / "pkg" / "a.py").write_text("x = 1\n")
    (proje / ".gitignore").write_text("artik/\n")
    (proje / "artik").mkdir()
    (proje / "artik" / "test-ciktisi.txt").write_text("eski")
    (proje / ".venv").mkdir()
    (proje / ".venv" / "buyuk").write_text("")
    subprocess.run(["git", "init", "-q", str(proje)], check=True)
    subprocess.run(["git", "-C", str(proje), "add", "pkg/a.py", ".gitignore"], check=True)
    (proje / "yeni.py").write_text("")  # takip edilmiyor ama yok sayılmıyor: kopyalanmalı

    kopya = tmp_path / "kopya"
    copy_project(proje, kopya, skip=[])
    assert (kopya / "pkg" / "a.py").read_text() == "x = 1\n"
    assert (kopya / "yeni.py").exists()
    assert not (kopya / "artik").exists()
    assert not (kopya / ".venv").exists() and not (kopya / ".git").exists()


def test_kopya_git_olmadan(tmp_path, monkeypatch):
    monkeypatch.setattr(verifier, "git_files", lambda project: None)
    proje = tmp_path / "proje"
    (proje / "__pycache__").mkdir(parents=True)
    (proje / "a.py").write_text("")
    (proje / "env").mkdir()
    copy_project(proje, tmp_path / "kopya", skip=[proje / "env"])
    assert sorted(p.name for p in (tmp_path / "kopya").iterdir()) == ["a.py"]


# --- uçtan uca: iki sahte ortam ----------------------------------------------------------

ESKI_KUTUPHANE = "def eski_ad():\n    return 1\n"
YENI_KUTUPHANE = "def yeni_ad():\n    return 1\n"  # 2.0: fonksiyonun adı değişti


def sahte_ortam(klasor: Path, kutuphane: str, surum: str) -> Path:
    """Botun pytest'ini gören, içinde 'kutuphane' modülü olan küçük bir sanal ortam."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(klasor)], check=True)
    python = klasor / "bin" / "python"
    kod = "import sysconfig; print(sysconfig.get_paths()['purelib'])"
    sp = Path(subprocess.run([python, "-c", kod], capture_output=True, text=True,
                             check=True).stdout.strip())
    (sp / "bot.pth").write_text("\n".join(site.getsitepackages()) + "\n")
    (sp / "kutuphane.py").write_text(kutuphane)
    dist = sp / f"kutuphane-{surum}.dist-info"  # importlib.metadata sürümü buradan okur
    dist.mkdir()
    (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: kutuphane\nVersion: {surum}\n")
    return python


@pytest.fixture
def ortamlar(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("POSIX venv düzeni")
    eski = sahte_ortam(tmp_path / "eski", ESKI_KUTUPHANE, "1.0")
    yeni = sahte_ortam(tmp_path / "yeni", YENI_KUTUPHANE, "2.0")

    def kur(old_python, project, package, version, cache, progress=None):
        return NewEnvironment(yeni, yeni.parent.parent, True, package, version)

    monkeypatch.setattr(verifier, "build_environment", kur)
    proje = tmp_path / "proje"
    (proje / "tests").mkdir(parents=True)
    (proje / "app.py").write_text("import kutuphane\n\n\ndef deger():\n"
                                  "    return kutuphane.eski_ad()\n\n\ndef iki():\n"
                                  "    return 2\n")
    (proje / "tests" / "test_app.py").write_text(
        "import app\n\n\ndef test_deger():\n    assert app.deger() == 1\n\n\n"
        "def test_iki():\n    assert app.iki() == 2\n")
    return eski, proje


def test_dogrulama_basarili(ortamlar, tmp_path):
    eski, proje = ortamlar
    duzeltilmis = (proje / "app.py").read_text().replace("eski_ad", "yeni_ad")
    sonuc = PythonVerifier(cache=tmp_path / "onbellek").verify(
        proje, {"app.py": duzeltilmis}, python=eski, package="kutuphane", new_version="2.0",
        old_version="1.0", test_args=["tests"])

    assert sonuc.baseline.passed == 2
    assert sonuc.before.failed == 1 and sonuc.before.passed == 1
    assert "AttributeError" in sonuc.before.messages["tests.test_app::test_deger"]
    assert sonuc.after.passed == 2
    assert sonuc.fixed == ["tests.test_app::test_deger"]
    assert sonuc.success, sonuc.output
    assert sonuc.typecheck == "tamam" or sonuc.typecheck.startswith("atlandı")
    assert "eski_ad" in (proje / "app.py").read_text()  # proje dosyası değişmedi
    assert sonuc.workdir == ""  # kopya silindi


def test_dogrulama_duzeltmenin_bozdugunu_yakalar(ortamlar, tmp_path, monkeypatch):
    monkeypatch.setattr(verifier, "find_pyright", lambda: None)
    eski, proje = ortamlar
    bozuk = (proje / "app.py").read_text().replace("eski_ad", "yeni_ad").replace(
        "return 2", "return 3")
    sonuc = PythonVerifier(cache=tmp_path).verify(
        proje, {"app.py": bozuk}, python=eski, package="kutuphane", new_version="2.0",
        test_args=["tests"], keep=True)

    assert sonuc.regressions == ["tests.test_app::test_iki"]
    assert not sonuc.success
    assert "BROKEN BY THE FIX" in sonuc.output and "assert 3 == 2" in sonuc.output
    assert sonuc.typecheck.startswith("atlandı")
    assert Path(sonuc.workdir, "app.py").read_text() == bozuk  # --keep: kopya duruyor
    shutil.rmtree(Path(sonuc.workdir).parent)


def test_dogrulama_eski_ortamda_testler_calismazsa(ortamlar, tmp_path):
    eski, proje = ortamlar
    (proje / "tests" / "conftest.py").write_text("import olmayan_modul\n")
    sonuc = PythonVerifier(cache=tmp_path).verify(
        proje, {}, python=eski, package="kutuphane", new_version="2.0", test_args=["tests"])
    assert not sonuc.success and sonuc.before is None
    assert "kendi ortamında bile" in sonuc.output


def test_dogrulama_eski_ortamda_baska_surum_varsa_durur(ortamlar, tmp_path):
    """Ortam daha önce yükseltilip öyle kaldıysa (run.py --upgrade gibi) karşılaştırma anlamsız:
    her şey "eski sürümde de kırık" görünür ve sonuç yanlışlıkla DOĞRULANDI olur."""
    eski, proje = ortamlar
    sonuc = PythonVerifier(cache=tmp_path).verify(
        proje, {}, python=eski, package="kutuphane", new_version="2.0", old_version="0.9",
        test_args=["tests"])
    assert not sonuc.success and sonuc.baseline is None  # testler hiç çalışmadı
    assert "kutuphane 1.0 kurulu, ama eski sürüm olarak 0.9 verildi" in sonuc.output
    assert any("kutuphane==0.9" in not_ for not_ in sonuc.notes)


def test_kurulu_surum_okunur(ortamlar):
    from code_update_bot.ecosystems.python.environment import (
        installed_version,
        version_mismatch,
    )

    eski, _ = ortamlar
    assert installed_version(eski, "kutuphane") == "1.0"
    assert installed_version(eski, "olmayan-paket") is None
    assert version_mismatch(eski, "Kutuphane", "1.0.0") is None  # 1.0 == 1.0.0
    assert "kurulu değil" in version_mismatch(eski, "olmayan-paket", "1.0")


# --- komut satırı -----------------------------------------------------------------------


def test_codemod_verify_komutu(tmp_path, monkeypatch, capsys):
    from code_update_bot.cli import main
    from code_update_bot.core.cache import ENV_VAR
    from code_update_bot.ecosystems import ECOSYSTEMS

    proje = tmp_path / "proje"
    proje.mkdir()
    (proje / "requirements.txt").write_text("pydantic>=1.8,<2\n")
    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({"package": "pydantic", "old_version": "1.10.13",
                                "new_version": "2.5.3", "usages": []}))
    gelen = {}

    def sahte_dogrula(project, changes, **kwargs):
        gelen.update(changes=changes, **kwargs)
        return VerificationResult(
            success=False, output="Tests still failing after the fix:\n- t1",
            baseline=TestRun("eski sürüm", summary="2 passed"),
            before=TestRun("yeni sürüm", summary="1 failed, 1 passed"),
            after=TestRun("yeni sürüm + düzeltme", summary="1 failed, 1 passed",
                          outcomes={"t1": "failed"}, messages={"t1": "AttributeError: x"}),
            still_failing=["t1"], typecheck="tamam")

    monkeypatch.setattr(ECOSYSTEMS["python"].verifier, "verify", sahte_dogrula)
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("")
    kod = main(["codemod", str(proje), "pydantic", "1.10.13", "2.5.3", "--usages", str(etki),
                "--no-llm", "--verify", "--python", str(python), "--test-args", "tests -x"])

    assert kod == 1  # doğrulanamadı: CI'da başarısız sayılsın
    cikti = capsys.readouterr().out
    assert "requirements.txt:1: >=1.8,<2 -> >=2.5.3,<3" in cikti
    assert "hâlâ kırık: 1" in cikti and "AttributeError: x" in cikti
    assert "SONUÇ: DOĞRULANAMADI" in cikti
    assert gelen["changes"] == {"requirements.txt": "pydantic>=2.5.3,<3\n"}
    assert gelen["test_args"] == ["tests", "-x"] and gelen["new_version"] == "2.5.3"
    assert gelen["old_version"] == "1.10.13"
    assert (proje / "requirements.txt").read_text() == "pydantic>=1.8,<2\n"


# --- doğrulama döngüsü uçtan uca (Çarşamba) ---------------------------------------------------

RENAME_KODU = '''class Codemod(TargetedTransformer):
    def leave_Attribute(self, original_node, updated_node):
        if self.on_target_line(original_node) and original_node.attr.value == "eski_ad":
            return updated_node.with_changes(attr=cst.Name("yeni_ad"))
        return updated_node
'''


def test_dogrulama_dongusu_kacirilan_kullanimi_duzeltir(ortamlar, tmp_path, monkeypatch, capsys):
    """Etki analizi hiçbir şey bulmamış (boş kullanım listesi). Doğrulama testin kırıldığını
    görür, hatanın satırı (app.py:5) LLM'e verilir, LLM'in codemod'u ikinci denemede onaylanır."""
    from code_update_bot import cli
    from code_update_bot.core.cache import ENV_VAR

    eski, proje = ortamlar
    istemler = []

    class SahteLLM:
        provider, model = "sahte", "model"

        def extract(self, system, prompt, schema, **kwargs):
            istemler.append(prompt)
            return {"can_fix": True, "code": RENAME_KODU, "explanation": "eski_ad -> yeni_ad",
                    "search_pattern": r"\.eski_ad\("}

    monkeypatch.setattr(cli, "client_from_settings", lambda *a, **k: SahteLLM())
    monkeypatch.setattr(verifier, "find_pyright", lambda: None)
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({"package": "kutuphane", "old_version": "1.0",
                                "new_version": "2.0", "usages": []}))
    yama = tmp_path / "duzeltme.patch"

    kod = cli.main(["codemod", str(proje), "kutuphane", "1.0", "2.0", "--usages", str(etki),
                    "--verify", "--python", str(eski), "--test-args", "tests",
                    "--patch", str(yama)])

    cikti = capsys.readouterr().out
    assert kod == 0, cikti
    assert "Deneme 1: hâlâ kırık 1, düzeltmenin bozduğu 0, düzelen 0" in cikti
    assert "yeni: kutuphane (doğrulama): AttributeError" in cikti
    assert "Deneme 2: hâlâ kırık 0, düzeltmenin bozduğu 0, düzelen 1" in cikti
    assert "SONUÇ: DOĞRULANDI" in cikti
    assert len(istemler) == 1 and "app.py" in istemler[0] and "eski_ad" in istemler[0]
    assert "+    return kutuphane.yeni_ad()" in yama.read_text()
    assert "eski_ad" in (proje / "app.py").read_text()  # proje dosyası değişmedi


def test_dongu_llm_olmadan_durur(ortamlar, tmp_path, monkeypatch, capsys):
    from code_update_bot import cli
    from code_update_bot.core.cache import ENV_VAR

    eski, proje = ortamlar
    monkeypatch.setattr(verifier, "find_pyright", lambda: None)
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    etki = tmp_path / "etki.json"
    etki.write_text(json.dumps({"package": "kutuphane", "old_version": "1.0",
                                "new_version": "2.0", "usages": []}))
    kod = cli.main(["codemod", str(proje), "kutuphane", "1.0", "2.0", "--usages", str(etki),
                    "--no-llm", "--verify", "--python", str(eski), "--test-args", "tests"])
    cikti = capsys.readouterr().out
    assert kod == 1
    assert "Döngü durdu: düzeltme değişmedi" in cikti and "LLM kapalı" in cikti
    assert "Deneme 2" not in cikti  # boşuna yeniden doğrulanmadı


def test_once_toplanamayan_testler_bozulan_sayilmaz():
    # pydantic-yaml: yeni sürümde test modülleri import edilemiyordu (toplama hatası, modül
    # düzeyinde). Düzeltme import'u giderince testler ilk kez çalışıyor: kırık olanlar "hâlâ
    # kırık", geçenler "düzelen" sayılmalı, "düzeltmenin bozduğu" değil.
    def calisma(**sonuclar):
        return TestRun("x", outcomes={k.replace("__", "::"): v for k, v in sonuclar.items()})

    eski = calisma(**{"p.test_a__t1": "passed", "p.test_a__t2": "passed",
                      "p.test_b__t3": "passed"})
    once = TestRun("x", outcomes={"p.test_a": "error", "p.test_b::t3": "passed"})
    sonra = calisma(**{"p.test_a__t1": "passed", "p.test_a__t2": "failed",
                       "p.test_b__t3": "passed"})
    sonuc = VerificationResult(success=False, output="")
    classify_tests(eski, once, sonra, sonuc)
    assert sonuc.fixed == ["p.test_a::t1"]
    assert sonuc.still_failing == ["p.test_a::t2"]
    assert sonuc.regressions == []


def test_toplanamayan_moduldeki_testler_kirik_sayilir_ve_en_iyi_deneme_secilmez():
    # openapi-python-client, 30 Kasım: 4. deneme 4 test modülünü import edilemez yaptı; o
    # modüllerin testleri sonuçta görünmediği için "hâlâ kırık" 139'dan 4'e düştü ve bu deneme
    # 306 testi düzelten denemeye tercih edildi.
    from code_update_bot.cli import _score

    eski = TestRun("x", outcomes={"p.test_a::t1": "passed", "p.test_a::t2": "passed",
                                  "p.test_b::t3": "passed"})
    once = TestRun("x", started=False, outcomes={})
    iyi = TestRun("x", outcomes={"p.test_a::t1": "passed", "p.test_a::t2": "passed",
                                 "p.test_b::t3": "failed"})
    kotu = TestRun("x", outcomes={"p.test_a": "error", "p.test_b": "error"})

    sonuclar = []
    for sonra in (iyi, kotu):
        sonuc = VerificationResult(success=False, output="", after=sonra)
        classify_tests(eski, once, sonra, sonuc)
        sonuclar.append(sonuc)
    assert sonuclar[0].fixed == ["p.test_a::t1", "p.test_a::t2"]
    # toplanamayan modüllerin testleri kırık sayılıyor (modül satırları da)
    assert {"p.test_a::t1", "p.test_a::t2", "p.test_b::t3"} <= set(sonuclar[1].still_failing)
    assert _score(sonuclar[0]) < _score(sonuclar[1])
