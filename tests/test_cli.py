from code_update_bot.cli import main


def test_hazir_olmayan_komut_duzgun_mesaj_verir(capsys):
    kod = main(["diff", "pydantic", "1.10.13", "2.5.0", "--ecosystem", "python"])
    assert kod == 2
    assert "henüz hazır değil" in capsys.readouterr().out
