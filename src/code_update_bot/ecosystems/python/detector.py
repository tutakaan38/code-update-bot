"""Python projelerinde güncel olmayan bağımlılıkları bulur.

Üç adım:
    1. OKU        Bağımlılık dosyalarını okur (internet yok):
                  requirements.txt, pyproject.toml (PEP 621 ve Poetry), setup.py (AST ile)
    2. SOR        Her paket için PyPI'dan kararlı ve geri çekilmemiş sürümleri alır
    3. KARŞILAŞTIR Dosyadaki aralık ile son sürümü karşılaştırır:
                  PINNED (==), BLOCKED (aralık yeni sürümü dışlıyor),
                  UNBOUNDED (üst sınır yok, yeni major sessizce kurulabilir)

Henüz yok: kilit dosyaları (uv.lock, poetry.lock). Şimdilik "şu anki sürüm",
aralığa uyan en yüksek sürümden hesaplanır.
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from ...interfaces import DependencyDetector
from ...models import DependencyUpdate, OutdatedDependency, UpgradeStatus
from .dependencies import update_declarations

PYPI_URL = "https://pypi.org/pypi/{name}/json"


# ---------------------------------------------------------------------------
# 1. OKU
# ---------------------------------------------------------------------------


@dataclass
class DeclaredDependency:
    """Bir bağımlılık dosyasında yazan tek bir bağımlılık."""

    name: str  # normalleştirilmiş ad: "sqlalchemy", "ruamel-yaml"
    declared: str  # dosyada yazan haliyle aralık: ">=1.8,<2" veya "^1.6.1"
    source: str  # "pyproject.toml", "setup.py", ...
    # Aralığın standart (PEP 440) karşılığı. Birden fazla eleman "VEYA" demektir
    # (Poetry'deki "^1.4 || ^2.0" gibi). Boş SpecifierSet = her sürüm uyar.
    alternatives: list[SpecifierSet] = field(default_factory=lambda: [SpecifierSet()])

    def allows(self, version: Version) -> bool:
        return any(spec.contains(version, prereleases=False) for spec in self.alternatives)


def read_declared(project: Path) -> list[DeclaredDependency]:
    """Projedeki bütün bağımlılık dosyalarını okur. Aynı paket birden fazla dosyada
    geçiyorsa birleştirilir (aralıkların hepsi birden geçerli olur)."""
    found: list[DeclaredDependency] = []
    pyproject = project / "pyproject.toml"
    if pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        found += _from_pep621(data)
        found += _from_poetry(data)
    if (project / "setup.py").is_file():
        found += _from_setup_py(project / "setup.py")
    if (project / "requirements.txt").is_file():
        found += _from_requirements_txt(project / "requirements.txt", project)
    return _merge(found)


def _from_requirement_string(text: str, source: str) -> DeclaredDependency | None:
    """'pydantic[email]>=1.8,<2; python_version >= "3.8"' gibi bir satırı ayrıştırır."""
    try:
        req = Requirement(text)
    except InvalidRequirement:
        return None
    if req.url:  # "paket @ git+https://..." -> sürüm bilgisi yok
        return None
    if req.marker is not None and not req.marker.evaluate(default_environment()):
        return None  # ör. "typing; python_version < '3.5'" bu ortamda geçerli değil
    # Aralığı dosyada yazdığı haliyle sakla ("SQLAlchemy >= 1.0" -> ">= 1.0").
    # str(req.specifier) kendi sırasına dizer ("<2,>=1.8"), kullanıcıya bu gösterilmez.
    written = re.sub(r"^[A-Za-z0-9._-]+\s*(\[[^\]]*\])?\s*", "", text.split(";")[0]).strip()
    return DeclaredDependency(
        name=canonicalize_name(req.name),
        declared=written.strip("()") or str(req.specifier),
        source=source,
        alternatives=[req.specifier],
    )


def _from_pep621(data: dict) -> list[DeclaredDependency]:
    """pyproject.toml -> [project] dependencies = ["pydantic>=1.8,<2", ...]"""
    deps = data.get("project", {}).get("dependencies", [])
    parsed = (_from_requirement_string(d, "pyproject.toml") for d in deps)
    return [d for d in parsed if d is not None]


def _from_poetry(data: dict) -> list[DeclaredDependency]:
    """pyproject.toml -> [tool.poetry.dependencies] pydantic = "^1.6.1" """
    deps = data.get("tool", {}).get("poetry", {}).get("dependencies", {})
    result = []
    for name, value in deps.items():
        if name.lower() == "python":
            continue
        # Değer: "^1.6.1" | {version = "^0.4.3", markers = "..."} | [{...}, {...}]
        entries = value if isinstance(value, list) else [value]
        constraints = []
        for entry in entries:
            if isinstance(entry, str):
                constraints.append(entry)
            elif isinstance(entry, dict) and "version" in entry:
                marker = entry.get("markers")
                if marker and not _marker_ok(marker):
                    continue
                constraints.append(entry["version"])
            # git/path bağımlılıkları (sürüm yok) atlanır
        if not constraints:
            continue
        alternatives = []
        for constraint in constraints:
            alternatives += poetry_to_specifiers(constraint)
        result.append(DeclaredDependency(
            name=canonicalize_name(name),
            declared=" || ".join(constraints),
            source="pyproject.toml",
            alternatives=alternatives,
        ))
    return result


def _marker_ok(marker: str) -> bool:
    try:
        return Requirement(f"x; {marker}").marker.evaluate(default_environment())
    except InvalidRequirement:
        return True


def poetry_to_specifiers(constraint: str) -> list[SpecifierSet]:
    """Poetry yazımını standart aralıklara çevirir.

    "^1.6.1"            -> [">=1.6.1,<2.0.0"]
    "^0.2.3"            -> [">=0.2.3,<0.3.0"]   (0.x'te minor artış kırıcıdır)
    "~1.2.3"            -> [">=1.2.3,<1.3.0"]
    "^1.4 || ^2.0.0"    -> [">=1.4,<2", ">=2.0.0,<3.0.0"]   (VEYA)
    ">0.6, <0.10"       -> [">0.6,<0.10"]     (zaten standart)
    "1.2.3"             -> ["==1.2.3"]         (Poetry'de yalın sürüm = tam eşleşme)
    "*"                 -> [""]                (her sürüm)
    """
    result = []
    for alternative in re.split(r"\s*\|\|\s*|\s*\|\s*", constraint.strip()):
        parts = [p.strip() for p in alternative.split(",") if p.strip()]
        converted = []
        for part in parts:
            converted += _poetry_part(part)
        try:
            result.append(SpecifierSet(",".join(converted)))
        except InvalidSpecifier:
            continue
    return result or [SpecifierSet()]


def _poetry_part(part: str) -> list[str]:
    if part in ("*", ""):
        return []
    if part.startswith("^"):
        return _caret(part[1:])
    if part.startswith("~") and not part.startswith("~="):
        return _tilde(part[1:])
    if re.match(r"^\d", part):  # yalın sürüm
        return [f"=={part}"]
    return [part.replace(" ", "")]  # >=, <, !=, ~=, == zaten standart


def _numbers(version: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", version)[:3]]


def _caret(version: str) -> list[str]:
    nums = _numbers(version)
    # Soldan ilk sıfır olmayan basamak artırılır: ^1.2.3 -> <2, ^0.2.3 -> <0.3, ^0.0.3 -> <0.0.4
    idx = next((i for i, n in enumerate(nums) if n != 0), len(nums) - 1)
    upper = nums[: idx + 1]
    upper[idx] += 1
    upper += [0] * (len(nums) - len(upper))
    return [f">={version}", f"<{'.'.join(map(str, upper))}"]


def _tilde(version: str) -> list[str]:
    nums = _numbers(version)
    # ~1.2.3 -> <1.3.0, ~1.2 -> <1.3, ~1 -> <2
    idx = 1 if len(nums) >= 2 else 0
    upper = nums[: idx + 1]
    upper[idx] += 1
    upper += [0] * (len(nums) - len(upper))
    return [f">={version}", f"<{'.'.join(map(str, upper))}"]


def _from_setup_py(path: Path) -> list[DeclaredDependency]:
    """setup.py dosyasını ÇALIŞTIRMADAN, AST ile okur: setup(install_requires=[...])"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []

    # install_requires=REQS gibi bir değişkene atıf varsa çözebilmek için
    # modül seviyesindeki basit atamaları topla: REQS = ["a", "b"]
    assignments: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                assignments[target.id] = node.value

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _call_name(node.func) == "setup"):
            continue
        for keyword in node.keywords:
            if keyword.arg != "install_requires":
                continue
            value = keyword.value
            if isinstance(value, ast.Name):
                value = assignments.get(value.id, value)
            strings = _string_list(value)
            parsed = (_from_requirement_string(s, "setup.py") for s in strings)
            return [d for d in parsed if d is not None]
    return []


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):  # setuptools.setup(...)
        return func.attr
    return ""


def _string_list(node: ast.expr) -> list[str]:
    if isinstance(node, (ast.List, ast.Tuple)):
        return [
            elt.value for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        ]
    return []


def _from_requirements_txt(
    path: Path, project: Path, seen: set[Path] | None = None
) -> list[DeclaredDependency]:
    """requirements.txt'yi satır satır okur. '-r diger.txt' satırlarını takip eder."""
    seen = seen if seen is not None else set()
    if path in seen or not path.is_file():
        return []
    seen.add(path)

    source = str(path.relative_to(project)) if path.is_relative_to(project) else path.name
    text = path.read_text(encoding="utf-8").replace("\\\n", " ")  # satır devamı
    result = []
    for raw_line in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw_line).strip()  # yorumlar
        if not line:
            continue
        include = re.match(r"^(-r|--requirement)\s*=?\s*(\S+)", line)
        if include:
            result += _from_requirements_txt(path.parent / include.group(2), project, seen)
            continue
        if line.startswith(("-", ".", "/")) or "://" in line:
            continue  # -e ., -c, --index-url, adresler ve yerel yollar: sürüm bilgisi yok
        dep = _from_requirement_string(line, source)
        if dep is not None:
            result.append(dep)
    return result


def _merge(deps: list[DeclaredDependency]) -> list[DeclaredDependency]:
    """Aynı paket birden fazla dosyada geçiyorsa tek kayıtta birleştirir."""
    merged: dict[str, DeclaredDependency] = {}
    for dep in deps:
        if dep.name not in merged:
            merged[dep.name] = dep
            continue
        old = merged[dep.name]
        # İki dosyadaki aralıkların ikisi birden geçerli: kesişim (VE)
        alternatives = [
            a & b for a in old.alternatives for b in dep.alternatives
        ]
        declared = " ; ".join(d for d in dict.fromkeys([old.declared, dep.declared]) if d)
        sources = ", ".join(dict.fromkeys(old.source.split(", ") + [dep.source]))
        merged[dep.name] = DeclaredDependency(dep.name, declared, sources, alternatives)
    return list(merged.values())


# ---------------------------------------------------------------------------
# 2. SOR
# ---------------------------------------------------------------------------


@cache
def fetch_versions(name: str) -> tuple[Version, ...]:
    """PyPI'dan paketin kararlı ve geri çekilmemiş sürümlerini, küçükten büyüğe döner."""
    url = PYPI_URL.format(name=name)
    request = urllib.request.Request(url, headers={"User-Agent": "code-update-bot"})
    with urllib.request.urlopen(request, timeout=15) as response:
        data = json.load(response)
    return parse_pypi_releases(data)


def parse_pypi_releases(data: dict) -> tuple[Version, ...]:
    versions = []
    for raw, files in data.get("releases", {}).items():
        if not files or all(f.get("yanked", False) for f in files):
            continue  # dosyası olmayan veya geri çekilmiş sürüm
        try:
            version = Version(raw)
        except InvalidVersion:
            continue
        if version.is_prerelease or version.is_devrelease:
            continue  # 2.0b1, 2.0rc1, 2.0.dev3
        versions.append(version)
    return tuple(sorted(versions))


# ---------------------------------------------------------------------------
# 3. KARŞILAŞTIR
# ---------------------------------------------------------------------------


def classify(dep: DeclaredDependency, versions: tuple[Version, ...]) -> OutdatedDependency | None:
    """Bir bağımlılığın durumunu belirler. Güncelse veya karar verilemiyorsa None döner."""
    if not versions:
        return None
    latest = versions[-1]

    pinned = _pinned_version(dep)
    if pinned is not None:
        if pinned >= latest:
            return None
        return _result(dep, pinned, latest, UpgradeStatus.PINNED)

    allowed = [v for v in versions if dep.allows(v)]
    if not allowed:
        return None  # aralığa uyan yayınlanmış sürüm yok; karar verilemez

    if not dep.allows(latest):
        # Aralık son sürümü dışlıyor: yükseltmek için dosyadaki aralık değişmeli
        return _result(dep, max(allowed), latest, UpgradeStatus.BLOCKED)

    # Aralık son sürüme izin veriyor. Son sürümü kabul eden kısımda üst sınır yoksa
    # ve alt sınır daha eski bir major'daysa, proje farklı kurulumlarda farklı major
    # sürümler alabilir: korumasız. ("^1.4 || ^2.0" gibi bilinçli üst sınırlar hariç.)
    open_ended = [
        a for a in dep.alternatives
        if a.contains(latest, prereleases=False) and not _has_upper_bound(a)
    ]
    lower = _lower_bound(open_ended)
    if lower is None:
        return None  # hiç sürüm yazılmamış ("six"): şimdilik raporlanmaz
    candidate = OutdatedDependency(
        dep.name, str(lower), str(latest), "python",
        dep.declared, dep.source, UpgradeStatus.UNBOUNDED,
    )
    return candidate if candidate.is_major else None


def _result(dep, current, latest, status) -> OutdatedDependency:
    return OutdatedDependency(
        package=dep.name, current=str(current), latest=str(latest), ecosystem="python",
        declared=dep.declared, source=dep.source, status=status,
    )


def _pinned_version(dep: DeclaredDependency) -> Version | None:
    """Tek alternatif ve tek '==X' ifadesi varsa X'i döner (joker '==1.*' hariç)."""
    if len(dep.alternatives) != 1:
        return None
    specs = list(dep.alternatives[0])
    if len(specs) == 1 and specs[0].operator in ("==", "===") and "*" not in specs[0].version:
        try:
            return Version(specs[0].version)
        except InvalidVersion:
            return None
    return None


def _has_upper_bound(alternative: SpecifierSet) -> bool:
    return any(spec.operator in ("<", "<=", "~=", "==", "===") for spec in alternative)


def _lower_bound(alternatives: list[SpecifierSet]) -> Version | None:
    """Aralığın alt sınırı: '>=0.8.0' -> 0.8.0. Birden fazla alternatifte en küçüğü."""
    bounds = []
    for alternative in alternatives:
        own = []
        for spec in alternative:
            if spec.operator in (">=", ">", "~=", "=="):
                try:
                    own.append(Version(spec.version.rstrip(".*")))
                except InvalidVersion:
                    pass
        if own:
            bounds.append(max(own))
    return min(bounds) if bounds else None


class PythonDetector(DependencyDetector):
    def __init__(self, fetch: Callable[[str], tuple[Version, ...]] = fetch_versions):
        # Testlerde gerçek PyPI yerine sahte bir fonksiyon verilebilir
        self._fetch = fetch

    def find_outdated(self, project: Path) -> list[OutdatedDependency]:
        if not project.is_dir():
            raise FileNotFoundError(f"Proje klasörü bulunamadı: {project}")
        result = []
        for dep in read_declared(project):
            try:
                versions = self._fetch(dep.name)
            except OSError:
                continue  # ağ hatası veya PyPI'da olmayan paket (ör. özel paket)
            outdated = classify(dep, versions)
            if outdated is not None:
                result.append(outdated)
        # Önce major yükseltmeler, sonra ada göre
        return sorted(result, key=lambda d: (not d.is_major, d.package))

    def update_declarations(self, project: Path, package: str,
                            version: str) -> DependencyUpdate:
        return update_declarations(project, package, version)

    def latest_version(self, package: str) -> str:
        try:
            versions = self._fetch(package)
        except OSError as e:
            raise RuntimeError(f"{package} sürümleri PyPI'dan alınamadı ({e}); --to ile "
                               "hedef sürümü verin.") from e
        if not versions:
            raise RuntimeError(f"{package} için PyPI'da kararlı sürüm bulunamadı; --to ile "
                               "hedef sürümü verin.")
        return str(versions[-1])

    def installed_version(self, python: Path | None, project: Path, package: str) -> str | None:
        from .environment import EnvironmentSetupError, installed_version

        if python is None:
            return None
        try:
            return installed_version(python, package)
        except (EnvironmentSetupError, RuntimeError):
            return None
