"""Botun bütün adımlarının birbirine aktardığı ortak veri modeli.

Python ve Node tarafı aynı yapıları kullanır; böylece çekirdek (core/)
hangi dille çalıştığını bilmek zorunda kalmaz.

Not: Burada bilerek pydantic yerine dataclass kullanılıyor. Bot pydantic'i
analiz edip yükselteceği için kendi bağımlılığını bozmasın.
"""

import re
from dataclasses import asdict, dataclass, field
from enum import Enum


class ChangeKind(str, Enum):
    """Kütüphanedeki bir değişikliğin türü."""

    REMOVED = "removed"  # API silindi
    RENAMED = "renamed"  # adı değişti veya başka modüle taşındı
    SIGNATURE = "signature"  # parametreleri / dönüş tipi değişti
    DEPRECATED = "deprecated"  # hâlâ çalışıyor ama kullanımdan kaldırıldı
    BEHAVIOR = "behavior"  # imza aynı, davranış değişti (sessiz değişiklik)


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class UpgradeStatus(str, Enum):
    """Bağımlılık dosyasındaki sürüm tanımının yeni sürüme göre durumu."""

    PINNED = "pinned"  # ==1.10.13: tek bir sürüme sabitlenmiş
    BLOCKED = "blocked"  # >=1.8,<2: aralık yeni sürümü dışlıyor, yükseltmek için değişmeli
    UNBOUNDED = "unbounded"  # >=0.8: üst sınır yok, yeni major sürüm sessizce kurulabilir


def _release(version: str) -> tuple[int, int]:
    """'1.10.13' -> (1, 10). Sayı olmayan ekler ('2.0b1', '1.5.0.post1') yok sayılır."""
    parts = [int(m) for m in re.findall(r"\d+", version.split("+")[0])[:2]]
    return (parts + [0, 0])[0], (parts + [0, 0])[1]


@dataclass
class OutdatedDependency:
    """Projede yükseltilebilecek bir bağımlılık."""

    package: str  # "pydantic"
    current: str  # "1.10.13" (UNBOUNDED'da aralığın alt sınırı)
    latest: str  # "2.5.0"
    ecosystem: str  # "python" veya "node"
    declared: str = ""  # dosyada yazan aralık: ">=1.8,<2"
    source: str = ""  # hangi dosyadan: "pyproject.toml"
    status: UpgradeStatus = UpgradeStatus.PINNED

    @property
    def is_major(self) -> bool:
        """Major sürüm atlaması mı? (kırıcı değişiklik ihtimali yüksek)

        0.x sürümlerde minor artış da kırıcı sayılır (semver): 0.14 -> 0.15 major'dır.
        """
        cur, new = _release(self.current), _release(self.latest)
        if cur[0] == 0 and new[0] == 0:
            return cur[1] != new[1]
        return cur[0] != new[0]


@dataclass
class Change:
    """Kütüphanenin iki sürümü arasındaki tek bir değişiklik."""

    package: str
    old_version: str
    new_version: str
    kind: ChangeKind
    symbol: str  # "pydantic.BaseModel.dict"
    new_symbol: str | None  # "pydantic.BaseModel.model_dump"
    description: str
    source: str  # "api_diff", "changelog" veya "api_diff+changelog"
    confidence: float = 1.0  # tahmin içeriyorsa (LLM, sezgisel kural) < 1.0
    evidence: str = ""  # sürüm notundan birebir alıntı (LLM kaynaklı kayıtlarda)

    def to_dict(self) -> dict:
        """JSON'a yazılabilir sözlük (kind metin olarak)."""
        data = asdict(self)
        data["kind"] = self.kind.value
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Change":
        return cls(**{**data, "kind": ChangeKind(data["kind"])})


@dataclass
class Usage:
    """Bir değişikliğin projede kullanıldığı tek bir yer."""

    file: str  # proje köküne göre yol: "src/app/models.py"
    line: int  # 1'den başlar
    column: int  # 1'den başlar (editörlerdeki gibi)
    snippet: str  # "data = user.dict()"
    change: Change
    certain: bool = True  # alıcının tipi bilinmiyorsa False (sadece isim eşleşti)
    covered_by_tests: bool | None = None  # bilinmiyorsa None
    via: str = ""  # import, call, attribute, reference, inheritance, override, decorator
    statement_line: int = 0  # kullanımın içinde bulunduğu deyimin ilk satırı (kapsam için)
    receiver_type: str = ""  # pyright'ın bulduğu alıcı tipi ("User", "Session | None")
    # Olası kullanımlarda aynı isimli üyeye sahip diğer sınıflar: x.get() -> Query.get mi,
    # Session.get mi? Tip bilinene kadar hepsi aday.
    alternatives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["change"] = self.change.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Usage":
        return cls(**{**data, "change": Change.from_dict(data["change"])})


@dataclass
class Fix:
    """Bir codemod'un bir dosyadaki kullanımlara uygulanması (henüz diske yazılmadı)."""

    usages: list[Usage]
    codemod_path: str  # önbellekteki .py dosyası (incelenebilir, düzenlenebilir)
    diff: str  # bu adımın unified diff'i (aynı dosyadaki önceki codemod'ların üstüne)
    verified: bool = False  # Salı: yeni sürümle pyright + pytest geçti mi?
    change: Change | None = None
    file: str = ""  # proje köküne göre yol
    origin: str = ""  # "template" | "llm" | "user" (önbellekte elle düzenlenmiş)


@dataclass
class VerificationResult:
    """Tip kontrolü + test çalıştırmasının sonucu."""

    success: bool
    output: str  # hata varsa LLM'e geri beslenecek çıktı


@dataclass
class RiskReport:
    """PR/MR açıklamasına dönüşecek özet."""

    package: str
    old_version: str
    new_version: str
    changes: list[Change] = field(default_factory=list)
    usages: list[Usage] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    behavior_diffs: list[str] = field(default_factory=list)
    level: RiskLevel = RiskLevel.LOW
