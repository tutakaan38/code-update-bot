"""PR Creator: gerçek git (yerel 'bare' uzak depo) ve sahte GitHub API'siyle.

GitHub'a hiç istek gitmez; dal, commit ve push gerçek git ile yerel bir uzak depoya yapılır.
"""

import functools
import io
import json
import subprocess
import urllib.error

import pytest
from test_difftest import iki_ortam  # noqa: F401 - pytest fixture'ı
from test_fix import fix_projesi  # noqa: F401 - pytest fixture'ı

from code_update_bot.core import pr
from code_update_bot.core.pr import (
    Git,
    GitHubClient,
    GitHubError,
    PullRequestError,
    PullRequestPlan,
    build_body,
    decide_draft,
    open_pull_request,
    parse_remote,
)

GIT = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
       "-c", "commit.gpgsign=false"]


def git(cwd, *args):
    return subprocess.run(["git", *GIT, *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


@pytest.fixture
def depo(tmp_path):
    """origin (bare) + klonlanmış proje; main dalında tek commit."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    proje = tmp_path / "proje"
    proje.mkdir()
    git(proje, "init", "-q", "-b", "main")
    (proje / "app.py").write_text("import kutuphane\nkutuphane.eski()\n")
    (proje / "requirements.txt").write_text("kutuphane>=1,<2\n")
    git(proje, "add", ".")
    git(proje, "commit", "-qm", "ilk")
    git(proje, "remote", "add", "origin", str(origin))
    git(proje, "push", "-q", "origin", "main")
    return origin, proje


class SahteGitHub:
    def __init__(self, existing=None, draft_unsupported=False):
        self.calls = []
        self.existing = existing
        self.draft_unsupported = draft_unsupported

    def repository(self, repo):
        self.calls.append(("repository", repo))
        return {"default_branch": "main"}

    def find_open(self, repo, branch):
        self.calls.append(("find_open", repo, branch))
        return self.existing

    def create(self, repo, **kw):
        self.calls.append(("create", repo, kw))
        if self.draft_unsupported and kw["draft"]:
            raise GitHubError(422, '{"message":"Draft pull requests are not supported in this '
                                   'repository."}')
        return {"number": 7, "html_url": f"https://github.com/{repo}/pull/7"}

    def update(self, repo, number, **kw):
        self.calls.append(("update", repo, number, kw))
        return {"number": number, "html_url": f"https://github.com/{repo}/pull/{number}"}

    def add_labels(self, repo, number, labels):
        self.calls.append(("labels", number, labels))

    def remove_labels(self, repo, number, labels):
        self.calls.append(("remove_labels", number, labels))


def plan(files=None, risk="medium", verified=True, draft=False):
    files = files or {
        "app.py": ("import kutuphane\nkutuphane.eski()\n", "import kutuphane\nkutuphane.yeni()\n"),
        "requirements.txt": ("kutuphane>=1,<2\n", "kutuphane>=2.0,<3\n"),
    }
    return PullRequestPlan("kutuphane", "1.0", "2.0", files, "# Risk raporu\n\nayrıntı\n", risk,
                           verified, draft=draft, labels=["dependencies", "code-update-bot"])


# ---------------------------------------------------------------------------
# Saf yardımcılar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url,beklenen", [
    ("https://github.com/kaan/proje.git", ("github.com", "kaan/proje")),
    ("https://x-access-token:abc@github.com/kaan/proje", ("github.com", "kaan/proje")),
    ("git@github.com:kaan/proje.git", ("github.com", "kaan/proje")),
    ("ssh://git@github.example.com:22/org/proje.git", ("github.example.com", "org/proje")),
    ("https://gitlab.sirket.com:8443/g/proje.git", ("gitlab.sirket.com:8443", "g/proje")),
    ("https://u:p@gitlab.sirket.com:8443/g/proje", ("gitlab.sirket.com:8443", "g/proje")),
    ("/yerel/depo.git", None),
])
def test_uzak_depo_adresi(url, beklenen):
    assert parse_remote(url) == beklenen


def test_draft_karari():
    assert decide_draft("high", True)  # yüksek risk
    assert decide_draft("low", False)  # doğrulanamadı
    assert decide_draft("low", None)  # doğrulanmadı
    assert not decide_draft("medium", True)
    assert decide_draft("low", True, "always") and not decide_draft("high", False, "never")


def test_dal_adi_ve_baslik():
    p = PullRequestPlan("@types/node", "1", "2", {}, "", "low", True)
    assert p.branch == "code-update-bot/types-node-2"
    assert p.title == "chore(deps): @types/node 1 → 2"


def test_aciklama_rapor_ve_kisaltma():
    govde = build_body(plan(draft=True))
    assert govde.startswith("<!-- code-update-bot:kutuphane -->")
    assert "# Risk raporu" in govde and "**draft**" in govde and "✅" in govde
    uzun = plan()
    uzun.report = "satır\n" * 20000
    govde = build_body(uzun)
    assert len(govde) <= pr.MAX_BODY_CHARS and "rapor kısaltıldı" in govde


def test_token_komut_satirina_girmez(tmp_path):
    g = Git(tmp_path, token="gizli-token")
    assert "gizli-token" not in json.dumps(g._env)  # base64 ile, sadece ortamda
    keys = [k for k in g._env if k.startswith("GIT_CONFIG_KEY_")]
    assert g._env[keys[-1]] == "http.https://github.com/.extraheader"
    assert g._env["GIT_TERMINAL_PROMPT"] == "0"


def test_github_istemcisi_istekleri_ve_hatalari():
    istekler = []

    class Cevap(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def ac(request, timeout):
        istekler.append(request)
        if request.full_url.endswith("/pulls") and request.get_method() == "POST":
            raise urllib.error.HTTPError(request.full_url, 403, "yasak", {},
                                         io.BytesIO(b'{"message":"Resource not accessible"}'))
        return Cevap(b'[{"number": 3}]')

    client = GitHubClient("tkn", "https://api.github.com", opener=ac)
    assert client.find_open("kaan/proje", "code-update-bot/x-2")["number"] == 3
    assert "head=kaan%3Acode-update-bot%2Fx-2" in istekler[0].full_url
    assert istekler[0].get_header("Authorization") == "Bearer tkn"
    with pytest.raises(GitHubError, match="pull-requests: write"):
        client.create("kaan/proje", title="t", body="b", head="h", base="main", draft=False)
    assert json.loads(istekler[1].data)["draft"] is False


# ---------------------------------------------------------------------------
# Uçtan uca (gerçek git)
# ---------------------------------------------------------------------------


def test_pr_acilir_ve_calisma_agacina_dokunulmaz(depo):
    origin, proje = depo
    gh = SahteGitHub()
    sonuc = open_pull_request(proje, plan(), repo="kaan/proje", client=gh)

    assert sonuc.created and sonuc.number == 7 and not sonuc.draft
    assert sonuc.branch == "code-update-bot/kutuphane-2.0"
    # Dal uzak depoda, içerik yeni
    assert git(origin, "show", f"{sonuc.branch}:app.py") == \
        "import kutuphane\nkutuphane.yeni()\n"
    mesaj = git(origin, "log", "-1", "--format=%an <%ae>%n%B", sonuc.branch)
    assert mesaj.startswith("Code Update Bot <code-update-bot@users.noreply.github.com>")
    assert "chore(deps): kutuphane 1.0 → 2.0" in mesaj and "- app.py" in mesaj
    # Dalın atası main
    assert git(origin, "rev-parse", f"{sonuc.branch}~1").strip() == \
        git(origin, "rev-parse", "main").strip()
    # Kullanıcının çalışma ağacı ve dalı aynı; geçici worktree kalmadı
    assert (proje / "app.py").read_text() == "import kutuphane\nkutuphane.eski()\n"
    assert git(proje, "branch", "--show-current").strip() == "main"
    assert git(proje, "worktree", "list").count("\n") == 1
    # API çağrıları
    create = next(c for c in gh.calls if c[0] == "create")
    assert create[2]["head"] == sonuc.branch and create[2]["base"] == "main"
    assert "<!-- code-update-bot:kutuphane -->" in create[2]["body"]
    assert ("labels", 7, ["dependencies", "code-update-bot"]) in gh.calls


def test_acik_pr_guncellenir_ve_dal_uzerine_yazilir(depo):
    origin, proje = depo
    open_pull_request(proje, plan(), repo="kaan/proje", client=SahteGitHub())
    gh = SahteGitHub(existing={"number": 5, "draft": False})
    yeni = plan()
    yeni.files["app.py"] = (yeni.files["app.py"][0], "import kutuphane\nkutuphane.en_yeni()\n")
    sonuc = open_pull_request(proje, yeni, repo="kaan/proje", client=gh)
    assert not sonuc.created and sonuc.number == 5
    assert not any(c[0] == "create" for c in gh.calls)
    assert "en_yeni" in git(origin, "show", f"{sonuc.branch}:app.py")
    assert git(origin, "rev-list", "--count", sonuc.branch).strip() == "2"  # main + tek commit


def test_draft_desteklenmeyince_normal_pr(depo):
    _, proje = depo
    gh = SahteGitHub(draft_unsupported=True)
    sonuc = open_pull_request(proje, plan(risk="high", draft=True), repo="kaan/proje",
                              client=gh)
    creates = [c for c in gh.calls if c[0] == "create"]
    assert [c[2]["draft"] for c in creates] == [True, False]
    assert creates[1][2]["title"].startswith("[DRAFT] ")
    assert not sonuc.draft and "draft PR desteklemiyor" in sonuc.notes[0]


def test_commit_edilmemis_degisiklik_reddedilir(depo):
    _, proje = depo
    (proje / "app.py").write_text("import kutuphane\nkutuphane.eski()  # yerel\n")
    yerel = plan()
    yerel.files["app.py"] = ((proje / "app.py").read_text(), "x\n")
    with pytest.raises(PullRequestError, match="commit edilmemiş değişiklik var.*PR.a girmez: app.py"):
        open_pull_request(proje, yerel, repo="kaan/proje", client=SahteGitHub())


def test_push_edilmemis_commit_reddedilir(depo):
    _, proje = depo
    (proje / "README.md").write_text("yerel\n")
    git(proje, "add", "README.md")
    git(proje, "commit", "-qm", "yerel")
    with pytest.raises(PullRequestError, match="origin/main'de olmayan 1 commit"):
        open_pull_request(proje, plan(), repo="kaan/proje", client=SahteGitHub())


def test_monorepo_alt_klasoru(depo):
    origin, proje = depo
    (proje / "packages" / "core").mkdir(parents=True)
    (proje / "packages" / "core" / "package.json").write_text('{"dependencies":{"a":"1"}}\n')
    git(proje, "add", ".")
    git(proje, "commit", "-qm", "paket")
    git(proje, "push", "-q", "origin", "main")
    alt = plan({"package.json": ('{"dependencies":{"a":"1"}}\n',
                                 '{"dependencies":{"a":"2"}}\n')})
    sonuc = open_pull_request(proje / "packages" / "core", alt, repo="kaan/proje",
                              client=SahteGitHub())
    assert '"a":"2"' in git(origin, "show", f"{sonuc.branch}:packages/core/package.json")


def test_crlf_dosyanin_satir_sonu_korunur(depo):
    origin, proje = depo
    (proje / "win.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    git(proje, "add", "win.py")
    git(proje, "commit", "-qm", "crlf")
    git(proje, "push", "-q", "origin", "main")
    p = plan({"win.py": ("a = 1\nb = 2\n", "a = 1\nb = 3\n")})
    sonuc = open_pull_request(proje, p, repo="kaan/proje", client=SahteGitHub())
    blob = subprocess.run(["git", "show", f"{sonuc.branch}:win.py"], cwd=origin,
                          capture_output=True, check=True).stdout
    assert blob == b"a = 1\r\nb = 3\r\n"


def test_kilit_dosyasi_ayni_commite_girer(depo):
    origin, proje = depo
    (proje / "requirements.lock").write_text("kutuphane==1.0\n")
    git(proje, "add", ".")
    git(proje, "commit", "-qm", "kilit")
    git(proje, "push", "-q", "origin", "main")

    def kilit(folder):  # worktree'deki proje klasörü verilir, kullanıcınınki değil
        assert folder != proje and (folder / "requirements.txt").read_text() == \
            "kutuphane>=2.0,<3\n"
        (folder / "requirements.lock").write_text("kutuphane==2.0\n")
        return [folder / "requirements.lock"], "Kilit dosyası güncellendi: `requirements.lock`"

    p = plan()
    p.lock = kilit
    gh = SahteGitHub()
    sonuc = open_pull_request(proje, p, repo="kaan/proje", client=gh)
    assert git(origin, "show", f"{sonuc.branch}:requirements.lock") == "kutuphane==2.0\n"
    assert (proje / "requirements.lock").read_text() == "kutuphane==1.0\n"
    body = next(c for c in gh.calls if c[0] == "create")[2]["body"]
    assert "> Kilit dosyası güncellendi: `requirements.lock`" in body


def test_kilit_guncellenemezse_pr_yine_acilir(depo):
    _, proje = depo

    def bozuk(folder):
        raise RuntimeError("npm install başarısız: ağ yok")

    p = plan()
    p.lock = bozuk
    gh = SahteGitHub()
    open_pull_request(proje, p, repo="kaan/proje", client=gh)
    body = next(c for c in gh.calls if c[0] == "create")[2]["body"]
    assert "Kilit dosyası güncellenemedi" in body and "ağ yok" in body


def test_token_yoksa_anlasilir_hata(depo, monkeypatch):
    _, proje = depo
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(PullRequestError, match="GITHUB_TOKEN"):
        open_pull_request(proje, plan(), repo="kaan/proje")


def test_git_deposu_degilse(tmp_path):
    with pytest.raises(PullRequestError, match="git deposu değil"):
        open_pull_request(tmp_path, plan(), repo="kaan/proje", client=SahteGitHub())


# ---------------------------------------------------------------------------
# CLI: fix --pr (python, test_fix.py'deki iki sahte ortam) ve auto
# ---------------------------------------------------------------------------


@pytest.fixture
def depo_fix(fix_projesi, tmp_path):  # noqa: F811
    _, _, proje, komut = fix_projesi
    origin = tmp_path / "fix-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    git(proje, "init", "-q", "-b", "main")
    git(proje, "add", ".")
    git(proje, "commit", "-qm", "ilk")
    git(proje, "remote", "add", "origin", str(origin))
    git(proje, "push", "-q", "origin", "main")
    return proje, komut, origin


def test_fix_pr(depo_fix, tmp_path, monkeypatch, capsys):
    from code_update_bot import cli

    proje, komut, origin = depo_fix
    monkeypatch.setenv("GITHUB_TOKEN", "sahte")  # sahte istemci; token erken denetim için
    gh = SahteGitHub()
    monkeypatch.setattr(cli, "open_pull_request",
                        functools.partial(open_pull_request, client=gh))
    kod = cli.main([*komut, "--output-dir", str(tmp_path / "c"), "--pr", "--repo", "kaan/proje"])
    ekran = capsys.readouterr().out
    assert "PR açıldı (draft): https://github.com/kaan/proje/pull/7" in ekran, ekran
    assert kod == 0
    sonuc = json.loads((tmp_path / "c" / "sonuc.json").read_text())
    assert sonuc["pull_request"]["branch"] == "code-update-bot/kutuphane-2.0"
    assert sonuc["pull_request"]["draft"]  # davranış farkı: yüksek risk
    dosyalar = git(origin, "show", "--name-only", "--format=", sonuc["pull_request"]["branch"])
    assert "tests/test_code_update_bot_kutuphane.py" in dosyalar  # üretilen testler de PR'da
    create = next(c for c in gh.calls if c[0] == "create")
    assert create[2]["draft"] and "risk: high" in next(c for c in gh.calls
                                                       if c[0] == "labels")[2]
    assert not (proje / "tests" / "test_code_update_bot_kutuphane.py").exists()


def test_auto_major_paketler_icin_fix(monkeypatch, tmp_path, capsys):
    from code_update_bot import cli

    monkeypatch.setenv("GITHUB_TOKEN", "sahte")
    monkeypatch.delenv("GITLAB_CI", raising=False)
    from code_update_bot.ecosystems import ECOSYSTEMS
    from code_update_bot.models import OutdatedDependency

    eco = ECOSYSTEMS["node"]
    deps = [OutdatedDependency("express", "4.22.3", "5.2.1", "node"),
            OutdatedDependency("zod", "3.22.0", "3.25.0", "node"),
            OutdatedDependency("openai", "3.3.0", "4.56.0", "node"),
            OutdatedDependency("chalk", "4.1.0", "5.3.0", "node")]
    monkeypatch.setattr(eco.detector, "find_outdated", lambda project: deps)
    monkeypatch.setattr(eco.detector, "installed_version",
                        lambda python, project, package: None)
    cagrilar = []

    def sahte_fix(eco_, args):
        cagrilar.append(args)
        if args.package == "openai":
            raise RuntimeError("API farkı çıkarılamadı")
        return 0

    monkeypatch.setattr(cli, "_fix", sahte_fix)
    (tmp_path / "package.json").write_text("{}")
    kod = cli.main(["auto", str(tmp_path), "--pr", "--skip", "chalk", "--no-llm",
                    "--output-root", str(tmp_path / "out")])
    ekran = capsys.readouterr().out
    assert kod == 1  # openai başarısız, express yine de denendi
    assert [a.package for a in cagrilar] == ["express", "openai"]  # zod minor, chalk atlandı
    express = cagrilar[0]
    assert (express.old, express.new, express.pr, express.no_llm) == \
        ("4.22.3", "5.2.1", True, True)
    assert express.output_dir == tmp_path / "out" / f"duzeltme-{tmp_path.name}-express-5.2.1"
    assert "express: tamam" in ekran and "openai: hata" in ekran


def test_auto_pr_acildiysa_basarili(monkeypatch, tmp_path, capsys):
    from code_update_bot import cli

    monkeypatch.setenv("GITHUB_TOKEN", "sahte")
    monkeypatch.delenv("GITLAB_CI", raising=False)
    from code_update_bot.ecosystems import ECOSYSTEMS
    from code_update_bot.models import OutdatedDependency

    eco = ECOSYSTEMS["node"]
    monkeypatch.setattr(eco.detector, "find_outdated", lambda project: [
        OutdatedDependency("express", "4.22.3", "5.2.1", "node")])
    monkeypatch.setattr(eco.detector, "installed_version", lambda *a: "4.22.3")

    def sahte_fix(eco_, args):  # doğrulanamadı (1) ama draft PR açıldı
        args.output_dir.mkdir(parents=True)
        (args.output_dir / "sonuc.json").write_text(json.dumps({"pull_request": {
            "url": "https://github.com/k/p/pull/1", "draft": True}}))
        return 1

    monkeypatch.setattr(cli, "_fix", sahte_fix)
    (tmp_path / "package.json").write_text("{}")
    assert cli.main(["auto", str(tmp_path), "--pr", "--output-root", str(tmp_path)]) == 0
    assert "express: PR (draft) https://github.com/k/p/pull/1" in capsys.readouterr().out


def test_rapor_islevi_guncellenen_kilit_dosyalarini_alir(depo):
    _, proje = depo
    (proje / "requirements.lock").write_text("kutuphane==1.0\n")
    git(proje, "add", ".")
    git(proje, "commit", "-qm", "kilit")
    git(proje, "push", "-q", "origin", "main")
    gorulen = []

    def rapor(kilitler):
        gorulen.append(list(kilitler))
        return "# Rapor\n" + ("" if kilitler else "- requirements.lock güncellenmeli\n")

    p = plan()
    p.report = rapor

    def kilit(folder):
        (folder / "requirements.lock").write_text("kutuphane==2.0\n")
        return [folder / "requirements.lock"], ""

    p.lock = kilit
    gh = SahteGitHub()
    open_pull_request(proje, p, repo="kaan/proje", client=gh)
    body = next(c for c in gh.calls if c[0] == "create")[2]["body"]
    assert gorulen == [["requirements.lock"]] and "güncellenmeli" not in body


def test_tablo_hucresinde_boru_karakteri_ve_gecici_yol():
    from code_update_bot.core.risk_report import _code
    from code_update_bot.ecosystems.python.codemod import TEMP_COPY_RE

    assert _code("Type 'string | null'", table=True) == "`Type 'string \\| null'`"
    assert _code("a | b") == "`a | b`"
    hata = ("TS2345 Argument of type 'import(\"/tmp/cub-verify-d8ga5jmg/opencommit-fork/src/"
            "x\").E' is no")
    assert TEMP_COPY_RE.sub("", hata) == "TS2345 Argument of type 'import(\"src/x\").E' is no"


def test_acik_pr_eski_risk_etiketi_kaldirilir(depo):
    _, proje = depo
    gh = SahteGitHub(existing={"number": 5, "draft": False})
    yeni = plan(risk="low")
    yeni.labels.append("risk: low")
    open_pull_request(proje, yeni, repo="kaan/proje", client=gh)
    assert ("remove_labels", 5, ["risk: high", "risk: medium"]) in gh.calls
    sira = [c[0] for c in gh.calls]
    assert sira.index("remove_labels") < sira.index("labels")


def test_yeni_pr_etiket_kaldirmaz(depo):
    _, proje = depo
    gh = SahteGitHub()
    yeni = plan()
    yeni.labels.append("risk: medium")
    open_pull_request(proje, yeni, repo="kaan/proje", client=gh)
    assert not any(c[0] == "remove_labels" for c in gh.calls)


def test_github_etiket_kaldirma_404_yok_sayilir():
    import io
    import urllib.error

    from code_update_bot.core.pr import GitHubClient

    istekler = []

    def ac(request, timeout):
        istekler.append(request)
        if request.full_url.endswith("risk%3A%20high"):
            raise urllib.error.HTTPError(request.full_url, 404, "yok", {}, io.BytesIO(b"{}"))

        class Cevap(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return Cevap(b"[]")

    GitHubClient("t", opener=ac).remove_labels("kaan/proje", 5, ["risk: high", "risk: medium"])
    assert [r.get_method() for r in istekler] == ["DELETE", "DELETE"]
    assert istekler[1].full_url.endswith("/repos/kaan/proje/issues/5/labels/risk%3A%20medium")


# ---------------------------------------------------------------------------
# Token işin başında denetlenir
# ---------------------------------------------------------------------------


def _token_yok(monkeypatch):
    for ad in ("GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "GITLAB_CI"):
        monkeypatch.delenv(ad, raising=False)


def test_fix_token_yoksa_hemen_durur(depo_fix, tmp_path, monkeypatch, capsys):
    from code_update_bot import cli
    from code_update_bot.ecosystems import ECOSYSTEMS

    _token_yok(monkeypatch)
    _, komut, _ = depo_fix

    def calismamali(*a, **kw):
        raise AssertionError("token yokken düzeltme başlamamalı")

    # Token denetiminden hemen sonraki adımlar (komut --from/--changes verdiği için diff ve
    # sürüm bulma zaten çalışmaz)
    monkeypatch.setattr(cli, "_python_for", calismamali)
    monkeypatch.setattr(cli, "_load_changes", calismamali)
    for eco in ECOSYSTEMS.values():
        monkeypatch.setattr(eco.differ, "diff", calismamali)
    kod = cli.main([*komut, "--output-dir", str(tmp_path / "c"), "--pr"])
    ekran = capsys.readouterr().out
    assert kod == 1
    assert "GITHUB_TOKEN" in ekran
    assert not (tmp_path / "c").exists()


def test_auto_token_yoksa_hemen_durur(monkeypatch, tmp_path, capsys):
    from code_update_bot import cli
    from code_update_bot.ecosystems import ECOSYSTEMS

    _token_yok(monkeypatch)
    eco = ECOSYSTEMS["node"]

    def calismamali(project):
        raise AssertionError("token yokken bağımlılıklar taranmamalı")

    monkeypatch.setattr(eco.detector, "find_outdated", calismamali)
    (tmp_path / "package.json").write_text("{}")
    assert cli.main(["auto", str(tmp_path), "--mr", "--forge", "gitlab"]) == 1
    assert "GITLAB_TOKEN" in capsys.readouterr().out


def test_token_denetimi_forge_u_adresten_bulur(depo, monkeypatch):
    from code_update_bot.core.pr import require_token

    _token_yok(monkeypatch)
    _, proje = depo
    git(proje, "remote", "set-url", "origin", "https://gitlab.sirket.com:8443/g/p.git")
    with pytest.raises(PullRequestError, match="GITLAB_TOKEN"):
        require_token(proje)
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-x")

    def ag_yok(request, timeout):
        raise urllib.error.URLError("ağ yok")

    assert require_token(proje, opener=ag_yok) == "gitlab"  # ağ yoksa erişim denetimi atlanır


def _cevaplayan(status, body):
    class Cevap(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    istekler = []

    def ac(request, timeout):
        istekler.append(request.full_url)
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "x", {},
                                         io.BytesIO(b'{"message":"Not Found"}'))
        return Cevap(json.dumps(body).encode())

    return ac, istekler


def test_erisim_denetimi_github():
    from code_update_bot.core.pr import check_access

    ac, istekler = _cevaplayan(404, None)
    with pytest.raises(PullRequestError, match=r"erişemiyor \(404\).*Repository access"):
        check_access("github", "github.com", "tutakaan38/job-radar", "t", ac)
    assert istekler == ["https://api.github.com/repos/tutakaan38/job-radar"]
    ac, _ = _cevaplayan(200, {"permissions": {"push": False, "pull": True}})
    with pytest.raises(PullRequestError, match="yazma izni yok"):
        check_access("github", "github.com", "k/p", "t", ac)
    ac, _ = _cevaplayan(200, {"permissions": {"push": True}})
    check_access("github", "github.com", "k/p", "t", ac)  # hata yok
    # GitHub Actions iş token'ı: push=false görünse de iş akışı contents: write verebilir
    ac, _ = _cevaplayan(200, {"permissions": {"push": False, "pull": True}})
    check_access("github", "github.com", "k/p", "ghs_isTokeni", ac)  # hata yok
    ac, _ = _cevaplayan(502, None)
    check_access("github", "github.com", "k/p", "t", ac)  # sunucu hatası: atlanır


def test_erisim_denetimi_gitlab_rolu():
    from code_update_bot.core.pr import check_access

    guest = {"permissions": {"project_access": {"access_level": 10}, "group_access": None}}
    ac, istekler = _cevaplayan(200, guest)
    with pytest.raises(PullRequestError, match="Guest/Reporter"):
        check_access("gitlab", "gitlab.com", "ktutak03/opencommit", "t", ac)
    assert istekler == ["https://gitlab.com/api/v4/projects/ktutak03%2Fopencommit"]
    gelistirici = {"permissions": {"project_access": None, "group_access": {"access_level": 30}}}
    ac, _ = _cevaplayan(200, gelistirici)
    check_access("gitlab", "gitlab.com", "g/p", "t", ac)
    ac, _ = _cevaplayan(401, None)
    with pytest.raises(PullRequestError, match="projesine erişemiyor"):
        check_access("gitlab", "gitlab.com", "g/p", "t", ac)


def test_token_denetimi_git_deposu_disinda(tmp_path, monkeypatch):
    from code_update_bot.core.pr import require_token

    _token_yok(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    assert require_token(tmp_path) == "github"  # git denetimi PR adımında


def test_tip_denetimi_yapilamadiysa_aciklamada_yazar():
    p = plan()
    p.typecheck_skipped = True
    assert "✅ testler geçiyor (⚠️ tip denetimi yapılamadı)" in build_body(p)
    assert "testler ve tip denetimi geçiyor" in build_body(plan())
