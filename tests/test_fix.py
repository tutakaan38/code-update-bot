"""Cumartesi: uçtan uca `fix` komutu ve diferansiyel testten davranış testi üretimi."""

import json
import subprocess
import sys

import pytest
from test_difftest import iki_ortam  # noqa: F401 - pytest fixture'ı

from code_update_bot.cli import _apply_problem, _not_newer, main
from code_update_bot.ecosystems.python import verifier
from code_update_bot.ecosystems.python.environment import NewEnvironment
from code_update_bot.ecosystems.python.testgen import (
    MAX_LITERAL_CHARS,
    find_tests_directory,
    generated_tests_name,
    new_file_diff,
    render_tests,
)
from code_update_bot.models import (
    DifferentialResult,
    FunctionComparison,
    VerificationResult,
)


def karsilastirma(**kw) -> FunctionComparison:
    varsayilan = {
        "function": "paket.mod.f", "file": "paket/mod.py", "line": 1, "status": "same",
        "module": "paket.mod", "qualname": "f", "inputs": 2,
        "cases": [{"input": {"x": 1}, "old": {"ok": 1}, "same": True},
                  {"input": {"x": -1}, "old": {"error": "ValueError"}, "same": True}]}
    varsayilan.update(kw)
    return FunctionComparison(**varsayilan)


# --- testgen ------------------------------------------------------------------------------------


def test_uretilen_dosya_derlenir_ve_sayar():
    sonuc = DifferentialResult(functions=[
        karsilastirma(),
        karsilastirma(qualname="g", function="paket.mod.g", status="different",
                      cases=[{"input": {"x": 2}, "old": {"ok": 4}, "same": True},
                             {"input": {"x": -2}, "old": {"ok": 4}, "same": False}]),
    ])
    metin, sayim = render_tests(sonuc, "kutuphane", "1.0", "2.0")
    compile(metin, "test.py", "exec")
    assert sayim["same"] == 3 and sayim["changed"] == 1
    assert metin.count("pytest.param(") == 4 and metin.count("xfail") >= 1
    assert "kutuphane 1.0 -> 2.0" in metin and "def normalize" in metin


def test_zayif_ve_karsilastirilamayanlar_atlanir():
    sonuc = DifferentialResult(functions=[
        karsilastirma(reason="bütün girdiler aynı sonucu verdi (null)"),  # davranışı kilitlemez
        karsilastirma(status="error"),
        karsilastirma(status="untestable", cases=[]),
        karsilastirma(module=""),
    ])
    metin, sayim = render_tests(sonuc, "k", "1", "2")
    assert metin is None and sayim["weak_functions"] == 1


def test_cok_uzun_girdi_yazilmaz():
    uzun = {"input": {"x": "a" * (MAX_LITERAL_CHARS + 10)}, "old": {"ok": 1}, "same": True}
    metin, sayim = render_tests(DifferentialResult(functions=[karsilastirma(cases=[uzun])]),
                                "k", "1", "2")
    assert metin is None and sayim["skipped"] == 1


def test_test_klasoru_ve_dosya_adi(tmp_path):
    (tmp_path / "src" / "pkg" / "test").mkdir(parents=True)
    for ad in ("test_a.py", "test_b.py"):
        (tmp_path / "src" / "pkg" / "test" / ad).write_text("")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_c.py").write_text("")
    assert find_tests_directory(tmp_path) == "src/pkg/test"  # en çok test dosyası olan klasör
    assert find_tests_directory(tmp_path / "tests") == ""  # proje kökü
    assert generated_tests_name("SQLAlchemy") == "test_code_update_bot_sqlalchemy.py"
    bos = tmp_path / "bos"
    bos.mkdir()
    assert find_tests_directory(bos) == "tests"


def test_yeni_dosya_yamasi_git_apply_ile_uygulanir(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    yama = tmp_path / "y.patch"
    yama.write_text(new_file_diff("a = 1\nb = 2\n", "tests/test_yeni.py"))
    subprocess.run(["git", "apply", str(yama)], cwd=tmp_path, check=True)
    assert (tmp_path / "tests" / "test_yeni.py").read_text() == "a = 1\nb = 2\n"


# --- --apply denetimleri ------------------------------------------------------------------------


def test_surum_karsilastirma():
    assert _not_newer("2.5.3", "2.5.3") and _not_newer("2.0", "1.10")
    assert not _not_newer("1.10.13", "2.5.3")


def test_apply_git_denetimi(tmp_path):
    assert "git deposu değil" in _apply_problem(tmp_path, ["a.py"], None, force=False)
    assert _apply_problem(tmp_path, ["a.py"], None, force=True) == ""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.py").write_text("x = 1\n")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "add", "a.py"], check=True)
    subprocess.run([*git, "commit", "-qm", "ilk"], check=True)
    assert _apply_problem(tmp_path, ["a.py", "tests/yeni.py"], None, force=False) == ""
    (tmp_path / "a.py").write_text("x = 2\n")
    assert "kaydedilmemiş" in _apply_problem(tmp_path, ["a.py"], None, force=False)
    bozan = VerificationResult(success=False, output="", regressions=["t::a"])
    assert "1 testi bozuyor" in _apply_problem(tmp_path, ["b.py"], bozan, force=False)


# --- uçtan uca: iki sahte ortam (test_difftest.py'deki kutuphane.kare) ---------------------------


@pytest.fixture
def fix_projesi(iki_ortam, tmp_path, monkeypatch):  # noqa: F811
    from code_update_bot import cli
    from code_update_bot.core.cache import ENV_VAR

    eski, proje, kullanimlar = iki_ortam
    yeni = tmp_path / "yeni" / "bin" / "python"
    monkeypatch.setattr(verifier, "build_environment",
                        lambda *a, **k: NewEnvironment(yeni, yeni.parent.parent, True,
                                                       "kutuphane", "2.0"))
    monkeypatch.setattr(verifier, "find_pyright", lambda: None)
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    # API farkı ve etki analizi ayrı testlerde: burada hazır kullanımlar
    monkeypatch.setattr(cli, "_find_usages", lambda *a, **k: kullanimlar)
    (proje / "tests").mkdir()
    (proje / "tests" / "test_alan.py").write_text(
        "from hesap.alan import alan\n\n\ndef test_alan():\n    assert alan(3) == 9\n")
    degisiklikler = tmp_path / "degisiklikler.json"
    degisiklikler.write_text(json.dumps([kullanimlar[0].change.to_dict()]))
    komut = ["fix", str(proje), "--package", "kutuphane", "--from", "1.0", "--to", "2.0",
             "--python", str(eski), "--no-llm", "--no-coverage", "--changes", str(degisiklikler)]
    return eski, yeni, proje, komut


def calistir(python, proje, dosya):
    return subprocess.run([str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           str(proje / dosya)], cwd=proje, capture_output=True, text=True,
                          check=False)


def test_fix_uctan_uca(fix_projesi, tmp_path, capsys):
    eski, yeni, proje, komut = fix_projesi
    cikti_klasoru = tmp_path / "cikti"
    kod = main([*komut, "--output-dir", str(cikti_klasoru)])
    ekran = capsys.readouterr().out
    assert kod == 0, ekran
    assert "kutuphane 1.0 -> 2.0  (proje)" in ekran
    assert "Doğrulama:      DOĞRULANDI" in ekran
    assert "Üretilen test:  tests/test_code_update_bot_kutuphane.py" in ekran
    assert "Proje dosyaları DEĞİŞTİRİLMEDİ" in ekran
    assert not (proje / "tests" / "test_code_update_bot_kutuphane.py").exists()

    sonuc = json.loads((cikti_klasoru / "sonuc.json").read_text())
    uretilen = sonuc["generated_tests"]
    assert uretilen["file"] == "tests/test_code_update_bot_kutuphane.py"
    assert uretilen["same"] > 0 and uretilen["changed"] > 0 and not uretilen["applied"]
    assert sonuc["risk"]["level"] == "high"  # davranış farkı var
    rapor = (cikti_klasoru / "rapor.md").read_text()
    assert "## Üretilen davranış testleri" in rapor and "xfail" in rapor
    assert "+++ b/tests/test_code_update_bot_kutuphane.py" in sonuc["patch"]
    assert (cikti_klasoru / "duzeltme.patch").read_text() == sonuc["patch"]

    # Üretilen testler: eski sürümde hepsi geçer (beklenenler oradan), yeni sürümde davranışı
    # değişen girdiler xfail olur, korunanlar geçer
    test = proje / "tests" / "test_code_update_bot_kutuphane.py"
    test.write_text((cikti_klasoru / "test_code_update_bot_kutuphane.py").read_text())
    eski_sonuc = calistir(eski, proje, "tests/test_code_update_bot_kutuphane.py")
    assert eski_sonuc.returncode == 0, eski_sonuc.stdout
    assert f"{uretilen['same']} passed, {uretilen['changed']} xpassed" in eski_sonuc.stdout
    yeni_sonuc = calistir(yeni, proje, "tests/test_code_update_bot_kutuphane.py")
    assert yeni_sonuc.returncode == 0, yeni_sonuc.stdout
    assert f"{uretilen['same']} passed, {uretilen['changed']} xfailed" in yeni_sonuc.stdout


def test_fix_apply_git_olmadan_yazmaz(fix_projesi, tmp_path, capsys):
    _, _, proje, komut = fix_projesi
    main([*komut, "--output-dir", str(tmp_path / "c"), "--apply"])
    ekran = capsys.readouterr().out
    assert "--apply yapılmadı: proje bir git deposu değil" in ekran
    assert not (proje / "tests" / "test_code_update_bot_kutuphane.py").exists()


def test_fix_apply_git_deposunda_yazar(fix_projesi, tmp_path, capsys):
    _, _, proje, komut = fix_projesi
    git = ["git", "-C", str(proje), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(proje)], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "ilk"], check=True)
    assert main([*komut, "--output-dir", str(tmp_path / "c"), "--apply"]) == 0
    ekran = capsys.readouterr().out
    assert "Düzeltme proje dosyalarına YAZILDI" in ekran
    assert (proje / "tests" / "test_code_update_bot_kutuphane.py").exists()
    sonuc = json.loads((tmp_path / "c" / "sonuc.json").read_text())
    assert sonuc["applied"] and sonuc["generated_tests"]["applied"]
    assert "(projeye eklendi)" in (tmp_path / "c" / "rapor.md").read_text()


def test_fix_zaten_guncel(tmp_path, capsys):
    if sys.platform == "win32":
        pytest.skip("POSIX")
    assert main(["fix", str(tmp_path), "--package", "k", "--from", "2.0", "--to", "2.0",
                 "--python", sys.executable]) == 0
    assert "zaten 2.0" in capsys.readouterr().out


# --- satır sonları (sqlalchemy-mixins'te CRLF dosyalar yamayı bozuyordu) -------------------------


def test_crlf_dosyanin_yamasi_ve_yazilmasi(tmp_path):
    from code_update_bot.core import newlines

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    dosya = tmp_path / "a.py"
    dosya.write_bytes(b"import x\r\nfrom a import b\r\ny = 1\r\n")
    once = dosya.read_text()  # Python "\r\n" -> "\n"
    sonra = once.replace("from a import b", "from c import b")
    satir_sonu = newlines.detect(dosya)
    assert satir_sonu == "\r\n"
    yama = newlines.unified_diff(once, sonra, "a.py", satir_sonu)
    assert yama.count("\n") == yama.count("\r\n") + 3  # sadece başlık satırları LF
    (tmp_path / "y.patch").write_bytes(yama.encode())
    subprocess.run(["git", "apply", "y.patch"], cwd=tmp_path, check=True)
    assert dosya.read_bytes() == b"import x\r\nfrom c import b\r\ny = 1\r\n"

    newlines.write(dosya, "z = 2\n")  # var olan dosyanın satır sonu korunur
    assert dosya.read_bytes() == b"z = 2\r\n"


def test_son_satirda_satir_sonu_yoksa(tmp_path):
    from code_update_bot.core import newlines

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.py").write_bytes(b"a = 1\nb = 2")
    yama = newlines.unified_diff("a = 1\nb = 2", "a = 1\nb = 3", "a.py")
    assert newlines.NO_NEWLINE in yama
    (tmp_path / "y.patch").write_text(yama)
    subprocess.run(["git", "apply", "y.patch"], cwd=tmp_path, check=True)
    assert (tmp_path / "a.py").read_bytes() == b"a = 1\nb = 3"


def test_kod_isleri_icin_guclu_model(monkeypatch):
    from code_update_bot.core.llm import client_from_settings

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.delenv("CODE_UPDATE_BOT_MODEL", raising=False)
    monkeypatch.delenv("CODE_UPDATE_BOT_LLM", raising=False)
    assert client_from_settings().model == "claude-haiku-5-5"  # sürüm notu analizi
    assert client_from_settings(purpose="code").model == "claude-sonnet-5-5"
    assert client_from_settings(model="x", purpose="code").model == "x"  # --model önceliklidir
