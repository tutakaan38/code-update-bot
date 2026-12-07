import json

from code_update_bot.cli import main


def test_hazir_olmayan_komut_duzgun_mesaj_verir(tmp_path, capsys):
    from code_update_bot.models import Change, ChangeKind, Usage

    change = Change(package="express", old_version="4.21.0", new_version="5.0.0",
                    kind=ChangeKind.REMOVED, symbol="express.Request.param", new_symbol=None,
                    description="", source="api_diff")
    usage = Usage(file="a.js", line=1, column=1, snippet="req.param('x')", change=change)
    (tmp_path / "etki.json").write_text(json.dumps({
        "package": "express", "old_version": "4.21.0", "new_version": "5.0.0",
        "usages": [usage.to_dict()]}))
    kod = main(["codemod", str(tmp_path), "express", "4.21.0", "5.0.0", "--ecosystem", "node",
                "--usages", str(tmp_path / "etki.json"), "--no-llm"])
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


def test_diff_surum_notlariyla(tmp_path, monkeypatch, capsys):
    """diff --notes-file: sahte paket + gerçek bir not dosyası + sahte LLM, uçtan uca."""
    import shutil

    from test_python_api_diff import V1, V2, build

    from code_update_bot import cli
    from code_update_bot.ecosystems import ECOSYSTEMS

    sources = {"1.0": build(tmp_path / "v1", V1), "2.0": build(tmp_path / "v2", V2)}
    differ = ECOSYSTEMS["python"].differ
    monkeypatch.setattr(differ, "_cache", tmp_path / "onbellek")
    monkeypatch.setattr(differ, "_downloader", lambda n, v, t: shutil.copytree(sources[v], t))
    monkeypatch.setenv("CODE_UPDATE_BOT_CACHE", str(tmp_path / "onbellek"))

    notes_file = tmp_path / "MIGRATION.md"
    notes_file.write_text("# 2.0\n\nModel.kaydet now writes to disk immediately instead of "
                          "buffering.\n", encoding="utf-8")

    class FakeLLM:
        provider, model = "sahte", "test"

        def extract(self, system, prompt, schema):
            return {"changes": [{
                "kind": "behavior", "symbol": "Model.kaydet", "new_symbol": None,
                "description": "kaydet artık hemen diske yazıyor",
                "evidence": "Model.kaydet now writes to disk immediately",
            }]}

    monkeypatch.setattr(cli, "client_from_settings", lambda *a: FakeLLM())

    assert main(["diff", "kutuphane", "1.0", "2.0", "--notes-file", str(notes_file),
                 "--json"]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)  # stdout sadece JSON: bilgi mesajları stderr'de
    # API diff de Model.kaydet için bir davranış kaydı buluyor (zaman_asimi 30 -> 5). Sürüm
    # notu aynı sembol ve türde olduğu için yeni kayıt açılmaz, o kayıt zenginleştirilir.
    [behavior] = [c for c in data if c["source"] == "api_diff+changelog"]
    assert behavior["symbol"] == "kutuphane.cekirdek.Model.kaydet"
    assert behavior["confidence"] == 1.0 and "hemen diske" in behavior["description"]
    assert behavior["evidence"] == "Model.kaydet now writes to disk immediately"
    assert "Sürüm notlarından: 1 kayıt zenginleştirildi, 0 yeni" in captured.err


def _analyze_project(tmp_path):
    from code_update_bot.models import Change, ChangeKind

    project = tmp_path / "proje"
    (project / "app").mkdir(parents=True)
    (project / "app" / "m.py").write_text(
        "from pydantic import BaseModel\n\n"
        "class User(BaseModel):\n"
        "    pass\n\n"
        "def f(u: User):\n"
        "    return u.dict()\n"
    )
    changes = tmp_path / "degisiklikler.json"
    change = Change("pydantic", "1.10.13", "2.5.3", ChangeKind.DEPRECATED,
                    "pydantic.BaseModel.dict", "pydantic.BaseModel.model_dump",
                    "dict yerine model_dump", "api_diff")
    changes.write_text(json.dumps([change.to_dict()]))
    return project, changes


def test_analyze_komutu_rapor(tmp_path, monkeypatch, capsys):
    from code_update_bot.ecosystems import ECOSYSTEMS

    project, changes = _analyze_project(tmp_path)
    # --changes verildiğinde diff yeniden hesaplanmaz; resolver da indirme yapmasın
    monkeypatch.setattr(ECOSYSTEMS["python"].differ, "resolver", lambda *a: None)

    code = main(["analyze", str(project), "pydantic", "1.10.13", "2.5.3",
                 "--changes", str(changes), "--no-pyright"])
    assert code == 0
    out = capsys.readouterr().out
    assert "1 dosyada 1 kullanım (1 kesin, 0 olası)" in out
    assert "app/m.py" in out and "7:14" in out and "return u.dict()" in out  # sütun: metodun adı
    assert "pydantic.BaseModel.dict => pydantic.BaseModel.model_dump  (çağrı)" in out


def test_analyze_komutu_json(tmp_path, monkeypatch, capsys):
    from code_update_bot.ecosystems import ECOSYSTEMS

    project, changes = _analyze_project(tmp_path)
    monkeypatch.setattr(ECOSYSTEMS["python"].differ, "resolver", lambda *a: None)

    assert main(["analyze", str(project), "pydantic", "1.10.13", "2.5.3",
                 "--changes", str(changes), "--no-pyright", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["files_scanned"] == 1
    [usage] = data["usages"]
    assert (usage["file"], usage["line"], usage["via"]) == ("app/m.py", 7, "call")
    assert usage["change"]["kind"] == "deprecated"


def test_analyze_bozuk_degisiklik_dosyasi(tmp_path, capsys):
    bad = tmp_path / "x.json"
    bad.write_text("{}")
    assert main(["analyze", str(tmp_path), "pydantic", "1", "2", "--changes", str(bad)]) == 1
    assert "diff --output" in capsys.readouterr().out
