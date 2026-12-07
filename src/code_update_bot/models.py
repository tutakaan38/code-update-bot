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
class DependencyUpdate:
    """Bağımlılık dosyalarında bir paketin sürüm aralığının yeni sürüme taşınması."""

    package: str
    version: str
    files: dict[str, str] = field(default_factory=dict)  # dosya -> yeni içerik
    changes: list[str] = field(default_factory=list)  # "pyproject.toml:29: ^1.6.1 -> ^2.5.3"
    manual: list[str] = field(default_factory=list)  # elle yapılması gerekenler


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
class TestRun:
    """Bir test çalıştırmasının sonucu (pytest, ileride npm test)."""

    __test__ = False  # adı "Test" ile başlıyor: pytest bunu test sınıfı sanmasın

    label: str  # "eski sürüm", "yeni sürüm", "yeni sürüm + düzeltme"
    started: bool = True  # testler çalışabildi mi? (False: kurulum/toplama aşamasında koptu)
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    warnings: int = 0
    returncode: int = 0
    duration: float = 0.0
    summary: str = ""  # "2 failed, 445 passed, 4 skipped in 9.06s"
    outcomes: dict[str, str] = field(default_factory=dict)  # test kimliği -> passed/failed/...
    messages: dict[str, str] = field(default_factory=dict)  # başarısız test -> kısa hata
    # Başarısız test -> hatanın son satırı ("ArgumentError: Strings are not accepted ...")
    error_lines: dict[str, str] = field(default_factory=dict)
    # Başarısız test -> traceback'teki proje dosyası çerçeveleri [(dosya, satır), ...]
    # (dıştan içe; sonuncusu hatanın projede en derin yeri). Doğrulama döngüsü bunlarla
    # hatanın hangi satırdan kaynaklandığını bulur.
    frames: dict[str, list[tuple[str, int]]] = field(default_factory=dict)

    def failing(self) -> set[str]:
        return {t for t, outcome in self.outcomes.items() if outcome in ("failed", "error")}


@dataclass
class VerificationResult:
    """Tip kontrolü + test çalıştırmasının sonucu.

    Testler üç kez çalışır: eski sürüm (projenin bugünkü hali), yeni sürüm (düzeltmesiz),
    yeni sürüm + düzeltme. Karşılaştırma test bazında yapılır:
      fixed          yeni sürümde kırılan, düzeltmeyle geçen testler
      still_failing  düzeltmeye rağmen kırık kalanlar
      regressions    yeni sürümde geçen ama düzeltmeden SONRA kırılanlar (düzeltme bozdu)
      preexisting    eski sürümde de kırık olanlar (değerlendirme dışı)
    """

    success: bool
    output: str  # hata varsa LLM'e geri beslenecek çıktı (Çarşamba)
    baseline: TestRun | None = None
    before: TestRun | None = None
    after: TestRun | None = None
    fixed: list[str] = field(default_factory=list)
    still_failing: list[str] = field(default_factory=list)
    regressions: list[str] = field(default_factory=list)
    preexisting: list[str] = field(default_factory=list)
    type_errors_added: list[str] = field(default_factory=list)  # düzeltmenin getirdiği
    type_errors_removed: int = 0  # düzeltmenin giderdiği
    typecheck: str = ""  # "tamam" | "atlandı: ..." | hata mesajı
    typechecker: str = "pyright"  # Node: "tsc"
    workdir: str = ""  # izole kopya (--keep ile korunur)
    notes: list[str] = field(default_factory=list)


@dataclass
class RiskItem:
    """Risk raporunda tek bir satır: bir kütüphane değişikliği, bir test sorunu, bir davranış farkı."""

    level: RiskLevel
    title: str  # "pydantic.main.BaseModel.Config" / "3 test kırık: ValidationError ..."
    category: str  # change | tests | behavior | typecheck | dependencies
    detail: str = ""  # neden bu risk seviyesi
    locations: list[str] = field(default_factory=list)  # "dosya:satır"
    kind: str = ""  # değişiklikler için: removed / renamed / signature / deprecated / behavior
    counts: dict[str, int] = field(default_factory=dict)  # durum -> kullanım sayısı


@dataclass
class RiskReport:
    """Yükseltmenin risk değerlendirmesi (Markdown raporu ve PR/MR açıklaması bundan üretilir)."""

    package: str
    old_version: str
    new_version: str
    changes: list[Change] = field(default_factory=list)
    usages: list[Usage] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    behavior_diffs: list[str] = field(default_factory=list)
    level: RiskLevel = RiskLevel.LOW
    reasons: list[str] = field(default_factory=list)  # genel seviyenin gerekçeleri
    items: list[RiskItem] = field(default_factory=list)  # en riskliden başlayarak
    actions: list[str] = field(default_factory=list)  # yapılması gerekenler, öncelik sırasıyla
    project: str = ""
    verified: bool | None = None  # doğrulama yapılmadıysa None


@dataclass
class BehaviorDiff:
    """Diferansiyel testte aynı girdiye iki sürümün verdiği farklı sonuç."""

    kind: str  # result_changed | now_raises | no_longer_raises | exception_changed
    input: str  # JSON
    old: str  # eski sürümün sonucu (veya "HataTürü: mesaj")
    new: str


@dataclass
class FunctionComparison:
    """Bir fonksiyonun / sınıfın eski ve yeni sürümdeki davranış karşılaştırması."""

    function: str  # "pkg.modul.fonksiyon" veya "pkg.modul.Sinif"
    file: str
    line: int
    status: str  # same | different | nondeterministic | error | untestable
    reason: str = ""
    inputs: int = 0
    strategy: str = ""  # girdiler nereden: llm | annotations
    changes: list[str] = field(default_factory=list)  # içindeki değişen API'ler
    kind: str = "function"  # function | class
    differences: int = 0
    kinds: dict[str, int] = field(default_factory=dict)  # fark türü -> sayı
    examples: list[BehaviorDiff] = field(default_factory=list)  # en fazla 5
    # Davranış testi üretimi için: içe aktarma yolu ve deterministik her girdinin eski sürüm
    # sonucu ({"input": {...}, "old": {"ok": ...} | {"error": "Tür"}, "same": bool})
    module: str = ""
    qualname: str = ""
    cases: list[dict] = field(default_factory=list)


@dataclass
class DifferentialResult:
    functions: list[FunctionComparison] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # aday olmayanlar ve sebepleri
    notes: list[str] = field(default_factory=list)
    workdir: str = ""

