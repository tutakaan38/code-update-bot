"""Node etki analizi: değişen API'nin projede kullanıldığı yerler.

Üstteki testler hedef listesini, bilinen kuralları ve sonucun modele çevrilmesini dener
(node gerekmez). Alttaki testler gerçek analizciyi (js/analyze.ts impact) küçük bir projede
çalıştırır; node ve npm yoksa atlanır.
"""

import json
import shutil
from pathlib import Path

import pytest

from code_update_bot.ecosystems.node.api_diff import (
    InstalledPackage,
    NodeSymbolResolver,
    extract_surface,
)
from code_update_bot.ecosystems.node.impact import NodeImpactAnalyzer, build_targets
from code_update_bot.ecosystems.node.known import known_changes, rule_for
from code_update_bot.models import Change, ChangeKind


def change(symbol, kind=ChangeKind.REMOVED, package="demo", source="api_diff"):
    return Change(package=package, old_version="1.0.0", new_version="2.0.0", kind=kind,
                  symbol=symbol, new_symbol=None, description="", source=source)


SURFACE = {"symbols": {
    "demo.Client": {"kind": "class", "id": "demo/index.d.ts#Client"},
    "demo.Client.get": {"kind": "method", "id": "demo/index.d.ts#Client.get"},
    "demo.Client.fetch": {"kind": "method", "id": "demo/index.d.ts#Client.fetch"},
    "demo.Options": {"kind": "interface", "id": "demo/index.d.ts#Options"},
    "demo.Options.apiKey": {"kind": "property", "id": "demo/index.d.ts#Options.apiKey"},
}}


# ---------------------------------------------------------------------------
# Hedefler ve bilinen kurallar
# ---------------------------------------------------------------------------


def test_hedefler_kimlik_ve_uyeler():
    resolver = NodeSymbolResolver(SURFACE, SURFACE, "demo")
    targets = build_targets([change("demo.Client"), change("demo.Options"),
                             change("Client.get", ChangeKind.SIGNATURE), change("demo.Yok")],
                            resolver)
    client, options, get, missing = targets
    assert client["ids"] == ["demo/index.d.ts#Client"]
    assert client["members"] is True  # silinen sınıfın üyelerine erişim de kullanım
    assert client["member_names"] == ["fetch", "get"]
    assert options["members"] is False  # arayüz silindiğinde sadece adın geçtiği yerler
    assert get["path"] == "demo.Client.get"  # kısa ad çözüldü
    assert get["ids"] == ["demo/index.d.ts#Client.get"]
    assert missing["ids"] == [] and missing["name"] == "Yok"  # sadece isimle aranır


def test_cozucu_yoksa_sadece_isim():
    target = build_targets([change("demo.Client")], None)[0]
    assert target["ids"] == [] and target["name"] == "Client"


@pytest.mark.parametrize(("package", "old", "new", "expected"), [
    ("express", "4.22.3", "5.2.1", ["express.route-path"]),
    ("express", "4.17.0", "6.0.0", ["express.route-path"]),
    ("express", "5.0.0", "5.2.1", []),
    ("express", "3.0.0", "4.22.3", []),
    ("openai", "3.3.0", "4.0.0", []),
])
def test_bilinen_degisiklikler(package, old, new, expected):
    found = known_changes(package, old, new)
    assert [c.symbol for c in found] == expected
    assert all(c.kind == ChangeKind.BEHAVIOR and c.source == "known" for c in found)


def test_bilinen_kural_hedefi():
    known = known_changes("express", "4.22.3", "5.2.1")[0]
    assert rule_for(known) == "route-pattern"
    assert rule_for(change("express.Router", package="express")) is None
    target = build_targets([known], None)[0]
    assert target["rule"] == "route-pattern"


def test_analizci_ciktisi_modele_cevrilir(monkeypatch):
    analyzer = NodeImpactAnalyzer()
    seen = {}

    def fake(project, package, targets):
        seen["targets"] = targets
        return {"files_scanned": 3, "package_types": None, "usages": [
            {"key": 0, "file": "src/b.ts", "line": 4, "column": 7, "snippet": "x.get()",
             "via": "call", "certain": False, "statement_line": 4,
             "alternatives": ["demo.Other.get"]},
            {"key": 0, "file": "src/a.ts", "line": 1, "column": 10, "snippet": "import",
             "via": "import", "certain": True, "statement_line": 1},
        ]}

    monkeypatch.setattr(analyzer, "run_analyzer", fake)
    changes = [change("demo.Client")]
    usages = analyzer.find_usages(Path("."), changes)
    assert [(u.file, u.line, u.certain) for u in usages] == [("src/a.ts", 1, True),
                                                             ("src/b.ts", 4, False)]
    assert usages[1].alternatives == ["demo.Other.get"]
    assert usages[0].change is changes[0]
    assert analyzer.context.files_scanned == 3
    assert "tipleri projede bulunamadı" in analyzer.messages[0]


def test_degisiklik_yoksa_analizci_calismaz(monkeypatch):
    analyzer = NodeImpactAnalyzer()
    monkeypatch.setattr(analyzer, "run_analyzer", lambda *a: pytest.fail("çağrılmamalı"))
    assert analyzer.find_usages(Path("."), []) == []


# ---------------------------------------------------------------------------
# Gerçek analizci
# ---------------------------------------------------------------------------

needs_node = pytest.mark.skipif(not (shutil.which("node") and shutil.which("npm")),
                                reason="node/npm kurulu değil")

DEMO_TYPES = """
export interface Options { apiKey?: string; timeout: number }
export declare class Client {
    constructor(options?: Options);
    get(path: string): Promise<string>;
    fetch(path: string): Promise<string>;
}
export declare function create(name: string): Client;
"""

SOURCES = {
    "src/a.ts": """import { Client, Options as Opts, create } from "demo";
const c = new Client();
c.fetch("x");
const o: Opts = { apiKey: "k", timeout: 1 };
create("n");
""",
    "src/b.js": """const { Client } = require("demo");
const x = new Client();
x.get("p");
""",
    "src/c.ts": """import { Client } from "demo";
class Mine extends Client {
    fetch(p: string) { return super.get(p); }
}
const m = new Mine();
m.fetch("z");
let v: Mine;
""",
    "src/server.js": """import express from "express";
const app = express();
app.get("*", (req, res) => res.send("x"));
app.get("/ok", (req, res) => res.send("y"));
app.get("/files/:name?", (req, res) => res.send("z"));
""",
    "src/ilgisiz.ts": """const map = new Map(); map.get("a");
""",
}


@pytest.fixture(scope="module")
def analyzer_cache(tmp_path_factory):
    return tmp_path_factory.mktemp("cache")


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "proje"
    package = folder / "node_modules" / "demo"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "demo", "types": "index.d.ts"}))
    (package / "index.d.ts").write_text(DEMO_TYPES)
    for name, text in SOURCES.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return folder


def lines(usages, symbol):
    return sorted({(u.file, u.line, u.via, u.certain) for u in usages if u.change.symbol == symbol})


@needs_node
def test_gercek_etki_analizi(project, analyzer_cache):
    surface = extract_surface(InstalledPackage(project, "1.0.0", "demo"), "demo", analyzer_cache)
    resolver = NodeSymbolResolver(surface, surface, "demo")
    changes = [change("demo.Client"), change("demo.create", ChangeKind.SIGNATURE),
               change("demo.Options.apiKey", ChangeKind.SIGNATURE)]
    analyzer = NodeImpactAnalyzer(cache=analyzer_cache)
    usages = analyzer.find_usages(project, changes, resolver=resolver)
    assert analyzer.context.files_scanned == 5
    assert analyzer.messages == []

    client = lines(usages, "demo.Client")
    # import / new / silinen sınıfın üyesine erişim
    assert ("src/a.ts", 1, "import", True) in client
    assert ("src/a.ts", 2, "call", True) in client
    assert ("src/a.ts", 3, "call", True) in client
    # CommonJS JS dosyası: require + new + üye
    assert ("src/b.js", 1, "import", True) in client
    assert ("src/b.js", 2, "call", True) in client
    assert ("src/b.js", 3, "call", True) in client
    # alt sınıf: kalıtım, ezme, alt sınıfın yapıcısı, ezilmiş üyenin çağrısı, tip olarak
    assert ("src/c.ts", 2, "inheritance", True) in client
    assert ("src/c.ts", 3, "override", True) in client
    assert any(f == "src/c.ts" and line == 5 for f, line, _, _ in client)
    assert any(f == "src/c.ts" and line == 6 for f, line, _, _ in client)
    assert any(f == "src/c.ts" and line == 7 for f, line, _, _ in client)
    # ilgisiz Map.get eşleşmez
    assert not any(u.file == "src/ilgisiz.ts" for u in usages)

    assert ("src/a.ts", 5, "call", True) in lines(usages, "demo.create")
    # takma adla içe aktarılmış arayüzün nesne özelliği (parametre tipinden)
    assert ("src/a.ts", 4, "reference", True) in lines(usages, "demo.Options.apiKey")


@needs_node
def test_paket_kurulu_degilse_isimle(project, analyzer_cache):
    shutil.rmtree(project / "node_modules")
    resolver = NodeSymbolResolver(SURFACE, SURFACE, "demo")
    analyzer = NodeImpactAnalyzer(cache=analyzer_cache)
    usages = analyzer.find_usages(project, [change("demo.Client")], resolver=resolver)
    found = lines(usages, "demo.Client")
    assert ("src/a.ts", 1, "import", True) in found
    assert ("src/a.ts", 2, "call", True) in found  # import edilen ad: kesin
    assert ("src/a.ts", 3, "call", False) in found  # c.fetch: tip yok, üye adıyla (olası)
    assert "tipleri projede bulunamadı" in analyzer.messages[0]


@needs_node
def test_express_yol_kalibi_kurali(project, analyzer_cache):
    known = known_changes("express", "4.22.3", "5.2.1")
    analyzer = NodeImpactAnalyzer(cache=analyzer_cache)
    usages = analyzer.find_usages(project, known, resolver=None)
    assert sorted((u.file, u.line) for u in usages) == [("src/server.js", 3),
                                                        ("src/server.js", 5)]
    assert all(not u.certain for u in usages)  # express kurulu değil: 'app' adından tahmin
