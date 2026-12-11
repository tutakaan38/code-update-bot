"""Hafta 3 Pazartesi: Node Dependency Detector (package.json, kilit dosyaları, npm registry).

Ağa çıkılmaz: registry cevabı sahte. Kilit dosyası örnekleri gerçek projelerin biçiminde
(npm lockfileVersion 3 ve 1, pnpm 6.0 çalışma alanı ve 5.4, yarn v1 ve berry).
"""

import json
from pathlib import Path

import pytest

from code_update_bot.cli import resolve_ecosystem
from code_update_bot.ecosystems.node.detector import (
    NodeDependency,
    NodeDetector,
    RegistryInfo,
    classify,
    exact_version,
    lower_bound,
    new_spec,
    npm_lock_versions,
    parse_registry,
    pnpm_lock_versions,
    read_declared,
    update_declarations,
    update_package_json,
    yarn_lock_versions,
)
from code_update_bot.models import UpgradeStatus

EXPRESS = RegistryInfo(("4.17.1", "4.18.2", "4.21.2", "4.22.3", "5.0.0", "5.2.1", "5.3.0"),
                       "5.3.0")


def proje(tmp_path: Path, package: dict, **dosyalar) -> Path:
    (tmp_path / "package.json").write_text(json.dumps(package, indent=2) + "\n")
    for ad, icerik in dosyalar.items():
        (tmp_path / ad.replace("__", "-").replace("_", ".")).write_text(icerik)
    return tmp_path


def dep(declared, installed=None, name="express"):
    return NodeDependency(name, declared, "dependencies", installed=installed,
                          installed_from="package-lock.json" if installed else "")


# --- registry ----------------------------------------------------------------------------------


def test_registry_on_surumleri_ve_latest_etiketi():
    info = parse_registry({"versions": {"4.18.2": {}, "5.0.0-beta.1": {}, "5.0.0": {},
                                        "5.1.0": {}, "6.0.0-rc.1": {}, "x": {}},
                           "dist-tags": {"latest": "5.0.0", "next": "6.0.0-rc.1"}})
    assert info.versions == ("4.18.2", "5.0.0", "5.1.0")  # ön sürümler ve geçersizler yok
    assert info.latest == "5.0.0"  # yayıncının "latest" etiketi esas
    eksik = parse_registry({"versions": {"1.0.0": {}, "2.0.0": {}},
                            "dist-tags": {"latest": "3.0.0-beta"}})
    assert eksik.latest == "2.0.0"  # etiket ön sürümü gösteriyorsa en büyük kararlı sürüm


# --- sınıflandırma -------------------------------------------------------------------------------


@pytest.mark.parametrize(("declared", "installed", "status", "current"), [
    ("4.18.2", None, UpgradeStatus.PINNED, "4.18.2"),
    ("=4.18.2", None, UpgradeStatus.PINNED, "4.18.2"),
    ("^4.18.2", "4.21.2", UpgradeStatus.BLOCKED, "4.21.2"),  # kilit dosyasındaki sürüm
    ("^4.18.2", None, UpgradeStatus.BLOCKED, "4.22.3"),  # kilit yok: aralıktaki en büyük
    ("~4.18.2", None, UpgradeStatus.BLOCKED, "4.18.2"),
    ("4.x", None, UpgradeStatus.BLOCKED, "4.22.3"),
    (">=4.17 <5", None, UpgradeStatus.BLOCKED, "4.22.3"),
    (">=4.17.1", "4.18.2", UpgradeStatus.UNBOUNDED, "4.18.2"),  # izin veriyor, kurulu eski
    (">=4.17.1", None, UpgradeStatus.UNBOUNDED, "4.17.1"),  # kurulu bilinmiyor: alt sınır
    ("^4.0.0 || ^5.0.0", "4.22.3", UpgradeStatus.UNBOUNDED, "4.22.3"),
    ("latest", "4.18.2", UpgradeStatus.UNBOUNDED, "4.18.2"),  # dist-tag: kurulu sürüme bak
])
def test_siniflandirma(declared, installed, status, current):
    sonuc = classify(dep(declared, installed), EXPRESS)
    assert sonuc is not None and sonuc.status == status and sonuc.current == current
    assert sonuc.latest == "5.3.0" and sonuc.ecosystem == "node" and sonuc.is_major


@pytest.mark.parametrize(("declared", "installed"), [
    ("5.3.0", None),  # zaten en yenisi
    ("^5.0.0", "5.3.0"),
    ("*", None),  # her sürüme izin veriyor, kurulu bilinmiyor: karar yok
    (">=5", None),  # izin veriyor ve alt sınır zaten yeni major'da
    ("^4.22.3", "5.3.0"),  # kurulu sürüm zaten en yenisi (aralık yazımı geride kalmış)
    ("^9.0.0", None),  # aralığa uyan yayınlanmış sürüm yok
])
def test_raporlanmayanlar(declared, installed):
    assert classify(dep(declared, installed), EXPRESS) is None


def test_alt_sinir_ve_tam_surum():
    assert lower_bound("^4.18.2") == "4.18.2" and lower_bound(">=4") == "4.0.0"
    assert lower_bound("*") is None and lower_bound("") is None
    assert exact_version("v4.18.2") == "4.18.2" and exact_version("^4.18.2") is None


# --- package.json ve kilit dosyaları -------------------------------------------------------------


def test_package_json_bolumleri_ve_atlananlar(tmp_path):
    proje(tmp_path, {
        "dependencies": {"express": "^4.18.2", "yerel": "file:../yerel",
                         "fork": "github:kisi/fork#dal", "eski-ad": "npm:openai@^3.3.0"},
        "devDependencies": {"@types/express": "^4.17.21", "uzak": "https://x.org/a.tgz"},
        "peerDependencies": {"express": "^4 || ^5"},  # ilki (dependencies) kazanır
        "optionalDependencies": {"ws": "*"},
    })
    bagimliliklar = {d.name: d for d in read_declared(tmp_path)}
    assert set(bagimliliklar) == {"express", "openai", "@types/express", "ws"}
    assert bagimliliklar["express"].section == "dependencies"
    assert bagimliliklar["openai"].declared == "^3.3.0"
    assert bagimliliklar["openai"].source == "package.json (dependencies), takma ad: eski-ad"


NPM_LOCK_V3 = json.dumps({"lockfileVersion": 3, "packages": {
    "": {"dependencies": {"express": "^4.18.2"}},
    "node_modules/express": {"version": "4.21.2"},
    "node_modules/body-parser/node_modules/qs": {"version": "6.0.0"},  # iç içe: alınmaz
    "packages/api/node_modules/express": {"version": "4.18.2"},  # çalışma alanı üyesi
}})


def test_npm_kilit_dosyasi():
    assert npm_lock_versions(NPM_LOCK_V3, ".") == {"express": "4.21.2"}
    # çalışma alanı üyesi kendi sürümünü alır
    assert npm_lock_versions(NPM_LOCK_V3, "packages/api")["express"] == "4.18.2"
    v1 = json.dumps({"lockfileVersion": 1, "dependencies": {"express": {"version": "4.17.1"}}})
    assert npm_lock_versions(v1, ".") == {"express": "4.17.1"}


PNPM_V6 = """lockfileVersion: '6.0'

importers:

  .:
    devDependencies:
      turbo:
        specifier: ^1.10.11
        version: 1.10.11

  packages/core:
    dependencies:
      openai:
        specifier: ^3.3.0
        version: 3.3.0
      react-dom:
        specifier: ^18
        version: 18.2.0(react@18.2.0)
    devDependencies:
      '@types/lodash':
        specifier: ^4.14.195
        version: 4.14.195

packages:

  /openai@3.3.0:
    resolution: {integrity: sha512-x}
"""

PNPM_V5 = """lockfileVersion: 5.4

specifiers:
  express: ^4.18.2

dependencies:
  express: 4.18.2_supports-color@9.0.0

packages:

  /express/4.18.2:
    resolution: {integrity: sha512-x}
"""


def test_pnpm_kilit_dosyasi():
    core = pnpm_lock_versions(PNPM_V6, "packages/core")
    assert core == {"openai": "3.3.0", "react-dom": "18.2.0", "@types/lodash": "4.14.195"}
    assert pnpm_lock_versions(PNPM_V6, ".") == {"turbo": "1.10.11"}
    assert pnpm_lock_versions(PNPM_V5, ".") == {"express": "4.18.2"}  # tek paket, eski biçim


YARN_V1 = '''# yarn lockfile v1

"express@^4.17.0", "express@^4.18.2":
  version "4.18.2"
  resolved "https://registry.yarnpkg.com/express/-/express-4.18.2.tgz"

express@^5.0.0:
  version "5.0.1"
'''

YARN_BERRY = '''__metadata:
  version: 8

"express@npm:^4.18.2":
  version: 4.21.2
  resolution: "express@npm:4.21.2"
'''


def test_yarn_kilit_dosyasi():
    paket = {"dependencies": {"express": "^4.18.2"}}
    assert yarn_lock_versions(YARN_V1, paket) == {"express": "4.18.2"}
    assert yarn_lock_versions(YARN_BERRY, paket) == {"express": "4.21.2"}


def test_kurulu_surum_once_node_modules_celisirse_kilit(tmp_path):
    proje(tmp_path, {"dependencies": {"express": "^4.18.2"}}, package__lock_json=NPM_LOCK_V3)
    modules = tmp_path / "node_modules" / "express"
    modules.mkdir(parents=True)
    (modules / "package.json").write_text('{"version": "4.22.3"}')
    (express,) = read_declared(tmp_path)
    assert (express.installed, express.installed_from) == ("4.22.3", "node_modules")
    # node_modules package.json'daki aralıkla çelişiyor (ör. --no-save ile 5 kurulmuş)
    (modules / "package.json").write_text('{"version": "5.3.0"}')
    (express,) = read_declared(tmp_path)
    assert (express.installed, express.installed_from) == ("4.21.2", "package-lock.json")


def test_calisma_alani_kilidi_ust_klasorde(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "pnpm-lock.yaml").write_text(PNPM_V6)
    core = tmp_path / "packages" / "core"
    core.mkdir(parents=True)
    proje(core, {"dependencies": {"openai": "^3.3.0"}})
    (openai,) = read_declared(core)
    assert (openai.installed, openai.installed_from) == ("3.3.0", "pnpm-lock.yaml")


def test_dedektor_uctan_uca(tmp_path):
    proje(tmp_path, {"dependencies": {"express": "^4.18.2", "ozel": "^1.0.0"}},
          package__lock_json=NPM_LOCK_V3)

    def fetch(name):
        if name == "ozel":
            raise OSError("404")  # özel registry'deki paket: atlanır
        return EXPRESS

    (sonuc,) = NodeDetector(fetch=fetch).find_outdated(tmp_path)
    assert (sonuc.package, sonuc.current, sonuc.latest) == ("express", "4.21.2", "5.3.0")
    assert sonuc.status == UpgradeStatus.BLOCKED
    assert "kurulu sürüm package-lock.json dosyasından" in sonuc.source
    assert NodeDetector(fetch=fetch).installed_version(None, tmp_path, "express") == "4.21.2"
    assert NodeDetector(fetch=fetch).latest_version("express") == "5.3.0"


# --- package.json güncellemesi -------------------------------------------------------------------


@pytest.mark.parametrize(("declared", "expected"), [
    ("^4.18.2", "^5.3.0"), ("~4.18.2", "~5.3.0"), ("4.18.2", "5.3.0"), ("=4.18.2", "=5.3.0"),
    ("4.x", "5.x"), ("4", "5"), (">=4.17 <5", "^5.3.0"), ("^4 || ^5", None), (">=4", None),
    ("*", None),
])
def test_yeni_aralik_yazim_tarzini_korur(declared, expected):
    assert new_spec(declared, "5.3.0") == expected


def test_package_json_bicimi_korunur():
    metin = ('{\n    "name": "x",\n    "scripts": {"express": "^4.0.0"},\n'
             '    "dependencies": {\n        "express": "^4.18.2",\n        "zod": "^3"\n    },\n'
             '    "devDependencies": {\n        "eski": "npm:express@~4.17.1"\n    }\n}\n')
    yeni, degisiklikler = update_package_json(metin, "express", "5.3.0")
    assert '"express": "^5.3.0"' in yeni and '"eski": "npm:express@~5.3.0"' in yeni
    assert '"scripts": {"express": "^4.0.0"}' in yeni  # bağımlılık bölümü değil: dokunulmaz
    assert yeni.count("\n") == metin.count("\n") and '        "zod": "^3"' in yeni
    assert degisiklikler == [
        "package.json:5: ^4.18.2 -> ^5.3.0 (dependencies)",
        "package.json:9: npm:express@~4.17.1 -> npm:express@~5.3.0 (devDependencies)"]


def test_bagimlilik_guncellemesi_ve_elle_yapilacaklar(tmp_path):
    proje(tmp_path, {"dependencies": {"express": "^4.18.2"},
                     "devDependencies": {"@types/express": "^4.17.21"}},
          package__lock_json=NPM_LOCK_V3)
    guncelleme = update_declarations(tmp_path, "express", "5.3.0")
    assert json.loads(guncelleme.files["package.json"])["dependencies"]["express"] == "^5.3.0"
    assert guncelleme.manual == [
        "package-lock.json güncellenmeli: `npm install`",
        "@types/express de yeni major sürüme göre yükseltilmeli (tipler ayrı pakette)"]


def test_types_surumu_otomatik_yazilir(tmp_path):
    proje(tmp_path, {"dependencies": {"express": "^4.18.2"},
                     "devDependencies": {"@types/express": "^4.17.21"}})
    istenen = []

    def fetch(name):
        istenen.append(name)
        return RegistryInfo(("4.17.21", "5.0.0", "5.0.3"), "5.0.3")

    guncelleme = update_declarations(tmp_path, "express", "5.0.1", fetch)
    data = json.loads(guncelleme.files["package.json"])
    assert data["devDependencies"]["@types/express"] == "^5.0.3"
    assert istenen == ["@types/express"] and guncelleme.manual == []
    assert guncelleme.changes[-1].endswith("^4.17.21 -> ^5.0.3 (devDependencies)")

    def ulasilamaz(name):
        raise OSError("ağ yok")

    guncelleme = update_declarations(tmp_path, "express", "5.0.1", ulasilamaz)
    assert "@types/express de yeni major" in guncelleme.manual[-1]


def test_tek_satirlik_package_json(tmp_path):
    metin = '{"name":"d","dependencies":{"marked":"4.3.0"},"k":[{"marked":"1"}]}'
    yeni, degisiklikler = update_package_json(metin, "marked", "15.0.12")
    assert yeni == '{"name":"d","dependencies":{"marked":"15.0.12"},"k":[{"marked":"1"}]}'
    assert degisiklikler == ["package.json:1: 4.3.0 -> 15.0.12 (dependencies)"]


# --- ekosistem seçimi ----------------------------------------------------------------------------


class Args:
    def __init__(self, project, ecosystem="auto"):
        self.project, self.ecosystem = project, ecosystem


def test_ekosistem_otomatik_secilir(tmp_path):
    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text("{}")
    karma = tmp_path / "karma"
    karma.mkdir()
    (karma / "package.json").write_text("{}")
    (karma / "pyproject.toml").write_text("")
    assert resolve_ecosystem(Args(node)) == "node"
    assert resolve_ecosystem(Args(karma)) == "python"  # ikisi de varsa Python (varsayılan)
    assert resolve_ecosystem(Args(node, "python")) == "python"  # açıkça seçilen kazanır
    assert resolve_ecosystem(Args(None)) == "python"  # proje yok (diff, report)
