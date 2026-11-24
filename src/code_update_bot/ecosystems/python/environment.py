"""Projenin ortamının, kütüphanenin YENİ sürümüyle ayrı bir kopyasını kurar.

Doğrulamanın sorusu: "Düzeltilmiş kod, yeni sürümle çalışıyor mu?" Bunun için projenin
bugünkü ortamıyla aynı paketlerin, sadece güncellenen kütüphanenin farklı olduğu bir ortam
gerekiyor. Projenin kendi ortamına dokunulmaz.

Adımlar:
  1. Eski ortamın paket listesi alınır (uv pip freeze). Proje kendisi ve güncellenen
     kütüphane listeden çıkarılır.
  2. Yeni bir sanal ortam kurulur (aynı Python sürümüyle) ve liste aynen yüklenir.
  3. Kütüphane yeni sürüme yükseltilir. Yeni sürümün istediği yan bağımlılıklar
     (pydantic 2 için pydantic-core, daha yeni typing-extensions...) uv tarafından getirilir.
  4. Proje bu ortama KURULMAZ: projenin paket bilgisi (dist-info) kopyalanır ve bir .pth
     dosyası projenin izole kopyasını gösterir. Böylece:
       - projenin bağımlılık dosyasındaki "pydantic<2" gibi bir aralık kurulumu engellemez,
       - projenin derleme sistemi (poetry, setuptools...) çalıştırılmaz,
       - aynı ortam, kopya değiştikçe (Çarşamba: her denemede) yeniden kurulmadan kullanılır.

Ortam önbelleğe alınır (<önbellek>/venvs/): eski ortamın paket listesi ve hedef sürüm aynıysa
ikinci doğrulamada kurulum atlanır.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ENV_SCHEMA = 1
INSTALL_TIMEOUT = 900  # saniye
MARKER = ".code-update-bot.json"
LINK_FILE = "_code_update_bot_project.pth"
FINDER_MAPPING_RE = re.compile(r"^MAPPING\s*(?::[^=]*)?=\s*(\{.*\})\s*$", re.MULTILINE)


class EnvironmentSetupError(RuntimeError):
    """Yeni ortam kurulamadı."""


def _uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise EnvironmentSetupError("Doğrulama için 'uv' gerekli (https://docs.astral.sh/uv/).")
    return uv


def _run(cmd: list, what: str, timeout: int = INSTALL_TIMEOUT) -> str:
    try:
        result = subprocess.run([str(c) for c in cmd], capture_output=True, text=True,
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise EnvironmentSetupError(f"{what} {timeout} sn içinde bitmedi.") from e
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1500:]
        raise EnvironmentSetupError(f"{what} başarısız oldu:\n{detail}")
    return result.stdout


def site_packages(python: Path) -> Path:
    out = _run([python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
               "site-packages klasörünü bulma")
    return Path(out.strip())


def python_version(python: Path) -> str:
    return _run([python, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                "Python sürümünü okuma").strip()


def installed_version(python: Path, package: str) -> str | None:
    """Ortamda kurulu sürüm ('1.4.52'); paket kurulu değilse None."""
    code = ("import importlib.metadata as m, sys\n"
            "try: print(m.version(sys.argv[1]))\n"
            "except m.PackageNotFoundError: pass")
    out = _run([python, "-c", code, package], f"{package} sürümünü okuma", timeout=60)
    return out.strip() or None


def version_mismatch(python: Path, package: str, expected: str) -> str | None:
    """Ortamdaki sürüm beklenen (eski) sürüm değilse açıklayıcı bir mesaj."""
    installed = installed_version(python, package)
    if installed is None:
        return f"{python} ortamında {package} kurulu değil (beklenen: {expected})."
    try:
        same = Version(installed) == Version(expected)
    except InvalidVersion:
        same = installed == expected
    if same:
        return None
    return (f"{python} ortamında {package} {installed} kurulu, ama eski sürüm olarak "
            f"{expected} verildi. Eski sürümle yapılan karşılaştırma yanlış olur.")


# --------------------------------------------------------------------------------------
# 1. Eski ortam: paket listesi ve projenin nasıl kurulduğu
# --------------------------------------------------------------------------------------


def freeze(python: Path) -> list[str]:
    out = _run([_uv(), "pip", "freeze", "--python", python], "Eski ortamın paket listesi")
    return [line.strip() for line in out.splitlines() if line.strip()]


def _file_url_path(text: str) -> Path | None:
    """'-e file:///a/b', 'pkg @ file:///a/b' -> /a/b"""
    match = re.search(r"file://\S+", text)
    if not match:
        return None
    return Path(unquote(urlparse(match.group(0)).path))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _requirement_name(line: str) -> str:
    return canonicalize_name(re.split(r"[\s=<>!~;@\[]", line, maxsplit=1)[0])


def requirements_for_new_env(lines: list[str], project: Path, package: str) -> list[str]:
    """Freeze listesinden projenin kendisini ve güncellenecek kütüphaneyi çıkarır."""
    target = canonicalize_name(package)
    result = []
    for line in lines:
        if line.startswith("#"):
            continue
        local = _file_url_path(line)
        if local is not None and _inside(local, project):
            continue  # proje kendisi (genelde "-e file:///proje")
        if not line.startswith("-") and _requirement_name(line) == target:
            continue  # eski kütüphane: yerine yeni sürüm kurulacak
        result.append(line)
    return result


@dataclass
class ProjectInstall:
    """Projenin eski ortamda nasıl kurulu olduğu."""

    dist_info: Path | None = None  # projenin paket bilgisi (sürüm, giriş noktaları)
    roots: list[Path] = field(default_factory=list)  # import edilen klasörler (projenin içinde)


def find_project_install(python: Path, project: Path) -> ProjectInstall:
    """Eski ortamda projeye ait dist-info'yu ve import köklerini bulur.

    Düzenlenebilir (editable) kurulumlar iki biçimde olur:
      - .pth dosyası, içinde klasör yolu:  /proje  veya  /proje/src
      - setuptools "finder" modülü:  MAPPING = {'paket': '/proje/paket'}  -> kök: /proje
    Hiçbiri yoksa: proje/src varsa o, yoksa projenin kökü.
    """
    sp = site_packages(python)
    install = ProjectInstall()
    for dist in sorted(sp.glob("*.dist-info")):
        direct = dist / "direct_url.json"
        if not direct.exists():
            continue
        try:
            url = json.loads(direct.read_text(encoding="utf-8")).get("url", "")
        except (OSError, ValueError):
            continue
        path = _file_url_path(url)
        if path is not None and path.resolve() == project.resolve():
            install.dist_info = dist
            break

    roots: list[Path] = []
    for pth in sorted(sp.glob("*.pth")):
        for line in pth.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith(("#", "import ")) and _inside(Path(line), project):
                roots.append(Path(line))
    for finder in sorted(sp.glob("__editable___*_finder.py")):
        match = FINDER_MAPPING_RE.search(finder.read_text(encoding="utf-8", errors="replace"))
        if not match:
            continue
        try:
            mapping = json.loads(match.group(1).replace("'", '"'))
        except ValueError:
            continue
        for location in mapping.values():
            if _inside(Path(location), project):
                roots.append(Path(location).parent)
    if not roots:
        roots.append(project / "src" if (project / "src").is_dir() else project)
    install.roots = list(dict.fromkeys(r.resolve() for r in roots))
    return install


# --------------------------------------------------------------------------------------
# 2-3. Yeni ortam
# --------------------------------------------------------------------------------------


@dataclass
class NewEnvironment:
    python: Path
    path: Path
    reused: bool  # önbellekten mi geldi?
    package: str
    version: str


def _bin(venv: Path) -> Path:
    for candidate in (venv / "bin" / "python", venv / "Scripts" / "python.exe"):
        if candidate.exists():
            return candidate
    raise EnvironmentSetupError(f"Yeni ortamda python bulunamadı: {venv}")


def build_environment(old_python: Path, project: Path, package: str, version: str,
                      cache: Path, progress=None) -> NewEnvironment:
    """Eski ortamın kütüphanesi yeni sürüme yükseltilmiş kopyasını kurar (önbellekli)."""
    log = progress or (lambda message: None)
    requirements = requirements_for_new_env(freeze(old_python), project, package)
    py_version = python_version(old_python)
    identity = json.dumps({"schema": ENV_SCHEMA, "python": py_version,
                           "requirements": requirements, "package": canonicalize_name(package),
                           "version": version}, sort_keys=True)
    key = hashlib.sha256(identity.encode()).hexdigest()[:12]
    venv = cache / "venvs" / f"{canonicalize_name(package)}-{version}-{key}"
    marker = venv / MARKER

    if marker.exists():
        log(f"Yeni ortam önbellekten: {venv}")
        return NewEnvironment(_bin(venv), venv, True, package, version)

    if venv.exists():
        shutil.rmtree(venv)  # yarım kalmış önceki kurulum
    venv.parent.mkdir(parents=True, exist_ok=True)
    uv = _uv()
    log(f"Yeni ortam kuruluyor (Python {py_version}, {len(requirements)} paket): {venv}")
    _run([uv, "venv", "--quiet", "--python", old_python, venv], "Sanal ortam oluşturma")
    python = _bin(venv)
    if requirements:
        req_file = venv / "eski-ortam.txt"
        req_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        _run([uv, "pip", "install", "--quiet", "--python", python, "-r", req_file],
             "Eski ortamdaki paketlerin kurulması")
    log(f"{package} {version} kuruluyor")
    _run([uv, "pip", "install", "--quiet", "--python", python, f"{package}=={version}"],
         f"{package} {version} kurulumu")
    marker.write_text(identity, encoding="utf-8")  # en son: kurulum tamamlandı
    return NewEnvironment(python, venv, False, package, version)


# --------------------------------------------------------------------------------------
# 4. Projeyi (izole kopyasını) yeni ortama bağlamak
# --------------------------------------------------------------------------------------


def link_project(env: NewEnvironment, install: ProjectInstall, project: Path, copy: Path) -> None:
    """Yeni ortamın projeyi izole KOPYADAN import etmesini sağlar."""
    sp = site_packages(env.python)
    if install.dist_info is not None:
        target = sp / install.dist_info.name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(install.dist_info, target)
    roots = [copy / root.relative_to(project.resolve()) for root in install.roots]
    (sp / LINK_FILE).write_text("".join(f"{root}\n" for root in roots), encoding="utf-8")
