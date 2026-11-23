"""Değişikliklerin Python projesinde kullanıldığı yerleri bulur (LibCST).

Akış:
  1. Proje dosyalarını bul (sanal ortam, build, .git gibi klasörler hariç).
  2. 1. tur: bütün dosyalardaki sınıfları ve taban sınıflarını topla (sınıf tablosu).
     Böylece 'class Kullanici(Temel)' ve başka dosyada 'class Temel(BaseModel)' varsa
     Kullanici'nın da bir pydantic BaseModel olduğu bilinir.
  3. 2. tur: her dosyada şunları değişiklik listesiyle eşleştir:
       import        from pydantic import validator
       referans      sa.orm.Query.get / validator(...) / @validator(...)
       kalıtım       class User(BaseModel)
       ezme          User sınıfında BaseModel'in değişen bir metodunu yeniden tanımlamak
       öznitelik     self.dict(), User.parse_obj(...), user.json()  (alıcı tipi çıkarımıyla)
  4. Alıcının tipi bilinmiyorsa (x.dict() ve x'in ne olduğu belli değil) kullanım
     "olası" (certain=False) olarak işaretlenir. Bunları typecheck.py pyright ile doğrular.

Eşleştirme yolları: kullanıcı 'from pydantic import BaseModel' yazar (görünen yol
pydantic.BaseModel), değişiklik ise pydantic.main.BaseModel olarak kayıtlı olabilir. Her iki
taraf da resolver ile asıl yola çevrilip karşılaştırılır.

Güvenlik: proje kodu hiçbir zaman çalıştırılmaz, sadece ayrıştırılır.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst
from libcst.helpers import get_full_name_for_node
from libcst.metadata import (
    MetadataWrapper,
    PositionProvider,
    QualifiedName,
    QualifiedNameProvider,
    QualifiedNameSource,
)

from ...core.changelog import SymbolResolver
from ...interfaces import ImpactAnalyzer
from ...models import Change, ChangeKind, Usage
from .coverage_map import attach_coverage, load_coverage_json, run_coverage

# --------------------------------------------------------------------------------------
# 1. DOSYALAR
# --------------------------------------------------------------------------------------

SKIP_DIRS = {
    "__pycache__", "build", "dist", "env", "node_modules", "site-packages", "venv",
}


def project_files(project: Path) -> list[Path]:
    """Analiz edilecek .py dosyaları. Gizli klasörler (.git, .venv, .tox) ve
    sanal ortam / derleme klasörleri atlanır."""
    files = []
    for path in sorted(project.rglob("*.py")):
        folders = path.relative_to(project).parts[:-1]
        if any(p in SKIP_DIRS or p.startswith(".") or p.endswith(".egg-info") for p in folders):
            continue
        files.append(path)
    return files


def module_name(relative: Path, project: Path | None = None) -> str:
    """'src/app/models.py' -> 'app.models', 'app/__init__.py' -> 'app'.

    project verilirse Python'un kendi kuralı uygulanır: dosyanın klasöründen yukarı doğru
    __init__.py içeren klasörler pakettir, ilk __init__.py'siz klasör kaynak köküdür.
    'examples/flaskr/flaskr/auth/models.py' -> 'flaskr.auth.models' (examples/flaskr/ kök)."""
    parts = list(relative.with_suffix("").parts)
    if project is not None:
        root = len(parts) - 1  # dosyanın bulunduğu klasör
        while root > 0 and (project.joinpath(*parts[:root]) / "__init__.py").exists():
            root -= 1
        parts = parts[root:]
    elif parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def absolute_name(name: str, module: str, is_package: bool) -> str:
    """Göreli import adını mutlak yapar: '.models.Base' (app/views.py içinde) -> 'app.models.Base'."""
    if not name.startswith("."):
        return name
    dots = len(name) - len(name.lstrip("."))
    base = module.split(".") if module else []
    if not is_package:
        base = base[:-1]  # app.views -> paket app
    if dots > 1:
        base = base[: max(len(base) - (dots - 1), 0)]
    rest = name[dots:]
    return ".".join([*base, rest] if rest else base)


# --------------------------------------------------------------------------------------
# 2. DEĞİŞİKLİK İNDEKSİ: kullanıcının yazdığı yol -> değişiklik
# --------------------------------------------------------------------------------------

SEVERITY = [ChangeKind.REMOVED, ChangeKind.RENAMED, ChangeKind.SIGNATURE,
            ChangeKind.DEPRECATED, ChangeKind.BEHAVIOR]

# Bunlar kaldırıldığında / taşındığında altındaki her şey de etkilenir (modül, sınıf)
PREFIX_KINDS = {ChangeKind.REMOVED, ChangeKind.RENAMED}

# import satırı ancak isim kaldırılır / taşınır / kullanımdan kalkarsa etkilenir; imzası veya
# davranışı değişen bir fonksiyonun import'u değişmez (çağrıldığı yer değişir)
IMPORT_KINDS = {ChangeKind.REMOVED, ChangeKind.RENAMED, ChangeKind.DEPRECATED}

# İmza değişikliği sadece çağrıyı (ve metodu ezen alt sınıfı) etkiler; 'except ValidationError'
# veya 'class User(BaseModel)' kurucunun imzası değişti diye bozulmaz
SIGNATURE_VIAS = {"call", "decorator", "override"}

# Her Python nesnesinde bulunan özellikler; griffe'in bunlarda gördüğü farklar
# (ör. docstring değişti) kullanıcı kodunu etkilemez
GENERIC_DUNDERS = {
    "__doc__", "__module__", "__dict__", "__annotations__", "__slots__", "__qualname__",
    "__name__", "__weakref__", "__class__", "__version__", "__file__",
}


def is_relevant(change: Change, via: str) -> bool:
    if via == "import":
        return change.kind in IMPORT_KINDS
    if change.kind == ChangeKind.SIGNATURE:
        return via in SIGNATURE_VIAS
    return True


def _most_severe(changes: list[Change]) -> Change:
    return min(changes, key=lambda c: (SEVERITY.index(c.kind), -c.confidence))


class ChangeIndex:
    """Değişiklikleri hem kayıtlı yollarıyla hem asıl (canonical) yollarıyla indeksler."""

    def __init__(self, changes: list[Change], resolver: SymbolResolver | None):
        self.resolver = resolver
        self._canonical: dict[str, str | None] = {}
        self.exact: dict[str, list[Change]] = defaultdict(list)
        self.prefix: dict[str, list[Change]] = defaultdict(list)
        self.members: dict[str, list[Change]] = defaultdict(list)
        self.unmapped = 0
        self.roots = self._roots(changes)
        for change in changes:
            if change.symbol.rpartition(".")[2] in GENERIC_DUNDERS:
                continue
            keys = self._change_keys(change)
            if not keys:
                self.unmapped += 1
                continue
            for key in keys:
                self.exact[key].append(change)
                if change.kind in PREFIX_KINDS:
                    self.prefix[key].append(change)
            owner, _, member = change.symbol.rpartition(".")
            # 'pydantic.BaseModel.dict' gibi sınıf üyeleri: alıcı tipi bilinmeyen x.dict()
            # çağrıları için isimle aranır
            private = member.startswith("_") and not member.endswith("__")
            if owner and owner.rpartition(".")[2][:1].isupper() and not private:
                self.members[member].append(change)

    @staticmethod
    def _roots(changes: list[Change]) -> set[str]:
        """Kütüphanenin kökleri ('pydantic', 'sqlalchemy'). API diff kayıtlarından alınır;
        sadece sürüm notu kayıtları varsa onlardan."""
        trusted = [c for c in changes if "api_diff" in c.source] or changes
        return {c.symbol.split(".")[0] for c in trusted if c.symbol and c.symbol[0].islower()}

    def is_library(self, name: str) -> bool:
        return name.split(".")[0] in self.roots

    def canonical(self, name: str) -> str | None:
        """Takma ad yolunu asıl yola çevirir; bulunamazsa None."""
        if self.resolver is None:
            return None
        if name not in self._canonical:
            found = self.resolver.old(name)
            self._canonical[name] = found[1] if found else None
        return self._canonical[name]

    def keys(self, name: str) -> list[str]:
        canonical = self.canonical(name)
        return [name] if canonical in (None, name) else [name, canonical]

    def _change_keys(self, change_or_symbol) -> list[str]:
        change = change_or_symbol if isinstance(change_or_symbol, Change) else None
        symbol = change.symbol if change else change_or_symbol
        if self.is_library(symbol):
            keys = self.keys(symbol)
            if change is not None and change.kind in PREFIX_KINDS and len(keys) > 1:
                # Silinen/taşınan bir TAKMA AD yolu (sqlalchemy.orm.query.aliased): nesnenin
                # kendisi (sqlalchemy.orm.util.aliased) yerinde duruyor; sadece bu yolu
                # kullananlar etkilenir.
                return [symbol]
            return keys
        # Sürüm notundan gelen, kök içermeyen sembol ('BaseModel.dict'): çözülebiliyorsa al
        found = self.resolver.old(symbol) if self.resolver else None
        return list(dict.fromkeys(found)) if found else []

    def match(self, name: str) -> Change | None:
        """name (pydantic.BaseModel.dict) bir değişikliğe denk geliyor mu?
        Önce birebir, sonra kaldırılan/taşınan bir üst yol (modül, sınıf) aranır."""
        keys = self.keys(name)
        for key in keys:
            if key in self.exact:
                return _most_severe(self.exact[key])
        for key in keys:
            parts = key.split(".")
            for i in range(len(parts) - 1, 0, -1):
                parent = ".".join(parts[:i])
                if parent in self.prefix:
                    return _most_severe(self.prefix[parent])
        return None


# --------------------------------------------------------------------------------------
# 3. SINIF TABLOSU (1. tur)
# --------------------------------------------------------------------------------------

STDLIB = set(sys.stdlib_module_names) | {"builtins"}


@dataclass
class ClassInfo:
    bases: list[str]  # mutlak yollar: ['pydantic.BaseModel', 'app.models.Temel']
    members: set[str] = field(default_factory=set)  # sınıfta tanımlanan isimler


@dataclass
class FileInfo:
    path: Path
    relative: str
    module: str
    is_package: bool
    wrapper: MetadataWrapper | None
    lines: list[str]


def _qualified(visitor: cst.CSTVisitor, node: cst.CSTNode) -> set[QualifiedName]:
    return visitor.get_metadata(QualifiedNameProvider, node, set())


def _absolute(names: set[QualifiedName], info: FileInfo) -> list[str]:
    """LibCST'nin verdiği nitelikli adları projede mutlak yollara çevirir.
    Fonksiyon içindeki isimler 'test_simple.<locals>.MyModel' biçiminde gelir; bunlar da
    modül adıyla tekilleştirilip saklanır (testlerde sınıflar çoğu zaman fonksiyon içinde)."""
    result = []
    for qn in names:
        if qn.source == QualifiedNameSource.LOCAL:
            result.append(f"{info.module}.{qn.name}" if info.module else qn.name)
        elif qn.source == QualifiedNameSource.IMPORT:
            result.append(absolute_name(qn.name, info.module, info.is_package))
        else:  # BUILTIN
            result.append(qn.name)
    return result


class ClassCollector(cst.CSTVisitor):
    """1. tur: sınıflar, taban sınıfları ve modül seviyesindeki yeniden dışa aktarmalar.

    aliases: 'pydantic_yaml/__init__.py' içinde 'from .model import YamlModel' varsa
    'pydantic_yaml.YamlModel' -> 'pydantic_yaml.model.YamlModel'. Testler sınıfı paketten
    import ettiğinde gerçek tanıma ulaşabilmek için gerekli.
    """

    METADATA_DEPENDENCIES = (QualifiedNameProvider,)

    def __init__(self, info: FileInfo, table: dict[str, ClassInfo], aliases: dict[str, str]):
        super().__init__()
        self.info = info
        self.table = table
        self.aliases = aliases
        self.functions = 0
        self.classes = 0

    def visit_ImportFrom(self, node: cst.ImportFrom) -> None:
        if self.functions or self.classes or isinstance(node.names, cst.ImportStar):
            return
        written = get_full_name_for_node(node.module) if node.module else ""
        module = absolute_name("." * len(node.relative) + (written or ""), self.info.module,
                               self.info.is_package)
        for alias in node.names:
            name = get_full_name_for_node(alias.name) or ""
            local = get_full_name_for_node(alias.asname.name) if alias.asname else name
            if self.info.module:
                self.aliases[f"{self.info.module}.{local}"] = f"{module}.{name}"

    def leave_ClassDef(self, original_node: cst.ClassDef) -> None:
        self.classes -= 1

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        self.functions += 1

    def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
        self.functions -= 1

    def visit_ClassDef(self, node: cst.ClassDef) -> None:
        self.classes += 1
        names = _absolute(_qualified(self, node.name), self.info)
        if not names:
            return
        bases = []
        for arg in node.bases:
            target = arg.value.value if isinstance(arg.value, cst.Subscript) else arg.value
            bases += _absolute(_qualified(self, target), self.info)
        members = set()
        for statement in node.body.body:
            if isinstance(statement, (cst.FunctionDef, cst.ClassDef)):
                members.add(statement.name.value)
            elif isinstance(statement, cst.SimpleStatementLine):
                for small in statement.body:
                    targets = []
                    if isinstance(small, cst.Assign):
                        targets = [t.target for t in small.targets]
                    elif isinstance(small, cst.AnnAssign):
                        targets = [small.target]
                    members |= {t.value for t in targets if isinstance(t, cst.Name)}
        self.table[names[0]] = ClassInfo(bases, members)


class Hierarchy:
    """Projedeki bir sınıfın kütüphanedeki atalarını bulur."""

    def __init__(self, table: dict[str, ClassInfo], index: ChangeIndex,
                 aliases: dict[str, str] | None = None):
        self.table = table
        self.index = index
        self.aliases = aliases or {}
        self._cache: dict[str, list[str] | None] = {}
        self._mixin_cache: dict[str, list[str]] = {}
        for info in table.values():
            info.bases = [self.resolve(b) for b in info.bases]

    def resolve(self, name: str) -> str:
        """Projedeki yeniden dışa aktarmaları izler: pydantic_yaml.YamlModel.parse_raw ->
        pydantic_yaml.model.YamlModel.parse_raw. En uzun eşleşen ön ek kullanılır."""
        for _ in range(10):  # a -> b -> c zincirleri; döngüye karşı sınırlı
            parts = name.split(".")
            for i in range(len(parts), 0, -1):
                prefix = ".".join(parts[:i])
                target = self.aliases.get(prefix)
                if target and target != prefix:
                    name = ".".join([target, *parts[i:]])
                    break
            else:
                return name
        return name

    def project_ancestors(self, cls: str, seen: set[str] | None = None) -> set[str]:
        seen = seen if seen is not None else set()
        for base in self.table[cls].bases:
            if base in self.table and base not in seen:
                seen.add(base)
                self.project_ancestors(base, seen)
        return seen

    def mixin_bases(self, cls: str) -> list[str]:
        """Kütüphaneden türemeyen bir mixin için: onu kullanan alt sınıfların kütüphane
        ataları. 'class YamlModel(YamlModelMixin, BaseModel)' -> YamlModelMixin içindeki
        self.dict() aslında BaseModel.dict'tir."""
        if cls not in self._mixin_cache:
            found: list[str] = []
            for other in self.table:
                if other != cls and cls in self.project_ancestors(other):
                    found += self.library_bases(other) or []
            self._mixin_cache[cls] = list(dict.fromkeys(found))
        return self._mixin_cache[cls]

    def defines(self, cls: str, attribute: str, include_self: bool = True) -> bool:
        """Sınıf (veya projedeki bir atası) bu üyeyi kendisi tanımlıyor mu? Öyleyse
        MyModel.parse_raw projenin kendi metodudur, kütüphaneninki değil."""
        owners = self.project_ancestors(cls) | ({cls} if include_self else set())
        return any(attribute in self.table[o].members for o in owners)

    def effective_bases(self, cls: str) -> list[str] | None:
        """Kütüphane ataları; yoksa mixin olarak kullanıldığı sınıfların ataları."""
        bases = self.library_bases(cls)
        return bases if bases else (self.mixin_bases(cls) or bases)

    def library_bases(self, cls: str) -> list[str] | None:
        """Kütüphane ataları. [] = kütüphaneyle ilgisi yok, None = bilinmiyor
        (ör. 'Base = declarative_base()' gibi dinamik bir taban)."""
        if cls in self._cache:
            return self._cache[cls]
        self._cache[cls] = []  # döngüye karşı
        result: list[str] = []
        unknown = False
        for base in self.table[cls].bases:
            if self.index.is_library(base):
                result.append(base)
            elif base in self.table:
                found = self.library_bases(base)
                if found is None:
                    unknown = True
                else:
                    result += found
            elif base.split(".")[0] not in STDLIB:
                unknown = True  # başka bir paketten veya dinamik oluşturulmuş taban
        value = None if unknown and not result else list(dict.fromkeys(result))
        self._cache[cls] = value
        return value


# --------------------------------------------------------------------------------------
# 4. KULLANIM BULUCU (2. tur)
# --------------------------------------------------------------------------------------

Ref = list[str] | None  # alıcının kütüphane sınıfları; None = bilinmiyor


@dataclass(frozen=True)
class TypeRef:
    """Bir ifadenin bilinen tipi. İkisi de boşsa: tip biliniyor ama kütüphaneyle ilgisiz
    (str, dict, kütüphane sınıfından türemeyen proje sınıfı...)."""

    project: str | None = None  # projedeki sınıf: 'app.models.User'
    library: str | None = None  # kütüphane sınıfı: 'sqlalchemy.orm.Session'
    # 'for m in sqlalchemy, sqlalchemy.orm:' -> m bu kütüphane nesnelerinden biri
    others: tuple[str, ...] = ()


OTHER = TypeRef()

# Bunların tipi bellidir ve kütüphaneyle ilgisi yoktur: {}.copy() bir pydantic metodu değil
LITERALS = (
    cst.Dict, cst.DictComp, cst.List, cst.ListComp, cst.Set, cst.SetComp, cst.Tuple,
    cst.SimpleString, cst.ConcatenatedString, cst.FormattedString, cst.Integer, cst.Float,
    cst.Imaginary,
)


class UsageFinder(cst.CSTVisitor):
    METADATA_DEPENDENCIES = (QualifiedNameProvider, PositionProvider)

    def __init__(self, info: FileInfo, index: ChangeIndex, hierarchy: Hierarchy):
        super().__init__()
        self.info = info
        self.index = index
        self.hierarchy = hierarchy
        self.found: dict[tuple[int, int, str], Usage] = {}
        self.covered: set[int] = set()  # eşleşen bir zincirin iç parçaları (tekrar sayılmaz)
        self.imports_library = False
        self.calls: set[int] = set()
        self.decorators: set[int] = set()
        self.bases: set[int] = set()
        self.statements: list[int] = []
        self.classes: list[str | None] = []  # iç içe sınıflar
        self.class_depth: list[int] = []  # sınıfa girildiğinde kaç fonksiyonun içindeydik
        self.scopes: list[dict[str, TypeRef | None]] = [{}]  # [modül, fonksiyon, ...]
        self.functions: list[cst.FunctionDef] = []
        self.imported: dict[str, str] = {}  # dosyadaki import edilen isim -> mutlak yol
        self.in_import = False  # 'import a.b.c' içindeki a.b.c bir öznitelik erişimi değil

    # --- yardımcılar ---------------------------------------------------------------

    def _position(self, node: cst.CSTNode) -> tuple[int, int]:
        start = self.get_metadata(PositionProvider, node).start
        return start.line, start.column + 1

    def _add(self, node: cst.CSTNode, change: Change, via: str,
             certain: bool = True) -> Usage | None:
        if not is_relevant(change, via):
            return None
        # x.y.z için konum 'z'nin kendisi: çok satırlı zincirlerde (query.outerjoin(...)
        # \n .options(...)) kullanım zincirin başladığı satıra değil metodun satırına yazılır
        line, column = self._position(node.attr if isinstance(node, cst.Attribute) else node)
        key = (line, column, change.symbol)
        old = self.found.get(key)
        if old is not None and (old.certain or not certain):
            return None
        if certain:
            # sa.orm.Query.get eşleştiyse içindeki sa.orm.Query ve sa.orm ayrıca sayılmaz
            inner = node
            while isinstance(inner, cst.Attribute):
                inner = inner.value
                self.covered.add(id(inner))
        usage = Usage(
            file=self.info.relative, line=line, column=column,
            snippet=self.info.lines[line - 1].strip()[:160], change=change, certain=certain,
            via=via, statement_line=self.statements[-1] if self.statements else line,
        )
        self.found[key] = usage
        return usage

    def _names(self, node: cst.CSTNode) -> list[str]:
        return [self.hierarchy.resolve(n) for n in _absolute(_qualified(self, node), self.info)]

    def _class_ref(self, node: cst.BaseExpression) -> TypeRef | None:
        """node bir sınıfı (veya tipi bilinen bir değişkeni) gösteriyorsa onun tipi."""
        if not isinstance(node, (cst.Name, cst.Attribute)):
            return None
        for name in self._names(node):
            if name in self.hierarchy.table:
                return TypeRef(project=name)
            if self.index.is_library(name):
                return TypeRef(library=name)
            if name.split(".")[0] in STDLIB:
                return OTHER  # str, dict, pathlib.Path...: kütüphaneyle ilgisi yok
        if isinstance(node, cst.Name):
            return self._lookup(node.value)
        return None

    def _annotation_ref(self, node: cst.BaseExpression) -> TypeRef | None:
        """Tip ipucundan sınıf: User, Optional[User], User | None, 'User'."""
        if isinstance(node, cst.SimpleString):
            return self._text_ref(str(node.evaluated_value))
        if isinstance(node, cst.BinaryOperation) and isinstance(node.operator, cst.BitOr):
            left, right = self._annotation_ref(node.left), self._annotation_ref(node.right)
            return left if left not in (None, OTHER) else right
        if isinstance(node, cst.Subscript) and any(
            n.endswith("Optional") for n in self._names(node.value)
        ):
            element = node.slice[0].slice
            return self._annotation_ref(element.value) if isinstance(element, cst.Index) else None
        return self._class_ref(node)

    def _text_ref(self, text: str) -> TypeRef | None:
        """Metin olarak yazılmış tip ipucu: 'Kullanici' veya 'models.Kullanici'."""
        head, _, rest = text.strip().partition(".")
        local = f"{self.info.module}.{head}" if self.info.module else head
        for full in (self.imported.get(head), local):
            if not full:
                continue
            name = self.hierarchy.resolve(f"{full}.{rest}" if rest else full)
            if name in self.hierarchy.table:
                return TypeRef(project=name)
            if self.index.is_library(name):
                return TypeRef(library=name)
        return None

    def _lookup(self, name: str) -> TypeRef | None:
        for scope in (self.scopes[-1], self.scopes[0]):
            if name in scope:
                return scope[name]
        return None

    def _bases(self, ref: TypeRef | None, attribute: str) -> Ref:
        """Tipi bilinen alıcıda 'attribute' hangi kütüphane sınıflarından gelebilir?"""
        if ref is None:
            return None
        if ref.library:
            return [ref.library, *ref.others]
        if ref.project:
            if self.hierarchy.defines(ref.project, attribute):
                return []  # proje bu üyeyi kendisi tanımlıyor (ör. mixin'deki parse_raw)
            return self.hierarchy.library_bases(ref.project)
        return []

    def _receiver(self, node: cst.BaseExpression, attribute: str) -> Ref:
        """x.attr ifadesindeki x'in kütüphane sınıfları. [] = kütüphaneyle ilgisiz,
        None = bilinmiyor."""
        owner = self.classes[-1] if self.classes else None
        known_owner = owner is not None and owner in self.hierarchy.table
        if isinstance(node, cst.Name) and node.value in ("self", "cls") and self.functions:
            if known_owner:
                if self.hierarchy.defines(owner, attribute):
                    return []  # sınıf bu metodu kendisi tanımlıyor: kütüphaneninki değil
                return self.hierarchy.effective_bases(owner)
            return None
        if isinstance(node, LITERALS):
            return []
        if isinstance(node, cst.Call):
            if isinstance(node.func, cst.Name) and node.func.value == "super" and owner:
                # super().__init__(...): atalardaki metot (sınıfın kendisi hariç)
                if not known_owner:
                    return None
                if self.hierarchy.defines(owner, attribute, include_self=False):
                    return []
                return self.hierarchy.effective_bases(owner)
            return self._bases(self._class_ref(node.func), attribute)  # User(...).dict()
        return self._bases(self._class_ref(node), attribute)

    # --- deyimler ve kapsamlar -------------------------------------------------------

    def visit_SimpleStatementLine(self, node: cst.SimpleStatementLine) -> None:
        self.statements.append(self._position(node)[0])

    def leave_SimpleStatementLine(self, original_node: cst.SimpleStatementLine) -> None:
        self.statements.pop()

    def _enter_compound(self, node: cst.CSTNode) -> None:
        # Dekoratörlü fonksiyon/sınıfın deyimi ilk dekoratörün satırından başlar
        decorators = getattr(node, "decorators", ())
        self.statements.append(self._position(decorators[0] if decorators else node)[0])

    def _leave_compound(self, node: cst.CSTNode) -> None:
        self.statements.pop()

    visit_If = visit_While = visit_With = visit_Try = _enter_compound
    leave_If = leave_While = leave_For = leave_With = leave_Try = _leave_compound

    def visit_For(self, node: cst.For) -> None:
        self._enter_compound(node)
        # for m in (sqlalchemy, sqlalchemy.orm): -> m'nin tipi bu kütüphane nesneleri
        if isinstance(node.target, cst.Name) and isinstance(node.iter, (cst.Tuple, cst.List)):
            refs = [self._class_ref(e.value) for e in node.iter.elements]
            libraries = [r.library for r in refs if r is not None and r.library]
            if refs and len(libraries) == len(refs):
                self.scopes[-1][node.target.value] = TypeRef(library=libraries[0],
                                                             others=tuple(libraries[1:]))

    def _direct_member(self) -> bool:
        """Şu an bir sınıfın gövdesinde miyiz (metodun içinde değil)?"""
        return bool(self.classes) and self.class_depth[-1] == len(self.functions)

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        self._enter_compound(node)
        if self._direct_member():
            self._check_override(node.name)
        scope: dict[str, TypeRef | None] = {}
        params = node.params
        for param in [*params.posonly_params, *params.params, *params.kwonly_params]:
            if param.annotation is not None:
                scope[param.name.value] = self._annotation_ref(param.annotation.annotation)
        self.scopes.append(scope)
        self.functions.append(node)

    def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
        self.scopes.pop()
        self.functions.pop()
        self._leave_compound(original_node)

    def visit_ClassDef(self, node: cst.ClassDef) -> None:
        self._enter_compound(node)
        if self._direct_member():
            self._check_override(node.name)  # pydantic: iç 'class Config'
        names = self._names(node.name)
        self.classes.append(names[0] if names else None)
        self.class_depth.append(len(self.functions))
        self.bases |= {id(arg.value) for arg in node.bases}
        self.bases |= {id(arg.value.value) for arg in node.bases
                       if isinstance(arg.value, cst.Subscript)}

    def leave_ClassDef(self, original_node: cst.ClassDef) -> None:
        self.classes.pop()
        self.class_depth.pop()
        self._leave_compound(original_node)

    def _check_override(self, name: cst.Name) -> None:
        """Kütüphane sınıfından türeyen bir sınıfta, değişen bir üyeyi yeniden tanımlamak."""
        owner = self.classes[-1]
        if not owner or owner not in self.hierarchy.table:
            return
        for base in self.hierarchy.effective_bases(owner) or []:
            change = self.index.match(f"{base}.{name.value}")
            if change is not None:
                self._add(name, change, "override")
                return

    def visit_Assign(self, node: cst.Assign) -> None:
        if self._direct_member():
            for target in node.targets:
                if isinstance(target.target, cst.Name):
                    self._check_override(target.target)
        if len(node.targets) == 1 and isinstance(node.targets[0].target, cst.Name):
            value = node.value
            if isinstance(value, LITERALS):
                ref = OTHER  # options = {} -> options.update(...) bir sözlük metodu
            elif isinstance(value, cst.Call):
                ref = self._class_ref(value.func)
            else:
                ref = self._class_ref(value)
            self.scopes[-1][node.targets[0].target.value] = ref

    def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
        if isinstance(node.target, cst.Name):
            if self._direct_member():
                self._check_override(node.target)
            self.scopes[-1][node.target.value] = self._annotation_ref(node.annotation.annotation)

    # --- import'lar ------------------------------------------------------------------

    def _remember(self, alias: cst.ImportAlias, full: str) -> None:
        local = alias.asname.name if alias.asname else alias.name
        local_name = get_full_name_for_node(local) or ""
        if alias.asname or "." not in local_name:
            self.imported[local_name] = full  # from x import y (as z) / import a as b
        else:
            self.imported[local_name.split(".")[0]] = full.split(".")[0]  # import a.b -> 'a'
        # Projeden kütüphane sınıfı türeten bir sınıf import ediliyorsa bu dosya da
        # kütüphaneyi dolaylı olarak kullanıyor (isimle eşleştirme için)
        full = self.hierarchy.resolve(full)
        if full in self.hierarchy.table and self.hierarchy.library_bases(full) != []:
            self.imports_library = True

    def leave_Import(self, original_node: cst.Import) -> None:
        self.in_import = False

    def leave_ImportFrom(self, original_node: cst.ImportFrom) -> None:
        self.in_import = False

    def visit_Import(self, node: cst.Import) -> None:
        self.in_import = True
        for alias in node.names:
            name = get_full_name_for_node(alias.name) or ""
            self._remember(alias, name)
            if self.index.is_library(name):
                self.imports_library = True
                change = self.index.match(name)
                if change is not None:
                    self._add(alias, change, "import")

    def visit_ImportFrom(self, node: cst.ImportFrom) -> None:
        self.in_import = True
        written = get_full_name_for_node(node.module) if node.module else ""
        module = "." * len(node.relative) + (written or "")
        module = absolute_name(module, self.info.module, self.info.is_package)
        if isinstance(node.names, cst.ImportStar):
            self.imports_library |= self.index.is_library(module)
            return
        for alias in node.names:
            name = f"{module}.{get_full_name_for_node(alias.name)}"
            self._remember(alias, name)
            if not self.index.is_library(module):
                continue
            self.imports_library = True
            change = self.index.match(name)
            if change is not None:
                self._add(alias, change, "import")

    # --- isimler, öznitelikler, çağrılar --------------------------------------------

    def visit_Call(self, node: cst.Call) -> None:
        self.calls.add(id(node.func))

    def visit_Decorator(self, node: cst.Decorator) -> None:
        target = node.decorator.func if isinstance(node.decorator, cst.Call) else node.decorator
        self.decorators.add(id(target))

    def _via(self, node: cst.CSTNode, default: str) -> str:
        if id(node) in self.bases:
            return "inheritance"
        if id(node) in self.decorators:
            return "decorator"
        if id(node) in self.calls:
            return "call"
        return default

    def visit_Name(self, node: cst.Name) -> None:
        if self.in_import or id(node) in self.covered:
            return
        for name in self._names(node):
            if self.index.is_library(name):
                change = self.index.match(name)
                if change is not None:
                    self._add(node, change, self._via(node, "reference"))
                return

    def visit_Attribute(self, node: cst.Attribute) -> None:
        if self.in_import:
            return
        if id(node) in self.covered:
            self.covered.add(id(node.value))
            return
        names = self._names(node)
        library = [n for n in names if self.index.is_library(n)]
        if library:  # sa.orm.Query.get: import edilen isimden doğrudan çözüldü
            change = self.index.match(library[0])
            if change is not None:
                self._add(node, change, self._via(node, "reference"))
            return
        attribute = node.attr.value
        receiver = self._receiver(node.value, attribute)
        if receiver:  # alıcının tipi biliniyor: User.parse_obj, self.dict, user.json
            for base in receiver:
                change = self.index.match(f"{base}.{attribute}")
                if change is not None:
                    self._add(node, change, self._via(node, "attribute"))
                    return
            return
        if receiver is None and self.imports_library and attribute in self.index.members:
            # Alıcının tipi bilinmiyor: aynı isimli üyesi değişen bütün sınıflar aday.
            # Konum bir kez sayılır; en ciddi değişiklik gösterilir, diğerleri alternatif.
            via = self._via(node, "attribute")
            candidates = [c for c in self.index.members[attribute] if is_relevant(c, via)]
            if candidates:
                best = _most_severe(candidates)
                usage = self._add(node, best, via, certain=False)
                if usage is not None:
                    usage.alternatives = sorted({c.symbol for c in candidates} - {best.symbol})


# --------------------------------------------------------------------------------------
# 5. ANALİZÖR
# --------------------------------------------------------------------------------------


@dataclass
class AnalysisContext:
    """Son analizin pyright doğrulaması için gereken durumu."""

    project: Path
    index: ChangeIndex
    hierarchy: Hierarchy
    files_scanned: int = 0
    parse_errors: list[str] = field(default_factory=list)


def _read(project: Path, path: Path) -> FileInfo:
    relative = path.relative_to(project)
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        wrapper = MetadataWrapper(cst.parse_module(text))
    except cst.ParserSyntaxError:
        wrapper = None  # Python 2 kodu veya bozuk dosya
    return FileInfo(path, relative.as_posix(), module_name(relative, project),
                    relative.name == "__init__.py", wrapper, text.splitlines() or [""])


class PythonImpactAnalyzer(ImpactAnalyzer):
    def __init__(self) -> None:
        self.context: AnalysisContext | None = None

    def find_usages(self, project: Path, changes: list[Change],
                    resolver: SymbolResolver | None = None) -> list[Usage]:
        project = project.resolve()
        if not project.is_dir():
            raise FileNotFoundError(f"Proje klasörü bulunamadı: {project}")
        index = ChangeIndex(changes, resolver)
        files = [_read(project, path) for path in project_files(project)]
        table: dict[str, ClassInfo] = {}
        aliases: dict[str, str] = {}
        for info in files:
            if info.wrapper is not None:
                info.wrapper.visit(ClassCollector(info, table, aliases))
        hierarchy = Hierarchy(table, index, aliases)
        self.context = AnalysisContext(project, index, hierarchy, len(files),
                                       [f.relative for f in files if f.wrapper is None])

        usages: list[Usage] = []
        for info in files:
            if info.wrapper is None:
                continue
            finder = UsageFinder(info, index, hierarchy)
            info.wrapper.visit(finder)
            usages += finder.found.values()
        usages.sort(key=lambda u: (u.file, u.line, u.column, not u.certain, u.change.symbol))
        return usages

    def verify_types(self, project: Path, usages: list[Usage],
                     python: Path | None = None) -> list[Usage]:
        # Burada import ediliyor: typecheck.py de bu modülü import ediyor (döngü olmasın)
        from .typecheck import verify_with_pyright

        if self.context is None or all(u.certain for u in usages):
            return usages
        return verify_with_pyright(self.context, usages, python)

    def add_coverage(self, project: Path, usages: list[Usage], *, python: Path | None = None,
                     coverage_file: Path | None = None,
                     test_args: list[str] | None = None) -> list[Usage]:
        project = project.resolve()
        if coverage_file is not None:
            data = load_coverage_json(coverage_file, project)
        else:
            data = run_coverage(project, python, test_args or [])
        return attach_coverage(usages, data)
