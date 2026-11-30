"""LLM istemcisi testleri. Gerçek ağa çıkılmaz; HTTP katmanı sahtesiyle değiştirilir."""

import io
import json
import urllib.error

import pytest

from code_update_bot.core import llm
from code_update_bot.core.llm import (
    AnthropicClient,
    LLMError,
    OllamaClient,
    client_from_settings,
)

SCHEMA = {"type": "object", "properties": {"changes": {"type": "array"}}, "required": ["changes"]}


def test_claude_istegi_zorunlu_arac_kullanir():
    body = AnthropicClient("anahtar", "claude-haiku-5-5").build_request("sistem", "metin", SCHEMA)
    assert body["model"] == "claude-haiku-5-5"
    assert "temperature" not in body  # yeni modeller bu parametreyi reddediyor
    assert body["tools"][0]["input_schema"] == SCHEMA
    assert body["tool_choice"] == {"type": "tool", "name": body["tools"][0]["name"]}


def test_claude_cevabindaki_arac_girdisi_okunur(monkeypatch):
    sent = {}

    def fake_post(url, body, headers, timeout):
        sent.update(url=url, headers=headers)
        return {"content": [{"type": "text", "text": "..."},
                            {"type": "tool_use", "name": "record_changes",
                             "input": {"changes": [{"kind": "removed"}]}}]}

    monkeypatch.setattr(llm, "_post_json", fake_post)
    result = AnthropicClient("gizli", "m").extract("s", "p", SCHEMA)
    assert result == {"changes": [{"kind": "removed"}]}
    assert sent["headers"]["x-api-key"] == "gizli"
    assert sent["headers"]["anthropic-version"] == llm.ANTHROPIC_VERSION


def test_ollama_json_cevabi_okunur(monkeypatch):
    monkeypatch.setattr(llm, "_post_json", lambda *a: {"message": {"content": '{"changes": []}'}})
    assert OllamaClient("llama3.1:8b", host="http://x").extract("s", "p", SCHEMA) == {"changes": []}


def test_anahtar_yoksa_yol_gosteren_hata(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CODE_UPDATE_BOT_LLM", raising=False)
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY") as error:
        client_from_settings()
    assert "ollama" in str(error.value)  # yerel model seçeneği de söyleniyor


def test_saglayici_ve_model_secimi(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("CODE_UPDATE_BOT_MODEL", "claude-sonnet-5-5")
    client = client_from_settings()
    assert client.provider == "anthropic" and client.model == "claude-sonnet-5-5"
    assert client_from_settings("ollama", "qwen").model == "qwen"


def test_gecici_hatada_tekrar_dener(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, 529, "overloaded", {},
                                         io.BytesIO(b"{}"))
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    assert llm._post_json("https://x", {}, {}, 1) == {"ok": True}
    assert len(calls) == 2


def test_gecersiz_anahtar_anlasilir_mesaj(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LLMError, match="geçersiz"):
        llm._post_json("https://x", {}, {}, 1)


# --- zorunlu araç kullanımını kabul etmeyen modeller (claude-sonnet-5-5: 400) -------------------

STRATEJI_SEMASI = {
    "type": "object",
    "properties": {"testable": {"type": "boolean"},
                   "strategies": {"type": "object", "additionalProperties": {"type": "string"}}},
    "required": ["testable"],
}


def test_tool_choice_reddedilince_json_ciktisina_gecer(monkeypatch):
    istekler = []

    def fake_post(url, body, headers, timeout):
        istekler.append(body)
        if "tool_choice" in body:
            raise LLMError('LLM isteği başarısız (400): {"message":"tool_choice: type \\"tool\\" '
                           'and \\"any\\" are not supported for this model."}')
        cevap = {"testable": True, "strategies": [{"key": "x", "value": "st.integers()"}]}
        return {"stop_reason": "end_turn",
                "content": [{"type": "text", "text": json.dumps(cevap)}]}

    monkeypatch.setattr(llm, "_post_json", fake_post)
    istemci = AnthropicClient("k", "claude-sonnet-5-5")
    assert istemci.extract("s", "p", STRATEJI_SEMASI) == {
        "testable": True, "strategies": {"x": "st.integers()"}}  # sözlük geri çevrildi
    sema = istekler[1]["output_config"]["format"]["schema"]
    assert sema["additionalProperties"] is False
    assert sema["properties"]["strategies"]["type"] == "array"
    # ikinci çağrı doğrudan JSON çıktısıyla gider (tekrar 400 almaz)
    istemci.extract("s", "p", STRATEJI_SEMASI)
    assert len(istekler) == 3 and "tool_choice" not in istekler[2]


def test_baska_400_hatasi_gizlenmez(monkeypatch):
    def fake_post(*a):
        raise LLMError("LLM isteği başarısız (400): invalid model")

    monkeypatch.setattr(llm, "_post_json", fake_post)
    with pytest.raises(LLMError, match="invalid model"):
        AnthropicClient("k", "m").extract("s", "p", SCHEMA)


def test_kesilen_cevap_hata_verir(monkeypatch):
    istemci = AnthropicClient("k", "m")
    istemci.json_mode = True
    monkeypatch.setattr(llm, "_post_json", lambda *a: {"stop_reason": "max_tokens",
                                                       "content": [{"type": "text", "text": "{"}]})
    with pytest.raises(LLMError, match="max_tokens"):
        istemci.extract("s", "p", SCHEMA)


def test_json_semasinda_butun_alanlar_zorunlu():
    sema = llm.strict_schema({"type": "object", "properties": {"a": {"type": "string"},
                                                               "b": {"type": "string"}},
                              "required": ["a"]})
    assert sema["required"] == ["a", "b"] and sema["additionalProperties"] is False
