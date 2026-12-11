"""Node doğrulayıcı: paket yöneticisi, test komutu, test çıktısı okuma, tsc karşılaştırması ve
küçük bir projede uçtan uca doğrulama (node gerekir; ağ gerekmez)."""

import json
import shutil
from pathlib import Path

import pytest

from code_update_bot.ecosystems.node import verifier as node_verifier
from code_update_bot.ecosystems.node.detector import RegistryInfo
from code_update_bot.ecosystems.node.verifier import (
    NodeVerifier,
    compare_errors,
    package_manager,
    parse_json_report,
    parse_text_output,
    plan_tests,
    reclassify_hidden,
    upgrade_command,
    upgrade_specs,
)
from code_update_bot.models import TestRun, VerificationResult


def write(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


# ---------------------------------------------------------------------------
# Paket yöneticisi ve komutlar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("lock", "content", "manifest", "expected"), [
    (None, "", {}, ["npm"]),
    ("package-lock.json", "{}", {}, ["npm"]),
    ("pnpm-lock.yaml", "lockfileVersion: '6.0'\n", {}, ["npx", "-y", "pnpm@8"]),
    ("pnpm-lock.yaml", "lockfileVersion: 5.4\n", {}, ["npx", "-y", "pnpm@7"]),
    ("pnpm-lock.yaml", "lockfileVersion: '6.0'\n", {"packageManager": "pnpm@7.15.0+sha"},
     ["npx", "-y", "pnpm@7"]),
    ("yarn.lock", "", {}, ["npx", "-y", "yarn@1"]),
])
def test_paket_yoneticisi(tmp_path, lock, content, manifest, expected):
    write(tmp_path, "package.json", json.dumps(manifest))
    path = write(tmp_path, lock, content) if lock else None
    assert package_manager(path, tmp_path) == expected


def test_yarn_berry_desteklenmiyor(tmp_path):
    write(tmp_path, "package.json", json.dumps({"packageManager": "yarn@4.1.0"}))
    with pytest.raises(RuntimeError):
        package_manager(write(tmp_path, "yarn.lock", ""), tmp_path)


def test_yukseltme_komutu_betikleri_calistirmaz():
    assert "--ignore-scripts" in upgrade_command(["npm"], ["express@5.2.1"])
    assert upgrade_command(["npx", "-y", "pnpm@8"], ["openai@4.0.0"]) == \
        ["npx", "-y", "pnpm@8", "add", "--ignore-scripts", "--prefer-offline", "openai@4.0.0"]


def test_types_paketi_de_yukseltilir(tmp_path):
    write(tmp_path, "package.json", json.dumps({"dependencies": {"express": "^4.22.3"},
                                                "devDependencies": {"@types/express": "^4"}}))

    def registry(name):
        assert name == "@types/express"
        return RegistryInfo(("4.17.25", "5.0.0", "5.0.6"), "5.0.6")

    assert upgrade_specs(tmp_path, "express", "5.2.1", registry) == \
        ["express@5.2.1", "@types/express@5.0.6"]
    assert upgrade_specs(tmp_path, "openai", "4.0.0", registry) == ["openai@4.0.0"]


@pytest.mark.parametrize(("script", "mode"), [
    ("jest", "jest-json"),
    ("jest --runInBand test/unit", "jest-json"),
    ("vitest run", "vitest-json"),
    ("vitest", "vitest-json"),
    ("NODE_ENV=test vitest run", "vitest-json"),
    ("npm run test:node && npm run test:unit", "text"),
    ("node --test", "text"),
])
def test_test_plani(tmp_path, script, mode):
    write(tmp_path, "package.json", json.dumps({"scripts": {"test": script}}))
    for name in ("jest", "vitest"):
        write(tmp_path, f"node_modules/.bin/{name}", "")
    command, found = plan_tests(tmp_path, tmp_path, ["npm"], [], tmp_path / "r.json")
    assert found == mode
    if mode == "vitest-json":
        assert command[1] == "run" and "--reporter=json" in command
    if mode == "text":
        assert command == ["npm", "test"]


def test_test_betigi_yoksa_plan_yok(tmp_path):
    write(tmp_path, "package.json", json.dumps({"scripts": {
        "test": 'echo "Error: no test specified" && exit 1'}}))
    assert plan_tests(tmp_path, tmp_path, ["npm"], [], tmp_path / "r.json") is None


# ---------------------------------------------------------------------------
# Test çıktısını okuma
# ---------------------------------------------------------------------------


def test_json_raporu_ve_coken_dosya(tmp_path):
    report = write(tmp_path, "r.json", json.dumps({"testResults": [
        {"name": str(tmp_path / "test/a.test.ts"), "status": "failed", "assertionResults": [
            {"fullName": "a works", "status": "passed"},
            {"fullName": "a fails", "status": "failed", "failureMessages": ["Error: boom\n at x"]},
        ]},
        # vitest: beforeAll çöktü, testler "skipped" yazılır
        {"name": str(tmp_path / "test/b.test.ts"), "status": "failed", "message": "",
         "assertionResults": [{"fullName": "b one", "status": "skipped"}]},
    ]}))
    run = TestRun("x")
    assert parse_json_report(report, tmp_path, run)
    assert run.outcomes == {"test/a.test.ts::a works": "passed",
                            "test/a.test.ts::a fails": "failed",
                            "test/b.test.ts::b one": "error", "test/b.test.ts": "error"}
    assert run.error_lines["test/a.test.ts::a fails"] == "Error: boom"
    assert (run.passed, run.failed, run.errors) == (1, 1, 1)


ZINCIR = """
> test:node
> tsx --test tests/*.test.mjs

TAP version 13
ok 1 - parser works
not ok 2 - tests/server.test.mjs
  ---
  ...
ok 3 - store works # SKIP no db
1..3
# tests 3
# pass 1
# fail 1
# skipped 1

> test:unit
> vitest run

 FAIL  src/ui.test.ts > menu > opens
 Test Files  1 failed | 7 passed (8)
      Tests  1 failed | 368 passed (369)
"""


def test_metin_ciktisi_zincir():
    run = TestRun("x")
    assert parse_text_output(ZINCIR, run)
    assert run.outcomes["node:test::parser works"] == "passed"
    assert run.outcomes["node:test::tests/server.test.mjs"] == "error"  # dosya çöktü
    assert run.outcomes["node:test::store works"] == "skipped"
    assert run.outcomes["src/ui.test.ts::menu > opens"] == "failed"
    assert (run.passed, run.failed, run.skipped) == (369, 2, 1)  # özet satırları toplanır


SPEC = """✔ says hi (0.839527ms)
✖ fails (1.020428ms)
▶ group
  ✔ inner ok (0.170368ms)
✔ group (0.596054ms)
﹣ skipped (0.178993ms) # SKIP
✖ test/b.test.mjs (36.522702ms)
ℹ tests 6
ℹ pass 3
ℹ fail 2
ℹ skipped 1

✖ failing tests:

test at test/a.test.mjs:3:1
✖ fails (1.020428ms)
"""


def test_node_test_spec_bicimi():
    """Node 23+ node --test çıktısı borulu olsa da 'spec' biçiminde (TAP değil)."""
    run = TestRun("x")
    assert parse_text_output(SPEC, run)
    assert run.outcomes == {
        "node:test::says hi": "passed", "node:test::fails": "failed",
        "node:test::group > inner ok": "passed", "node:test::group": "passed",
        "node:test::skipped": "skipped", "node:test::test/b.test.mjs": "error",
    }
    assert (run.passed, run.failed, run.skipped) == (3, 2, 1)


def test_jest_metni_dosya_bazinda():
    run = TestRun("x")
    parse_text_output("PASS test/a.test.ts\nFAIL test/b.test.ts\nTests:  1 failed, 6 passed, 7 total",
                      run)
    assert run.outcomes == {"test/a.test.ts": "passed", "test/b.test.ts": "failed"}
    assert (run.passed, run.failed) == (6, 1)


def test_coken_dosyanin_testleri_duzelen_sayilir():
    baseline = TestRun("eski", outcomes={"node:test::a": "passed", "node:test::b": "passed"})
    before = TestRun("yeni", outcomes={"node:test::tests/x.test.mjs": "error"})
    after = TestRun("düzeltme", outcomes={"node:test::a": "passed", "node:test::b": "failed"})
    result = VerificationResult(False, "", baseline, before, after)
    result.regressions = ["node:test::b"]  # classify_tests bunu "bozdu" sanar
    reclassify_hidden(result)
    assert result.fixed == ["node:test::a"]
    assert result.still_failing == ["node:test::b"] and result.regressions == []


def test_tsc_hatalari_satir_kaymasina_dayanikli():
    before = [("src/a.ts", 10, "TS2305", "no member 'X'")]
    after = [("src/a.ts", 11, "TS2305", "no member 'X'"), ("src/b.ts", 3, "TS2339", "nope")]
    added, removed = compare_errors(before, after)
    assert added == ["src/b.ts:3: TS2339 nope"] and removed == 0


# ---------------------------------------------------------------------------
# Uçtan uca (node + npm; ağ yok: yeni sürüm yerel bir klasörden kurulur)
# ---------------------------------------------------------------------------

needs_node = pytest.mark.skipif(shutil.which("node") is None or shutil.which("npm") is None,
                                reason="node/npm kurulu değil")


@needs_node
def test_uctan_uca_dogrulama(tmp_path, monkeypatch):
    project = tmp_path / "proje"
    write(project, "package.json", json.dumps({
        "name": "proje", "version": "1.0.0", "type": "module",
        "scripts": {"test": "node --test"}, "dependencies": {"demo": "^1.0.0"}}))
    write(project, "node_modules/demo/package.json",
          json.dumps({"name": "demo", "version": "1.0.0", "main": "index.js"}))
    write(project, "node_modules/demo/index.js", "exports.greet = () => 'hi';\n")
    write(project, "src/app.js", "import { greet } from 'demo';\nexport const say = () => greet();\n")
    write(project, "test/app.test.js",
          "import test from 'node:test';\nimport assert from 'node:assert';\n"
          "import { say } from '../src/app.js';\n"
          "test('says hi', () => assert.equal(say(), 'hi'));\n"
          "test('unrelated', () => assert.ok(true));\n")
    v2 = tmp_path / "demo-2"
    write(v2, "package.json", json.dumps({"name": "demo", "version": "2.0.0", "main": "index.js"}))
    write(v2, "index.js", "exports.hello = () => 'hi';\n")
    monkeypatch.setattr(node_verifier, "upgrade_specs",
                        lambda project, package, version, registry: [f"demo@file:{v2}"])

    fixed = "import { hello } from 'demo';\nexport const say = () => hello();\n"
    result = NodeVerifier().verify(project, {"src/app.js": fixed}, python=None, package="demo",
                                   new_version="2.0.0", old_version="1.0.0")
    assert result.success, result.output
    assert result.baseline.passed == 2
    assert result.before.failed >= 1
    assert result.after.passed == 2
    assert result.typechecker == "tsc" and result.typecheck.startswith("atlandı")
    # proje dosyaları değişmedi
    assert "greet" in (project / "src/app.js").read_text()
    assert (project / "node_modules/demo/package.json").read_text().count("1.0.0") == 1

    broken = NodeVerifier().verify(project, {"src/app.js": "export const say = () => 'x';\n"},
                                   python=None, package="demo", new_version="2.0.0")
    assert not broken.success and broken.still_failing


def test_paketi_import_eden_dosyalar(tmp_path):
    from code_update_bot.ecosystems.node.verifier import importing_files

    files = {
        "src/a.ts": 'import { OpenAIApi } from "openai";\n',
        "src/b.js": "const x = require('openai/resources');\n",
        "src/c.ts": 'import type { X } from "openai-edge";\nimport "./openai";\n',
        "src/d.mts": 'const m = await import("openai");\n',
        "node_modules/z/i.js": 'require("openai")\n',
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    assert importing_files(tmp_path, "openai") == ["src/a.ts", "src/b.js", "src/d.mts"]
