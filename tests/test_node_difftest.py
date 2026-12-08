"""Node diferansiyel test: aday seçimi, fast-check girdileri, iki ayrı node_modules ile
karşılaştırma (node + npm gerekir; ağ gerekmez: yeni sürüm yerel bir klasörden kurulur)."""

import json
import shutil
from pathlib import Path

import pytest

from code_update_bot.ecosystems.node import difftest as node_difftest
from code_update_bot.ecosystems.node import verifier as node_verifier
from code_update_bot.ecosystems.node.difftest import (
    NodeCandidate,
    NodeDifferentialTester,
)
from code_update_bot.models import Change, ChangeKind, Usage


def test_aday_adlari_ve_girdiler():
    candidate = NodeCandidate("0", "src/format.ts", 3, "describe", "function",
                              ["role", "count"], [["user", 1], ["admin", -2]])
    assert candidate.name == "src/format.describe"
    assert candidate.module == "src/format" and candidate.qualname == "describe"
    assert candidate.named_inputs() == [{"role": "user", "count": 1},
                                        {"role": "admin", "count": -2}]


needs_node = pytest.mark.skipif(shutil.which("node") is None or shutil.which("npm") is None,
                                reason="node/npm kurulu değil")


def write(folder: Path, name: str, text: str) -> None:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


SOURCES = {
    # saf, dışa açık, tipli parametreler: kütüphanenin davranışı değişiyor -> FARK
    "src/format.ts": 'import { label } from "lib";\n\n'
                     'export function describe(role: "user" | "admin", count: number): string {\n'
                     '  return label(role) + ":" + count;\n}\n',
    # dışa açık değer: enum yerine dize (codemod) -> AYNI
    "src/msg.ts": 'import { Roles } from "lib";\n\n'
                  'export const MSG = { role: Roles.User, text: "hi" };\n',
    # saf değil: Date
    "src/impure.ts": 'import { label } from "lib";\n\n'
                     'export function stamp(): string {\n  return label("user") + Date.now();\n}\n',
    # dışa açık değil
    "src/private.ts": 'import { label } from "lib";\n\n'
                      'function hidden(x: string): string {\n  return label(x);\n}\n'
                      'export const unused = 1;\n',
    # modül yüklenirken process.exit (ayar doğrulaması gibi)
    "src/exits.ts": 'import { label } from "lib";\n\n'
                    'export const NAME = label("admin");\nprocess.exit(1);\n',
}

# (dosya, satır, sütun) -> kütüphane kullanımı
USAGES = [("src/format.ts", 4, 10, "lib.label"), ("src/msg.ts", 3, 25, "lib.Roles"),
          ("src/impure.ts", 4, 10, "lib.label"), ("src/private.ts", 4, 10, "lib.label"),
          ("src/exits.ts", 3, 21, "lib.label")]


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "proje"
    write(folder, "package.json", json.dumps({"name": "proje", "version": "1.0.0",
                                              "dependencies": {"lib": "^1.0.0"}}))
    write(folder, "node_modules/lib/package.json",
          json.dumps({"name": "lib", "version": "1.0.0", "main": "index.js"}))
    write(folder, "node_modules/lib/index.js",
          "exports.label = (r) => r.toUpperCase();\n"
          "exports.Roles = { User: 'user', Admin: 'admin' };\n")
    for name, text in SOURCES.items():
        write(folder, name, text)
    v2 = tmp_path / "lib-2"
    write(v2, "package.json", json.dumps({"name": "lib", "version": "2.0.0", "main": "index.js"}))
    write(v2, "index.js", "exports.label = (r) => r;\n")  # Roles kaldırıldı, label küçük harf
    monkeypatch.setattr(node_difftest, "upgrade_specs",
                        lambda project, package, version: [f"lib@file:{v2}"])
    monkeypatch.setattr(node_verifier, "upgrade_specs",
                        lambda project, package, version, registry=None: [f"lib@file:{v2}"])
    return folder


def usages():
    result = []
    for file, line, column, symbol in USAGES:
        change = Change(package="lib", old_version="1.0.0", new_version="2.0.0",
                        kind=ChangeKind.REMOVED, symbol=symbol, new_symbol=None,
                        description="", source="api_diff")
        result.append(Usage(file=file, line=line, column=column, snippet="", change=change))
    return result


@needs_node
def test_iki_ayri_node_modules_ile_karsilastirma(project, tmp_path):
    fixed = SOURCES["src/msg.ts"].replace('import { Roles } from "lib";\n\n', "") \
        .replace("Roles.User", "'user'")
    result = NodeDifferentialTester(cache=tmp_path / "cache").compare(
        project, usages(), {"src/msg.ts": fixed}, python=None, package="lib",
        old_version="1.0.0", new_version="2.0.0", examples=10)
    functions = {f.function: f for f in result.functions}
    assert result.notes == []

    describe = functions["src/format.describe"]
    assert describe.status == "different"
    assert describe.strategy == "fast-check" and describe.inputs >= 2
    assert describe.kinds == {"result_changed": describe.inputs}
    example = describe.examples[0]
    assert example.old.startswith('"USER:') or example.old.startswith('"ADMIN:')
    assert example.new.startswith('"user:') or example.new.startswith('"admin:')

    message = functions["src/msg.MSG"]
    assert (message.status, message.kind, message.strategy) == ("same", "value", "değer")

    exits = functions["src/exits.NAME"]
    assert exits.status == "error" and "process.exit" in exits.reason

    skipped = "\n".join(result.skipped)
    assert "stamp: saf değil: 'Date' kullanıyor" in skipped
    assert "hidden: dışa açık değil" in skipped
    # proje dosyaları değişmedi, kopyalar silindi
    assert "Roles.User" in (project / "src/msg.ts").read_text()
    assert not (project / ".code-update-bot-difftest").exists()


@needs_node
def test_aday_yoksa_not(project, tmp_path):
    only_impure = [u for u in usages() if u.file == "src/impure.ts"]
    result = NodeDifferentialTester(cache=tmp_path / "cache").compare(
        project, only_impure, {}, python=None, package="lib", old_version="1.0.0",
        new_version="2.0.0")
    assert result.functions == []
    assert "bulunamadı" in result.notes[0]
