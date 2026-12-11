"""Node.js projelerinde güncel olmayan bağımlılıkları bulur.

Python'daki detector.py'nin karşılığı. Üç adım:
    1. OKU          package.json: dependencies, devDependencies, peerDependencies,
                    optionalDependencies. Kurulu sürüm sırayla node_modules/<paket>/package.json,
                    package-lock.json, pnpm-lock.yaml ve yarn.lock'tan okunur (kilit dosyası
                    üst klasörlerde de aranır: monorepo/çalışma alanı).
    2. SOR          npm registry'den kararlı sürümler ve "latest" etiketi
                    (https://registry.npmjs.org/<paket>, kısaltılmış meta veri)
    3. KARŞILAŞTIR  npm aralığı (^4.18.2, ~4.18.2, 4.x, >=4 <6, ...) ile son sürüm:
                    PINNED (tam sürüm), BLOCKED (aralık son sürümü dışlıyor),
                    UNBOUNDED (aralık son sürüme izin veriyor, kurulu sürüm eski major'da)

npm aralık sözdizimi PEP 440'tan farklı; node-semver kütüphanesinin Python uyarlaması
(nodesemver) kullanılıyor: npm'in kendi kurallarıyla aynı sonuçları verir.

Sürüm yerine başka bir kaynak gösteren bağımlılıklar (git+..., github:, file:, link:,
workspace:, http(s) arşivleri) atlanır: bunların "son sürümü" registry'de değil.
"npm:gercek-paket@^1.0" takma adları gerçek paket adıyla değerlendirilir.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import nodesemver

from ...interfaces import DependencyDetector
from ...models import DependencyUpdate, OutdatedDependency, UpgradeStatus

REGISTRY_URL = "https://registry.npmjs.org/{name}"
SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
NON_REGISTRY = re.compile(r"^(git\+|git:|github:|gitlab:|bitbucket:|file:|link:|workspace:|"
                          r"portal:|patch:|https?:|[\w.-]+/[\w.-]+(#.*)?$)")
EXACT = re.compile(r"^=?v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$")
LOCK_NAMES = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock")


# ---------------------------------------------------------------------------
# 1. OKU
# ---------------------------------------------------------------------------


@dataclass
class NodeDependency:
    """package.json'da yazan tek bir bağımlılık."""

    name: str  # registry'deki ad ("express", "@types/express")
    declared: str  # dosyada yazan aralık: "^4.18.2"
    section: str  # "dependencies", "devDependencies", ...
    alias: str = ""  # "npm:gercek@^1" takma adında package.json'daki anahtar
    installed: str | None = None  # kurulu sürüm (node_modules ya da kilit dosyası)
    installed_from: str = ""  # "node_modules", "package-lock.json", ...

    @property
    def source(self) -> str:
        where = f"package.json ({self.section})"
        if self.alias:
            where += f", takma ad: {self.alias}"
        return where


def read_package_json(project: Path) -> dict:
    path = project / "package.json"
    if not path.is_file():
        raise FileNotFoundError(f"package.json bulunamadı: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def read_declared(project: Path) -> list[NodeDependency]:
    """package.json'daki registry bağımlılıkları. Aynı paket birden fazla bölümdeyse
    (ör. hem dependencies hem peerDependencies) ilki alınır."""
    data = read_package_json(project)
    deps: dict[str, NodeDependency] = {}
    for section in SECTIONS:
        for key, spec in (data.get(section) or {}).items():
            if not isinstance(spec, str):
                continue
            spec = spec.strip()
            name, alias = key, ""
            if spec.startswith("npm:"):
                # "npm:gercek-paket@^1.0" (kapsamlı ad "@kapsam/ad@^1" olabilir)
                target = spec[4:]
                at = target.rfind("@")
                if at <= 0:
                    name, spec = target, "*"
                else:
                    name, spec = target[:at], target[at + 1:]
                alias = key
            elif NON_REGISTRY.match(spec):
                continue
            if name not in deps:
                deps[name] = NodeDependency(name, spec or "*", section, alias)
    names = [d.alias or d.name for d in deps.values()]
    installed = installed_versions(project, names)
    locked = installed_versions(project, names, use_node_modules=False)
    for dep in deps.values():
        key = dep.alias or dep.name
        found = installed.get(key)
        if found and found[1] == "node_modules" and key in locked \
                and not _satisfies(found[0], dep.declared) \
                and _satisfies(locked[key][0], dep.declared):
            # node_modules package.json'la çelişiyor (ör. --no-save ile başka sürüm
            # kurulmuş): commit'lenmiş durumu kilit dosyası gösteriyor
            found = locked[key]
        if found:
            dep.installed, dep.installed_from = found
    return list(deps.values())


def _satisfies(version: str, declared: str) -> bool:
    try:
        return bool(nodesemver.satisfies(version, declared, False))
    except (ValueError, TypeError):
        return False


def installed_versions(project: Path, names: list[str],
                       use_node_modules: bool = True) -> dict[str, tuple[str, str]]:
    """Paket adı -> (kurulu sürüm, nereden okundu). node_modules önce (gerçekte kurulu olan),
    sonra kilit dosyaları (projenin klasöründen başlayıp üst klasörlere doğru)."""
    found: dict[str, tuple[str, str]] = {}
    for name in names if use_node_modules else []:
        manifest = project / "node_modules" / name / "package.json"
        try:
            version = json.loads(manifest.read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError):
            continue
        if isinstance(version, str):
            found[name] = (version, "node_modules")
    missing = [n for n in names if n not in found]
    if not missing:
        return found
    lock, root = find_lock(project)
    if lock is None:
        return found
    relative = project.resolve().relative_to(root.resolve()).as_posix()
    text = lock.read_text(encoding="utf-8", errors="replace")
    if lock.name in ("package-lock.json", "npm-shrinkwrap.json"):
        versions = npm_lock_versions(text, relative)
    elif lock.name == "pnpm-lock.yaml":
        versions = pnpm_lock_versions(text, "." if relative == "." else relative)
    else:
        versions = yarn_lock_versions(text, read_package_json(project))
    for name in missing:
        if name in versions:
            found[name] = (versions[name], lock.name)
    return found


def find_lock(project: Path) -> tuple[Path | None, Path]:
    """Kilit dosyası ve bulunduğu klasör (çalışma alanı kökü). En fazla 5 üst klasör; git
    deposunun kökünde durur."""
    folder = project.resolve()
    for _ in range(6):
        for name in LOCK_NAMES:
            if (folder / name).is_file():
                return folder / name, folder
        if (folder / ".git").exists() or folder.parent == folder:
            break
        folder = folder.parent
    return None, project


def npm_lock_versions(text: str, relative: str) -> dict[str, str]:
    """package-lock.json (lockfileVersion 1, 2, 3). Çalışma alanında paket kendi klasöründe
    ayrı bir sürüm alabilir: önce <klasör>/node_modules/<ad>, sonra kökteki node_modules/<ad>."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    versions: dict[str, str] = {}
    packages = data.get("packages")
    if isinstance(packages, dict):
        prefix = "" if relative == "." else relative + "/"
        for key, info in packages.items():
            if not isinstance(info, dict) or "version" not in info:
                continue
            for base in (prefix + "node_modules/", "node_modules/"):
                if key.startswith(base) and "/node_modules/" not in key[len(base):]:
                    name = key[len(base):]
                    if base == prefix + "node_modules/" or name not in versions:
                        versions[name] = info["version"]
    for name, info in (data.get("dependencies") or {}).items():  # lockfileVersion 1
        if isinstance(info, dict) and "version" in info:
            versions.setdefault(name, info["version"])
    return versions


def pnpm_lock_versions(text: str, importer: str) -> dict[str, str]:
    """pnpm-lock.yaml'dan bir çalışma alanı üyesinin (importer) bağımlılık sürümleri.

    lockfileVersion 5.x ("ad: 1.2.3") ve 6/9 ("ad:" + "specifier: ..." + "version: 1.2.3")
    biçimleri. YAML kütüphanesi gerekmesin diye satır tabanlı. Çalışma alanında bölümler
    "importers: <klasör>:" altında (girinti 4), tek paketli projede kökte (girinti 0)."""
    lines = text.splitlines()
    if "importers:" in lines:
        block, inside = [], False
        for line in lines[lines.index("importers:") + 1:]:
            if line and not line.startswith(" "):
                break
            if re.match(r"^  \S", line):
                inside = line.strip().rstrip(":").strip("'\"") == importer
                continue
            if inside:
                block.append(line[4:])
        lines = block
    versions: dict[str, str] = {}
    section, name = None, None
    for line in lines:
        if line and not line.startswith(" "):
            section = line.rstrip(":").strip() if line.rstrip(":").strip() in SECTIONS \
                else None
            name = None
            continue
        if section is None:
            continue
        if match := re.match(r"^  (?P<name>'[^']+'|[^:\s]+):(?:\s+(?P<version>\S+))?\s*$",
                             line):
            name = match.group("name").strip("'")
            if match.group("version"):
                versions[name] = _pnpm_clean(match.group("version"))
                name = None
        elif name and (match := re.match(r"^    version:\s+(?P<version>\S+)", line)):
            versions[name] = _pnpm_clean(match.group("version"))
            name = None
    return versions


def _pnpm_clean(version: str) -> str:
    """'1.0.7(react@18.2.0)' / '1.0.7_react@18.2.0' -> '1.0.7'; 'link:../x' olduğu gibi."""
    version = version.strip("'\"")
    return re.split(r"[(_]", version, maxsplit=1)[0]


YARN_HEADER = re.compile(r'^(?P<keys>"?[^\s].*):\s*$')
YARN_VERSION = re.compile(r'^\s+version:?\s+"?(?P<version>[^"\s]+)"?')


def yarn_lock_versions(text: str, package_json: dict) -> dict[str, str]:
    """yarn.lock (v1 ve berry). Başlık satırı '"express@^4.18.2", "express@^4.17.0":'
    biçiminde; package.json'daki aralıkla eşleşen girdi seçilir."""
    wanted = {}
    for section in SECTIONS:
        for name, spec in (package_json.get(section) or {}).items():
            if isinstance(spec, str):
                wanted.setdefault(name, spec)
    versions: dict[str, str] = {}
    keys: list[str] = []
    for line in text.splitlines():
        if (match := YARN_HEADER.match(line)) and not line.startswith(" "):
            keys = [k.strip().strip('"') for k in match.group("keys").split(",")]
        elif keys and (match := YARN_VERSION.match(line)):
            for key in keys:
                at = key.rfind("@")
                if at <= 0:
                    continue
                name, spec = key[:at], key[at + 1:].removeprefix("npm:")
                if name in wanted and spec == wanted[name].removeprefix("npm:"):
                    versions[name] = match.group("version")
            keys = []
    return versions


# ---------------------------------------------------------------------------
# 2. SOR
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegistryInfo:
    versions: tuple[str, ...]  # kararlı sürümler, küçükten büyüğe
    latest: str | None  # dist-tags.latest (kararlıysa)


@cache
def fetch_registry(name: str) -> RegistryInfo:
    """npm registry'den paketin kararlı sürümleri ve latest etiketi. Kısaltılmış meta veri
    (install-v1) istenir: README'ler gelmez, cevap çok daha küçük."""
    url = REGISTRY_URL.format(name=urllib.parse.quote(name, safe="@"))
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.npm.install-v1+json; q=1.0, application/json; q=0.8",
        "User-Agent": "code-update-bot",
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.load(response)
    return parse_registry(data)


def parse_registry(data: dict) -> RegistryInfo:
    stable = []
    for raw in (data.get("versions") or {}):
        parsed = _parse(raw)
        if parsed is not None and not parsed.prerelease:  # 5.0.0-beta.1 gibi ön sürümler hariç
            stable.append(parsed.version)
    stable.sort(key=nodesemver.cmp_to_key(lambda a, b: nodesemver.compare(a, b, False)))
    latest = (data.get("dist-tags") or {}).get("latest")
    if latest not in stable:
        latest = stable[-1] if stable else None
    return RegistryInfo(tuple(stable), latest)


# ---------------------------------------------------------------------------
# 3. KARŞILAŞTIR
# ---------------------------------------------------------------------------


def _parse(version: str):
    """Geçerli semver ise nodesemver.SemVer, değilse None."""
    try:
        return nodesemver.make_semver(version, False)
    except (ValueError, TypeError):
        return None


def _valid(version: str | None) -> bool:
    return bool(version) and _parse(version) is not None


def _major(version: str) -> tuple[int, int]:
    parsed = _parse(version)
    return (parsed.major, parsed.minor) if parsed else (0, 0)


def _older(a: str, b: str) -> bool:
    return nodesemver.lt(a, b, False)


def exact_version(declared: str) -> str | None:
    """'4.18.2' / '=4.18.2' / 'v4.18.2' -> '4.18.2'; aralıksa None."""
    match = EXACT.match(declared.strip())
    return match.group(1) if match else None


def lower_bound(declared: str) -> str | None:
    """Aralığın izin verdiği en küçük sürüm ('^4.18.2' -> 4.18.2, '>=4' -> 4.0.0). Her sürüme
    izin veren aralıkta ('*', '') None."""
    normalized = nodesemver.valid_range(declared, False) or ""
    match = re.search(r">=?\s*v?(\d+(?:\.\d+){0,2})", normalized)
    if not match:
        return None
    return ".".join((match.group(1).split(".") + ["0", "0"])[:3])


def classify(dep: NodeDependency, info: RegistryInfo) -> OutdatedDependency | None:
    """Bağımlılığın durumu; güncelse ya da karar verilemiyorsa None."""
    latest = info.latest
    if latest is None:
        return None
    declared = dep.declared
    pinned = exact_version(declared)
    if pinned is not None:
        if not _older(pinned, latest):
            return None
        return _result(dep, pinned, latest, UpgradeStatus.PINNED)

    if nodesemver.valid_range(declared, False) is None:
        # "latest", "next" gibi dist-tag'ler ya da tanınmayan yazımlar: kurulu sürüme bak
        if dep.installed and _major(dep.installed)[0] < _major(latest)[0]:
            return _result(dep, dep.installed, latest, UpgradeStatus.UNBOUNDED)
        return None

    allowed = [v for v in info.versions if nodesemver.satisfies(v, declared, False)]
    if not allowed:
        return None  # aralığa uyan yayınlanmış kararlı sürüm yok
    if not nodesemver.satisfies(latest, declared, False):
        current = dep.installed if _valid(dep.installed) else allowed[-1]
        if not _older(current, latest):
            return None  # kurulu sürüm zaten en yenisi (aralık yazımı geride kalmış olsa da)
        return _result(dep, current, latest, UpgradeStatus.BLOCKED)

    # Aralık son sürüme izin veriyor (">=4", "*", "4 || 5"): kurulu (ya da alt sınır)
    # eski bir major'daysa, yeniden kurulumda sessizce yeni major gelebilir
    current = dep.installed if _valid(dep.installed) else lower_bound(declared)
    if current is None:
        return None
    candidate = _result(dep, current, latest, UpgradeStatus.UNBOUNDED)
    return candidate if candidate.is_major else None


def _result(dep: NodeDependency, current: str, latest: str,
            status: UpgradeStatus) -> OutdatedDependency:
    source = dep.source
    where = "node_modules klasöründen" if dep.installed_from == "node_modules" \
        else f"{dep.installed_from} dosyasından"
    if dep.installed and dep.installed != current:
        source += f"; kurulu {dep.installed} ({where})"
    elif dep.installed:
        source += f"; kurulu sürüm {where}"
    return OutdatedDependency(package=dep.name, current=current, latest=latest,
                              ecosystem="node", declared=dep.declared, source=source,
                              status=status)


# ---------------------------------------------------------------------------
# Bağımlılık satırının güncellenmesi (fix / codemod)
# ---------------------------------------------------------------------------


def new_spec(declared: str, version: str) -> str | None:
    """Yeni sürüm için aralık; yazım tarzı korunur. Değişiklik gerekmiyorsa None.

    ^4.18.2 -> ^5.2.1, ~4.18.2 -> ~5.2.1, 4.18.2 -> 5.2.1, 4.x -> 5.x,
    ">=4 <5" -> ^5.2.1 (üst sınır yeni sürümü dışlıyordu), >=4 / * -> değişmez."""
    stripped = declared.strip()
    if nodesemver.valid_range(stripped, False) and nodesemver.satisfies(version, stripped,
                                                                        False):
        return None
    if match := re.fullmatch(r"([~^]?=?v?)\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", stripped):
        return f"{match.group(1)}{version}"
    if re.fullmatch(r"\d+(\.x|\.\*)?(\.x|\.\*)?", stripped):
        major = version.split(".")[0]
        tail = stripped[len(stripped.split(".")[0]):]
        return major + tail
    return f"^{version}"


STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')


def _json_strings(text: str):
    """package.json'daki dizeler: (başlangıç, bitiş, değer, yol). Yol, dizenin bulunduğu
    nesnelerin anahtarları; anahtar dizelerinin yolu None. Biçime (tek satır, girinti, satır
    sonları) bağlı değildir: eskiden satır satır okunuyordu ve tek satırlık package.json'da
    (JSON.stringify çıktısı) sürüm güncellenmiyordu."""
    path: list[str | None] = []  # her açık kabın o anki anahtarı (dizi: None)
    index = 0
    while index < len(text):
        char = text[index]
        if char == '"':
            match = STRING_RE.match(text, index)
            if match is None:
                return
            value = json.loads(match.group(0))
            after = text[match.end():].lstrip()
            if after.startswith(":") and path and path[-1] != "[":
                path[-1] = value  # nesne anahtarı
                yield match.start(), match.end(), value, None
            else:
                yield match.start(), match.end(), value, [p for p in path]
            index = match.end()
            continue
        if char == "{":
            path.append("")
        elif char == "[":
            path.append("[")
        elif char in "}]" and path:
            path.pop()
        index += 1


def update_package_json(text: str, package: str, version: str,
                        sections: tuple[str, ...] = SECTIONS) -> tuple[str, list[str]]:
    """package.json metninde paketin aralığını değiştirir; biçim (girinti, sıra, satır
    sonları) korunur. (yeni metin, "satır: eski -> yeni" listesi)"""
    edits: list[tuple[int, int, str]] = []
    changes: list[str] = []
    for start, end, old, path in _json_strings(text):
        if path is None or len(path) != 2 or path[0] not in sections:
            continue
        alias = old.startswith(f"npm:{package}@")
        if path[1] != package and not alias:
            continue
        prefix = "npm:" + package + "@" if alias else ""
        spec = old[len(prefix):] if prefix else old
        replacement = new_spec(spec, version)
        if replacement is None:
            continue
        edits.append((start, end, json.dumps(prefix + replacement)))
        changes.append(f"package.json:{text.count(chr(10), 0, start) + 1}: {old} -> "
                       f"{prefix}{replacement} ({path[0]})")
    for start, end, value in reversed(edits):
        text = text[:start] + value + text[end:]
    return text, changes


def update_declarations(project: Path, package: str, version: str,
                        fetch: Callable[[str], RegistryInfo] | None = None) -> DependencyUpdate:
    """Paketin aralığı + projede tanımlıysa @types paketinin aralığı (fetch verilirse
    registry'den yeni sürüme denk gelen @types sürümü seçilir; yoksa elle notu)."""
    update = DependencyUpdate(package, version)
    path = project / "package.json"
    if not path.is_file():
        update.manual.append("package.json bulunamadı")
        return update
    text = path.read_text(encoding="utf-8")
    new_text, changes = update_package_json(text, package, version)
    if changes:
        update.files["package.json"] = new_text
        update.changes = changes
    lock, root = find_lock(project)
    if lock is not None:
        command = {"pnpm-lock.yaml": "pnpm install", "yarn.lock": "yarn install"}.get(
            lock.name, "npm install")
        where = "" if root.resolve() == project.resolve() else \
            f" (çalışma alanı kökünde: {os.path.relpath(root, project)})"
        update.manual.append(f"{lock.name} güncellenmeli: `{command}`{where}")
    types = f"@types/{package.lstrip('@').replace('/', '__')}"
    data = json.loads(new_text)
    if any(types in (data.get(s) or {}) for s in SECTIONS):
        from .api_diff import pick_types_version  # api_diff bu modülü içe aktarır

        chosen = None
        if fetch is not None:
            try:
                chosen = pick_types_version(fetch(types).versions, version)
            except OSError:
                chosen = None
        typed_text, typed = update_package_json(new_text, types, chosen) if chosen \
            else (new_text, [])
        if typed:
            update.files["package.json"] = typed_text
            update.changes = changes + typed
        elif chosen is None:
            update.manual.append(f"{types} de yeni major sürüme göre yükseltilmeli "
                                 f"(tipler ayrı pakette)")
    return update


class NodeDetector(DependencyDetector):
    def __init__(self, fetch: Callable[[str], RegistryInfo] = fetch_registry):
        self._fetch = fetch

    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        outdated = []
        for dep in read_declared(project):
            try:
                info = self._fetch(dep.name)
            except OSError:
                continue  # registry'ye ulaşılamadı ya da paket yok (özel registry)
            result = classify(dep, info)
            if result is not None:
                outdated.append(result)
        return sorted(outdated, key=lambda d: (not d.is_major, d.package))

    def update_declarations(self, project: Path, package: str,
                            version: str) -> DependencyUpdate:
        return update_declarations(project, package, version, self._fetch)

    def latest_version(self, package: str) -> str:
        try:
            info = self._fetch(package)
        except OSError as e:
            raise RuntimeError(f"{package} sürümleri npm registry'den alınamadı ({e}); --to "
                               "ile hedef sürümü verin.") from e
        if info.latest is None:
            raise RuntimeError(f"{package} için kararlı sürüm bulunamadı; --to ile verin.")
        return info.latest

    def installed_version(self, python: Path | None, project: Path, package: str) -> str | None:
        found = installed_versions(project, [package]).get(package)
        return found[0] if found else None
