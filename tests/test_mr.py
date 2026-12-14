"""MR Creator (GitLab): sahte GitLab API ve gerçek git (yerel 'bare' uzak depo).

GitLab'a hiç istek gitmez. Git kısmı (worktree, denetimler, push) PR Creator'la ortaktır ve
test_pr.py'de ayrıntılı denenir; burada GitLab'a özgü olanlar var.
"""

import base64
import functools
import io
import json
import urllib.error
from pathlib import Path

import pytest
from test_difftest import iki_ortam  # noqa: F401 - pytest fixture'ı
from test_fix import fix_projesi  # noqa: F401 - pytest fixture'ı
from test_pr import depo, depo_fix, git, plan  # noqa: F401 - fixture'lar ve yardımcılar

from code_update_bot.core.pr import (
    Git,
    GitLabClient,
    GitLabError,
    PullRequestError,
    detect_forge,
    open_pull_request,
    split_server,
)


class SahteGitLab:
    kind, noun = "gitlab", "MR"

    def __init__(self, existing=None):
        self.calls = []
        self.existing = existing

    def repository(self, repo):
        self.calls.append(("repository", repo))
        return {"default_branch": "main"}

    def find_open(self, repo, branch):
        self.calls.append(("find_open", repo, branch))
        return self.existing

    def create(self, repo, **kw):
        self.calls.append(("create", repo, kw))
        return {"number": 3, "html_url": f"https://gitlab.com/{repo}/-/merge_requests/3",
                "draft": kw["draft"]}

    def update(self, repo, number, **kw):
        self.calls.append(("update", repo, number, kw))
        return {"number": number, "html_url": f"https://gitlab.com/{repo}/-/merge_requests/"
                                              f"{number}", "draft": kw.get("draft")}

    def add_labels(self, repo, number, labels):
        self.calls.append(("labels", number, labels))

    def remove_labels(self, repo, number, labels):
        self.calls.append(("remove_labels", number, labels))


# ---------------------------------------------------------------------------
# Saf yardımcılar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host,forge", [
    ("github.com", "github"), ("gitlab.com", "gitlab"), ("gitlab.sirket.com.tr", "gitlab"),
    ("github.sirket.com", "github"), (None, "github"),
])
def test_forge_tahmini(host, forge, monkeypatch):
    monkeypatch.delenv("GITLAB_CI", raising=False)
    assert detect_forge(host) == forge


def test_forge_ci_ortamindan_ve_elle(monkeypatch):
    monkeypatch.setenv("GITLAB_CI", "true")
    assert detect_forge("kod.sirket.local") == "gitlab"
    assert detect_forge("kod.sirket.local", "github") == "github"


def test_gitlab_push_kimligi_oauth2():
    g = Git(Path("."), token="glpat-gizli", host="gitlab.com", user="oauth2")
    keys = [k for k in g._env if k.startswith("GIT_CONFIG_KEY_")]
    value = g._env[keys[-1].replace("KEY", "VALUE")]
    assert g._env[keys[-1]] == "http.https://gitlab.com/.extraheader"
    assert base64.b64decode(value.split()[-1]).decode() == "oauth2:glpat-gizli"
    assert "glpat-gizli" not in json.dumps(g._env)


@pytest.mark.parametrize("host,path,repo,beklenen", [
    ("gitlab.com", "g/p", None, ("gitlab.com", "g/p")),
    ("kod.sirket.com", "gitlab/g/alt/p", "g/alt/p", ("kod.sirket.com/gitlab", "g/alt/p")),
    ("kod.sirket.com:8443", "gitlab/g/p", "g/p", ("kod.sirket.com:8443/gitlab", "g/p")),
    ("gitlab.com", "fork/p", "asil/p", ("gitlab.com", "asil/p")),  # başka proje: önek yok
    ("gitlab.com", "xg/p", "g/p", ("gitlab.com", "g/p")),  # sadece tam parça eşleşir
])
def test_alt_yolda_sunucu(host, path, repo, beklenen):
    assert split_server(host, path, repo) == beklenen


class Cevap(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_gitlab_istemcisi_istekleri():
    istekler = []

    def ac(request, timeout):
        istekler.append(request)
        if request.get_method() == "GET" and "merge_requests" in request.full_url:
            return Cevap(json.dumps([{"iid": 4, "web_url": "u", "title": "Draft: t"}]).encode())
        return Cevap(json.dumps({"iid": 5, "web_url": "https://gitlab.com/g/a/p/-/merge_"
                                 "requests/5", "title": "Draft: başlık", "draft": True}).encode())

    client = GitLabClient("glpat-x", "https://gitlab.com/api/v4", opener=ac)
    assert client.find_open("grup/alt/proje", "code-update-bot/x-2") == \
        {"number": 4, "html_url": "u", "draft": True, "title": "Draft: t"}
    assert istekler[0].full_url == ("https://gitlab.com/api/v4/projects/grup%2Falt%2Fproje/"
                                    "merge_requests?source_branch=code-update-bot%2Fx-2"
                                    "&state=opened")
    assert istekler[0].get_header("Private-token") == "glpat-x"

    mr = client.create("grup/alt/proje", title="başlık", body="açıklama", head="dal",
                       base="main", draft=True)
    gonderilen = json.loads(istekler[1].data)
    assert gonderilen == {"title": "Draft: başlık", "description": "açıklama",
                          "source_branch": "dal", "target_branch": "main",
                          "remove_source_branch": True}
    assert mr["number"] == 5 and mr["draft"]

    client.update("grup/alt/proje", 5, title="başlık", body="b", draft=False)
    assert istekler[2].get_method() == "PUT"
    assert json.loads(istekler[2].data)["title"] == "başlık"  # draft kaldırıldı
    client.add_labels("grup/alt/proje", 5, ["dependencies", "risk: low"])
    assert json.loads(istekler[3].data) == {"add_labels": "dependencies,risk: low"}
    client.remove_labels("grup/alt/proje", 5, ["risk: high", "risk: medium"])
    assert istekler[4].get_method() == "PUT"
    assert json.loads(istekler[4].data) == {"remove_labels": "risk: high,risk: medium"}


def test_gitlab_hata_ipucu():
    def ac(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "yasak", {},
                                     io.BytesIO(b'{"message":"403 Forbidden"}'))

    with pytest.raises(GitLabError, match="Developer rolü"):
        GitLabClient("t", opener=ac).repository("g/p")


# ---------------------------------------------------------------------------
# Uçtan uca (gerçek git)
# ---------------------------------------------------------------------------


def test_mr_acilir(depo):  # noqa: F811
    origin, proje = depo
    gl = SahteGitLab()
    sonuc = open_pull_request(proje, plan(risk="high", draft=True), repo="ktutak03/opencommit",
                              client=gl)
    assert sonuc.noun == "MR" and sonuc.created and sonuc.draft and sonuc.number == 3
    assert "kutuphane.yeni()" in git(origin, "show", f"{sonuc.branch}:app.py")
    create = next(c for c in gl.calls if c[0] == "create")[2]
    assert create["draft"] and create["base"] == "main"
    assert "Bu MR **Code Update Bot** tarafından açıldı" in create["body"]
    assert "Bu MR **draft** olarak açıldı" in create["body"]
    assert ("labels", 3, ["dependencies", "code-update-bot"]) in gl.calls


def test_acik_mr_guncellenir_ve_draft_kalkar(depo):  # noqa: F811
    _, proje = depo
    gl = SahteGitLab(existing={"number": 9, "draft": True})
    sonuc = open_pull_request(proje, plan(draft=False), repo="g/p", client=gl)
    update = next(c for c in gl.calls if c[0] == "update")
    assert update[2] == 9 and update[3]["draft"] is False  # GitLab'da değiştirilebilir
    assert not sonuc.created and not sonuc.draft and sonuc.notes == []


def test_gitlab_token_yoksa(depo, monkeypatch):  # noqa: F811
    _, proje = depo
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    with pytest.raises(PullRequestError, match="GITLAB_TOKEN"):
        open_pull_request(proje, plan(), repo="g/p", forge="gitlab")


def test_fix_mr(depo_fix, tmp_path, monkeypatch, capsys):  # noqa: F811
    from code_update_bot import cli

    _, komut, origin = depo_fix
    monkeypatch.setenv("GITLAB_TOKEN", "sahte")  # sahte istemci; token erken denetim için
    gl = SahteGitLab()
    monkeypatch.setattr(cli, "open_pull_request",
                        functools.partial(open_pull_request, client=gl))
    kod = cli.main([*komut, "--output-dir", str(tmp_path / "c"), "--mr", "--forge", "gitlab",
                    "--repo", "ktutak03/proje"])
    ekran = capsys.readouterr().out
    assert kod == 0, ekran
    assert "MR açıldı (draft): https://gitlab.com/ktutak03/proje/-/merge_requests/3" in ekran
    sonuc = json.loads((tmp_path / "c" / "sonuc.json").read_text())
    assert sonuc["pull_request"]["kind"] == "MR"
    assert git(origin, "rev-parse", "--verify", "-q", "refs/heads/code-update-bot/kutuphane-2.0")


def _token_push_adresi(depo, monkeypatch, origin_url, **kw):  # noqa: F811
    """origin adresini değiştirip token'lı push'un nereye gittiğini ve API adresini yakalar."""
    from code_update_bot.core import pr

    _, proje = depo
    git(proje, "remote", "set-url", "origin", origin_url)
    hedefler, apiler = [], []

    def commit(git_, prefix, plan_, remote="origin", push=True):
        hedefler.append((remote, git_._env.get("GIT_CONFIG_KEY_" + str(
            int(git_._env["GIT_CONFIG_COUNT"]) - 1))))
        return "0" * 40

    class Istemci(SahteGitLab):
        def __init__(self, token, api):
            super().__init__()
            apiler.append(api)

    monkeypatch.setattr(pr, "commit_to_branch", commit)
    monkeypatch.setattr(pr, "GitLabClient", Istemci)
    monkeypatch.delenv("CI_API_V4_URL", raising=False)
    sonuc = open_pull_request(proje, plan(), token="glpat-x", forge="gitlab", force=True, **kw)
    return sonuc, hedefler[0], apiler[0]


def test_ozel_portlu_gitlab(depo, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CI_PROJECT_PATH", raising=False)
    _, (hedef, baslik), api = _token_push_adresi(
        depo, monkeypatch, "https://gitlab.sirket.com:8443/g/p.git")
    assert hedef == "https://gitlab.sirket.com:8443/g/p.git"
    assert baslik == "http.https://gitlab.sirket.com:8443/.extraheader"
    assert api == "https://gitlab.sirket.com:8443/api/v4"


def test_alt_yolda_gitlab_repo_ile(depo, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CI_PROJECT_PATH", raising=False)
    _, (hedef, baslik), api = _token_push_adresi(
        depo, monkeypatch, "https://kod.sirket.com/gitlab/g/p.git", repo="g/p")
    assert hedef == "https://kod.sirket.com/gitlab/g/p.git"
    assert baslik == "http.https://kod.sirket.com/gitlab/.extraheader"
    assert api == "https://kod.sirket.com/gitlab/api/v4"


def test_alt_yolda_gitlab_ci_proje_yolundan(depo, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CI_PROJECT_PATH", "g/p")
    _, (hedef, _), _ = _token_push_adresi(
        depo, monkeypatch, "https://gitlab-ci-token:abc@kod.sirket.com/gitlab/g/p.git")
    assert hedef == "https://kod.sirket.com/gitlab/g/p.git"  # CI_JOB_TOKEN'sız temiz adres


def test_acik_mr_eski_risk_etiketi_kaldirilir(depo):  # noqa: F811
    _, proje = depo
    gl = SahteGitLab(existing={"number": 9, "draft": True})
    yeni = plan(risk="low")
    yeni.labels.append("risk: low")
    open_pull_request(proje, yeni, repo="g/p", client=gl)
    assert ("remove_labels", 9, ["risk: high", "risk: medium"]) in gl.calls
