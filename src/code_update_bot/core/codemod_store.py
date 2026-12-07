"""Üretilen codemod'ların önbelleği.

Bir codemod belirli bir PROJEYE değil, belirli bir DEĞİŞİKLİĞE aittir: "pydantic 1.10.13 ->
2.5.3 yükseltmesinde BaseModel.dict -> model_dump". Bu yüzden bir kez üretilen codemod aynı
yükseltmeyi yapan her projede tekrar kullanılır; LLM'e ikinci kez sorulmaz.

Klasör yapısı (okunabilir; elle incelenip düzenlenebilir):

    <önbellek>/codemods/pydantic/1.10.13-2.5.3/
        BaseModel_dict-3f2a9c1e.py      codemod kodu
        BaseModel_dict-3f2a9c1e.json    üst bilgi: değişiklik, kaynak (şablon/LLM), model, tarih

Kodu elle düzenlersen bot bunu fark eder (üst bilgideki özet tutmaz) ve senin sürümünü
"user" kaynağıyla kullanmaya devam eder. Silmek için dosyaları silmek yeterli.

"Düzeltilemez" cevapları da saklanır (can_fix: false): LLM bir kez "bu davranış değişikliği
otomatik düzeltilemez" dediyse aynı soru tekrar ücretlendirilmez.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from packaging.utils import canonicalize_name

from ..models import Change


@dataclass
class StoredCodemod:
    key: str
    origin: str  # "template" | "llm" | "user" (elle düzenlenmiş)
    can_fix: bool
    explanation: str
    code: str = ""
    model: str = ""  # LLM ise hangi model; şablonsa şablon adı
    created: str = ""
    path: str = ""  # .py dosyası (can_fix False ise boş)
    # Doğrulamadan doğan codemod'larda: aynı düzeltmenin gerektiği satırları bulan düzenli
    # ifade (LLM yazar; projedeki diğer yerler bununla hedeflenir)
    pattern: str = ""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CodemodStore:
    def __init__(self, root: Path, suffix: str = ".py", comment: str = "#"):
        # suffix/comment: Node codemod'ları JavaScript (".js", "//")
        self.root = root / "codemods"
        self.suffix = suffix
        self.comment = comment

    @staticmethod
    def key(change: Change, unit: str) -> str:
        """Değişikliğin kimliği. unit: aynı değişiklik için farklı codemod'ları ayırır
        ("template" veya "llm")."""
        identity = [canonicalize_name(change.package), change.old_version, change.new_version,
                    change.kind.value, change.symbol, change.new_symbol or "", unit]
        return _digest("|".join(identity))[:12]

    def _base(self, change: Change, key: str) -> Path:
        # Nokta yok: with_suffix() "BaseModel.dict-<anahtar>" adını noktadan keserdi
        short = "_".join(change.symbol.split(".")[-2:])
        slug = re.sub(r"[^\w-]", "_", short)[:60]
        folder = self.root / canonicalize_name(change.package) / \
            f"{change.old_version}-{change.new_version}"
        return folder / f"{slug}-{key}"

    def load(self, change: Change, unit: str) -> StoredCodemod | None:
        key = self.key(change, unit)
        base = self._base(change, key)
        meta_file = base.with_suffix(".json")
        if not meta_file.exists():
            return None
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        stored = StoredCodemod(**{k: meta[k] for k in StoredCodemod.__dataclass_fields__
                                  if k in meta})
        code_file = base.with_suffix(self.suffix)
        if stored.can_fix:
            if not code_file.exists():
                return None
            stored.code = code_file.read_text(encoding="utf-8")
            if _digest(stored.code) != meta.get("code_sha256"):
                stored.origin = "user"  # elle düzenlenmiş: kullanıcının sürümü geçerli
        return stored

    def save(self, change: Change, unit: str, *, origin: str, can_fix: bool,
             explanation: str, code: str = "", model: str = "",
             pattern: str = "") -> StoredCodemod:
        key = self.key(change, unit)
        base = self._base(change, key)
        base.parent.mkdir(parents=True, exist_ok=True)
        stored = StoredCodemod(key, origin, can_fix, explanation, code, model,
                               datetime.now(UTC).isoformat(timespec="seconds"),
                               str(base.with_suffix(self.suffix)) if can_fix else "", pattern)
        if can_fix:
            c = self.comment
            header = (f"{c} Code Update Bot codemod: {change.symbol} ({change.kind.value})\n"
                      f"{c} {change.package} {change.old_version} -> {change.new_version}\n"
                      f"{c} Kaynak: {origin} {model}\n{c} {explanation}\n\n")
            stored.code = code if code.startswith(f"{c} Code Update Bot") else header + code
            base.with_suffix(self.suffix).write_text(stored.code, encoding="utf-8")
        meta = {**asdict(stored), "code_sha256": _digest(stored.code) if can_fix else "",
                "change": change.to_dict()}
        meta.pop("code")
        base.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        return stored
