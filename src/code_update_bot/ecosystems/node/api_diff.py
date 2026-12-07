"""İki paket sürümünün TypeScript tip tanımlarını (.d.ts) karşılaştırır.

Python'daki api_diff.py'nin (griffe) karşılığı. Dört adım:
    1. İNDİR     Paketin iki sürümü önbellekteki ayrı klasörlere npm ile kurulur
                 (--ignore-scripts: paketin hiçbir betiği çalışmaz). Bağımlılıklar da kurulur,
                 çünkü tip dosyaları birbirine başvurur (@types/express ->
                 @types/express-serve-static-core).
    2. TİP BUL   Paket kendi tiplerini taşıyorsa ("types", "typings", "exports" içinde "types"
                 ya da main'in yanında .d.ts) onlar kullanılır. Taşımıyorsa (express gibi)
                 DefinitelyTyped'daki @types/<paket>'in aynı major.minor'a (yoksa aynı major'a)
                 denk gelen en yeni sürümü kurulur. O da yoksa NoTypeInformation: CLI sürüm
                 notlarına (changelog + LLM) düşer.
    3. ÇIKAR     js/analyze.ts (TypeScript Compiler API) dışa açık API'yi düz bir listeye
                 çevirir: "express.Router.use" -> {kind, signatures, type, optional, ...}.
    4. KARŞILAŞTIR  Bu modülde, Python'da: silinen / taşınan / imzası değişen / kullanımdan
                 kaldırılan semboller -> Change listesi.

Tip metinleri TypeScript'in yazdığı hâliyle karşılaştırılır (iki sürüm iki ayrı programda
olduğu için gerçek atanabilirlik denetimi yapılamıyor). Bu yüzden sadece tipi değişen
kayıtların güveni 1.0'dan düşüktür; birlik tipi genişlemesi ('a' -> 'a' | 'b') parametrede
kırıcı sayılmaz.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import nodesemver

from ...core.cache import cache_root
from ...core.notes import GITHUB_REPO, github_url_from_links
from ...interfaces import ApiDiffer, NoTypeInformation
from ...models import Change, ChangeKind
from .detector import RegistryInfo, fetch_registry
from .known import known_changes

CACHE_SCHEMA = 2  # 2: bilinen davranış değişiklikleri (known.py) eklendi
ANALYZER_SOURCE = Path(__file__).parent / "js"
ANALYZER_FILES = ("analyze.ts", "package.json", "package-lock.json", "tsconfig.json")
SECRET_RE = re.compile(r"API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY", re.IGNORECASE)

CONFIDENCE_TYPE_TEXT = 0.8  # tip metni değişti (gerçekten kırıcı mı, metinden kesin bilinemez)
CONFIDENCE_OPTIONAL = 0.6  # özellik isteğe bağlı oldu: okuyanlar için undefined riski

KIND_ORDER = [ChangeKind.REMOVED, ChangeKind.RENAMED, ChangeKind.SIGNATURE,
              ChangeKind.DEPRECATED, ChangeKind.BEHAVIOR]

KIND_TR = {
    "class": "sınıf", "function": "fonksiyon", "interface": "arayüz", "type": "tip",
    "enum": "enum", "enum-member": "enum üyesi", "variable": "değişken",
    "namespace": "ad alanı", "method": "metot", "property": "özellik",
}

# Birbirinin yerine geçebilen türler: callable özellik ile metot aynı şekilde kullanılır.
KIND_GROUP = {
    "class": "class", "function": "callable", "variable": "callable", "method": "member",
    "property": "member", "interface": "type", "type": "type", "enum": "enum",
    "enum-member": "enum-member", "namespace": "namespace",
}

Surface = dict  # analyze.ts'in api-surface çıktısı
SurfaceLoader = Callable[[str, str], Surface]


# ---------------------------------------------------------------------------
# 1-2. İNDİR ve TİP BUL
# ---------------------------------------------------------------------------


def node_environment() -> dict[str, str]:
    """npm/node alt süreçleri için ortam: API anahtarı gibi gizli değişkenler aktarılmaz."""
    env = {k: v for k, v in os.environ.items() if not SECRET_RE.search(k)}
    env.update(CI="1", NO_UPDATE_NOTIFIER="1", npm_config_fund="false",
               npm_config_audit="false", npm_config_update_notifier="false")
    return env


def _require(tool: str) -> str:
    found = shutil.which(tool)
    if not found:
        raise RuntimeError(f"Node API farkı için '{tool}' gerekli ama bulunamadı. "
                           "Node.js'i (npm ile birlikte) kurun: https://nodejs.org")
    return found


def _run(command: list[str], cwd: Path, what: str) -> subprocess.CompletedProcess:
    result = subprocess.run(command, cwd=cwd, env=node_environment(), capture_output=True,
                            text=True, timeout=600, check=False)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout).strip().splitlines()[-8:]
        raise RuntimeError(f"{what} başarısız (çıkış kodu {result.returncode}):\n"
                           + "\n".join(tail))
    return result


def safe_name(package: str) -> str:
    """@types/express -> @types+express (klasör adı)."""
    return package.replace("/", "+")


def types_package(package: str) -> str:
    """DefinitelyTyped adı: express -> @types/express, @babel/core -> @types/babel__core."""
    if package.startswith("@"):
        scope, name = package[1:].split("/", 1)
        return f"@types/{scope}__{name}"
    return f"@types/{package}"


def pick_types_version(versions: tuple[str, ...] | list[str], version: str) -> str | None:
    """Kütüphane sürümüne denk gelen @types sürümü. DefinitelyTyped'da major.minor
    kütüphaneninkiyle aynıdır (yama numarası tiplerin kendi düzeltmeleridir): önce aynı
    major.minor'un en yenisi, yoksa aynı major'un en yenisi."""
    try:
        target = nodesemver.make_semver(version, False)
    except (ValueError, TypeError):
        return None
    for spec in (f"~{target.major}.{target.minor}.0", f"^{target.major}.0.0"
                 if target.major else f"~0.{target.minor}.0"):
        found = nodesemver.max_satisfying(list(versions), spec, False)
        if found:
            return str(found)
    return None


def has_own_types(package_dir: Path) -> bool:
    """Paket kendi .d.ts dosyalarını taşıyor mu?"""
    try:
        data = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if data.get("types") or data.get("typings"):
        return True

    def mentions_types(value) -> bool:
        if isinstance(value, dict):
            return any(k == "types" or mentions_types(v) for k, v in value.items())
        if isinstance(value, list):
            return any(mentions_types(v) for v in value)
        return isinstance(value, str) and bool(re.search(r"\.d\.[cm]?ts$", value))

    if mentions_types(data.get("exports")):
        return True
    main = str(data.get("main") or "index.js")
    stem = re.sub(r"\.[cm]?js$", "", main)
    return any((package_dir / f"{stem}{ext}").is_file() for ext in (".d.ts", ".d.mts", ".d.cts")) \
        or (package_dir / stem / "index.d.ts").is_file()


@dataclass
class InstalledPackage:
    root: Path  # içinde node_modules olan klasör
    version: str
    types: str  # "express" (kendi tipleri) ya da "@types/express@5.0.3"


def install(package: str, version: str, cache: Path,
            registry: Callable[[str], RegistryInfo] = fetch_registry) -> InstalledPackage:
    """Paketi (ve gerekirse @types paketini) önbellekteki ayrı bir klasöre kurar."""
    root = cache / "npm" / f"{safe_name(package)}@{version}"
    marker = root / ".code-update-bot.json"
    if marker.is_file():
        data = json.loads(marker.read_text(encoding="utf-8"))
        return InstalledPackage(root, version, data["types"])

    npm = _require("npm")
    if root.exists():
        shutil.rmtree(root)  # yarım kalmış önceki kurulum
    root.mkdir(parents=True)
    (root / "package.json").write_text('{"private": true}\n', encoding="utf-8")
    base = [npm, "install", "--ignore-scripts", "--no-audit", "--no-fund", "--no-package-lock",
            "--loglevel=error"]
    _run([*base, f"{package}@{version}"], root, f"npm install {package}@{version}")

    types = package
    if not has_own_types(root / "node_modules" / package):
        name = types_package(package)
        try:
            chosen = pick_types_version(registry(name).versions, version)
        except OSError:
            chosen = None  # @types paketi yok (404) ya da registry'ye ulaşılamadı
        if chosen is None:
            shutil.rmtree(root, ignore_errors=True)
            raise NoTypeInformation(
                f"{package} {version} tip tanımı (.d.ts) taşımıyor ve {name} paketinde bu "
                "sürüme denk gelen bir sürüm yok.")
        _run([*base, f"{name}@{chosen}"], root, f"npm install {name}@{chosen}")
        types = f"{name}@{chosen}"
    marker.write_text(json.dumps({"types": types}) + "\n", encoding="utf-8")
    return InstalledPackage(root, version, types)


# ---------------------------------------------------------------------------
# 3. ÇIKAR (js/analyze.ts)
# ---------------------------------------------------------------------------


def analyzer_script(cache: Path) -> Path:
    """analyze.ts'i önbellekteki bir klasörde derler (bir kez; kaynak değişince yeniden).
    Paket klasörüne yazılmaz: kurulu bot salt okunur bir yerde olabilir."""
    digest = hashlib.sha256()
    for name in ANALYZER_FILES:
        path = ANALYZER_SOURCE / name
        digest.update(name.encode() + b"\0" + (path.read_bytes() if path.is_file() else b""))
    build = cache / "node-analyzer" / digest.hexdigest()[:16]
    script = build / "dist" / "analyze.js"
    if script.is_file():
        return script
    npm = _require("npm")
    _require("node")
    if build.exists():
        shutil.rmtree(build)
    build.mkdir(parents=True)
    for name in ANALYZER_FILES:
        if (ANALYZER_SOURCE / name).is_file():
            shutil.copy2(ANALYZER_SOURCE / name, build / name)
    _run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--loglevel=error"], build,
         "Node analizcisinin bağımlılıklarını kurma (npm ci)")
    _run([npm, "exec", "--offline", "--", "tsc", "-p", "tsconfig.json"], build,
         "Node analizcisini derleme (tsc)")
    return script


def extract_surface(installed: InstalledPackage, package: str, cache: Path) -> Surface:
    script = analyzer_script(cache)
    result = subprocess.run(
        [_require("node"), str(script), "api-surface", "--root", str(installed.root),
         "--package", package],
        env=node_environment(), capture_output=True, text=True, timeout=600, check=False,
    )
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"Node analizcisi okunamayan bir çıktı verdi:\n"
                           f"{(result.stderr or result.stdout)[-2000:]}") from None
    if result.returncode == 3:
        raise NoTypeInformation(f"{package} {installed.version} için tip tanımı bulunamadı.")
    if result.returncode != 0 or "error" in data:
        raise RuntimeError(f"Node analizcisi hata verdi: {data.get('error', result.stderr)}")
    data["types"] = installed.types
    return data


# ---------------------------------------------------------------------------
# 4. KARŞILAŞTIR
# ---------------------------------------------------------------------------


def is_private(path: str) -> bool:
    return any(part.startswith("_") for part in path.split(".")[1:])


def split_union(text: str) -> list[str]:
    """Üst seviyedeki '|' ile ayrılmış parçalar (parantez, köşeli parantez ve tırnak içi
    hariç). "'a' | 'b' | Array<'c' | 'd'>" -> ["'a'", "'b'", "Array<'c' | 'd'>"]"""
    parts, depth, quote, current = [], 0, "", []
    for char in text:
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "'\"`":
            quote = char
        elif char in "([{<":
            depth += 1
        elif char in ")]}>":
            depth -= 1
        elif char == "|" and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    parts.append("".join(current).strip())
    return [p for p in parts if p]


def accepts_all(wider: str, narrower: str) -> bool:
    """'wider' tipi 'narrower'ın bütün değerlerini kabul ediyor mu? (metinden, yaklaşık)"""
    if wider == narrower or wider in ("any", "unknown"):
        return True
    members = set(split_union(wider))
    return all(part in members for part in split_union(narrower))


def _callback_compatible(old: str, new: str) -> bool:
    """Parametresiz bir geri çağırma ('() => void') yerine parametre alan bir geri çağırma
    ('(error?: Error) => void') istenirse eski kod yine çalışır: JavaScript fazla argümanları
    yok sayar. Dönüş tipi aynı kalmalı (ya da eskisi void olmalı)."""
    match_old = re.fullmatch(r"\(\)\s*=>\s*(.+)", old)
    match_new = re.fullmatch(r"\(.*\)\s*=>\s*(.+)", new)
    return bool(match_old and match_new) and match_old.group(1) in ("void", match_new.group(1))


def _signature_problems(old: dict, new: dict) -> list[str]:
    """Eski imzayla yapılan bir çağrı yeni imzada neden çalışmayabilir?"""
    problems = []
    new_params = new.get("params", [])
    rest = new_params[-1] if new_params and new_params[-1].get("rest") else None
    for index, param in enumerate(old.get("params", [])):
        if param.get("rest"):
            if not (rest or index < len(new_params)):
                problems.append(f"'...{param['name']}' parametresi kaldırıldı")
            break
        target = new_params[index] if index < len(new_params) else rest
        if target is None:
            problems.append(f"'{param['name']}' parametresi kaldırıldı")
            continue
        if param.get("optional") and not (target.get("optional") or target.get("rest")):
            problems.append(f"'{target['name']}' parametresi artık zorunlu")
        if not target.get("rest") and not accepts_all(target["type"], param["type"]) \
                and not _callback_compatible(param["type"], target["type"]):
            problems.append(f"'{param['name']}' parametresinin tipi değişti: "
                            f"{param['type']} -> {target['type']}")
    for param in new_params[len(old.get("params", [])):]:
        if not param.get("optional") and not param.get("rest"):
            problems.append(f"yeni zorunlu parametre: '{param['name']}'")
    # void dönen bir fonksiyonun sonucu kullanılmıyordu: yeni dönüş tipi kimseyi bozmaz
    if old.get("returns") != "void" and not accepts_all(old.get("returns", ""),
                                                        new.get("returns", "")):
        problems.append(f"dönüş tipi değişti: {old.get('returns')} -> {new.get('returns')}")
    return problems


def compare_signatures(old: list[dict], new: list[dict]) -> list[str]:
    """Aşırı yüklemeler (overload) dahil: her eski imza için en uyumlu yeni imza aranır.
    Bir eski imzanın tam karşılığı varsa o imzayla yazılmış çağrılar etkilenmez."""
    if not old:
        return []
    if not new:
        return ["artık çağrılamıyor"]
    problems: list[str] = []
    for signature in old:
        best = min((_signature_problems(signature, candidate) for candidate in new), key=len)
        if len(best) > 1 and any("tipi değişti" in p for p in best) \
                and any("zorunlu" in p or "kaldırıldı" in p for p in best):
            # Hiçbir yeni aşırı yüklemeye yakın değil: o kullanım biçimi kaldırılmış
            best = [f"bu kullanım biçimi kaldırıldı: {signature.get('text', '')}"]
        problems += [p for p in best if p not in problems]
    return problems


def _deprecation_target(message: str, new_symbols: dict, package: str) -> str | None:
    """'@deprecated Use {@link Foo.bar} instead' -> yeni API'de varsa 'paket.Foo.bar'."""
    for pattern in (r"\{@link(?:code|plain)?\s+([\w.$#]+)", r"`([\w.$#]+)(?:\(\))?`",
                    r"\b[Uu]se\s+([\w.$#]+)"):
        for match in re.finditer(pattern, message):
            name = match.group(1).replace("#", ".").strip(".")
            for candidate in (name, f"{package}.{name}"):
                if candidate in new_symbols:
                    return candidate
            suffix = [p for p in new_symbols if p.endswith("." + name)]
            if len(suffix) == 1:
                return suffix[0]
    return None


def _change(package: str, old_v: str, new_v: str, kind: ChangeKind, symbol: str,
            description: str, new_symbol: str | None = None, confidence: float = 1.0) -> Change:
    return Change(package=package, old_version=old_v, new_version=new_v, kind=kind,
                  symbol=symbol, new_symbol=new_symbol, description=description,
                  source="api_diff", confidence=confidence)


def compare_surfaces(old: Surface, new: Surface, package: str, old_version: str,
                     new_version: str) -> list[Change]:
    old_symbols: dict[str, dict] = old.get("symbols", {})
    new_symbols: dict[str, dict] = new.get("symbols", {})
    added = {p for p in new_symbols if p not in old_symbols}
    changes: list[Change] = []

    def add(kind, path, description, new_symbol=None, confidence=1.0):
        changes.append(_change(package, old_version, new_version, kind, path, description,
                               new_symbol, confidence))

    for path, entry in old_symbols.items():
        if is_private(path):
            continue
        kind_tr = KIND_TR.get(entry["kind"], entry["kind"])
        current = new_symbols.get(path)
        if current is None:
            parent = path.rsplit(".", 1)[0]
            if parent != path and parent in old_symbols and parent not in new_symbols:
                continue  # üst sembol zaten silindi; her üyesini ayrıca yazmaya gerek yok
            leaf = path.rsplit(".", 1)[-1]
            moved = [p for p in added if p.rsplit(".", 1)[-1] == leaf
                     and KIND_GROUP.get(new_symbols[p]["kind"]) == KIND_GROUP.get(entry["kind"])
                     and "." in path and p.count(".") <= 2]
            if len(moved) == 1 and entry["kind"] in ("class", "function", "interface", "type",
                                                     "enum", "variable"):
                add(ChangeKind.RENAMED, path, f"{kind_tr} taşındı: {moved[0]}", moved[0])
            else:
                add(ChangeKind.REMOVED, path, f"{kind_tr} kaldırıldı")
            continue

        if KIND_GROUP.get(entry["kind"]) != KIND_GROUP.get(current["kind"]):
            new_tr = KIND_TR.get(current["kind"], current["kind"])
            add(ChangeKind.SIGNATURE, path, f"türü değişti: {kind_tr} -> {new_tr}")
            continue

        problems = compare_signatures(entry.get("signatures") or [],
                                      current.get("signatures") or [])
        problems += [f"yapıcı (new): {p}" for p in compare_signatures(
            entry.get("construct") or [], current.get("construct") or [])]
        if problems:
            typed = all("tipi değişti" in p for p in problems)
            add(ChangeKind.SIGNATURE, path, f"{kind_tr} imzası değişti: " + "; ".join(problems),
                confidence=CONFIDENCE_TYPE_TEXT if typed else 1.0)

        old_type, new_type = entry.get("type"), current.get("type")
        if old_type is not None and new_type is not None and old_type != new_type \
                and not entry.get("signatures"):
            if entry["kind"] == "enum-member":
                add(ChangeKind.BEHAVIOR, path, f"enum değeri değişti: {old_type} -> {new_type}")
            elif not (entry["kind"] == "type" and accepts_all(new_type, old_type)):
                add(ChangeKind.SIGNATURE, path, f"{kind_tr} tipi değişti: {old_type} -> "
                    f"{new_type}", confidence=CONFIDENCE_TYPE_TEXT)

        if entry.get("optional") and not current.get("optional"):
            add(ChangeKind.SIGNATURE, path, f"{kind_tr} artık zorunlu (nesne oluştururken "
                "verilmeli)")
        elif current.get("optional") and not entry.get("optional"):
            add(ChangeKind.SIGNATURE, path, f"{kind_tr} artık isteğe bağlı (okurken undefined "
                "olabilir)", confidence=CONFIDENCE_OPTIONAL)
        if current.get("readonly") and not entry.get("readonly") and entry["kind"] == "property":
            add(ChangeKind.SIGNATURE, path, f"{kind_tr} artık salt okunur (readonly)")
        if bool(current.get("static")) != bool(entry.get("static")):
            add(ChangeKind.SIGNATURE, path, f"{kind_tr} artık " +
                ("statik (sınıf üzerinden çağrılır)" if current.get("static") else
                 "statik değil (nesne üzerinden çağrılır)"))

        if "deprecated" in current and "deprecated" not in entry:
            message = current["deprecated"]
            add(ChangeKind.DEPRECATED, path,
                f"{kind_tr} kullanımdan kaldırıldı" + (f": {message}" if message else ""),
                _deprecation_target(message, new_symbols, package))

    return _deduplicate(changes, old_symbols)


def _deduplicate(changes: list[Change], old_symbols: dict[str, dict]) -> list[Change]:
    """Aynı nesne birden fazla yoldan dışa açılır (express.Request ve express.request'in
    ikisi de express-serve-static-core'daki Request'e gider). Aynı nesnedeki aynı türden
    değişiklik bir kez, en kısa yoldan yazılır."""
    best: dict[tuple, Change] = {}
    for change in changes:
        # Açıklama yola göre biraz değişebilir ('this' dönüş tipi Express / Router olur):
        # anahtar sadece nesne ve değişiklik türü
        key = (old_symbols[change.symbol].get("id", change.symbol), change.kind)
        if key not in best or (len(change.symbol), change.symbol) < \
                (len(best[key].symbol), best[key].symbol):
            best[key] = change
    return sorted(best.values(), key=lambda c: (KIND_ORDER.index(c.kind), c.symbol))


# ---------------------------------------------------------------------------
# Sürüm notlarıyla birleştirme için sembol çözücü
# ---------------------------------------------------------------------------


class NodeSymbolResolver:
    """LLM'in sürüm notundan çıkardığı sembolü ('Router.use', 'app.del', 'OpenAIApi')
    API yoluna çevirir. (görünen yol, asıl yol): asıl yol aynı nesneye giden en kısa yol."""

    def __init__(self, old: Surface | None, new: Surface | None, package: str):
        self._old = (old or {}).get("symbols", {})
        self._new = (new or {}).get("symbols", {})
        self._package = package

    def old(self, symbol: str) -> tuple[str, str] | None:
        return self._resolve(symbol, self._old)

    def new(self, symbol: str | None) -> str | None:
        found = self._resolve(symbol, self._new) if symbol else None
        return found[0] if found else None

    def old_entry(self, symbol: str) -> tuple[str, dict] | None:
        """Etki analizi için: eski API'deki yol ve kaydı (kimlik, tür)."""
        found = self._resolve(symbol, self._old)
        return (found[0], self._old[found[0]]) if found else None

    def member_names(self, path: str) -> list[str]:
        """Bir sınıfın / arayüzün / ad alanının eski API'deki doğrudan üye adları."""
        prefix = path + "."
        return sorted({p[len(prefix):] for p in self._old
                       if p.startswith(prefix) and "." not in p[len(prefix):]})

    def _resolve(self, symbol: str, symbols: dict[str, dict]) -> tuple[str, str] | None:
        symbol = symbol.strip().strip("`").lstrip("@~").removesuffix("()").replace("#", ".")
        if not symbol:
            return None
        found = None
        for candidate in (symbol, f"{self._package}.{symbol}"):
            if candidate in symbols:
                found = candidate
                break
        if found is None:
            matches = [p for p in symbols if p.endswith("." + symbol)]
            ids = {symbols[p].get("id", p) for p in matches}
            if len(ids) != 1:
                return None  # bulunamadı ya da farklı nesnelere uyuyor (belirsiz)
            found = min(matches, key=lambda p: (len(p), p))
        same = [p for p, e in symbols.items() if e.get("id") == symbols[found].get("id")]
        return found, min(same or [found], key=lambda p: (len(p), p))


# ---------------------------------------------------------------------------
# npm registry'den depo adresi (sürüm notlarını bulmak için)
# ---------------------------------------------------------------------------


def repository_from_manifest(data: dict) -> str | None:
    repository = data.get("repository")
    url = repository.get("url", "") if isinstance(repository, dict) else str(repository or "")
    if re.fullmatch(r"(github:)?[\w.-]+/[\w.-]+", url):
        owner, name = url.removeprefix("github:").split("/")
        return f"https://github.com/{owner}/{name.removesuffix('.git')}"
    if GITHUB_REPO.search(url):
        return github_url_from_links({"repository": url})
    bugs = data.get("bugs")
    bugs = bugs.get("url", "") if isinstance(bugs, dict) else str(bugs or "")
    return github_url_from_links({"bugs": bugs}, data.get("homepage"))


def npm_repository_url(package: str, timeout: float = 15) -> str | None:
    import urllib.parse
    import urllib.request

    url = f"https://registry.npmjs.org/{urllib.parse.quote(package, safe='@')}/latest"
    request = urllib.request.Request(url, headers={"User-Agent": "code-update-bot"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return repository_from_manifest(json.load(response))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Ekosistem sınıfı
# ---------------------------------------------------------------------------


class NodeApiDiffer(ApiDiffer):
    path_language = "JavaScript/TypeScript"

    def __init__(self, cache: Path | None = None, loader: SurfaceLoader | None = None,
                 registry: Callable[[str], RegistryInfo] = fetch_registry):
        # loader: testlerde npm/node yerine hazır yüzey (dict) veren fonksiyon
        self._cache = cache
        self._loader = loader
        self._registry = registry
        self._surfaces: dict[tuple[str, str], Surface] = {}
        self.messages: list[str] = []  # CLI'nin göstereceği bilgi satırları

    def _root(self) -> Path:
        return self._cache or cache_root()

    def surface(self, package: str, version: str) -> Surface:
        key = (package, version)
        if key not in self._surfaces:
            if self._loader is not None:
                self._surfaces[key] = self._loader(package, version)
            else:
                installed = install(package, version, self._root(), self._registry)
                self._surfaces[key] = extract_surface(installed, package, self._root())
        return self._surfaces[key]

    def path_example(self, import_name: str) -> str:
        return f"{import_name}.Router.use"

    def repository_url(self, package: str) -> str | None:
        return npm_repository_url(package)

    def resolver(self, package: str, old: str, new: str) -> NodeSymbolResolver:
        try:
            return NodeSymbolResolver(self.surface(package, old), self.surface(package, new),
                                      package)
        except NoTypeInformation:
            return NodeSymbolResolver(None, None, package)  # hiçbir sembol doğrulanamaz

    def diff(self, package: str, old: str, new: str) -> list[Change]:
        cached = self._root() / "diffs" / f"node-{safe_name(package)}-{old}-{new}.json"
        if self._loader is None and cached.exists():
            data = json.loads(cached.read_text(encoding="utf-8"))
            if data.get("schema") == CACHE_SCHEMA:
                self.messages = data.get("messages", [])
                return [Change.from_dict(c) for c in data["changes"]]

        old_surface = self.surface(package, old)
        new_surface = self.surface(package, new)
        changes = compare_surfaces(old_surface, new_surface, package, old, new)
        changes += known_changes(package, old, new)
        counts = f"{len(old_surface['symbols'])} / {len(new_surface['symbols'])} sembol"
        self.messages = [(f"Tip tanımları: {old_surface.get('types', package)} -> "
                          f"{new_surface.get('types', package)} ({counts})")]
        if old_surface.get("types") == new_surface.get("types") != package:
            self.messages.append(f"İki sürüm için de aynı tip paketi ({old_surface['types']}) "
                                 "bulundu: tiplerde fark görünmez. Davranış değişiklikleri için "
                                 "--notes ile sürüm notlarına bakın.")
        elif any(s.get("types", package) != package for s in (old_surface, new_surface)):
            self.messages.append("Paket kendi tiplerini taşımadığı için DefinitelyTyped (@types) "
                                 "kullanıldı; bu tipler topluluk tarafından yazılır ve "
                                 "kütüphanenin davranışını birebir yansıtmayabilir.")
        if self._loader is None:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(json.dumps({
                "schema": CACHE_SCHEMA, "messages": self.messages,
                "changes": [c.to_dict() for c in changes],
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        return changes
