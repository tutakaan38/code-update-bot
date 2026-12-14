"""PR / MR Creator: düzeltmeyi bir dala commit edip GitHub'da pull request, GitLab'da merge
request açar.

Akış (fix --pr):
  1. DEPO     Proje klasörünün git kökü ve GitHub deposu (origin adresinden ya da --repo).
              Proje bir alt klasör olabilir (monorepo: packages/core): yollar köke göre çevrilir.
  2. DENETİM  Düzeltme, projenin ÇALIŞMA ağacındaki dosyalardan üretildi; commit ise HEAD'e
              yapılır. Değişecek dosyalar HEAD'dekiyle aynı olmalı (commit edilmemiş değişiklik
              PR'a sızmasın / kaybolmasın).
  3. COMMIT   HEAD'den geçici bir git worktree açılır, yeni içerikler oraya yazılır ve bot
              kimliğiyle commit edilir. Kullanıcının çalışma ağacına ve dalına DOKUNULMAZ.
  4. PUSH     Dal: code-update-bot/<paket>-<sürüm>. Dal botundur: her çalıştırmada üzerine
              yazılır (--force-with-lease yerine --force; haftalık çalıştırma aynı PR'ı
              günceller). Token (GITHUB_TOKEN / GH_TOKEN) komut satırına ya da adrese değil,
              git'in ortam değişkeni yapılandırmasına (GIT_CONFIG_*) konur: ps / hata
              mesajlarında görünmez.
  5. PR       Aynı daldan açık bir PR varsa başlığı ve açıklaması güncellenir; yoksa açılır.
              Açıklama: risk raporu. Yüksek risk ya da doğrulanamayan düzeltme -> draft PR
              (draft desteklenmeyen depolarda normal PR + başlıkta [DRAFT]). Etiketler:
              dependencies, code-update-bot, risk: <seviye> (eklenemezse PR yine açılır).

GitLab: aynı akış merge request olarak (GitLabClient; --mr / --forge gitlab). Draft MR başlıktaki
"Draft:" önekidir; push kimliği oauth2:<token>; API https://<sunucu>/api/v4 (CI'da CI_API_V4_URL).
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import newlines

API_URL = "https://api.github.com"
BRANCH_PREFIX = "code-update-bot/"
BOT_NAME = "Code Update Bot"
BOT_EMAIL = "code-update-bot@users.noreply.github.com"
MAX_BODY_CHARS = 60000  # GitHub sınırı 65536
MARKER = "<!-- code-update-bot:{package} -->"
GIT_TIMEOUT = 300

REMOTE_RE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?(?P<host1>[^/:]+(?::\d+)?)/|git@(?P<host2>[^:]+):|"
    r"ssh://git@(?P<host3>[^/:]+)(?::\d+)?/)(?P<path>[^?#]+?)(?:\.git)?/?$")


class PullRequestError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------------------


@dataclass
class PullRequestPlan:
    package: str
    old_version: str
    new_version: str
    files: dict[str, tuple[str, str]]  # proje klasörüne göre yol -> (önce, sonra)
    # risk raporu (Markdown) ya da güncellenen kilit dosyası adlarından raporu üreten işlev
    # (kilit dosyası PR'da güncellendiyse "package-lock.json güncellenmeli" maddesi düşer)
    report: str | Callable[[list[str]], str]
    risk: str  # "low" | "medium" | "high"
    verified: bool | None  # None: doğrulama yapılmadı
    draft: bool = False
    labels: list[str] = field(default_factory=list)
    # Kilit dosyasını güncelleyen işlev (worktree'deki proje klasörü -> (dosyalar, not))
    lock: Callable[[Path], tuple[list[Path], str]] | None = None
    notes: list[str] = field(default_factory=list)  # PR açıklamasına eklenir
    typecheck_skipped: bool = False  # tip denetleyicisi çalıştırılamadı
    updated_locks: list[str] = field(default_factory=list)  # güncellenen kilit dosyası adları

    def report_text(self) -> str:
        return self.report(self.updated_locks) if callable(self.report) else self.report

    @property
    def branch(self) -> str:
        name = re.sub(r"[^0-9A-Za-z._-]+", "-", self.package.lstrip("@")).strip("-")
        return f"{BRANCH_PREFIX}{name}-{self.new_version}"

    @property
    def title(self) -> str:
        return f"chore(deps): {self.package} {self.old_version} → {self.new_version}"

    def commit_message(self) -> str:
        files = "\n".join(f"- {file}" for file in sorted(self.files)[:30])
        more = f"\n- ... ve {len(self.files) - 30} dosya daha" if len(self.files) > 30 else ""
        return (f"{self.title}\n\n{self.package} {self.new_version} sürümüne geçiş: bağımlılık "
                f"satırı ve kırıcı değişikliklerden etkilenen kod Code Update Bot ile "
                f"güncellendi.\n\n{files}{more}\n")


RISK_TEXT = {"high": "YÜKSEK", "medium": "ORTA", "low": "DÜŞÜK"}


def decide_draft(risk: str, verified: bool | None, mode: str = "auto") -> bool:
    """auto: yüksek risk ya da doğrulanamayan (veya doğrulanmayan) düzeltme draft açılır."""
    if mode == "always":
        return True
    if mode == "never":
        return False
    return risk == "high" or verified is not True


def build_body(plan: PullRequestPlan, extra_notes: list[str] | None = None,
               noun: str = "PR") -> str:
    # Önce rapor: kilit dosyası güncellendiyse risk / draft burada yeniden hesaplanır ve
    # başlıktaki özet onunla aynı olur
    report = plan.report_text()
    status = {True: "✅ testler ve tip denetimi geçiyor", False: "❌ doğrulanamadı",
              None: "⚠️ doğrulama yapılmadı"}[plan.verified]
    if plan.verified and plan.typecheck_skipped:
        # ör. monorepo paketinde TypeScript kurulu değil: sadece testler denetlendi
        status = "✅ testler geçiyor (⚠️ tip denetimi yapılamadı)"
    head = [
        MARKER.format(package=plan.package),
        f"## {plan.package} {plan.old_version} → {plan.new_version}",
        "",
        (f"Bu {noun} **Code Update Bot** tarafından açıldı: kırıcı değişiklikler API farkıyla "
        "bulundu, etkilenen kod codemod'larla düzeltildi ve düzeltme projenin testleri ve tip "
        "denetleyicisiyle izole bir kopyada doğrulandı."),
        "",
        f"- **Risk:** {RISK_TEXT.get(plan.risk, plan.risk)}",
        f"- **Doğrulama:** {status}",
        f"- **Değişen dosya:** {len(plan.files) + len(plan.updated_locks)}",
    ]
    if plan.draft:
        head += ["", (f"> Bu {noun} **draft** olarak açıldı (yüksek risk ya da doğrulanamayan "
                     "düzeltme): birleştirmeden önce aşağıdaki maddeleri inceleyin.")]
    for note in [*plan.notes, *(extra_notes or [])]:
        head += ["", f"> {note}"]
    head += ["", "<details open><summary>Risk raporu</summary>", "", ""]
    tail = ["", "</details>", "", "---",
            ("_Dal bota aittir: bot yeniden çalıştığında üzerine yazılır. Değişiklik yapmak "
            "isterseniz kendi dalınızda devam edin._")]
    room = MAX_BODY_CHARS - len("\n".join(head + tail)) - 200
    if len(report) > room:
        report = report[:room].rsplit("\n", 1)[0] + \
            "\n\n_… rapor kısaltıldı; tamamı botun çıktı klasöründe (rapor.md)._"
    return "\n".join(head) + report + "\n".join(tail)


# --------------------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------------------


def parse_remote(url: str) -> tuple[str, str] | None:
    """'git@github.com:kaan/proje.git' -> ('github.com', 'kaan/proje').

    https adresinde port korunur ('gitlab.sirket.com:8443'): push ve API aynı porttan gider.
    ssh portu web portu olmadığı için atılır."""
    match = REMOTE_RE.match(url.strip())
    if not match:
        return None
    host = match.group("host1") or match.group("host2") or match.group("host3")
    path = match.group("path").strip("/")
    if path.count("/") < 1:
        return None
    return host, path


class Git:
    """Alt süreçle git. token verilirse https push'u için yetki başlığı ortamdan geçer."""

    def __init__(self, root: Path, token: str | None = None, host: str = "github.com",
                 user: str = "x-access-token"):
        self.root = root
        self._env = dict(os.environ)
        self._env["GIT_TERMINAL_PROMPT"] = "0"  # parola sormasın (CI'da takılır)
        if token:
            # GitHub: x-access-token, GitLab: oauth2 (proje / kişisel erişim token'ı)
            basic = base64.b64encode(f"{user}:{token}".encode()).decode()
            # actions/checkout'un yaptığı gibi: başlık argv'de değil ortamda
            count = int(self._env.get("GIT_CONFIG_COUNT", "0") or 0)
            self._env["GIT_CONFIG_COUNT"] = str(count + 1)
            self._env[f"GIT_CONFIG_KEY_{count}"] = f"http.https://{host}/.extraheader"
            self._env[f"GIT_CONFIG_VALUE_{count}"] = f"AUTHORIZATION: basic {basic}"
        self._secret = token or ""

    def run(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        try:
            proc = subprocess.run(["git", *args], cwd=cwd or self.root, env=self._env,
                                  capture_output=True, text=True, timeout=GIT_TIMEOUT,
                                  check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise PullRequestError(f"git {args[0]} çalıştırılamadı: {e}") from e
        if check and proc.returncode != 0:
            message = (proc.stderr or proc.stdout).strip()
            if self._secret:
                message = message.replace(self._secret, "***")
            raise PullRequestError(f"git {' '.join(args[:2])} başarısız: {message[-500:]}")
        return proc.stdout

    @classmethod
    def toplevel(cls, project: Path) -> Path:
        try:
            proc = subprocess.run(["git", "-C", str(project), "rev-parse", "--show-toplevel"],
                                  capture_output=True, text=True, timeout=60, check=False)
        except OSError as e:
            raise PullRequestError(f"git bulunamadı: {e}") from e
        if proc.returncode != 0:
            raise PullRequestError(f"{project} bir git deposu değil; PR açmak için git gerekli.")
        return Path(proc.stdout.strip()).resolve()

    def head_text(self, path: str) -> str | None:
        """HEAD'deki dosya içeriği (yoksa None)."""
        try:
            proc = subprocess.run(["git", "show", f"HEAD:{path}"], cwd=self.root, env=self._env,
                                  capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout.decode("utf-8", errors="replace")


def check_clean(git: Git, prefix: str, files: dict[str, tuple[str, str]]) -> list[str]:
    """Düzeltmenin 'önce' hali HEAD'deki dosyayla aynı değilse o dosyalar (commit edilmemiş
    değişiklik). Satır sonları (CRLF) karşılaştırmada yok sayılır."""
    dirty = []
    for file, (before, _) in sorted(files.items()):
        committed = git.head_text(prefix + file)
        if committed is None:
            if before:  # HEAD'de yok ama çalışma ağacında var
                dirty.append(file)
        elif committed.replace("\r\n", "\n") != before.replace("\r\n", "\n"):
            dirty.append(file)
    return dirty


def commit_to_branch(git: Git, prefix: str, plan: PullRequestPlan, remote: str = "origin",
                     push: bool = True) -> str:
    """HEAD'den geçici worktree, dosyaları yaz, commit, push. Commit kimliğini döner.

    remote: uzak deponun adı ya da adresi (GitLab CI'da origin adresinde salt okunur
    CI_JOB_TOKEN gömülüdür; o yüzden token'lı push temiz https adresine yapılır)."""
    folder = Path(tempfile.mkdtemp(prefix="cub-pr-"))
    tree = folder / "tree"
    git.run("worktree", "add", "--detach", str(tree), "HEAD")
    try:
        for file, (_, after) in plan.files.items():
            target = tree / (prefix + file)
            target.parent.mkdir(parents=True, exist_ok=True)
            newlines.write(target, after)  # var olan dosyanın satır sonu korunur
        paths = [prefix + f for f in sorted(plan.files)]
        paths += update_lock(plan, tree, prefix)
        git.run("add", "--", *paths, cwd=tree)
        if not git.run("diff", "--cached", "--name-only", cwd=tree).strip():
            raise PullRequestError("Düzeltme HEAD'e göre hiçbir dosyayı değiştirmiyor.")
        _commit(git, tree, plan.commit_message())
        sha = git.run("rev-parse", "HEAD", cwd=tree).strip()
        if push:
            git.run("push", "--force", "--no-verify", remote, f"HEAD:refs/heads/{plan.branch}",
                    cwd=tree)
        return sha
    finally:
        git.run("worktree", "remove", "--force", str(tree), check=False)
        shutil.rmtree(folder, ignore_errors=True)


def update_lock(plan: PullRequestPlan, tree: Path, prefix: str) -> list[str]:
    """Kilit dosyasını worktree'de günceller; değişen dosyalar (git köküne göre). Hata PR'ı
    durdurmaz: açıklamaya 'elle güncelleyin' notu düşülür."""
    if plan.lock is None:
        return []
    try:
        changed, note = plan.lock(tree / prefix if prefix else tree)
    except RuntimeError as e:
        plan.notes.append(f"⚠️ Kilit dosyası güncellenemedi; CI kurulumu (`npm ci` vb.) "
                          f"reddedebilir, elle güncelleyip bu dala commit edin. Hata: "
                          f"{str(e)[:300]}")
        return []
    if note:
        plan.notes.append(note)
    plan.updated_locks += [path.name for path in changed]
    return [path.resolve().relative_to(tree.resolve()).as_posix() for path in changed]


def _commit(git: Git, tree: Path, message: str) -> None:
    """Commit mesajı dosyadan (çok satırlı, Türkçe karakterli); kancalar çalışmaz
    (--no-verify: kullanıcının pre-commit kancaları botun ortamında çalışmasın)."""
    file = tree.parent / "COMMIT_MSG"
    file.write_text(message, encoding="utf-8")
    name = os.environ.get("CODE_UPDATE_BOT_GIT_NAME", BOT_NAME)
    email = os.environ.get("CODE_UPDATE_BOT_GIT_EMAIL", BOT_EMAIL)
    git.run("-c", f"user.name={name}", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
            "commit", "--no-verify", "-q", "-F", str(file), cwd=tree)


# --------------------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------------------


class GitHubClient:
    kind, noun = "github", "PR"

    def __init__(self, token: str, api_url: str = API_URL,
                 opener: Callable | None = None):
        self._token = token
        self._api = api_url.rstrip("/")
        self._open = opener or urllib.request.urlopen

    def request(self, method: str, path: str, data: dict | None = None):
        request = urllib.request.Request(
            self._api + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": f"Bearer {self._token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "code-update-bot",
                     **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with self._open(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:500]
            raise GitHubError(e.code, detail) from e
        except urllib.error.URLError as e:
            raise PullRequestError(f"GitHub'a ulaşılamadı: {e.reason}") from e
        return json.loads(body) if body else None

    def repository(self, repo: str) -> dict:
        return self.request("GET", f"/repos/{repo}")

    def find_open(self, repo: str, branch: str) -> dict | None:
        owner = repo.split("/")[0]
        query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open"})
        found = self.request("GET", f"/repos/{repo}/pulls?{query}")
        return found[0] if found else None

    def create(self, repo: str, *, title: str, body: str, head: str, base: str,
               draft: bool) -> dict:
        return self.request("POST", f"/repos/{repo}/pulls", {
            "title": title, "body": body, "head": head, "base": base, "draft": draft,
            "maintainer_can_modify": True})

    def update(self, repo: str, number: int, *, title: str, body: str,
               draft: bool | None = None) -> dict:
        # draft durumu REST API'de değiştirilemez (GraphQL gerekir): yok sayılır
        return self.request("PATCH", f"/repos/{repo}/pulls/{number}",
                            {"title": title, "body": body})

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self.request("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": labels})

    def remove_labels(self, repo: str, number: int, labels: list[str]) -> None:
        for label in labels:
            try:
                self.request("DELETE", f"/repos/{repo}/issues/{number}/labels/"
                                       f"{urllib.parse.quote(label, safe='')}")
            except GitHubError as e:
                if e.status != 404:  # PR'da zaten yok
                    raise


class GitLabClient:
    """GitLab REST API (v4). Dönen nesneler GitHubClient'ınkiyle aynı biçimdedir:
    {"number": iid, "html_url": web_url, "draft": bool}. Draft MR = başlıkta 'Draft: ' öneki;
    GitLab'da her projede desteklenir ve açık MR'da da değiştirilebilir."""

    kind, noun = "gitlab", "MR"

    def __init__(self, token: str, api_url: str = "https://gitlab.com/api/v4",
                 opener: Callable | None = None):
        self._token = token
        self._api = api_url.rstrip("/")
        self._open = opener or urllib.request.urlopen

    def request(self, method: str, path: str, data: dict | None = None):
        request = urllib.request.Request(
            self._api + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"PRIVATE-TOKEN": self._token, "User-Agent": "code-update-bot",
                     **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with self._open(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:500]
            raise GitLabError(e.code, detail) from e
        except urllib.error.URLError as e:
            raise PullRequestError(f"GitLab'a ulaşılamadı: {e.reason}") from e
        return json.loads(body) if body else None

    @staticmethod
    def _project(repo: str) -> str:
        return "/projects/" + urllib.parse.quote(repo, safe="")  # grup/alt-grup/proje

    @staticmethod
    def _normal(mr: dict) -> dict:
        title = mr.get("title", "")
        return {"number": mr["iid"], "html_url": mr.get("web_url", ""),
                "draft": bool(mr.get("draft") or mr.get("work_in_progress")
                              or title.startswith("Draft:")), "title": title}

    @staticmethod
    def _title(title: str, draft: bool) -> str:
        return f"Draft: {title}" if draft else title

    def repository(self, repo: str) -> dict:
        return self.request("GET", self._project(repo))

    def find_open(self, repo: str, branch: str) -> dict | None:
        query = urllib.parse.urlencode({"source_branch": branch, "state": "opened"})
        found = self.request("GET", f"{self._project(repo)}/merge_requests?{query}")
        return self._normal(found[0]) if found else None

    def create(self, repo: str, *, title: str, body: str, head: str, base: str,
               draft: bool) -> dict:
        return self._normal(self.request("POST", f"{self._project(repo)}/merge_requests", {
            "title": self._title(title, draft), "description": body, "source_branch": head,
            "target_branch": base, "remove_source_branch": True}))

    def update(self, repo: str, number: int, *, title: str, body: str,
               draft: bool | None = None) -> dict:
        data = {"title": self._title(title, bool(draft)), "description": body}
        return self._normal(self.request("PUT", f"{self._project(repo)}/merge_requests/{number}",
                                         data))

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        # Olmayan etiketler GitLab'da kendiliğinden oluşturulur
        self.request("PUT", f"{self._project(repo)}/merge_requests/{number}",
                     {"add_labels": ",".join(labels)})

    def remove_labels(self, repo: str, number: int, labels: list[str]) -> None:
        # MR'da olmayan etiketi kaldırmak hata değildir
        self.request("PUT", f"{self._project(repo)}/merge_requests/{number}",
                     {"remove_labels": ",".join(labels)})


class GitLabError(PullRequestError):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail
        hint = {401: " (token geçersiz ya da süresi dolmuş)", 403: " (token'ın 'api' ve "
                "'write_repository' izni ve en az Developer rolü olmalı)", 404: " (proje "
                "bulunamadı ya da token'ın erişimi yok)"}.get(status, "")
        super().__init__(f"GitLab API {status}{hint}: {detail}")


class GitHubError(PullRequestError):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail
        hint = {401: " (token geçersiz)", 403: " (token'ın 'contents: write' ve "
                "'pull-requests: write' izni olmalı)", 404: " (depo bulunamadı ya da token'ın "
                "erişimi yok)"}.get(status, "")
        super().__init__(f"GitHub API {status}{hint}: {detail}")


# --------------------------------------------------------------------------------------
# Hepsi
# --------------------------------------------------------------------------------------


@dataclass
class PullRequestResult:
    url: str
    number: int
    created: bool  # False: var olan PR güncellendi
    draft: bool
    branch: str
    commit: str
    notes: list[str] = field(default_factory=list)
    noun: str = "PR"  # GitLab: MR


TOKEN_VARIABLES = {"github": ("GITHUB_TOKEN", "GH_TOKEN"), "gitlab": ("GITLAB_TOKEN",)}


def find_token(forge: str = "github") -> str | None:
    return next((os.environ[name] for name in TOKEN_VARIABLES[forge] if os.environ.get(name)),
                None)


def split_server(host: str, path: str, repo: str | None) -> tuple[str, str]:
    """Alt yolda kurulu sunucu: 'kod.sirket.com' + 'gitlab/g/p' ve repo 'g/p' ->
    ('kod.sirket.com/gitlab', 'g/p'). repo bilinmiyorsa (ya da adres onunla bitmiyorsa) adresin
    yolu olduğu gibi proje adıdır."""
    repo = repo.strip("/") if repo else None
    if repo is None or path == repo or not path.endswith("/" + repo):
        return host, repo or path
    return f"{host}/{path[:-len(repo) - 1]}", repo


def detect_forge(host: str | None, forge: str = "auto") -> str:
    """github | gitlab. auto: adres (github.com / içinde 'gitlab' geçen sunucu), sonra CI
    ortamı (GITLAB_CI / GITHUB_ACTIONS). Kendi sunucusundaki GitLab için --forge gitlab."""
    if forge != "auto":
        return forge
    if host:
        if host == "github.com" or host.endswith(".github.com") or "github" in host:
            return "github"
        if "gitlab" in host:
            return "gitlab"
    if os.environ.get("GITLAB_CI"):
        return "gitlab"
    return "github"


def _missing_token(forge: str) -> PullRequestError:
    names = " ya da ".join(TOKEN_VARIABLES[forge])
    where = ("GitHub Actions'ta otomatik gelir" if forge == "github" else
             "GitLab CI'da proje erişim token'ını gizli CI/CD değişkeni olarak verin")
    return PullRequestError(f"{'GitHub' if forge == 'github' else 'GitLab'} token'ı "
                            f"bulunamadı: {names} ortam değişkenini tanımlayın ({where}).")


def require_token(project: Path, forge: str = "auto", remote: str = "origin",
                  repo: str | None = None, opener: Callable | None = None) -> str:
    """--pr/--mr için token'ı işin başında denetler (düzeltme ve testler dakikalar sürer; token
    yoksa ya da depoya yazamıyorsa en sonda değil hemen hata). Forge'u döner. Git deposu
    denetimi PR adımındadır."""
    url = ""
    try:
        url = Git(Git.toplevel(project)).run("remote", "get-url", remote, check=False).strip()
    except PullRequestError:
        pass
    parsed = parse_remote(url) if url else None
    forge = detect_forge(parsed[0] if parsed else None, forge)
    token = find_token(forge)
    if not token:
        raise _missing_token(forge)
    if parsed is not None:
        if repo is None and forge == "gitlab":
            repo = os.environ.get("CI_PROJECT_PATH") or None
        host, repo = split_server(parsed[0], parsed[1], repo)
        check_access(forge, host, repo, token, opener)
    return forge


GITLAB_DEVELOPER = 30  # GitLab erişim seviyesi: Developer (push yapabilen en düşük rol)


def check_access(forge: str, host: str, repo: str, token: str,
                 opener: Callable | None = None) -> None:
    """Token'ın depoya yazabildiğini API'den denetler. Gerçek denemelerde en sık hata buydu:
    yanlış token (depo listesinde yok, GitHub 403 'Permission denied') ve Guest rolündeki
    GitLab token'ı ('not allowed to push'). Ağ yoksa ya da sunucu cevap vermiyorsa denetim
    atlanır (asıl push zaten hatayı söyler)."""
    try:
        if forge == "gitlab":
            api = os.environ.get("CI_API_V4_URL") or f"https://{host}/api/v4"
            info = GitLabClient(token, api, opener).repository(repo)
            access = info.get("permissions") or {}
            levels = [(access.get(k) or {}).get("access_level") or 0
                      for k in ("project_access", "group_access")]
            if access and max(levels) < GITLAB_DEVELOPER:
                raise PullRequestError(
                    f"GitLab token'ının '{repo}' projesinde dal gönderme yetkisi yok (rol "
                    f"Developer'dan düşük, ör. Guest/Reporter). Rolü Developer olan ve api + "
                    f"write_repository kapsamlı yeni bir token oluşturun.")
        else:
            api = os.environ.get("GITHUB_API_URL") or (
                API_URL if host == "github.com" else f"https://{host}/api/v3")
            info = GitHubClient(token, api, opener).repository(repo)
            # GitHub Actions'ın iş token'ı (ghs_): depo bilgisindeki `permissions` alanı iş
            # akışının verdiği izni (contents: write) göstermiyor, push=false görünebiliyor.
            # Bu token'larda sadece erişim (404/403) denetlenir; gerçek izin push'ta belli olur.
            app_token = token.startswith("ghs_")
            if not app_token and (info.get("permissions") or {}).get("push") is False:
                raise PullRequestError(
                    f"GitHub token'ının '{repo}' deposuna yazma izni yok (Contents: Read and "
                    f"write gerekli).")
    except (GitHubError, GitLabError) as e:
        if e.status in (401, 403, 404):
            where = ("token'ın sayfasında Repository access listesine bu depoyu ekleyip "
                     "Update'e basın; doğru token'ı girdiğinizden emin olun "
                     "(echo \"${GITHUB_TOKEN:0:11}\")") if forge == "github" else \
                ("token'ın bu projeye ait olduğundan ve süresinin dolmadığından emin olun")
            raise PullRequestError(
                f"Token '{repo}' {'deposuna' if forge == 'github' else 'projesine'} erişemiyor "
                f"({e.status}): {where}.") from e
        # 5xx vb.: denetim atlanır
    except PullRequestError as e:
        if "ulaşılamadı" in str(e):
            return  # ağ yok: denetim atlanır
        raise


def open_pull_request(project: Path, plan: PullRequestPlan, *, repo: str | None = None,
                      base: str | None = None, remote: str = "origin", force: bool = False,
                      client: GitHubClient | GitLabClient | None = None,
                      token: str | None = None, forge: str = "auto",
                      log: Callable[[str], None] = lambda message: None) -> PullRequestResult:
    """Düzeltmeyi dala commit edip PR (GitHub) ya da MR (GitLab) açar; açık olanı günceller."""
    if not plan.files:
        raise PullRequestError("PR'a konacak değişiklik yok.")
    root = Git.toplevel(project)
    prefix = project.resolve().relative_to(root).as_posix()
    prefix = "" if prefix == "." else prefix + "/"
    url = Git(root).run("remote", "get-url", remote, check=False).strip()
    parsed = parse_remote(url) if url else None
    host = parsed[0] if parsed else None
    forge = client.kind if client is not None and hasattr(client, "kind") and forge == "auto" \
        else detect_forge(host, forge)
    token = token or find_token(forge)
    if client is None and not token:
        raise _missing_token(forge)
    if repo is None and parsed is None:
        raise PullRequestError(f"'{remote}' uzak deposunun adresi okunamadı ({url or 'yok'});"
                               " --repo sahip/ad verin.")
    if parsed is not None:
        # GitLab CI proje yolunu bildirir: alt yolda kurulu sunucuda (/gitlab/g/p) --repo
        # vermeden doğru proje ve sunucu adresi
        if repo is None and forge == "gitlab":
            repo = os.environ.get("CI_PROJECT_PATH") or None
        host, repo = split_server(parsed[0], parsed[1], repo)
    host = host or ("github.com" if forge == "github" else "gitlab.com")
    # https push'u için token başlığı; actions/checkout zaten bir başlık yazdıysa ikincisi
    # eklenmez (iki Authorization başlığını GitHub reddeder)
    configured = Git(root).run("config", "--get-all", f"http.https://{host}/.extraheader",
                               check=False).strip()
    use_token = bool(token) and url.startswith("https://") and not configured
    git = Git(root, token if use_token else None, host,
              user="oauth2" if forge == "gitlab" else "x-access-token")
    # Token'lı push: adresteki gömülü kimlik bilgisi (GitLab CI'da salt okunur CI_JOB_TOKEN)
    # kullanılmasın diye temiz adrese
    push_target = f"https://{host}/{repo}.git" if use_token else remote
    if client is None:
        if forge == "gitlab":
            api = os.environ.get("CI_API_V4_URL") or f"https://{host}/api/v4"
            client = GitLabClient(token, api)
        else:
            api = os.environ.get("GITHUB_API_URL") or (
                API_URL if host == "github.com" else f"https://{host}/api/v3")
            client = GitHubClient(token, api)
    noun = getattr(client, "noun", "PR")

    # 2. Denetim
    if not force:
        dirty = check_clean(git, prefix, plan.files)
        if dirty:
            raise PullRequestError(
                "Bu dosyalarda commit edilmemiş değişiklik var; PR HEAD'den açılır ve onlar "
                f"PR'a girmez: {', '.join(dirty[:5])} (önce commit edin ya da --force)")
    info = client.repository(repo)
    base = base or info.get("default_branch") or "main"
    if not force:
        git.run("fetch", "-q", remote, base, check=False)
        ahead = git.run("rev-list", "--count", f"{remote}/{base}..HEAD", check=False).strip()
        if ahead.isdigit() and int(ahead) > 0:
            raise PullRequestError(
                f"Yerel HEAD'de {remote}/{base}'de olmayan {ahead} commit var; PR onları da "
                f"içerirdi. {base} dalına geçin ya da önce push edin (veya --force).")

    # 3-4. Commit ve push
    log(f"{noun}: {plan.branch} dalına commit ({len(plan.files)} dosya)")
    sha = commit_to_branch(git, prefix, plan, push_target)
    log(f"{noun}: {remote}/{plan.branch} gönderildi ({sha[:8]})")

    # 5. PR / MR
    notes: list[str] = []
    title = plan.title
    existing = client.find_open(repo, plan.branch)
    if existing:
        body = build_body(plan, noun=noun)
        if getattr(client, "kind", "github") == "gitlab":
            pr = client.update(repo, existing["number"], title=title, body=body,
                               draft=plan.draft)  # GitLab'da başlık öneki: değişebilir
            draft = plan.draft
        else:
            draft = bool(existing.get("draft"))
            if draft != plan.draft:
                notes.append("Açık PR'ın draft durumu değiştirilmedi (GitHub'da elle "
                             "değiştirin).")
            pr = client.update(repo, existing["number"], title=title, body=body)
        created = False
    else:
        body = build_body(plan, noun=noun)
        try:
            pr = client.create(repo, title=title, body=body, head=plan.branch, base=base,
                               draft=plan.draft)
            draft = plan.draft
        except (GitHubError, GitLabError) as e:
            if not (isinstance(e, GitHubError) and plan.draft and e.status == 422
                    and "draft" in e.detail.lower()):
                raise
            # Ücretsiz özel depolarda draft PR yok: normal PR, başlıkta işaret
            notes.append("Depo draft PR desteklemiyor: normal PR açıldı, başlığa [DRAFT] "
                         "eklendi.")
            title = f"[DRAFT] {title}"
            pr = client.create(repo, title=title, body=build_body(plan, notes, noun), head=plan.branch,
                               base=base, draft=False)
            draft = False
        created = True
    if plan.labels:
        try:
            # Güncellenen PR/MR'da risk değiştiyse eski risk etiketi kalmasın
            stale = []
            if not created and any(label.startswith("risk: ") for label in plan.labels):
                stale = [f"risk: {level}" for level in RISK_TEXT
                         if f"risk: {level}" not in plan.labels]
            if stale:
                client.remove_labels(repo, pr["number"], stale)
            client.add_labels(repo, pr["number"], plan.labels)
        except PullRequestError as e:
            notes.append(f"Etiketler eklenemedi: {str(e)[:150]}")
    return PullRequestResult(pr.get("html_url", ""), pr["number"], created, draft,
                             plan.branch, sha, notes, noun)
