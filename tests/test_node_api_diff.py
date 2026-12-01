"""Node API farkı: tip tanımlarından çıkarılan API yüzeylerinin karşılaştırılması.

Karşılaştırma testleri elle yazılmış küçük yüzeylerle çalışır (npm ve node gerekmez).
En alttaki testler gerçek TypeScript çıkarıcısını (js/analyze.ts) küçük .d.ts dosyalarıyla
dener; node ve npm yoksa atlanır.
"""

import json
import shutil
from pathlib import Path

import pytest

from code_update_bot import cli
from code_update_bot.ecosystems.node.api_diff import (
    InstalledPackage,
    NodeApiDiffer,
    NodeSymbolResolver,
    accepts_all,
    compare_signatures,
    compare_surfaces,
    extract_surface,
    has_own_types,
    pick_types_version,
    repository_from_manifest,
    split_union,
    types_package,
)
from code_update_bot.interfaces import NoTypeInformation
from code_update_bot.models import ChangeKind


def sig(*params, returns="void"):
    """sig(("a", "string"), ("b?", "number"), ("...rest", "any[]"))"""
    result = []
    for name, type_ in params:
        result.append({"name": name.strip("?.").lstrip("."), "type": type_,
                       "optional": name.endswith("?"), "rest": name.startswith("...")})
    text = "(" + ", ".join(f"{n}: {t}" for n, t in params) + f") => {returns}"
    return {"params": result, "returns": returns, "text": text}


def surface(**symbols):
    """surface(**{"pkg.Foo": {...}}): id verilmezse yolun kendisi."""
    return {"symbols": {path: {"id": path, **entry} for path, entry in symbols.items()}}


def diff(old, new):
    return compare_surfaces(old, new, "pkg", "1.0.0", "2.0.0")


def by_symbol(changes):
    return {c.symbol: c for c in changes}


# ---------------------------------------------------------------------------
# Tip metni yardımcıları
# ---------------------------------------------------------------------------


def test_split_union_ic_ice_tipleri_bolmez():
    assert split_union("'a' | 'b' | Array<'c' | 'd'>") == ["'a'", "'b'", "Array<'c' | 'd'>"]
    assert split_union("(x: string | number) => void") == ["(x: string | number) => void"]
    assert split_union("'|' | string") == ["'|'", "string"]


@pytest.mark.parametrize(("wider", "narrower", "expected"), [
    ("string", "string", True),
    ("'a' | 'b'", "'a'", True),
    ("string | undefined", "string", True),
    ("'a'", "'a' | 'b'", False),
    ("number", "string", False),
    ("any", "string", True),
    ("unknown", "Foo", True),
])
def test_accepts_all(wider, narrower, expected):
    assert accepts_all(wider, narrower) is expected


# ---------------------------------------------------------------------------
# İmza karşılaştırması
# ---------------------------------------------------------------------------


def test_ayni_imza_sorunsuz():
    assert compare_signatures([sig(("a", "string"))], [sig(("a", "string"))]) == []


def test_yeni_zorunlu_parametre():
    problems = compare_signatures([sig(("a", "string"))], [sig(("a", "string"), ("b", "number"))])
    assert problems == ["yeni zorunlu parametre: 'b'"]


def test_yeni_istege_bagli_parametre_sorun_degil():
    assert compare_signatures([sig(("a", "string"))],
                              [sig(("a", "string"), ("b?", "number"))]) == []


def test_parametre_kaldirildi():
    problems = compare_signatures([sig(("url", "string"), ("status?", "number"))],
                                  [sig(("url", "string"))])
    assert problems == ["'status' parametresi kaldırıldı"]


def test_istege_bagli_parametre_zorunlu_oldu():
    problems = compare_signatures([sig(("a?", "string"))], [sig(("a", "string"))])
    assert problems == ["'a' parametresi artık zorunlu"]


def test_parametre_tipi_genislemesi_kirici_degil_daralmasi_kirici():
    assert compare_signatures([sig(("m", "'a'"))], [sig(("m", "'a' | 'b'"))]) == []
    problems = compare_signatures([sig(("m", "'a' | 'b'"))], [sig(("m", "'a'"))])
    assert problems == ["'m' parametresinin tipi değişti: 'a' | 'b' -> 'a'"]


def test_dinlenen_rest_parametresi_fazla_argumanlari_karsilar():
    assert compare_signatures([sig(("a", "string"), ("b", "string"))],
                              [sig(("a", "string"), ("...rest", "string"))]) == []


def test_void_donus_tipi_degisirse_sorun_degil():
    assert compare_signatures([sig(returns="void")], [sig(returns="Promise<void>")]) == []


def test_donus_tipi_degisti():
    problems = compare_signatures([sig(returns="string")], [sig(returns="number")])
    assert problems == ["dönüş tipi değişti: string -> number"]


def test_parametresiz_geri_cagirma_yeni_parametreli_hali_ile_uyumlu():
    # app.listen(port, () => {...}) express 5'te (error?: Error) => void bekliyor: eski kod çalışır
    assert compare_signatures([sig(("cb", "() => void"))],
                              [sig(("cb", "(error?: Error) => void"))]) == []


def test_aşiri_yuklemelerden_biri_tam_eslesirse_sorun_yok():
    old = [sig(("a", "string"))]
    new = [sig(("a", "number")), sig(("a", "string"))]
    assert compare_signatures(old, new) == []


def test_aşiri_yukleme_kaldirildiysa_kullanim_bicimi_mesaji():
    old = [sig(("callback", "(name: string) => void")), sig(("name", "string"), ("h", "Fn"))]
    new = [sig(("name", "string"), ("h", "Fn"))]
    problems = compare_signatures(old, new)
    assert problems == ["bu kullanım biçimi kaldırıldı: (callback: (name: string) => void) => void"]


def test_artik_cagrilamiyor():
    assert compare_signatures([sig()], []) == ["artık çağrılamıyor"]


# ---------------------------------------------------------------------------
# Yüzey karşılaştırması
# ---------------------------------------------------------------------------


def test_silinen_sinif_uyeleri_ayrica_yazilmaz():
    old = surface(**{"pkg.Api": {"kind": "class"}, "pkg.Api.create": {"kind": "method"},
                     "pkg.keep": {"kind": "function", "signatures": [sig()]}})
    new = surface(**{"pkg.keep": {"kind": "function", "signatures": [sig()]}})
    changes = diff(old, new)
    assert [(c.kind, c.symbol, c.description) for c in changes] == [
        (ChangeKind.REMOVED, "pkg.Api", "sınıf kaldırıldı")]


def test_silinen_uye_ust_sembol_duruyorsa_yazilir():
    old = surface(**{"pkg.Response": {"kind": "interface"},
                     "pkg.Response.sendfile": {"kind": "method", "signatures": [sig()]}})
    new = surface(**{"pkg.Response": {"kind": "interface"}})
    assert by_symbol(diff(old, new))["pkg.Response.sendfile"].kind == ChangeKind.REMOVED


def test_tek_adayli_tasima_renamed_olur():
    old = surface(**{"pkg.Model": {"kind": "interface"}})
    new = surface(**{"pkg.OpenAI.Model": {"kind": "interface"}})
    change = diff(old, new)[0]
    assert change.kind == ChangeKind.RENAMED
    assert change.new_symbol == "pkg.OpenAI.Model"


def test_ozel_uyeler_yok_sayilir():
    old = surface(**{"pkg.Api": {"kind": "class"}, "pkg.Api._internal": {"kind": "method"}})
    new = surface(**{"pkg.Api": {"kind": "class"}})
    assert diff(old, new) == []


def test_imza_degisikligi_guveni():
    old = surface(**{"pkg.f": {"kind": "function", "signatures": [sig(("a", "string"))]},
                     "pkg.g": {"kind": "function", "signatures": [sig(("a", "string"))]}})
    new = surface(**{"pkg.f": {"kind": "function", "signatures": [sig(("a", "number"))]},
                     "pkg.g": {"kind": "function", "signatures": [sig()]}})
    changes = by_symbol(diff(old, new))
    assert changes["pkg.f"].confidence == 0.8  # sadece tip metni değişti
    assert changes["pkg.g"].confidence == 1.0  # parametre kaldırıldı: kesin
    assert "parametresi kaldırıldı" in changes["pkg.g"].description


def test_yapici_degisikligi():
    old = surface(**{"pkg.Client": {"kind": "class", "construct": [sig(("key?", "string"))]}})
    new = surface(**{"pkg.Client": {"kind": "class", "construct": [sig(("opts", "Options"))]}})
    change = diff(old, new)[0]
    assert change.kind == ChangeKind.SIGNATURE
    assert "yapıcı (new)" in change.description


def test_tur_degisikligi():
    old = surface(**{"pkg.Configuration": {"kind": "class"}})
    new = surface(**{"pkg.Configuration": {"kind": "interface"}})
    assert diff(old, new)[0].description == "türü değişti: sınıf -> arayüz"


def test_metot_ve_cagrilabilir_ozellik_ayni_tur_grubunda():
    old = surface(**{"pkg.R.get": {"kind": "method", "signatures": [sig()]}})
    new = surface(**{"pkg.R.get": {"kind": "property", "type": "() => void",
                                   "signatures": [sig()]}})
    assert diff(old, new) == []


def test_ozellik_degisiklikleri():
    old = surface(**{
        "pkg.O.a": {"kind": "property", "type": "string", "optional": True},
        "pkg.O.b": {"kind": "property", "type": "string"},
        "pkg.O.c": {"kind": "property", "type": "string"},
        "pkg.O.d": {"kind": "property", "type": "string"},
    })
    new = surface(**{
        "pkg.O.a": {"kind": "property", "type": "string"},
        "pkg.O.b": {"kind": "property", "type": "string", "optional": True},
        "pkg.O.c": {"kind": "property", "type": "string", "readonly": True},
        "pkg.O.d": {"kind": "property", "type": "Router"},
    })
    changes = by_symbol(diff(old, new))
    assert "artık zorunlu" in changes["pkg.O.a"].description
    assert "isteğe bağlı" in changes["pkg.O.b"].description
    assert changes["pkg.O.b"].confidence == 0.6
    assert "salt okunur" in changes["pkg.O.c"].description
    assert changes["pkg.O.d"].description == "özellik tipi değişti: string -> Router"


def test_tip_takma_adi_genislemesi_kirici_degil():
    old = surface(**{"pkg.Mode": {"kind": "type", "type": "'a' | 'b'"}})
    assert diff(old, surface(**{"pkg.Mode": {"kind": "type", "type": "'a' | 'b' | 'c'"}})) == []
    narrowed = diff(old, surface(**{"pkg.Mode": {"kind": "type", "type": "'a'"}}))
    assert narrowed[0].kind == ChangeKind.SIGNATURE


def test_enum_degeri_degisti_davranis():
    old = surface(**{"pkg.Level.High": {"kind": "enum-member", "type": "2"}})
    new = surface(**{"pkg.Level.High": {"kind": "enum-member", "type": "3"}})
    assert diff(old, new)[0].kind == ChangeKind.BEHAVIOR


def test_deprecated_ve_yerine_gecen():
    old = surface(**{"pkg.Client.fetch": {"kind": "method", "signatures": [sig()]},
                     "pkg.Client.get": {"kind": "method", "signatures": [sig()]}})
    new = surface(**{
        "pkg.Client.fetch": {"kind": "method", "signatures": [sig()],
                             "deprecated": "Use {@link Client.get} instead."},
        "pkg.Client.get": {"kind": "method", "signatures": [sig()]},
    })
    change = diff(old, new)[0]
    assert change.kind == ChangeKind.DEPRECATED
    assert change.new_symbol == "pkg.Client.get"
    assert "Use {@link Client.get} instead." in change.description


def test_ayni_nesneye_giden_yollar_tek_kayit():
    member = {"kind": "method", "id": "core#Request.param", "signatures": [sig()]}
    old = {"symbols": {"pkg.Request": {"kind": "interface", "id": "core#Request"},
                       "pkg.request": {"kind": "variable", "id": "core#request", "type": "R"},
                       "pkg.Request.param": member, "pkg.request.param": member}}
    new = {"symbols": {"pkg.Request": {"kind": "interface", "id": "core#Request"},
                       "pkg.request": {"kind": "variable", "id": "core#request", "type": "R"}}}
    assert [c.symbol for c in diff(old, new)] == ["pkg.Request.param"]


# ---------------------------------------------------------------------------
# Tip kaynağı (@types)
# ---------------------------------------------------------------------------


def test_types_package_adi():
    assert types_package("express") == "@types/express"
    assert types_package("@babel/core") == "@types/babel__core"


@pytest.mark.parametrize(("version", "expected"), [
    ("4.21.0", "4.17.25"),  # 4.21 yok -> aynı major'un en yenisi
    ("4.17.1", "4.17.25"),
    ("5.0.0", "5.0.6"),
    ("6.0.0", None),
    ("0.3.1", "0.3.2"),
    ("0.4.0", None),  # 0.x'te minor kırıcıdır: 0.3'e düşülmez
])
def test_pick_types_version(version, expected):
    versions = ("0.3.1", "0.3.2", "4.16.0", "4.17.21", "4.17.25", "5.0.0", "5.0.6")
    assert pick_types_version(versions, version) == expected


@pytest.mark.parametrize(("manifest", "files", "expected"), [
    ({"types": "index.d.ts"}, [], True),
    ({"typings": "lib/x.d.ts"}, [], True),
    ({"exports": {".": {"types": "./a.d.ts", "default": "./a.js"}}}, [], True),
    ({"main": "lib/index.js"}, ["lib/index.d.ts"], True),
    ({}, ["index.d.ts"], True),
    ({"main": "index.js"}, ["index.js"], False),
])
def test_has_own_types(tmp_path, manifest, files, expected):
    (tmp_path / "package.json").write_text(json.dumps(manifest))
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    assert has_own_types(tmp_path) is expected


@pytest.mark.parametrize(("manifest", "expected"), [
    ({"repository": {"url": "git+https://github.com/expressjs/express.git"}},
     "https://github.com/expressjs/express"),
    ({"repository": "openai/openai-node"}, "https://github.com/openai/openai-node"),
    ({"repository": "github:foo/bar"}, "https://github.com/foo/bar"),
    ({"bugs": {"url": "https://github.com/a/b/issues"}}, "https://github.com/a/b"),
    ({"homepage": "https://example.com"}, None),
])
def test_repository_from_manifest(manifest, expected):
    assert repository_from_manifest(manifest) == expected


# ---------------------------------------------------------------------------
# Sembol çözücü ve ekosistem sınıfı
# ---------------------------------------------------------------------------


def test_resolver_kisa_ad_ve_takma_yollar():
    data = {"symbols": {
        "pkg.Router": {"kind": "function", "id": "r#Router"},
        "pkg.Router.use": {"kind": "method", "id": "core#IRouter.use"},
        "pkg.IRouter.use": {"kind": "method", "id": "core#IRouter.use"},
        "pkg.Application.get": {"kind": "method", "id": "core#App.get"},
        "pkg.Router.get": {"kind": "method", "id": "core#IRouter.get"},
    }}
    resolver = NodeSymbolResolver(data, data, "pkg")
    assert resolver.old("Router") == ("pkg.Router", "pkg.Router")
    assert resolver.old("pkg.IRouter.use") == ("pkg.IRouter.use", "pkg.Router.use")
    assert resolver.old("use") == ("pkg.Router.use", "pkg.Router.use")  # aynı nesne
    assert resolver.old("get") is None  # iki farklı nesne: belirsiz
    assert resolver.old("Router.use()") == ("pkg.Router.use", "pkg.Router.use")
    assert resolver.new("Yok") is None


def test_differ_hazir_yuzeyle_ve_mesajlar():
    surfaces = {
        "1.0.0": {"types": "@types/pkg@1.0.3", "symbols": {"pkg.a": {"kind": "function",
                                                                       "id": "a"}}},
        "2.0.0": {"types": "@types/pkg@2.0.1", "symbols": {}},
    }
    differ = NodeApiDiffer(loader=lambda package, version: surfaces[version])
    changes = differ.diff("pkg", "1.0.0", "2.0.0")
    assert [c.symbol for c in changes] == ["pkg.a"]
    assert "@types/pkg@1.0.3 -> @types/pkg@2.0.1" in differ.messages[0]
    assert "DefinitelyTyped" in differ.messages[1]


def test_differ_ayni_types_surumu_uyarisi():
    data = {"types": "@types/pkg@1.1.4", "symbols": {}}
    differ = NodeApiDiffer(loader=lambda package, version: data)
    assert differ.diff("pkg", "1.0.0", "1.1.0") == []
    assert "aynı tip paketi" in differ.messages[1]


def test_tipsiz_pakette_cozucu_bos():
    def loader(package, version):
        raise NoTypeInformation("tip yok")

    resolver = NodeApiDiffer(loader=loader).resolver("pkg", "1", "2")
    assert resolver.old("anything") is None


def test_cli_tipsiz_pakette_surum_notlarina_duser(monkeypatch, capsys):
    from code_update_bot.ecosystems import ECOSYSTEMS

    def loader(package, version):
        raise NoTypeInformation("pkg 1.0.0 tip tanımı (.d.ts) taşımıyor.")

    monkeypatch.setattr(ECOSYSTEMS["node"].differ, "_loader", loader)
    calls = []

    def fake_notes(eco, args, changes):
        calls.append((args.notes, changes))
        return changes

    monkeypatch.setattr(cli, "_with_notes", fake_notes)
    assert cli.main(["diff", "pkg", "1.0.0", "2.0.0", "--ecosystem", "node"]) == 0
    assert calls == [(True, [])]
    assert "sürüm notları (changelog + LLM)" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Gerçek çıkarıcı (TypeScript Compiler API); node ve npm gerekir
# ---------------------------------------------------------------------------

needs_node = pytest.mark.skipif(not (shutil.which("node") and shutil.which("npm")),
                                reason="node/npm kurulu değil")


def write_package(root: Path, name: str, files: dict[str, str]) -> None:
    folder = root / "node_modules" / name
    for relative, text in files.items():
        (folder / relative).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative).write_text(text)


@pytest.fixture(scope="module")
def analyzer_cache(tmp_path_factory):
    return tmp_path_factory.mktemp("cache")


V1 = """
export interface Options { apiKey?: string; timeout: number }
/** İstemci */
export declare class Client {
    constructor(options?: Options);
    get(path: string): Promise<string>;
    fetch(path: string, retries?: number): Promise<string>;
    private secret;
}
export declare function create(name: string): Client;
export type Mode = 'a' | 'b';
export declare enum Level { Low = 1, High = 2 }
export declare namespace Utils { function helper(x: number): string; }
export default Client;
"""

V2 = """
export interface Options { apiKey: string; timeout: number }
export declare class Client {
    constructor(options: Options);
    get(path: string): Promise<string>;
    /** @deprecated Use {@link Client.get} instead. */
    fetch(path: string): Promise<string>;
}
export declare function create(name: string, region: string): Client;
export type Mode = 'a';
export declare enum Level { Low = 1, High = 3 }
export default Client;
"""


@needs_node
def test_gercek_cikarici_ve_karsilastirma(tmp_path, analyzer_cache):
    for version, text in (("1.0.0", V1), ("2.0.0", V2)):
        root = tmp_path / version
        write_package(root, "demo", {"package.json": json.dumps({"name": "demo",
                                                                 "types": "index.d.ts"}),
                                     "index.d.ts": text})
    old = extract_surface(InstalledPackage(tmp_path / "1.0.0", "1.0.0", "demo"), "demo",
                          analyzer_cache)
    new = extract_surface(InstalledPackage(tmp_path / "2.0.0", "2.0.0", "demo"), "demo",
                          analyzer_cache)
    assert old["default_export"] == "demo.Client"
    symbols = old["symbols"]
    assert symbols["demo.Client"]["kind"] == "class"
    assert symbols["demo.Client.get"]["signatures"][0]["params"][0] == {
        "name": "path", "type": "string", "optional": False, "rest": False}
    assert symbols["demo.Options.apiKey"]["optional"] is True
    assert symbols["demo.Level.High"]["type"] == "2"
    assert symbols["demo.Utils.helper"]["kind"] == "function"
    assert "demo.Client.secret" not in symbols  # private üyeler dışarıda
    assert "demo.default" not in symbols  # default export ayrıca yazılmaz

    all_changes = compare_surfaces(old, new, "demo", "1.0.0", "2.0.0")
    changes = {c.symbol: c for c in all_changes if c.kind != ChangeKind.DEPRECATED}
    assert changes["demo.Utils"].kind == ChangeKind.REMOVED
    assert "yeni zorunlu parametre: 'region'" in changes["demo.create"].description
    assert "yapıcı (new)" in changes["demo.Client"].description
    assert "'retries' parametresi kaldırıldı" in changes["demo.Client.fetch"].description
    deprecated = [c for c in all_changes if c.kind == ChangeKind.DEPRECATED]
    assert deprecated[0].new_symbol == "demo.Client.get"
    assert "artık zorunlu" in changes["demo.Options.apiKey"].description
    assert changes["demo.Level.High"].kind == ChangeKind.BEHAVIOR
    assert changes["demo.Mode"].kind == ChangeKind.SIGNATURE


@needs_node
def test_gercek_cikarici_export_esittir_ve_types_klasoru(tmp_path, analyzer_cache):
    # express gibi: paket tipsiz, tipler node_modules/@types/<paket> içinde, "export = e"
    write_package(tmp_path, "cjs", {"package.json": json.dumps({"name": "cjs",
                                                                "main": "index.js"}),
                                    "index.js": "module.exports = function () {}"})
    write_package(tmp_path, "@types/cjs", {
        "package.json": json.dumps({"name": "@types/cjs", "types": "index.d.ts"}),
        "index.d.ts": """
declare function e(): e.App;
declare namespace e {
    interface App { listen(port: number, cb?: () => void): void }
    function json(): void;
    function Router(): Router;
    interface Router { use(path: string): Router }
}
export = e;
""",
    })
    data = extract_surface(InstalledPackage(tmp_path, "1.0.0", "@types/cjs@1.0.0"), "cjs",
                           analyzer_cache)
    symbols = data["symbols"]
    assert symbols["cjs"]["kind"] == "function"
    assert symbols["cjs.App.listen"]["kind"] == "method"
    assert symbols["cjs.json"]["kind"] == "function"
    # function Router + interface Router: çağrı imzası fonksiyondan, üyeler arayüzden
    assert symbols["cjs.Router"]["kind"] == "function"
    assert "cjs.Router.use" in symbols
    assert data["types"] == "@types/cjs@1.0.0"


@needs_node
def test_gercek_cikarici_tipsiz_paket(tmp_path, analyzer_cache):
    write_package(tmp_path, "untyped", {"package.json": json.dumps({"name": "untyped"}),
                                        "index.js": ""})
    with pytest.raises(NoTypeInformation):
        extract_surface(InstalledPackage(tmp_path, "1.0.0", "untyped"), "untyped",
                        analyzer_cache)
