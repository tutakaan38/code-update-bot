import json

from code_update_bot.cli import main


def test_hazir_olmayan_komut_duzgun_mesaj_verir(capsys):
    kod = main(["diff", "express", "4.21.0", "5.0.0", "--ecosystem", "node"])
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


def test_diff_komutu_json(tmp_path, monkeypatch, capsys):
    from code_update_bot.ecosystems import ECOSYSTEMS
    from code_update_bot.models import Change, ChangeKind

    change = Change("pydantic", "1.10.13", "2.5.3", ChangeKind.DEPRECATED,
                    "pydantic.main.BaseModel.dict", "pydantic.main.BaseModel.model_dump",
                    "The `dict` method is deprecated", "api_diff", 0.9)
    monkeypatch.setattr(ECOSYSTEMS["python"].differ, "diff", lambda *a: [change])

    assert main(["diff", "pydantic", "1.10.13", "2.5.3", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["kind"] == "deprecated"
    assert data[0]["new_symbol"] == "pydantic.main.BaseModel.model_dump"

    out_file = tmp_path / "fark.json"
    assert main(["diff", "pydantic", "1.10.13", "2.5.3", "--output", str(out_file)]) == 0
    assert "Kullanımdan kaldırılan (deprecated): 1" in capsys.readouterr().out
    assert json.loads(out_file.read_text())[0]["symbol"] == "pydantic.main.BaseModel.dict"
