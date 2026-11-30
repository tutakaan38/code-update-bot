"""LLM istemcileri: Claude API ve Ollama (yerel model).

Her istemci tek bir iş yapar: bir metin ve bir JSON şeması alır, şemaya uyan bir JSON
nesnesi döndürür.
    - Claude API: "zorunlu araç kullanımı" (tool_choice) ile model cevabını mutlaka verilen
      şemadaki aracı çağırarak verir; serbest metin dönmez. Zorunlu araç kullanımını kabul
      etmeyen modellerde (400, ör. claude-sonnet-5-5) istemci "structured outputs"a geçer:
      cevap metni doğrudan JSON şemasına bağlanır (output_config.format).
    - Ollama: 'format' alanına JSON şeması verilir.

Hangi sağlayıcı kullanılacak (öncelik sırasıyla):
    1. Komut satırı:      --llm anthropic|ollama   --model <ad>
    2. Ortam değişkenleri: CODE_UPDATE_BOT_LLM, CODE_UPDATE_BOT_MODEL
    3. Varsayılan:         anthropic; model işe göre:
                             sürüm notu analizi (metinden liste çıkarma): claude-haiku-5-5
                             kod yazma (codemod, doğrulama düzeltmesi, test girdisi):
                             claude-sonnet-5-5 (küçük model geçişi "elle düzeltilmeli" diye
                             bırakıyordu)

Claude için ANTHROPIC_API_KEY ortam değişkeni gerekir. Anahtar asla dosyaya veya
önbelleğe yazılmaz.

Ek kütüphane gerektirmez: Python'un yerleşik urllib modülü kullanılır.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Protocol

DEFAULT_PROVIDER = "anthropic"
DEFAULT_MODELS = {"anthropic": "claude-haiku-5-5", "ollama": "llama3.1:8b"}
# Kod yazan işler (codemod, doğrulama döngüsü, diferansiyel test stratejileri) için
CODE_MODELS = {"anthropic": "claude-sonnet-5-5", "ollama": "llama3.1:8b"}
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
RETRY_STATUS = {429, 500, 502, 503, 529}  # hız sınırı ve geçici sunucu hataları
DEFAULT_TOOL = "record_changes"
DEFAULT_TOOL_DESCRIPTION = "Record the breaking changes found in the text."


class LLMError(RuntimeError):
    """LLM çağrısı yapılamadı (yapılandırma eksik, ağ hatası, geçersiz cevap)."""


class LLMClient(Protocol):
    provider: str
    model: str

    def extract(self, system: str, prompt: str, schema: dict, *, tool: str = ...,
                description: str = ...) -> dict:
        """Şemaya uyan bir JSON nesnesi döndürür. tool/description: Claude'daki aracın adı ve
        açıklaması (sürüm notu analizi: record_changes, codemod: write_codemod)."""
        ...


def _post_json(url: str, body: dict, headers: dict, timeout: float) -> dict:
    """JSON gönderir, JSON alır. Geçici hatalarda birkaç kez bekleyip tekrar dener."""
    data = json.dumps(body).encode("utf-8")
    for attempt in range(4):
        request = urllib.request.Request(
            url, data=data, headers={"content-type": "application/json", **headers}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")[:300]
            if error.code in RETRY_STATUS and attempt < 3:
                time.sleep(2 ** attempt * 2)
                continue
            if error.code == 401:
                raise LLMError("API anahtarı geçersiz (401). ANTHROPIC_API_KEY'i kontrol edin.") \
                    from error
            raise LLMError(f"LLM isteği başarısız ({error.code}): {detail}") from error
        except OSError as error:
            if attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise LLMError(f"LLM sunucusuna ulaşılamadı: {error}") from error
    raise LLMError("LLM isteği tekrar denemelere rağmen başarısız.")


class AnthropicClient:
    provider = "anthropic"

    def __init__(self, api_key: str, model: str = DEFAULT_MODELS["anthropic"],
                 timeout: float = 120):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.json_mode = False  # zorunlu araç kullanımı reddedilince True (structured outputs)

    def build_request(self, system: str, prompt: str, schema: dict, *,
                      tool: str = DEFAULT_TOOL, description: str = DEFAULT_TOOL_DESCRIPTION) -> dict:
        return {
            "model": self.model,
            "max_tokens": 8192,
            # temperature gönderilmiyor: yeni Claude modelleri bu parametreyi
            # reddediyor (400). Tekrarlanabilirliği LLM önbelleği sağlıyor.
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "tools": [{"name": tool, "description": description, "input_schema": schema}],
            "tool_choice": {"type": "tool", "name": tool},
        }

    def build_json_request(self, system: str, prompt: str, schema: dict) -> dict:
        """Zorunlu araç kullanımını desteklemeyen modeller için: cevap metni doğrudan şemaya
        bağlanır (structured outputs, output_config.format)."""
        return {
            "model": self.model,
            "max_tokens": 8192,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {"format": {"type": "json_schema", "schema": strict_schema(schema)}},
        }

    def extract(self, system: str, prompt: str, schema: dict, *, tool: str = DEFAULT_TOOL,
                description: str = DEFAULT_TOOL_DESCRIPTION) -> dict:
        headers = {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION}
        if not self.json_mode:
            try:
                response = _post_json(
                    ANTHROPIC_URL,
                    self.build_request(system, prompt, schema, tool=tool,
                                       description=description),
                    headers, self.timeout)
            except LLMError as error:
                # Bazı modeller tool_choice "tool"/"any" kabul etmiyor (400): JSON çıktısına geç
                if "tool_choice" not in str(error):
                    raise
                self.json_mode = True
            else:
                _check_stop(response)
                for block in response.get("content", []):
                    if block.get("type") == "tool_use":
                        return block.get("input", {})
                raise LLMError("Claude beklenen yapıda cevap vermedi (tool_use bloğu yok).")
        response = _post_json(ANTHROPIC_URL, self.build_json_request(system, prompt, schema),
                              headers, self.timeout)
        _check_stop(response)
        text = "".join(block.get("text", "") for block in response.get("content", [])
                       if block.get("type") == "text")
        try:
            return from_strict(json.loads(text), schema)
        except json.JSONDecodeError as error:
            raise LLMError("Claude geçerli JSON döndürmedi.") from error


def _check_stop(response: dict) -> None:
    reason = response.get("stop_reason")
    if reason == "max_tokens":
        raise LLMError("Claude'un cevabı uzunluk sınırında kesildi (max_tokens).")
    if reason == "refusal":
        raise LLMError("Claude isteği yanıtlamayı reddetti.")


# Structured outputs JSON Schema'nın bir alt kümesini kabul ediyor: her nesnede
# additionalProperties false olmalı, sözlük (anahtarı serbest nesne) yok, sayı/uzunluk sınırları
# yok. Botun şemaları bu biçime çevrilir; cevap geri çevrilir (sözlükler [{key, value}] olarak
# gelir).
UNSUPPORTED_KEYWORDS = ("minimum", "maximum", "minLength", "maxLength")


def _is_map(schema: dict) -> bool:
    return schema.get("type") == "object" and isinstance(schema.get("additionalProperties"),
                                                          dict)


def strict_schema(schema: dict) -> dict:
    if not isinstance(schema, dict):
        return schema
    if _is_map(schema):
        return {"type": "array", "items": {
            "type": "object",
            "properties": {"key": {"type": "string"},
                           "value": strict_schema(schema["additionalProperties"])},
            "required": ["key", "value"], "additionalProperties": False}}
    out = {k: v for k, v in schema.items() if k not in UNSUPPORTED_KEYWORDS}
    if "properties" in out:
        out["properties"] = {k: strict_schema(v) for k, v in out["properties"].items()}
        out["additionalProperties"] = False
        # Bütün alanlar zorunlu: isteğe bağlı alanı model atlayabiliyor (codemod cevabında
        # can_fix=true ama "code" yok). Gereksizse boş değer ("", []) verir.
        out["required"] = list(out["properties"])
    if "items" in out:
        out["items"] = strict_schema(out["items"])
    return out


def from_strict(value, schema: dict):
    """strict_schema ile çevrilmiş şemaya göre gelen cevabı asıl şemanın biçimine döndürür."""
    if not isinstance(schema, dict):
        return value
    if _is_map(schema) and isinstance(value, list):
        return {str(item.get("key")): from_strict(item.get("value"),
                                                  schema["additionalProperties"])
                for item in value if isinstance(item, dict)}
    if isinstance(value, dict) and "properties" in schema:
        return {k: from_strict(v, schema["properties"].get(k, {})) for k, v in value.items()}
    if isinstance(value, list) and "items" in schema:
        return [from_strict(v, schema["items"]) for v in value]
    return value


class OllamaClient:
    provider = "ollama"

    def __init__(self, model: str = DEFAULT_MODELS["ollama"], host: str | None = None,
                 timeout: float = 600):
        self.model = model
        self.host = (host or os.environ.get("OLLAMA_HOST") or "http://localhost:11434").rstrip("/")
        self.timeout = timeout

    def extract(self, system: str, prompt: str, schema: dict, *, tool: str = DEFAULT_TOOL,
                description: str = DEFAULT_TOOL_DESCRIPTION) -> dict:
        # Ollama'da araç yok: şema doğrudan 'format' ile verilir; tool/description kullanılmaz
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": prompt}],
            "format": schema,
            "stream": False,
            "options": {"temperature": 0},
        }
        response = _post_json(f"{self.host}/api/chat", body, {}, self.timeout)
        try:
            return json.loads(response["message"]["content"])
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise LLMError("Ollama geçerli JSON döndürmedi.") from error


def client_from_settings(provider: str | None = None, model: str | None = None,
                         purpose: str = "notes") -> LLMClient:
    """Komut satırı ve ortam değişkenlerine göre istemciyi oluşturur. purpose: "notes" (sürüm
    notu analizi) ya da "code" (kod yazan işler); sadece varsayılan modeli belirler."""
    provider = (provider or os.environ.get("CODE_UPDATE_BOT_LLM") or DEFAULT_PROVIDER).lower()
    defaults = CODE_MODELS if purpose == "code" else DEFAULT_MODELS
    model = model or os.environ.get("CODE_UPDATE_BOT_MODEL") or defaults.get(provider)
    if provider == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise LLMError(
                "Sürüm notlarını analiz etmek için bir LLM gerekiyor ama ANTHROPIC_API_KEY "
                "tanımlı değil.\n"
                "  Claude için:        export ANTHROPIC_API_KEY=...\n"
                "  Yerel model için:   --llm ollama --model llama3.1:8b  (Ollama kurulu olmalı)"
            )
        return AnthropicClient(key, model)
    if provider == "ollama":
        return OllamaClient(model)
    raise LLMError(f"Bilinmeyen LLM sağlayıcısı: {provider} (anthropic veya ollama olmalı)")
