"""Node codemod üreticisi: şablonlar, güvenlik denetimi, LLM akışı ve uygulama.

Üstteki testler sahte bir çalıştırıcıyla (node gerekmez) akışı dener. Alttakiler gerçek
çalıştırıcıyı (js/codemod.ts, ts-morph) çalıştırır; node yoksa atlanır.
"""

import shutil
from pathlib import Path

import pytest

from code_update_bot.ecosystems.node.codemod import (
    FileRun,
    NodeCodemodGenerator,
    UnsafeCodemod,
    check_code,
    choose_template,
    clean_code,
    outside_changes,
    plan_units,
    run_codemod,
)
from code_update_bot.models import Change, ChangeKind, Usage


def change(symbol, kind=ChangeKind.REMOVED, new_symbol=None, package="demo"):
    return Change(package=package, old_version="1.0.0", new_version="2.0.0", kind=kind,
                  symbol=symbol, new_symbol=new_symbol, description="", source="api_diff")


def usage(ch, file="src/a.ts", line=2, column=5, certain=True, via="call"):
    return Usage(file=file, line=line, column=column, snippet="", change=ch, certain=certain,
                 via=via)


GOOD = """function transform(file, ctx) {
  for (const access of file.getDescendantsOfKind(ctx.SyntaxKind.PropertyAccessExpression)) {
    if (access.wasForgotten() || !ctx.isTarget(access)) continue;
    if (access.getName() === "old") access.getNameNode().replaceWithText("fresh");
  }
}
"""


# ---------------------------------------------------------------------------
# Güvenlik denetimi
# ---------------------------------------------------------------------------


def test_guvenli_kod_gecer():
    check_code(GOOD)
    # dizelerin ve yorumların içindeki yasak kelimeler sorun değil
    check_code('function transform(file, ctx) {\n  // process ve require burada yorum\n'
               '  file.insertText(0, "import OpenAI from \'openai\';\\n");\n}\n')


@pytest.mark.parametrize("code", [
    "function transform(f, c) { require('fs'); }",
    "function transform(f, c) { process.exit(1); }",
    "function transform(f, c) { f.constructor.constructor('x')(); }",
    "function transform(f, c) { globalThis.x = 1; }",
    "function transform(f, c) { fetch('https://x'); }",
    "function transform(f, c) { f['constr' + 'uctor']; }",
    "function transform(f, c) { const t = `${process.env.X}`; }",
    "function transform(f, c) { setTimeout(() => 0, 1); }",
    "const x = 1;",  # transform yok
])
def test_tehlikeli_kod_reddedilir(code):
    with pytest.raises(UnsafeCodemod):
        check_code(code)


def test_dize_dizisi_serbest():
    check_code('function transform(f, c) {\n  const roles = ["user", "assistant"];\n'
               '  const pick = roles[0];\n}\n')


def test_markdown_blogu_acilir():
    assert clean_code("Açıklama\n```js\nfunction transform(f, c) {}\n```") == \
        "function transform(f, c) {}\n"


# ---------------------------------------------------------------------------
# Plan ve şablon seçimi
# ---------------------------------------------------------------------------


def test_sablon_secimi():
    route = change("express.route-path", ChangeKind.BEHAVIOR, package="express")
    assert choose_template(route) == ("route-pattern", {})
    sendfile = change("express.Response.sendfile", package="express")
    assert choose_template(sendfile) == ("rename-member", {"from": "sendfile", "to": "sendFile"})
    method = change("demo.Client.fetchAll", ChangeKind.RENAMED, "demo.Client.listAll")
    assert choose_template(method) == ("rename-member", {"from": "fetchAll", "to": "listAll"})
    moved = change("demo.Model", ChangeKind.RENAMED, "demo.OpenAI.Model")
    assert choose_template(moved) is None  # import'u da değişir: LLM
    assert choose_template(change("demo.Client")) is None


def test_plan_olasi_ve_davranis_atlanir():
    removed, behavior = change("demo.Client"), change("demo.x", ChangeKind.BEHAVIOR)
    route = change("express.route-path", ChangeKind.BEHAVIOR, package="express")
    usages = [usage(removed), usage(removed, line=5), usage(removed, certain=False),
              usage(behavior), usage(route, file="src/app.ts")]
    units, skipped = plan_units(usages)
    assert [(u.change.symbol, u.method, len(u.usages)) for u in units] == [
        ("express.route-path", "template", 1), ("demo.Client", "llm", 2)]
    reasons = sorted(reason.split(":")[0] for _, reason in skipped)
    assert reasons == ["davranış değişikliği", "olası kullanım"]


# ---------------------------------------------------------------------------
# Hedef dışı değişiklik denetimi
# ---------------------------------------------------------------------------

BEFORE = """import { a } from "demo";
import {
  b,
} from "demo";

const x = a.old();

function other() {
  return b;
}
"""


def test_hedef_deyim_ve_importlar_serbest():
    after = BEFORE.replace("a.old()", "a.fresh()").replace('import { a } from "demo";',
                                                          'import { a, c } from "demo";')
    assert outside_changes(BEFORE, after, [(6, 6), (2, 4)]) == []


def test_uste_import_eklemek_serbest():
    after = 'import OpenAI from "openai";\n' + BEFORE.replace("a.old()", "a.fresh()")
    assert outside_changes(BEFORE, after, [(6, 6)]) == []


def test_bos_satir_silinmesi_serbest():
    after = BEFORE.replace("} from \"demo\";\n\n", "} from \"demo\";\n")
    assert outside_changes(BEFORE, after, [(6, 6), (2, 4)]) == []


def test_hedef_disi_degisiklik_yakalanir():
    after = BEFORE.replace("return b;", "return b + 1;")
    assert outside_changes(BEFORE, after, [(6, 6), (2, 4)]) == [9]


# ---------------------------------------------------------------------------
# Üretici (sahte çalıştırıcı ve sahte LLM)
# ---------------------------------------------------------------------------


class FakeRunner:
    """Kod yerine basit bir metin değişikliği yapar: '.old(' -> '.fresh('."""

    def __init__(self, error="", outside=False):
        self.calls = []
        self.error, self.outside = error, outside

    def __call__(self, files, *, code="", template="", params=None, cache=None):
        self.calls.append((template or "code", [f["path"] for f in files]))
        runs = []
        for item in files:
            text = item["text"].replace(".old(", ".fresh(")
            if self.outside:
                text = text.replace("console.log(x)", "console.log(x, 1)")
            allowed = [(line, line) for line, _ in item["targets"]]
            runs.append(FileRun(item["path"], item["text"] if self.error else text,
                                self.error, allowed))
        return runs


class FakeLLM:
    provider, model = "sahte", "test"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def extract(self, system, prompt, schema, **kwargs):
        self.prompts.append(prompt)
        return self.answers.pop(0)


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "proje"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "a.ts").write_text('import { a } from "demo";\nconst x = a.old();\n'
                                         'console.log(x);\n')
    (folder / "src" / "b.ts").write_text('import { a } from "demo";\n\nlet y = a.old(1);\n')
    return folder


def usages_for(ch):
    return [usage(ch, "src/a.ts", 2, 13), usage(ch, "src/b.ts", 3, 11)]


def test_llm_kodu_uygulanir_ve_onbellege_yazilir(project, tmp_path):
    ch = change("demo.A.old", ChangeKind.SIGNATURE)
    llm = FakeLLM({"can_fix": True, "code": GOOD, "explanation": "ad değişti"})
    runner = FakeRunner()
    generator = NodeCodemodGenerator(cache=tmp_path / "cache", runner=runner)
    fixes = generator.generate_and_apply(project, usages_for(ch), llm=lambda: llm)
    result = generator.results[0]
    assert (result.status, result.origin, result.applied) == ("ready", "llm", 2)
    assert sorted(generator.sources) == ["src/a.ts", "src/b.ts"]
    assert "a.fresh()" in generator.sources["src/a.ts"][1]
    assert len(fixes) == 2
    path = Path(result.codemod_path)
    assert path.suffix == ".js" and path.read_text().startswith("// Code Update Bot codemod")
    # proje dosyaları değişmedi
    assert "a.old()" in (project / "src" / "a.ts").read_text()

    # ikinci çalıştırma: önbellekten, LLM'e sorulmaz
    again = NodeCodemodGenerator(cache=tmp_path / "cache", runner=FakeRunner())
    again.generate_and_apply(project, usages_for(ch),
                             llm=lambda: pytest.fail("LLM çağrılmamalı"))
    assert again.results[0].cached is True and again.results[0].status == "ready"


def test_reddi_sorgulanir_sonra_elle(project, tmp_path):
    ch = change("demo.A.old")
    llm = FakeLLM({"can_fix": False, "explanation": "yerine bir şey yok"},
                  {"can_fix": False, "explanation": "gerçekten yok"})
    generator = NodeCodemodGenerator(cache=tmp_path, runner=FakeRunner())
    generator.generate_and_apply(project, usages_for(ch), llm=lambda: llm)
    assert generator.results[0].status == "manual"
    assert "Reconsider" in llm.prompts[1]
    assert generator.results[0].explanation == "gerçekten yok"


def test_guvensiz_kod_geri_beslenir(project, tmp_path):
    ch = change("demo.A.old")
    llm = FakeLLM({"can_fix": True, "code": "function transform(f, c) { process.exit(); }",
                   "explanation": "x"},
                  {"can_fix": True, "code": GOOD, "explanation": "düzeltildi"})
    generator = NodeCodemodGenerator(cache=tmp_path, runner=FakeRunner())
    generator.generate_and_apply(project, usages_for(ch), llm=lambda: llm)
    assert generator.results[0].status == "ready"
    assert "İzin verilmeyen ad(lar): process" in llm.prompts[1]


def test_hedef_disi_degisiklik_reddedilir(project, tmp_path):
    ch = change("demo.A.old")
    llm = FakeLLM({"can_fix": True, "code": GOOD, "explanation": "x"},
                  {"can_fix": True, "code": GOOD, "explanation": "x"})
    generator = NodeCodemodGenerator(cache=tmp_path, runner=FakeRunner(outside=True))
    generator.generate_and_apply(project, usages_for(ch), llm=lambda: llm)
    result = generator.results[0]
    assert result.status == "failed"
    assert "hedef deyimlerin dışında" in result.error
    assert generator.sources == {}


def test_llm_yoksa_needs_llm_ama_sablon_calisir(project, tmp_path):
    route = change("express.route-path", ChangeKind.BEHAVIOR, package="express")
    removed = change("demo.A.old")
    usages = [usage(route, "src/a.ts", 2, 13), *usages_for(removed)]
    runner = FakeRunner()
    generator = NodeCodemodGenerator(cache=tmp_path, runner=runner)
    generator.generate_and_apply(project, usages, llm=None)
    statuses = {r.change.symbol: r.status for r in generator.results}
    assert statuses == {"express.route-path": "ready", "demo.A.old": "needs_llm"}
    assert runner.calls == [("route-pattern", ["src/a.ts"])]


def test_onceki_birim_satir_kaydirinca_hedefler_eslenir(project, tmp_path):
    """İlk birim dosyanın başına satır ekler; ikinci birimin hedefi bir satır aşağı kayar."""
    first, second = change("demo.A.first"), change("demo.B.old")

    class ShiftingRunner(FakeRunner):
        def __call__(self, files, *, code="", template="", params=None, cache=None):
            if "first" in code:
                return [FileRun(f["path"], "// yeni\n" + f["text"], "", [(1, 1)]) for f in files]
            self.calls.append([f["targets"] for f in files])
            return super().__call__(files, code=code)

    llm = FakeLLM({"can_fix": True, "code": GOOD.replace("old", "first"), "explanation": "x"},
                  {"can_fix": True, "code": GOOD, "explanation": "y"})
    runner = ShiftingRunner()
    generator = NodeCodemodGenerator(cache=tmp_path, runner=runner)
    generator.generate_and_apply(project, [usage(first, "src/a.ts", 1, 10),
                                           usage(second, "src/a.ts", 2, 13)],
                                 llm=lambda: llm)
    assert [[[3, 13]]] in runner.calls  # 2. satır -> 3. satır
    assert generator.sources["src/a.ts"][1].startswith("// yeni\n")


def test_baska_dosyanin_hedefleri_kaymaz(project, tmp_path):
    """İlk birim a.ts'nin başına satır ekler; ikinci birimin b.ts'deki hedefi kaymamalı ve
    çakışma sayılmamalı (opencommit, 7 Aralık: 9/9 ve 4/4 kullanım yanlışlıkla çakışmaydı)."""
    first, second = change("demo.A.first"), change("demo.B.old")

    class Runner(FakeRunner):
        def __call__(self, files, *, code="", template="", params=None, cache=None):
            if "first" in code:
                return [FileRun(f["path"], "// yeni\n// ikinci\n" + f["text"], "", [(1, 1)])
                        for f in files]
            self.calls.append([f["targets"] for f in files])
            return super().__call__(files, code=code)

    llm = FakeLLM({"can_fix": True, "code": GOOD.replace("old", "first"), "explanation": "x"},
                  {"can_fix": True, "code": GOOD, "explanation": "y"})
    runner = Runner()
    generator = NodeCodemodGenerator(cache=tmp_path, runner=runner)
    generator.generate_and_apply(project, [usage(first, "src/a.ts", 1, 10),
                                           usage(second, "src/b.ts", 3, 11)], llm=lambda: llm)
    result = {r.change.symbol: r for r in generator.results}["demo.B.old"]
    assert (result.applied, result.conflicts) == (1, 0)
    assert [[[3, 11]]] in runner.calls


# ---------------------------------------------------------------------------
# Gerçek çalıştırıcı (ts-morph); node gerekir
# ---------------------------------------------------------------------------

needs_node = pytest.mark.skipif(shutil.which("node") is None or shutil.which("npm") is None,
                                reason="node/npm kurulu değil")


@pytest.fixture(scope="module")
def cache(tmp_path_factory):
    return tmp_path_factory.mktemp("cache")


ROUTES = """import express from "express";
const app = express();
app.get("*", handler);
app.get('/files/:name?', handler);
app.get("/api/*", handler);
app.get("/user/:id(\\\\d+)", handler);
"""


@needs_node
def test_yol_kalibi_sablonu(cache):
    files = [{"path": "app.ts", "text": ROUTES, "targets": [[3, 9], [4, 9], [5, 9]]}]
    run = run_codemod(files, template="route-pattern", cache=cache)[0]
    assert run.error == ""
    assert 'app.get("/{*splat}", handler);' in run.text
    assert "app.get('/files{/:name}', handler);" in run.text  # tırnak korunur
    assert 'app.get("/api/{*splat}", handler);' in run.text
    # düzenli ifade grubu: otomatik çevrilemez
    bad = run_codemod([{"path": "app.ts", "text": ROUTES, "targets": [[6, 9]]}],
                      template="route-pattern", cache=cache)[0]
    assert "elle düzeltilmeli" in bad.error and bad.text == ROUTES


@needs_node
def test_uye_adi_sablonu(cache):
    text = "res.sendfile(path);\nother.sendfile(x);\n"
    run = run_codemod([{"path": "a.js", "text": text, "targets": [[1, 5]]}],
                      template="rename-member", params={"from": "sendfile", "to": "sendFile"},
                      cache=cache)[0]
    assert run.text == "res.sendFile(path);\nother.sendfile(x);\n"  # sadece hedef


@needs_node
def test_llm_kodu_ve_yardimcilar(cache):
    code = """function transform(file, ctx) {
  for (const call of file.getDescendantsOfKind(ctx.SyntaxKind.CallExpression)) {
    if (call.wasForgotten() || !ctx.isTarget(call)) continue;
    const callee = call.getExpression();
    if (ctx.Node.isPropertyAccessExpression(callee)) {
      callee.getNameNode().replaceWithText("chat.completions.create");
    }
  }
  ctx.removeNamedImport("openai", "OpenAIApi");
  ctx.addDefaultImport("openai", "OpenAI");
}
"""
    check_code(code)
    text = ('import { OpenAIApi } from "openai";\n'
            'async function f(api) {\n  return api.createChatCompletion({});\n}\n')
    run = run_codemod([{"path": "a.ts", "text": text, "targets": [[3, 14]]}], code=code,
                      cache=cache)[0]
    assert run.error == ""
    assert "api.chat.completions.create({})" in run.text
    assert 'import OpenAI from "openai";' in run.text
    assert "OpenAIApi" not in run.text  # kullanılmayan import kaldırıldı
    assert (3, 3) in run.allowed


@needs_node
def test_kum_havuzu_kacisi_izin_modeline_takilir(cache, tmp_path):
    """Statik denetim atlatılsa bile (burada doğrudan çalıştırıcıya veriliyor) süreç dosya
    yazamaz ve alt süreç başlatamaz."""
    target = tmp_path / "kacis.txt"
    code = ("function transform(f, c) { const p = f.constructor.constructor('return process')();"
            f" p.getBuiltinModule('fs').writeFileSync({str(target)!r}, 'x'); }}")
    run = run_codemod([{"path": "a.ts", "text": "x.y();\n", "targets": [[1, 3]]}], code=code,
                      cache=cache)[0]
    assert run.error and not target.exists()
