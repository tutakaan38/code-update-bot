from code_update_bot.cli import main


def test_hazir_olmayan_komut_duzgun_mesaj_verir(capsys):
    kod = main(["diff", "pydantic", "1.10.13", "2.5.0", "--ecosystem", "python"])
    assert kod == 2
    assert "henüz hazır değil" in capsys.readouterr().out


def test_detect_komutu(tmp_path, monkeypatch, capsys):
    from packaging.version import Version

    from code_update_bot.ecosystems import ECOSYSTEMS

    (tmp_path / "requirements.txt").write_text("pydantic>=1.8,<2\n")
    def fake(name):
        return (Version("1.10.13"), Version("2.5.3"))

    monkeypatch.setattr(ECOSYSTEMS["python"].detector, "_fetch", fake)

    assert main(["detect", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "[MAJOR] pydantic: şu an 1.10.13 -> son 2.5.3" in out
    assert "aralık yeni sürümü engelliyor" in out
