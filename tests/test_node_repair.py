"""Node doğrulama döngüsü: hataların konumu (tsc, yığın izi) ve codemod onarımı.

Onarım testleri gerçek çalıştırıcıyı (js/codemod.ts, ts-morph) ve sahte bir LLM'i kullanır;
doğrulama sonucu elle kurulur (tsc ve testler çalıştırılmaz). Senaryo opencommit'teki gibi:
openai codemod'u çağrıyı düzeltir ama tsc sonucun tipinde yeni hatalar bulur.
"""

import shutil
from pathlib import Path

import pytest

from code_update_bot.ecosystems.node.codemod import NodeCodemodGenerator
from code_update_bot.ecosystems.node.repair import (
    collect_problems,
    is_test_file,
    source_files,
    stack_frames,
)
from code_update_bot.models import (
    Change,
    ChangeKind,
    TestRun,
    Usage,
    VerificationResult,
)

# ---------------------------------------------------------------------------
# Sorunların konumu
# ---------------------------------------------------------------------------


def test_test_dosyasi_tanima():
    for path in ("src/a.test.ts", "src/a.spec.js", "src/__tests__/a.ts", "test/a.js",
                 "tests/unit/a.mjs"):
        assert is_test_file(path), path
    for path in ("src/a.ts", "src/testing.ts", "lib/contest.js"):
        assert not is_test_file(path), path


def test_yigin_izi_proje_cercevelerine_cevrilir(tmp_path):
    root = tmp_path / "kopya"
    message = (
        "TypeError: Cannot read properties of undefined (reading 'choices')\n"
        f"    at ask ({root}/src/ai.ts:4:30)\n"
        f"    at Object.<anonymous> ({root}/node_modules/openai/core.js:10:2)\n"
        f"    at {root}/src/ai.test.ts:7:11\n"
        "    at /baska/yer/x.js:1:1\n")
    # dıştan içe: test -> proje kodu (node_modules ve proje dışı atlanır)
    assert stack_frames(message, root) == [("src/ai.test.ts", 7), ("src/ai.ts", 4)]
    # ts-jest derleme hatası (göreli yol) en derin çerçevedir
    diag = ("src/ai.ts:12:5 - error TS2339: Property 'data' does not exist\n"
            "src/ai.ts:30:1 - error TS2304: Cannot find name 'x'\n")
    assert stack_frames(diag, root) == [("src/ai.ts", 30), ("src/ai.ts", 12)]  # ilki en derin


def test_sorunlar_tsc_ve_testlerden_toplanir():
    after = TestRun("yeni sürüm + düzeltme")
    after.error_lines["src/ai.test.ts::ask"] = "TypeError: Cannot read 'choices'"
    after.messages["src/ai.test.ts::ask"] = "TypeError: ...\n at ask"
    after.frames["src/ai.test.ts::ask"] = [("src/ai.test.ts", 7), ("src/ai.ts", 4)]
    result = VerificationResult(
        success=False, output="", after=after, regressions=["src/ai.test.ts::ask"],
        still_failing=[("tsc: src/azure.ts:69: TS2322 Type 'string | null' is not "
                       "assignable to type 'string'.")],
        type_errors_added=[("src/openAi.ts:73: TS2353 Object literal may only specify known "
                           "properties, and 'basePath' does not exist.")])
    problems = collect_problems(result)
    assert [(p.kind, p.file, p.line, p.regression) for p in problems] == [
        ("test", "src/ai.ts", 4, True),  # test dosyası değil, çağırdığı kod
        ("type", "src/openAi.ts", 73, True),  # düzeltmenin getirdiği tip hatası önce
        ("type", "src/azure.ts", 69, False),
    ]
    assert problems[1].error.startswith("TS2353 ")


def test_coken_dosyanin_testleri_dosyanin_hatasini_alir():
    after = TestRun("sonra")
    after.error_lines["src/a.test.ts"] = "● Test suite failed to run"
    after.frames["src/a.test.ts"] = [("src/llm.ts", 4)]
    result = VerificationResult(success=False, output="", after=after,
                                still_failing=["src/a.test.ts", "src/a.test.ts::x",
                                               "src/a.test.ts::y"])
    (problem,) = collect_problems(result)
    assert (problem.file, problem.line, len(problem.tests)) == ("src/llm.ts", 4, 3)


def test_kaynak_dosyalari(tmp_path):
    for path in ("src/a.ts", "src/b.d.ts", "node_modules/x/i.js", "dist/a.js", ".git/h.js",
                 "README.md", "lib/c.mjs"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("")
    assert [p.relative_to(tmp_path).as_posix() for p in source_files(tmp_path)] == \
        ["lib/c.mjs", "src/a.ts"]


# ---------------------------------------------------------------------------
# Onarım (gerçek çalıştırıcı, sahte LLM)
# ---------------------------------------------------------------------------

needs_node = pytest.mark.skipif(shutil.which("node") is None or shutil.which("npm") is None,
                                reason="node/npm kurulu değil")

SOURCE = """import { OpenAIApi } from "openai";

export async function ask(api: OpenAIApi): Promise<string> {
  const res = await api.createChatCompletion({ model: "m", messages: [] });
  const text: string = res.data.choices[0].message.content;
  return text;
}
"""

FIRST = """function transform(file, ctx) {
  for (const access of file.getDescendantsOfKind(ctx.SyntaxKind.PropertyAccessExpression)) {
    if (access.wasForgotten() || !ctx.isTarget(access)) continue;
    if (access.getName() === "createChatCompletion")
      access.getNameNode().replaceWithText("chat.completions.create");
  }
}
"""

# İlk codemod'un onarılmış hali: çağrı + tip açıklaması
REPAIRED = """function transform(file, ctx) {
  for (const access of file.getDescendantsOfKind(ctx.SyntaxKind.PropertyAccessExpression)) {
    if (access.wasForgotten() || !ctx.isTarget(access)) continue;
    if (access.getName() === "createChatCompletion")
      access.getNameNode().replaceWithText("chat.completions.create");
  }
  for (const p of file.getDescendantsOfKind(ctx.SyntaxKind.Parameter)) {
    const t = p.getTypeNode();
    if (t && t.getText() === "OpenAIApi" && ctx.onTargetLine(p)) p.setType("OpenAI");
  }
}
"""

# Doğrulamadan doğan yeni birim: res.data.choices -> res.choices, null -> ""
CONTENT = """function transform(file, ctx) {
  for (const s of file.getDescendantsOfKind(ctx.SyntaxKind.VariableStatement)) {
    if (s.wasForgotten() || !ctx.containsTarget(s)) continue;
    for (const d of s.getDeclarations()) {
      const init = d.getInitializer();
      if (init && init.getText().includes(".data.choices"))
        init.replaceWithText(init.getText().replace(".data.choices", ".choices") + ' ?? ""');
    }
  }
}
"""


class FakeLLM:
    provider, model = "sahte", "test"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def extract(self, system, prompt, schema, **kwargs):
        self.prompts.append(prompt)
        return self.answers.pop(0)


def verification(*, still=(), added=()):
    return VerificationResult(success=False, output="", after=TestRun("sonra"),
                              still_failing=list(still), type_errors_added=list(added))


@pytest.fixture
def setup(tmp_path):
    project = tmp_path / "proje"
    (project / "src").mkdir(parents=True)
    (project / "src" / "ai.ts").write_text(SOURCE)
    change = Change(package="openai", old_version="3.3.0", new_version="4.56.0",
                    kind=ChangeKind.REMOVED, symbol="OpenAIApi.createChatCompletion",
                    new_symbol=None, description="", source="api_diff")
    usage = Usage("src/ai.ts", 4, 25, "", change, certain=True, via="call")
    generator = NodeCodemodGenerator(cache=tmp_path / "cache")
    return project, generator, usage


@needs_node
def test_degismemis_satirdaki_hata_yeni_birim_olur(setup):
    project, generator, usage = setup
    llm = FakeLLM({"can_fix": True, "code": FIRST, "explanation": "çağrı"},
                  {"can_fix": True, "code": CONTENT, "explanation": "içerik",
                   "search_pattern": r"\.data\.choices"})
    fixes = generator.generate_and_apply(project, [usage], llm=lambda: llm)
    assert len(fixes) == 1 and "chat.completions.create" in generator.sources["src/ai.ts"][1]
    before = generator.snapshot()

    problems = generator.collect_problems(verification(
        still=[("tsc: src/ai.ts:5: TS2339 Property 'data' does not exist on type "
               "'ChatCompletion'.")]))
    round_, fixes = generator.repair(problems, attempt=2, package="openai",
                                     old_version="3.3.0", new_version="4.56.0")
    assert round_.changed and round_.actions[0].startswith("yeni: openai (doğrulama)")
    after = generator.sources["src/ai.ts"][1]
    assert "api.chat.completions.create(" in after  # ilk codemod korunur
    assert 'const text: string = res.choices[0].message.content ?? "";' in after
    # LLM'e hata, satırın düzeltilmiş hali ve doğrulama kuralları gösterildi
    prompt = llm.prompts[-1]
    assert "TS2339" in prompt and "found by verifying" in prompt
    assert "search_pattern" in prompt

    # En iyi denemeye dönüş
    generator.restore(before)
    assert "res.data.choices" in generator.sources["src/ai.ts"][1]


@needs_node
def test_codemodun_degistirdigi_satir_llme_geri_verilir(setup):
    project, generator, usage = setup
    llm = FakeLLM({"can_fix": True, "code": FIRST, "explanation": "çağrı"},
                  {"can_fix": True, "code": REPAIRED, "explanation": "çağrı ve tip"})
    generator.generate_and_apply(project, [usage], llm=lambda: llm)
    problems = generator.collect_problems(verification(
        added=["src/ai.ts:4: TS2339 Property 'chat' does not exist on type 'OpenAIApi'."]))
    round_, _ = generator.repair(problems, attempt=2, package="openai", old_version="3.3.0",
                                 new_version="4.56.0")
    assert round_.actions[0].startswith("onarıldı: OpenAIApi.createChatCompletion")
    prompt = llm.prompts[-1]
    assert "Code at this line after the codemods: const res = await " \
           "api.chat.completions.create(" in prompt
    assert "Your previous codemod (it was applied)" in prompt
    # Onarılan codemod önbelleğe yazıldı ve yeniden uygulandı
    assert generator.results[0].attempt == 2
    assert generator.results[0].status == "ready"


@needs_node
def test_test_dosyasindaki_hata_test_dosyasini_degistirmez(setup):
    project, generator, usage = setup
    (project / "src" / "ai.test.ts").write_text('import { ask } from "./ai";\n'
                                                "const r = res.data.choices;\n")
    llm = FakeLLM({"can_fix": True, "code": FIRST, "explanation": "çağrı"},
                  {"can_fix": True, "code": CONTENT, "explanation": "içerik",
                   "search_pattern": r"\.data\.choices"})
    generator.generate_and_apply(project, [usage], llm=lambda: llm)
    problems = generator.collect_problems(verification(
        still=["tsc: src/ai.test.ts:2: TS2304 Cannot find name 'res'."]))
    generator.repair(problems, attempt=2, package="openai", old_version="3.3.0",
                     new_version="4.56.0")
    assert "src/ai.test.ts" not in generator.sources  # test dosyası değişmedi
    # arama kalıbı proje kodundaki satırı buldu
    assert "res.choices[0]" in generator.sources["src/ai.ts"][1]


def test_uretici_sozlesmesi():
    generator = NodeCodemodGenerator(cache=Path("/tmp/yok"))
    for name in ("snapshot", "restore", "repair", "collect_problems"):
        assert callable(getattr(generator, name))


# ---------------------------------------------------------------------------
# CLI döngüsü (sahte doğrulayıcı): tsc hatası -> yeni birim -> yeniden doğrulama
# ---------------------------------------------------------------------------


@needs_node
def test_cli_dogrulama_dongusu_node(setup, tmp_path, monkeypatch, capsys):
    import json

    from code_update_bot import cli
    from code_update_bot.core.cache import ENV_VAR
    from code_update_bot.ecosystems import ECOSYSTEMS

    project, _, usage = setup
    (project / "package.json").write_text('{"dependencies": {"openai": "^3.3.0"}}\n')
    answers = [{"can_fix": True, "code": FIRST, "explanation": "çağrı"},
               {"can_fix": True, "code": CONTENT, "explanation": "içerik",
                "search_pattern": r"\.data\.choices"}]
    llm = FakeLLM(*answers)
    monkeypatch.setattr(cli, "client_from_settings", lambda *a, **k: llm)
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "onbellek"))
    calls = []

    def verify(project_dir, changes, **kwargs):
        calls.append(changes)
        text = changes.get("src/ai.ts", "")
        ok = "res.choices" in text
        return VerificationResult(
            success=ok, output="", typecheck="tamam", typechecker="tsc",
            baseline=TestRun("eski", summary="1 passed"), before=TestRun("önce"),
            after=TestRun("sonra", summary="1 passed", outcomes={"t": "passed"}),
            still_failing=[] if ok else [
                ("tsc: src/ai.ts:5: TS2339 Property 'data' does not exist on type "
                "'ChatCompletion'.")])

    monkeypatch.setattr(ECOSYSTEMS["node"].verifier, "verify", verify)
    usages = tmp_path / "etki.json"
    usages.write_text(json.dumps({"package": "openai", "old_version": "3.3.0",
                                  "new_version": "4.56.0", "usages": [usage.to_dict()]}))
    patch = tmp_path / "duzeltme.patch"
    code = cli.main(["codemod", str(project), "openai", "3.3.0", "4.56.0", "--usages",
                     str(usages), "--verify", "--patch", str(patch)])
    output = capsys.readouterr().out
    assert code == 0, output
    assert "Deneme 1: hâlâ kırık 1" in output and "Deneme 2: hâlâ kırık 0" in output
    assert "SONUÇ: DOĞRULANDI" in output
    assert len(calls) == 2
    text = patch.read_text()
    assert "+  const res = await api.chat.completions.create(" in text
    assert '+  const text: string = res.choices[0].message.content ?? "";' in text
    assert '"openai": "^4.56.0"' in text
    assert (project / "src" / "ai.ts").read_text() == SOURCE  # proje değişmedi
