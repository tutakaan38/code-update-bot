"""CI dosyaları (GitHub Action, GitLab CI bileşeni ve örnekleri) ile CLI'ın uyumu.

Şablonlar CLI'ı bash'ten çağırır; bir seçenek yeniden adlandırılırsa testler geçer ama CI
çalışmaz. Burada şablonlardaki seçeneklerin, girdilerin ve sürüm adreslerinin tutarlılığı denenir.
"""

import re
from pathlib import Path

import pytest

from code_update_bot.cli import _build_parser

yaml = pytest.importorskip("yaml")

KOK = Path(__file__).resolve().parent.parent
SABLON = KOK / "templates" / "code-update-bot.yml"
GITLAB_ORNEK = KOK / "examples" / "gitlab" / ".gitlab-ci.yml"
ACTION = KOK / "action.yml"


def _auto_secenekleri() -> set[str]:
    parser = _build_parser()
    alt = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    return set(alt.choices["auto"]._option_string_actions)


def _betik_secenekleri(betik: str) -> set[str]:
    """args=(auto ...) ve args+=(...) içindeki --seçenekler (yorum satırları hariç)."""
    satirlar = [s for s in betik.splitlines() if not s.lstrip().startswith("#")]
    parcalar = re.findall(r"args\+?=\(([^)]*)\)", "\n".join(satirlar))
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", " ".join(parcalar)))


def _sablon():
    spec, is_ = list(yaml.safe_load_all(SABLON.read_text(encoding="utf-8")))
    return spec["spec"]["inputs"], is_


def test_gitlab_sablonu_iki_belge_ve_girdiler_tanimli():
    girdiler, is_ = _sablon()
    metin = SABLON.read_text(encoding="utf-8").split("\n---\n", 1)[1]
    kullanilan = set(re.findall(r"\$\[\[\s*inputs\.([\w-]+)\s*\]\]", metin))
    assert kullanilan <= set(girdiler), kullanilan - set(girdiler)
    assert set(girdiler) <= kullanilan, f"kullanılmayan girdi: {set(girdiler) - kullanilan}"
    assert "code-update-bot" in is_


def test_gitlab_sablonu_sadece_schedule_ve_web():
    _, is_ = _sablon()
    kurallar = [k["if"] for k in is_["code-update-bot"]["rules"]]
    assert kurallar == ['$CI_PIPELINE_SOURCE == "schedule"', '$CI_PIPELINE_SOURCE == "web"']


@pytest.mark.parametrize("dosya,zorunlu", [
    (SABLON, {"--mr", "--forge"}),
    (ACTION, {"--pr"}),
])
def test_ci_seçenekleri_cli_da_var(dosya, zorunlu):
    metin = dosya.read_text(encoding="utf-8")
    secenekler = _betik_secenekleri(metin)
    assert zorunlu <= secenekler
    bilinmeyen = secenekler - _auto_secenekleri()
    assert not bilinmeyen, f"{dosya.name}: CLI'da olmayan seçenek: {sorted(bilinmeyen)}"


def test_gitlab_ornegi_sablonla_uyumlu():
    girdiler, _ = _sablon()
    ornek = yaml.safe_load(GITLAB_ORNEK.read_text(encoding="utf-8"))
    include = ornek["include"][0]
    assert set(include.get("inputs", {})) <= set(girdiler)
    # Örnek şablonu hangi projeden ve sürümden alıyorsa bot da oradan kurulmalı
    assert include["project"] == girdiler["bot-project"]["default"]
    assert include["ref"] == girdiler["bot-ref"]["default"]
    assert include["file"] == "templates/code-update-bot.yml"
    assert girdiler["bot-source"]["default"] == ""


def test_gitlab_sablonu_botu_is_token_iyla_kurar():
    _, is_ = _sablon()
    betik = "\n".join(is_["code-update-bot"]["script"])
    assert "gitlab-ci-token:${CI_JOB_TOKEN}@" in betik
    # Token'lı adres sadece bot-source boşken kurulur; ekrana yazılmaz
    assert 'if [ -z "$CUB_SOURCE" ]' in betik
    assert not re.search(r"echo[^\n]*CUB_SOURCE", betik)


@pytest.mark.parametrize("dosya,degisken", [
    (ACTION, '--base "$GITHUB_REF_NAME"'),
    (SABLON, '--base "$CI_COMMIT_BRANCH"'),
])
def test_pr_hedefi_calisan_dal(dosya, degisken):
    """'Run workflow / Run pipeline' ile eski sürüm dalında çalıştırınca PR/MR o dala açılmalı;
    yoksa varsayılan dala açılır ve bot 'push edilmemiş commit' denetiminde durur."""
    assert degisken in dosya.read_text(encoding="utf-8")
