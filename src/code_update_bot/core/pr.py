"""PR Creator: düzeltmeyi bir dala commit edip GitHub'da pull request açar.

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

GitLab MR: Hafta 4 Salı.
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
    r"^(?:https?://(?:[^@/]+@)?(?P<host1>[^/:]+)(?::\d+)?/|git@(?P<host2>[^:]+):|"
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


def build_body(plan: PullRequestPlan, extra_notes: list[str] | None = None) -> str:
    status = {True: "✅ testler ve tip denetimi geçiyor", False: "❌ doğrulanamadı",
              None: "⚠️ doğrulama yapılmadı"}[plan.verified]
    head = [
        MARKER.format(package=plan.package),
        f"## {plan.package} {plan.old_version} → {plan.new_version}",
        "",
        ("Bu PR **Code Update Bot** tarafından açıldı: kırıcı değişiklikler API farkıyla "
        "bulundu, etkilenen kod codemod'larla düzeltildi ve düzeltme projenin testleri ve tip "
        "denetleyicisiyle izole bir kopyada doğrulandı."),
        "",
        f"- **Risk:** {RISK_TEXT.get(plan.risk, plan.risk)}",
        f"- **Doğrulama:** {status}",
        f"- **Değişen dosya:** {len(plan.files)}",
    ]
    if plan.draft:
        head += ["", ("> Bu PR **draft** olarak açıldı (yüksek risk ya da doğrulanamayan "
                     "düzeltme): birleştirmeden önce aşağıdaki maddeleri inceleyin.")]
    for note in [*plan.notes, *(extra_notes or [])]:
        head += ["", f"> {note}"]
    head += ["", "<details open><summary>Risk raporu</summary>", "", ""]
    tail = ["", "</details>", "", "---",
            ("_Dal bota aittir: bot yeniden çalıştığında üzerine yazılır. Değişiklik yapmak "
            "isterseniz kendi dalınızda devam edin._")]
    report = plan.report_text()
    room = MAX_BODY_CHARS - len("\n".join(head + tail)) - 200
    if len(report) > room:
        report = report[:room].rsplit("\n", 1)[0] + \
            "\n\n_… rapor kısaltıldı; tamamı botun çıktı klasöründe (rapor.md)._"
    return "\n".join(head) + report + "\n".join(tail)


# --------------------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------------------


def parse_remote(url: str) -> tuple[str, str] | None:
    """'git@github.com:kaan/proje.git' -> ('github.com', 'kaan/proje')."""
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

    def __init__(self, root: Path, token: str | None = None, host: str = "github.com"):
        self.root = root
        self._env = dict(os.environ)
        self._env["GIT_TERMINAL_PROMPT"] = "0"  # parola sormasın (CI'da takılır)
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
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
    """HEAD'den geçici worktree, dosyaları yaz, commit, push. Commit kimliğini döner."""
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

    def update(self, repo: str, number: int, *, title: str, body: str) -> dict:
        return self.request("PATCH", f"/repos/{repo}/pulls/{number}",
                            {"title": title, "body": body})

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self.request("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": labels})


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


def find_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def open_pull_request(project: Path, plan: PullRequestPlan, *, repo: str | None = None,
                      base: str | None = None, remote: str = "origin", force: bool = False,
                      client: GitHubClient | None = None, token: str | None = None,
                      log: Callable[[str], None] = lambda message: None) -> PullRequestResult:
    """Düzeltmeyi dala commit edip PR açar (ya da açık PR'ı günceller)."""
    if not plan.files:
        raise PullRequestError("PR'a konacak değişiklik yok.")
    token = token or find_token()
    if client is None and not token:
        raise PullRequestError("GitHub token'ı bulunamadı: GITHUB_TOKEN (ya da GH_TOKEN) ortam "
                               "değişkenini tanımlayın. GitHub Actions'ta otomatik gelir.")
    root = Git.toplevel(project)
    prefix = project.resolve().relative_to(root).as_posix()
    prefix = "" if prefix == "." else prefix + "/"
    url = Git(root).run("remote", "get-url", remote, check=False).strip()
    parsed = parse_remote(url) if url else None
    if repo is None:
        if parsed is None:
            raise PullRequestError(f"'{remote}' uzak deposunun adresi okunamadı ({url or 'yok'});"
                                   " --repo sahip/ad verin.")
        repo = parsed[1]
    host = parsed[0] if parsed else "github.com"
    # https push'u için token başlığı; actions/checkout zaten bir başlık yazdıysa ikincisi
    # eklenmez (iki Authorization başlığını GitHub reddeder)
    configured = Git(root).run("config", "--get-all", f"http.https://{host}/.extraheader",
                               check=False).strip()
    git = Git(root, token if url.startswith("https://") and not configured else None, host)
    if client is None:
        api = os.environ.get("GITHUB_API_URL") or (
            API_URL if host == "github.com" else f"https://{host}/api/v3")
        client = GitHubClient(token, api)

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
    log(f"PR: {plan.branch} dalına commit ({len(plan.files)} dosya)")
    sha = commit_to_branch(git, prefix, plan, remote)
    log(f"PR: {remote}/{plan.branch} gönderildi ({sha[:8]})")

    # 5. PR
    notes: list[str] = []
    title = plan.title
    existing = client.find_open(repo, plan.branch)
    if existing:
        draft = bool(existing.get("draft"))
        if draft != plan.draft:
            notes.append("Açık PR'ın draft durumu değiştirilmedi (GitHub'da elle değiştirin).")
        body = build_body(plan)
        pr = client.update(repo, existing["number"], title=title, body=body)
        created = False
    else:
        body = build_body(plan)
        try:
            pr = client.create(repo, title=title, body=body, head=plan.branch, base=base,
                               draft=plan.draft)
            draft = plan.draft
        except GitHubError as e:
            if not (plan.draft and e.status == 422 and "draft" in e.detail.lower()):
                raise
            # Ücretsiz özel depolarda draft PR yok: normal PR, başlıkta işaret
            notes.append("Depo draft PR desteklemiyor: normal PR açıldı, başlığa [DRAFT] "
                         "eklendi.")
            title = f"[DRAFT] {title}"
            pr = client.create(repo, title=title, body=build_body(plan, notes), head=plan.branch,
                               base=base, draft=False)
            draft = False
        created = True
    if plan.labels:
        try:
            client.add_labels(repo, pr["number"], plan.labels)
        except PullRequestError as e:
            notes.append(f"Etiketler eklenemedi: {str(e)[:150]}")
    return PullRequestResult(pr.get("html_url", ""), pr["number"], created, draft,
                             plan.branch, sha, notes)
