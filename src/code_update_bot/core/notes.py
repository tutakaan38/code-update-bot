"""Sürüm notlarını ve geçiş rehberlerini bulur.

Kaynaklar (öncelik sırasıyla):
    1. Kullanıcının verdiği dosya ya da adres (--notes-file)
    2. Paketin GitHub deposundaki belgeler. Depo sadece DOSYA LİSTESİ için indirilir
       (git --filter=blob:none); içerik sadece seçilen dosyalar için alınır:
         - geçiş rehberleri   (migration, upgrading, porting)
         - "yenilikler"        (whatsnew, release-notes)
         - sürüm notları       (CHANGELOG, HISTORY, CHANGES, NEWS)
    3. Belge bulunamazsa GitHub "Releases" sayfasındaki notlar

Sürüm notu dosyalarından sadece eski ve yeni sürüm ARASINDAKİ bölümler alınır.
Toplam metin bir sınırla kısıtlanır (LLM maliyeti metin uzunluğuna bağlıdır);
sınıra ulaşılınca düşük öncelikli kaynaklar kesilir.

Bu modül dilden bağımsızdır: Python ve Node paketleri için aynı şekilde çalışır.
Sadece "deponun adresi nerede?" sorusu kayıt defterine (PyPI, npm) göre değişir.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

DEFAULT_MAX_CHARS = 200_000
KIND_ORDER = ["user", "migration", "whatsnew", "changelog", "release"]
KIND_PATTERNS = [
    ("migration", re.compile(r"migrat|upgrad|porting", re.IGNORECASE)),
    ("whatsnew", re.compile(r"whats?[-_ ]?new|release[-_ ]?notes", re.IGNORECASE)),
    ("changelog", re.compile(r"changelog|history|changes|news", re.IGNORECASE)),
]
EXCLUDED_PARTS = re.compile(r"(^|/)(tests?|node_modules|vendor|unreleased)(/|$)", re.IGNORECASE)
# Belgeler ya deponun kökünde ya da bir belge klasöründe olur. Kaynak kod klasörlerindeki
# notlar (ör. SQLAlchemy'nin lib/.../type_migration_guidelines.txt'si, 0.6'ya ait) alınmaz.
DOC_DIRS = re.compile(r"^(docs?|documentation|changelog|changes|news|release|history|whatsnew)",
                      re.IGNORECASE)
MAX_FILES_PER_KIND = 3
GITHUB_REPO = re.compile(r"github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/#?]|$)")
VERSION_IN_TEXT = re.compile(r"(?<![\w.])v?(\d+\.\d+(?:\.\d+)*(?:[-.]?(?:a|b|rc|alpha|beta)\.?\d*)?)")


@dataclass
class NoteDocument:
    """LLM'e gidecek bir metin parçası ve nereden geldiği."""

    title: str  # "docs/migration.md", "https://...", "GitHub Release v2.0.0"
    kind: str  # user | migration | whatsnew | changelog | release
    text: str


# ---------------------------------------------------------------------------
# Deponun adresi
# ---------------------------------------------------------------------------


def pypi_repository_url(package: str, timeout: float = 15) -> str | None:
    """PyPI'daki proje bağlantılarından GitHub deposunu bulur."""
    url = f"https://pypi.org/pypi/{package}/json"
    request = urllib.request.Request(url, headers={"User-Agent": "code-update-bot"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            info = json.load(response).get("info", {})
    except OSError:
        return None
    return github_url_from_links(info.get("project_urls") or {}, info.get("home_page"))


def github_url_from_links(links: dict, home_page: str | None = None) -> str | None:
    """Bağlantılar arasından GitHub deposunu seçer. 'Source', 'Repository' gibi anahtarlar
    önceliklidir; 'Issues' gibi adreslerden de depo kökü çıkarılabilir."""
    preferred = ("source", "repository", "code", "github")
    ordered = sorted(links.items(), key=lambda kv: not any(p in kv[0].lower() for p in preferred))
    for _, link in [*ordered, ("home_page", home_page or "")]:
        match = GITHUB_REPO.search(link or "")
        if match:
            return f"https://github.com/{match.group(1)}/{match.group(2)}"
    return None


# ---------------------------------------------------------------------------
# Sürüm ve etiket yardımcıları
# ---------------------------------------------------------------------------


def parse_version(text: str) -> Version | None:
    try:
        return Version(text)
    except InvalidVersion:
        return None


def version_from_tag(tag: str) -> Version | None:
    """'v2.5.3' -> 2.5.3, 'rel_2_0_25' -> 2.0.25, 'pydantic-2.0' -> 2.0"""
    stripped = re.sub(r"^[^\d]*", "", tag).replace("_", ".")
    return parse_version(stripped)


def find_tag(repo_url: str, version: str) -> str | None:
    """Depoda verilen sürüme karşılık gelen etiketi bulur."""
    result = subprocess.run(
        ["git", "ls-remote", "--tags", repo_url], check=False, text=True,
        capture_output=True, timeout=60,
    )
    target = parse_version(version)
    if result.returncode != 0 or target is None:
        return None
    for line in result.stdout.splitlines():
        tag = line.split("refs/tags/")[-1].removesuffix("^{}")
        if version_from_tag(tag) == target:
            return tag
    return None


def in_range(version: Version, old: Version, new: Version) -> bool:
    """old < version <= new. Yeni serinin ön sürümleri (2.0.0b1) de dahil: kırıcı
    değişiklikler genelde orada duyurulur."""
    return old < version <= new or (version.is_prerelease and old < version < new)


# ---------------------------------------------------------------------------
# Depodaki belgeler
# ---------------------------------------------------------------------------


def classify_path(path: str) -> str | None:
    """Dosya yolundan belge türünü çıkarır; uygun değilse None."""
    if not path.lower().endswith((".md", ".rst", ".txt")) or EXCLUDED_PARTS.search(path):
        return None
    directories = path.split("/")[:-1]
    if directories and not DOC_DIRS.match(directories[0]):
        return None
    name = path.rsplit("/", 1)[-1]
    for kind, pattern in KIND_PATTERNS:
        if pattern.search(name):
            return kind
    return None


def _versions_in_name(name: str) -> list[tuple[int, int]]:
    """'migration_20.rst' -> [(2, 0)], 'changelog_14.rst' -> [(1, 4)], 'v2-migration' -> [(2, 0)]"""
    stem = name.rsplit(".", 1)[0]
    found = []
    for token in re.findall(r"\d+(?:[._]\d+)*", stem):
        parts = re.split(r"[._]", token)
        if len(parts) == 1 and len(parts[0]) == 2:  # "20" -> 2.0
            found.append((int(parts[0][0]), int(parts[0][1])))
        elif len(parts) == 1:
            found.append((int(parts[0]), 0))
        else:
            found.append((int(parts[0]), int(parts[1])))
    return found


def select_files(paths: list[str], old: str, new: str) -> list[tuple[str, str]]:
    """Dosya listesinden ilgili belgeleri seçer: [(tür, yol), ...] öncelik sırasıyla.

    Adında sürüm geçen dosyalar (migration_20.rst) sadece eski ile yeni sürüm arasındaki
    seriye aitse alınır: 1.4 -> 2.0 yükseltmesinde migration_20 alınır, migration_14 alınmaz.
    """
    old_v, new_v = parse_version(old), parse_version(new)
    if old_v is None or new_v is None:
        return []
    old_series, new_series = (old_v.major, old_v.minor), (new_v.major, new_v.minor)
    chosen: dict[str, list[str]] = {}
    for path in paths:
        kind = classify_path(path)
        if kind is None:
            continue
        series = _versions_in_name(path.rsplit("/", 1)[-1])
        if series and not any(old_series < s <= new_series for s in series):
            continue
        chosen.setdefault(kind, []).append(path)
    result = []
    for kind in KIND_ORDER:
        for path in sorted(chosen.get(kind, []), key=lambda p: (p.count("/"), len(p)))[
            :MAX_FILES_PER_KIND
        ]:
            result.append((kind, path))
    return result


def repo_documents(repo_url: str, old: str, new: str, cache: Path) -> list[NoteDocument]:
    """Depoyu (sadece dosya listesiyle) indirir ve seçilen belgeleri okur."""
    tag = find_tag(repo_url, new)
    owner_repo = "-".join(repo_url.rstrip("/").split("/")[-2:])
    target = cache / "repos" / f"{canonicalize_name(owner_repo)}-{tag or 'HEAD'}"
    if not (target / ".complete").exists():
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "-c", "gc.auto=0", "clone", "--quiet", "--depth", "1",
               "--filter=blob:none", "--no-checkout"]
        if tag:
            cmd += ["--branch", tag]
        result = subprocess.run([*cmd, repo_url, str(target)], check=False, text=True,
                                capture_output=True, timeout=300)
        if result.returncode != 0:
            return []
        (target / ".complete").touch()

    def git(*args: str) -> str:
        out = subprocess.run(["git", "-c", "gc.auto=0", "-C", str(target), *args],
                             check=False, text=True, capture_output=True, timeout=300)
        return out.stdout if out.returncode == 0 else ""

    paths = git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
    documents = []
    for kind, path in select_files(paths, old, new):
        text = git("show", f"HEAD:{path}")
        if kind == "changelog":
            text = changelog_between(text, old, new)
        if text.strip():
            documents.append(NoteDocument(title=path, kind=kind, text=text))
    return documents


# ---------------------------------------------------------------------------
# Sürüm notu dosyasından sadece aradaki bölümleri almak
# ---------------------------------------------------------------------------


RST_UNDERLINE = re.compile(r"^([=\-~^\"'`#*+])\1{2,}\s*$")


def split_version_sections(text: str) -> list[tuple[Version | None, str]]:
    """Metni sürüm başlıklarına göre böler. Tanınan başlıklar:
        ## v2.5.3 (2023-12-22)              Markdown
        2.0.25 / ======                     reStructuredText
        :version: 2.0.25                    SQLAlchemy'nin changelog biçimi
    Sürüm içermeyen alt başlıklar bir önceki sürüm bölümüne aittir."""
    lines = text.splitlines(keepends=True)
    boundaries: list[tuple[int, Version]] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        is_heading = bool(re.match(r"^#{1,6}\s", stripped)) or stripped.startswith(":version:")
        is_rst_title = bool(stripped) and i + 1 < len(lines) and bool(RST_UNDERLINE.match(lines[i + 1]))
        if not (is_heading or is_rst_title):
            continue
        match = VERSION_IN_TEXT.search(stripped)
        version = parse_version(match.group(1)) if match else None
        if version is not None:
            boundaries.append((i, version))
    sections: list[tuple[Version | None, str]] = []
    if not boundaries:
        return [(None, text)]
    if boundaries[0][0] > 0:
        sections.append((None, "".join(lines[: boundaries[0][0]])))
    for index, (start, version) in enumerate(boundaries):
        end = boundaries[index + 1][0] if index + 1 < len(boundaries) else len(lines)
        sections.append((version, "".join(lines[start:end])))
    return sections


def changelog_between(text: str, old: str, new: str) -> str:
    """Sadece old < sürüm <= new olan bölümler, en ESKİDEN yeniye sıralı.

    Major yükseltmelerde kırıcı değişiklikler yeni serinin ilk sürümlerinde (2.0.0b1, 2.0.0)
    duyurulur; metin sınırda kesilirse önemli kısım kaybolmasın diye eskiden yeniye dizilir.
    """
    old_v, new_v = parse_version(old), parse_version(new)
    if old_v is None or new_v is None:
        return ""
    sections = [
        (version, body) for version, body in split_version_sections(text)
        if version is not None and in_range(version, old_v, new_v)
    ]
    sections.sort(key=lambda s: s[0])
    return "\n".join(body for _, body in sections)


# ---------------------------------------------------------------------------
# GitHub Releases (belge bulunamazsa)
# ---------------------------------------------------------------------------


def github_releases(repo_url: str, old: str, new: str, timeout: float = 15) -> list[NoteDocument]:
    """Aradaki sürümlerin GitHub 'Releases' notları. GITHUB_TOKEN tanımlıysa kullanılır
    (tanımsızken GitHub saatte 60 istekle sınırlar)."""
    old_v, new_v = parse_version(old), parse_version(new)
    match = GITHUB_REPO.search(repo_url)
    if old_v is None or new_v is None or match is None:
        return []
    headers = {"User-Agent": "code-update-bot", "Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    documents = []
    for page in range(1, 4):
        api = (f"https://api.github.com/repos/{match.group(1)}/{match.group(2)}"
               f"/releases?per_page=100&page={page}")
        try:
            with urllib.request.urlopen(urllib.request.Request(api, headers=headers),
                                        timeout=timeout) as response:
                releases = json.load(response)
        except OSError:
            break
        if not releases:
            break
        for release in releases:
            version = version_from_tag(release.get("tag_name", ""))
            if version is not None and in_range(version, old_v, new_v) and release.get("body"):
                documents.append(NoteDocument(
                    title=f"GitHub Release {release['tag_name']}", kind="release",
                    text=f"# {release['tag_name']}\n\n{release['body']}",
                ))
    return sorted(documents, key=lambda d: version_from_tag(d.title.split()[-1]) or Version("0"))


# ---------------------------------------------------------------------------
# Kullanıcının verdiği dosya veya adres
# ---------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "footer"):
            self._skip += 1
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "pre", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "footer") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()


def user_document(source: str, timeout: float = 30) -> NoteDocument:
    """--notes-file ile verilen yerel dosya veya http(s) adresi."""
    if source.startswith(("http://", "https://")):
        request = urllib.request.Request(source, headers={"User-Agent": "code-update-bot"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
                is_html = "html" in response.headers.get("Content-Type", "")
        except OSError as error:
            raise RuntimeError(f"Sürüm notu adresi okunamadı: {source} ({error})") from error
        return NoteDocument(source, "user", html_to_text(raw) if is_html else raw)
    path = Path(source).expanduser()
    if not path.is_file():
        raise RuntimeError(f"Sürüm notu dosyası bulunamadı: {source}")
    return NoteDocument(str(path), "user", path.read_text(encoding="utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# Hepsi bir arada
# ---------------------------------------------------------------------------


def collect_notes(package: str, old: str, new: str, cache: Path, *,
                  user_sources: list[str] | None = None, automatic: bool = True,
                  max_chars: int = DEFAULT_MAX_CHARS,
                  repository_url=pypi_repository_url) -> list[NoteDocument]:
    """Bütün kaynakları toplar, öncelik sırasına dizer ve toplam uzunluğu sınırlar."""
    documents = [user_document(s) for s in user_sources or []]
    if automatic:
        repo = repository_url(package)
        if repo:
            found = repo_documents(repo, old, new, cache)
            if not found:
                found = github_releases(repo, old, new)
            documents += found
    documents.sort(key=lambda d: KIND_ORDER.index(d.kind))
    return limit_total(documents, max_chars)


def limit_total(documents: list[NoteDocument], max_chars: int) -> list[NoteDocument]:
    """Öncelik sırasına göre metinleri sınıra kadar alır; sınırı aşan belge kesilir."""
    result, remaining = [], max_chars
    for document in documents:
        if remaining <= 0:
            break
        text = document.text[:remaining]
        remaining -= len(text)
        result.append(NoteDocument(document.title, document.kind, text))
    return result
