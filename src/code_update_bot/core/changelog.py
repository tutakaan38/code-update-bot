"""Sürüm notlarını ve geçiş rehberlerini LLM ile sınıflandırır ve API diff ile birleştirir.

Neden gerekli? API diff kesin ama dar: sadece imzalara bakar. "int artık str'e
dönüştürülmüyor" gibi DAVRANIŞ değişiklikleri imzada görünmez; ancak sürüm notunda yazar.
LLM geniş ama emin değil. İkisi birbirini tamamlar.

Akış:
    1. BÖL         Metin başlıklara göre ~12.000 karakterlik parçalara bölünür.
    2. SOR         Her parça LLM'e gönderilir; LLM şemaya uyan bir liste döndürür:
                   tür, sembol, yerine geçen, Türkçe açıklama ve metinden BİREBİR alıntı.
                   Cevaplar önbelleğe yazılır: aynı parça ikinci kez ücretlendirilmez.
    3. DOĞRULA     Alıntı gerçekten metinde geçmiyorsa kayıt atılır (uydurmaya karşı).
    4. BİRLEŞTİR   LLM'in yazdığı semboller (ör. "BaseModel.dict") gerçek API'de çözülür.
                   API diff'te aynı kayıt varsa zenginleştirilir (yerine geçen, alıntı),
                   yoksa yeni kayıt olarak eklenir.

Bu modül dilden bağımsızdır. Sembol çözme işi ekosisteme özel bir "çözücüye" bırakılır
(Python için griffe ile, bkz. ecosystems/python/api_diff.py).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from ..models import Change, ChangeKind
from .llm import LLMClient
from .notes import NoteDocument

PROMPT_VERSION = 1  # istem değişirse artırılır; eski önbellek kayıtları kullanılmaz
CHUNK_CHARS = 12_000

# Kaynağa göre güven: API diff kesin (1.0); LLM kaydı alıntıyla doğrulanmış olsa da yorum içerir.
CONFIDENCE_VERIFIED_SYMBOL = 0.7  # sembol gerçek API'de bulundu
CONFIDENCE_UNVERIFIED_SYMBOL = 0.5  # sembol API'de bulunamadı (kavram veya yanlış ad olabilir)

SYSTEM_PROMPT = """You read release notes and migration guides of a software library and \
extract changes that can break, or silently change the behavior of, code written for the \
older version. Report ONLY what the given text explicitly states; never use outside knowledge."""

PROMPT_TEMPLATE = """Library: {package}
Upgrade: {old} -> {new}
Source: {title}

Text:
<<<
{text}
>>>

List every change in the text above that can break or alter existing code written for \
{package} {old}. For each change:
- kind:
    removed    = API was removed
    renamed    = API was renamed or moved (new_symbol tells where)
    signature  = parameters, return type or required arguments changed
    behavior   = same API, different runtime behavior (defaults, validation, coercion, ...)
    deprecated = still works but deprecated (new_symbol tells the replacement, if stated)
- symbol: the affected API as a dotted {language} path, as fully qualified as the text allows \
(e.g. "{example}"). If the text does not name a concrete API, use the \
closest class or function that is affected. Skip the change if no API can be named at all.
- new_symbol: the replacement API if the text names one, otherwise null.
- description: ONE short sentence in Turkish explaining the change.
- evidence: copy a short excerpt (max 200 characters) VERBATIM from the text that states \
this change. Do not paraphrase.

Do NOT list: bug fixes, new features, performance improvements, documentation changes, or \
anything that cannot break existing code. Return an empty list if there is nothing relevant."""

SCHEMA = {
    "type": "object",
    "properties": {
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": [k.value for k in ChangeKind]},
                    "symbol": {"type": "string"},
                    "new_symbol": {"type": ["string", "null"]},
                    "description": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["kind", "symbol", "description", "evidence"],
            },
        }
    },
    "required": ["changes"],
}


# ---------------------------------------------------------------------------
# 1. BÖL
# ---------------------------------------------------------------------------


HEADING = re.compile(r"^(#{1,6}\s|\S.*\n[=\-~^\"'`#*+]{3,}\s*$)", re.MULTILINE)


def chunk_text(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Metni mümkünse başlık sınırlarından bölerek en fazla `limit` karakterlik parçalar
    üretir. Tek bir bölüm sınırı aşarsa paragraflardan, o da yetmezse düz bölünür."""
    starts = sorted({0, *(m.start() for m in HEADING.finditer(text))})
    sections = [text[a:b] for a, b in zip(starts, [*starts[1:], len(text)], strict=True)]
    pieces: list[str] = []
    for section in sections:
        if len(section) <= limit:
            pieces.append(section)
            continue
        for paragraph in re.split(r"(?<=\n\n)", section):
            while len(paragraph) > limit:
                pieces.append(paragraph[:limit])
                paragraph = paragraph[limit:]
            pieces.append(paragraph)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > limit:
            chunks.append(current)
            current = ""
        current += piece
    if current.strip():
        chunks.append(current)
    return [c for c in chunks if c.strip()]


# ---------------------------------------------------------------------------
# 2. SOR ve 3. DOĞRULA
# ---------------------------------------------------------------------------


def _normalize(text: str) -> str:
    """Biçimlendirme farklarını yok sayarak karşılaştırma: `x`, **x**, :meth:`x`, boşluklar."""
    text = re.sub(r":[a-z]+:", "", text.lower())
    text = re.sub(r"[`*_~\[\]\"'\\]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def evidence_found(evidence: str, chunk: str) -> bool:
    """LLM'in alıntısı gerçekten metinde geçiyor mu? (uydurmaya karşı)"""
    quote = _normalize(evidence).strip(" .…")
    if len(quote) < 12:
        return False
    source = _normalize(chunk)
    if quote in source:
        return True
    # LLM uzun bir alıntıyı "..." ile kısaltmış olabilir: her parça metinde geçmeli
    parts = [p.strip() for p in re.split(r"\.{3}|…", quote) if len(p.strip()) >= 12]
    return bool(parts) and all(p in source for p in parts)


def _cache_file(cache: Path, llm: LLMClient, key: str) -> Path:
    digest = hashlib.sha256(f"{PROMPT_VERSION}|{llm.provider}|{llm.model}|{key}".encode())
    return cache / "llm" / f"{digest.hexdigest()}.json"


def ask(llm: LLMClient, prompt: str, cache: Path) -> list[dict]:
    """LLM'e sorar; aynı soru daha önce sorulduysa cevabı önbellekten verir."""
    path = _cache_file(cache, llm, prompt)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    result = llm.extract(SYSTEM_PROMPT, prompt, SCHEMA)
    items = result.get("changes", []) if isinstance(result, dict) else []
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return items


def analyze_documents(package: str, old: str, new: str, documents: list[NoteDocument],
                      llm: LLMClient, cache: Path, *, import_name: str | None = None,
                      language: str = "Python", example: str | None = None,
                      progress=None) -> tuple[list[Change], int]:
    """Belgeleri LLM ile sınıflandırır. (doğrulanmış kayıtlar, atılan kayıt sayısı) döner."""
    changes: list[Change] = []
    rejected = 0
    tasks = [(doc, chunk) for doc in documents for chunk in chunk_text(doc.text)]
    for index, (document, chunk) in enumerate(tasks, start=1):
        if progress:
            progress(index, len(tasks), document.title)
        prompt = PROMPT_TEMPLATE.format(
            package=package, old=old, new=new, language=language,
            example=example or f"{import_name or package}.BaseModel.dict",
            title=document.title, text=chunk,
        )
        for item in ask(llm, prompt, cache):
            change = _to_change(item, package, old, new, document.title)
            if change is None or not evidence_found(change.evidence, chunk):
                rejected += 1
                continue
            changes.append(change)
    return _deduplicate(changes), rejected


def _to_change(item: dict, package: str, old: str, new: str, title: str) -> Change | None:
    try:
        kind = ChangeKind(item.get("kind"))
    except ValueError:
        return None
    symbol = str(item.get("symbol") or "").strip().strip("`").removesuffix("()")
    if not symbol:
        return None
    new_symbol = item.get("new_symbol")
    new_symbol = str(new_symbol).strip().strip("`").removesuffix("()") if new_symbol else None
    return Change(
        package=package, old_version=old, new_version=new, kind=kind, symbol=symbol,
        new_symbol=new_symbol or None,
        description=f"{str(item.get('description', '')).strip()} [{title}]",
        source="changelog", confidence=CONFIDENCE_UNVERIFIED_SYMBOL,
        evidence=str(item.get("evidence", "")).strip()[:300],
    )


def _deduplicate(changes: list[Change]) -> list[Change]:
    """Aynı sembol ve tür birden fazla parçada geçebilir (geçiş rehberi ve sürüm notu)."""
    seen: dict[tuple[str, ChangeKind], Change] = {}
    for change in changes:
        key = (change.symbol, change.kind)
        if key not in seen:
            seen[key] = change
        elif not seen[key].new_symbol and change.new_symbol:
            seen[key] = replace(seen[key], new_symbol=change.new_symbol)
    return list(seen.values())


# ---------------------------------------------------------------------------
# 4. BİRLEŞTİR
# ---------------------------------------------------------------------------


class SymbolResolver(Protocol):
    """LLM'in yazdığı sembolü gerçek API yoluna çevirir (ekosisteme özel)."""

    def old(self, symbol: str) -> tuple[str, str] | None:
        """Eski sürümde (görünen yol, asıl yol) ya da bulunamazsa None."""
        ...

    def new(self, symbol: str) -> str | None:
        """Yeni sürümdeki görünen yol ya da None."""
        ...


def merge(api_changes: list[Change], note_changes: list[Change],
          resolver: SymbolResolver) -> tuple[list[Change], dict[str, int]]:
    """LLM kayıtlarını API diff kayıtlarıyla birleştirir.

    - Sembol eski API'de çözülür. Aynı sembolde ve uyumlu türde bir API diff kaydı varsa
      o kayıt ZENGİNLEŞTİRİLİR: eksik 'yerine geçen' doldurulur, alıntı ve açıklama eklenir,
      kaynak 'api_diff+changelog' olur. Güven 1.0 kalır (API diff kesin).
    - Yoksa LLM kaydı yeni kayıt olarak eklenir. Sembol API'de bulunduysa güven 0.7,
      bulunamadıysa 0.5 (davranış değişiklikleri çoğu zaman tek bir sembole bağlı değildir).
    - 'Yerine geçen' sadece yeni API'de gerçekten varsa kabul edilir.
    """
    result = [replace(c) for c in api_changes]
    index: dict[str, list[int]] = {}
    for i, change in enumerate(result):
        index.setdefault(change.symbol, []).append(i)
        resolved = resolver.old(change.symbol)
        if resolved and resolved[1] != change.symbol:
            index.setdefault(resolved[1], []).append(i)

    stats = {"enriched": 0, "added": 0, "unverified": 0}
    for note in note_changes:
        resolved = resolver.old(note.symbol)
        new_symbol = resolver.new(note.new_symbol) if note.new_symbol else None
        if resolved is None:
            stats["added"] += 1
            stats["unverified"] += 1
            result.append(replace(note, new_symbol=new_symbol or note.new_symbol,
                                  description=f"{note.description} (API'de doğrulanamadı)"))
            continue
        visible, canonical = resolved
        candidates = {i for key in (visible, canonical) for i in index.get(key, [])}
        # Önce aynı türdeki kayıt, yoksa uyumlu türdeki: 'validator' notu (deprecated) hem
        # "taşındı" hem "deprecated" kaydıyla eşleşebilir; doğrusu deprecated olandır.
        ordered = sorted(candidates, key=lambda i: (result[i].kind != note.kind, i))
        match = next((result[i] for i in ordered if _compatible(result[i].kind, note.kind)), None)
        if match is not None:
            stats["enriched"] += 1
            if not match.new_symbol and new_symbol:
                match.new_symbol = new_symbol
            match.source = "api_diff+changelog"
            match.evidence = match.evidence or note.evidence
            match.description = f"{match.description} | Sürüm notu: {note.description}"
            continue
        stats["added"] += 1
        result.append(replace(note, symbol=visible, new_symbol=new_symbol,
                              confidence=CONFIDENCE_VERIFIED_SYMBOL))
    return result, stats


def _compatible(api_kind: ChangeKind, note_kind: ChangeKind) -> bool:
    """Aynı değişikliği anlatıyorlar mı? Silindi/taşındı aynı olayın iki yorumu olabilir.
    Davranış değişikliği ise imza değişikliğinden ayrı bir bilgidir; ayrı kayıt olur."""
    if api_kind == note_kind:
        return True
    same_event = {ChangeKind.REMOVED, ChangeKind.RENAMED, ChangeKind.DEPRECATED}
    return api_kind in same_event and note_kind in same_event
