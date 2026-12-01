"""Bir Python paketinin iki sürümü arasındaki API farkını griffe ile çıkarır.

Adımlar:
    1. İNDİR        İki sürüm önbellek klasörüne açılır. Sadece hazır paket (wheel) kabul
                    edilir; kaynak paket derlenmez, çünkü derleme setup.py'yi ÇALIŞTIRIR.
    2. YÜKLE        griffe dosyaları statik olarak okur (allow_inspection=False):
                    paket import edilmez, tek satırı bile çalışmaz.
    3. KARŞILAŞTIR  griffe.find_breaking_changes -> bizim Change modelimize eşlenir.
                    Varsayılan değer ve sabit değeri değişiklikleri BEHAVIOR sayılır
                    (imza aynı kalır ama davranış değişir: sessiz kırılma).
    4. ZENGİNLEŞTİR griffe'nin göremedikleri:
                    - deprecation'lar (dekoratör veya gövdede koşulsuz warn()) ve
                      mesajdan çıkarılan, yeni sürümde var olduğu doğrulanan öneri
                    - başka modüle taşınan nesneler (REMOVED -> RENAMED)
                    - değeri değişen düz sabitler (griffe 2.x bunu henüz yapmıyor)
    5. SAKLA        Sonuç önbelleğe JSON olarak yazılır; aynı soru tekrar sorulursa
                    indirme ve analiz yapılmaz.

Önbellek düzeni (bkz. core/cache.py):
    <önbellek>/packages/<paket>/<sürüm>/          açılmış wheel
    <önbellek>/diffs/<paket>-<eski>-<yeni>.json    hesaplanmış fark
"""

from __future__ import annotations

import ast
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections import Counter
from collections.abc import Callable, Iterator
from functools import cache
from importlib.metadata import version as installed_version
from pathlib import Path

import griffe
from packaging.utils import canonicalize_name

from ...core.cache import cache_root
from ...core.notes import pypi_repository_url
from ...interfaces import ApiDiffer
from ...models import Change, ChangeKind

# Önbellekteki JSON'un biçimi değişirse bu sayı artırılır; eski kayıtlar yok sayılır.
CACHE_SCHEMA = 3  # 2: property deprecation'ları, işaret değerleri; 3: __all__ kaldırılması

# Taşınma tespitinde aday sayılmayacak uyumluluk klasörleri.
# (pydantic 2, v1 API'sinin tam bir kopyasını pydantic.v1 altında taşıyor; bunlar
# "taşınma" değil, eski kodu çalıştırmaya devam etmek için bırakılmış kopyalar.)
COMPAT_SEGMENTS = {"v1", "compat", "_compat", "legacy"}

# griffe kırılma türü -> bizim değişiklik türümüz
KIND_MAP = {
    griffe.BreakageKind.OBJECT_REMOVED: ChangeKind.REMOVED,
    griffe.BreakageKind.OBJECT_CHANGED_KIND: ChangeKind.SIGNATURE,
    griffe.BreakageKind.PARAMETER_REMOVED: ChangeKind.SIGNATURE,
    griffe.BreakageKind.PARAMETER_MOVED: ChangeKind.SIGNATURE,
    griffe.BreakageKind.PARAMETER_CHANGED_KIND: ChangeKind.SIGNATURE,
    griffe.BreakageKind.PARAMETER_CHANGED_REQUIRED: ChangeKind.SIGNATURE,
    griffe.BreakageKind.PARAMETER_ADDED_REQUIRED: ChangeKind.SIGNATURE,
    griffe.BreakageKind.RETURN_CHANGED_TYPE: ChangeKind.SIGNATURE,
    griffe.BreakageKind.ATTRIBUTE_CHANGED_TYPE: ChangeKind.SIGNATURE,
    griffe.BreakageKind.CLASS_REMOVED_BASE: ChangeKind.SIGNATURE,
    # İmza aynı, davranış değişiyor:
    griffe.BreakageKind.PARAMETER_CHANGED_DEFAULT: ChangeKind.BEHAVIOR,
    griffe.BreakageKind.ATTRIBUTE_CHANGED_VALUE: ChangeKind.BEHAVIOR,
}

KIND_ORDER = [
    ChangeKind.REMOVED, ChangeKind.RENAMED, ChangeKind.SIGNATURE,
    ChangeKind.DEPRECATED, ChangeKind.BEHAVIOR,
]

Downloader = Callable[[str, str, Path], None]


# ---------------------------------------------------------------------------
# 1. İNDİR
# ---------------------------------------------------------------------------


def download_command(distribution: str, version: str, target: Path) -> list[str]:
    """Paketi sadece wheel olarak, bağımlılıksız, bir klasöre açan komut."""
    spec = f"{distribution}=={version}"
    if shutil.which("uv"):
        return ["uv", "pip", "install", "--quiet", "--no-deps", "--only-binary", ":all:",
                "--python", sys.executable, "--target", str(target), spec]
    return [sys.executable, "-m", "pip", "install", "--quiet", "--no-deps",
            "--only-binary=:all:", "--target", str(target), spec]


def install_wheel(distribution: str, version: str, target: Path) -> None:
    """Varsayılan indirici: uv (yoksa pip) ile wheel'i hedef klasöre açar."""
    cmd = download_command(distribution, version, target)
    result = subprocess.run(cmd, check=False, text=True, capture_output=True)
    if result.returncode != 0:
        # uv/pip'in uzun hata mesajı birkaç satıra bölünür; son satırlar birleştirilir
        lines = [ln.strip(" ×│╰─▶") for ln in (result.stderr or result.stdout).splitlines()]
        detail = " ".join(ln for ln in lines if ln)[-300:]
        raise RuntimeError(
            f"{distribution}=={version} indirilemedi. Sürüm var mı, internet bağlantısı "
            f"çalışıyor mu kontrol edin. Not: Güvenlik nedeniyle sadece hazır paket (wheel) "
            f"kullanılır, kaynak paket derlenmez.\n  Ayrıntı: {detail}"
        )


def package_dir(root: Path, distribution: str, version: str, downloader: Downloader) -> Path:
    """Sürümü önbellekte bulur; yoksa indirir. Yarım kalan indirmeler kullanılmaz."""
    target = root / "packages" / canonicalize_name(distribution) / version
    if (target / ".complete").exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        downloader(distribution, version, Path(tmp) / "pkg")
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(Path(tmp) / "pkg"), target)
    (target / ".complete").touch()
    return target


def import_names(folder: Path, distribution: str) -> list[str]:
    """Açılmış paketin import adlarını bulur: 'SQLAlchemy' -> ['sqlalchemy'].

    Önce *.dist-info/top_level.txt dosyasına, yoksa klasör yapısına bakar.
    """
    names: list[str] = []
    for top_level in folder.glob("*.dist-info/top_level.txt"):
        names += [n.strip() for n in top_level.read_text().splitlines() if n.strip()]
    if not names:
        for item in sorted(folder.iterdir()):
            if item.name.startswith((".", "_")) or item.name.endswith((".dist-info", ".libs")):
                continue
            if item.is_dir() and (item / "__init__.py").exists():
                names.append(item.name)
            elif item.suffix == ".py":
                names.append(item.stem)
    names = [n for n in dict.fromkeys(names) if not n.startswith("_")]
    # Dağıtım adıyla eşleşen bir import adı varsa sadece onu al (ör. testler, örnekler hariç)
    expected = canonicalize_name(distribution).replace("-", "_")
    return [expected] if expected in names else names


# ---------------------------------------------------------------------------
# 2. YÜKLE ve 3. KARŞILAŞTIR
# ---------------------------------------------------------------------------


def load_static(name: str, folder: Path) -> griffe.Object:
    """Paketi ÇALIŞTIRMADAN okur."""
    return griffe.load(name, search_paths=[folder], allow_inspection=False)


def is_private(path: str) -> bool:
    """'pkg._internal.x' veya 'pkg.Sinif._gizli' gibi tek alt çizgili bir parça varsa özeldir.
    Dunder isimler (__init__, __fields__) özel sayılmaz: kullanıcı kodu bunları kullanır."""
    return any(
        part.startswith("_") and not (part.startswith("__") and part.endswith("__"))
        for part in path.split(".")
    )


def describe(breakage: griffe.Breakage) -> str:
    """Kırılmayı Türkçe ve tek satır olarak açıklar."""
    k, old, new = breakage.kind, breakage.old_value, breakage.new_value
    param = getattr(old, "name", None) or getattr(new, "name", None)
    kinds = griffe.BreakageKind
    if k == kinds.OBJECT_REMOVED:
        return "Silindi"
    if k == kinds.OBJECT_CHANGED_KIND:
        return f"Türü değişti: {_text(old)} -> {_text(new)}"
    if k == kinds.PARAMETER_REMOVED:
        return f"'{param}' parametresi kaldırıldı"
    if k == kinds.PARAMETER_MOVED:
        return f"'{param}' parametresinin sırası değişti"
    if k == kinds.PARAMETER_CHANGED_KIND:
        return f"'{param}' parametresinin türü değişti: {_text(old.kind)} -> {_text(new.kind)}"
    if k == kinds.PARAMETER_CHANGED_DEFAULT:
        return f"'{param}' parametresinin varsayılan değeri değişti: {old.default} -> {new.default}"
    if k == kinds.PARAMETER_CHANGED_REQUIRED:
        return f"'{param}' parametresi zorunlu hale geldi"
    if k == kinds.PARAMETER_ADDED_REQUIRED:
        return f"Yeni zorunlu parametre: '{param}'"
    if k == kinds.RETURN_CHANGED_TYPE:
        return f"Dönüş tipi değişti: {_text(old)} -> {_text(new)}"
    if k == kinds.ATTRIBUTE_CHANGED_TYPE:
        return f"Tipi değişti: {_text(old)} -> {_text(new)}"
    if k == kinds.ATTRIBUTE_CHANGED_VALUE:
        return f"Değeri değişti: {_text(old)} -> {_text(new)}"
    if k == kinds.CLASS_REMOVED_BASE:
        return f"Üst sınıf kaldırıldı: {_text(old)} -> {_text(new)}"
    return str(k.value)


def _text(value: object) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_text(v) for v in value) + "]"
    if hasattr(value, "value") and not isinstance(value, str):
        return str(value.value)  # enum
    return str(value)


# "Verilmedi" anlamına gelen işaret değerleri: None -> _Unset, Undefined -> PydanticUndefined.
# Varsayılan değerin biri yerine diğerinin gelmesi kullanıcı için bir şey değiştirmez.
SENTINEL_RE = re.compile(r"^(None|_\w*|\w*(Unset|Undefined|Missing|NotSet|NoDefault|Sentinel)\w*)$",
                         re.IGNORECASE)


def is_sentinel_swap(breakage: griffe.Breakage) -> bool:
    if breakage.kind != griffe.BreakageKind.PARAMETER_CHANGED_DEFAULT:
        return False
    old_value = str(breakage.old_value.default).strip()
    new_value = str(breakage.new_value.default).strip()
    # Yeni varsayılan bir işaret değeriyse (repr: True -> _Unset) asıl varsayılan başka yerde
    # belirleniyor; imzadan bir değişiklik çıkarılamaz.
    return new_value != "None" and bool(SENTINEL_RE.match(new_value)) and \
        (bool(SENTINEL_RE.match(old_value)) or new_value.startswith("_"))


def breaking_changes(old: griffe.Object, new: griffe.Object, package: str,
                     old_version: str, new_version: str) -> list[Change]:
    changes = []
    for breakage in griffe.find_breaking_changes(old, new):
        path = breakage.obj.path
        if is_private(path) or is_sentinel_swap(breakage):
            continue
        changes.append(Change(
            package=package, old_version=old_version, new_version=new_version,
            kind=KIND_MAP.get(breakage.kind, ChangeKind.SIGNATURE),
            symbol=path, new_symbol=None, description=describe(breakage),
            source="api_diff", confidence=1.0,
        ))
    return changes


# ---------------------------------------------------------------------------
# 4. ZENGİNLEŞTİR: deprecation'lar ve taşınan nesneler
# ---------------------------------------------------------------------------


def walk(module: griffe.Object) -> Iterator[griffe.Object]:
    """Paketin herkese açık nesnelerini gezer.

    Takma adlar (from x import y) kullanıcının import ettiği yolu temsil ettiği için
    listelenir ama içlerine girilmez; aynı nesne iki kez raporlanmasın.
    """
    for member in module.members.values():
        if member.name.startswith("_") and not member.name.startswith("__"):
            continue
        yield member
        if member.is_alias:
            continue
        if member.is_module or member.is_class:
            yield from walk(member)


# Yol bulunamadığında veya takma ad çözülemediğinde griffe'nin verdiği hatalar
LOOKUP_ERRORS = (KeyError, ValueError, griffe.AliasResolutionError, griffe.CyclicAliasError)


def _resolve(obj: griffe.Object) -> griffe.Object | None:
    if not obj.is_alias:
        return obj
    try:
        return obj.final_target
    except LOOKUP_ERRORS:  # paket dışına işaret eden veya çözülemeyen takma ad
        return None


def _lookup(root: griffe.Object, path: str) -> griffe.Object | None:
    relative = path.split(".", 1)[1] if "." in path else ""
    if not relative:
        return root
    try:
        return root[relative]
    except LOOKUP_ERRORS:
        return None


STRING_RE = re.compile(r"""(?:^|[^\w])[rbfu]?(['"])(.*?)(?<!\\)\1""", re.DOTALL)
BACKTICK_RE = re.compile(r"`[~@]?([A-Za-z_][\w.]*)(?:\(\))?`")


def deprecation_message(obj: griffe.Object) -> tuple[str, float] | None:
    """Nesne deprecated ise (mesaj, güven) döner, değilse None.

    İki yöntem:
      - Dekoratör: adında 'deprecat', 'legacy' veya 'moved' geçen (pydantic: @deprecated,
        SQLAlchemy: @util.became_legacy_20, @util.deprecated_20, @util.moved_20). Adında
        'param' veya 'signature' geçenler (@util.deprecated_params, @event._legacy_signature)
        sayılmaz: onlar fonksiyonun kendisini değil bir parametresini ilgilendirir. Güven: 0.9
      - Gövde: fonksiyonun gövdesinde KOŞULSUZ bir warn(..., ...Deprecat...) çağrısı
        (pydantic: validator). Bir 'if' içindeki çağrılar sayılmaz; onlar genelde sadece
        bir parametrenin kaldırıldığını haber verir (validator'daki allow_reuse gibi). Güven: 0.8
    """
    for text in _decorator_texts(obj):
        callee = text.split("(", 1)[0]  # "util.deprecated_20", "typing_extensions.deprecated"
        if re.search(r"param|signature", callee, re.IGNORECASE):
            continue
        if re.search(r"deprecat|legacy|moved", callee, re.IGNORECASE):
            strings = [
                m.group(2) for m in STRING_RE.finditer(text)
                if not re.fullmatch(r"\d+(\.\d+)*", m.group(2))  # "2.0" gibi sürüm numaraları
            ]
            return " ".join(strings) or callee, 0.9
    if obj.is_function or _is_property(obj):
        message = _unconditional_deprecation_warning(obj)
        if message is not None:
            return message or "Çağrıldığında DeprecationWarning veriyor", 0.8
    return None


def _is_property(obj: griffe.Object) -> bool:
    return obj.is_attribute and "property" in obj.labels


def _decorator_texts(obj: griffe.Object) -> list[str]:
    """Nesnenin dekoratörleri metin olarak. griffe @property metodlarını öznitelik olarak
    modeller ve dekoratörlerini atar (pydantic 2'deki @property @deprecated __fields__ gibi);
    onlar için dekoratörler modülün kaynağından okunur."""
    decorators = getattr(obj, "decorators", None)
    if decorators:
        return [str(d.value) for d in decorators]
    if not _is_property(obj):
        return []
    for node in ast.walk(_module_ast(obj.filepath)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == obj.name and node.lineno == obj.lineno:
            return [ast.unparse(d) for d in node.decorator_list]
    return []


@cache
def _module_ast(path: Path | list[Path] | None) -> ast.Module:
    if not isinstance(path, Path):
        return ast.Module(body=[], type_ignores=[])
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, ValueError, OSError):
        return ast.Module(body=[], type_ignores=[])


def _unconditional_deprecation_warning(obj: griffe.Object) -> str | None:
    """Fonksiyon gövdesinin doğrudan içindeki warn(..., Deprecat...) çağrısının mesajı."""
    try:
        tree = ast.parse(textwrap.dedent(obj.source))
    except (SyntaxError, ValueError, OSError, griffe.GriffeError):
        return None
    function = next(
        (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None
    )
    if function is None:
        return None
    for statement in function.body:  # sadece en üst seviye: if/try içine girilmez
        call = statement.value if isinstance(statement, ast.Expr) else None
        if not (isinstance(call, ast.Call) and _call_name(call.func) == "warn"):
            continue
        arguments = [*call.args, *(k.value for k in call.keywords)]
        if not any("Deprecat" in ast.unparse(a) for a in arguments):
            continue
        return _literal_text(call.args[0]) if call.args else ""
    return None


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):  # warnings.warn
        return func.attr
    return ""


def _literal_text(node: ast.expr) -> str:
    """'mesaj' -> mesaj; f'... {x} ...' -> sabit parçaları; değişken -> ''."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant))
    return ""


def replacement_from_message(message: str, obj: griffe.Object, package: str,
                             new_root: griffe.Object) -> str | None:
    """Mesajdaki ters tırnaklı isimlerden, yeni sürümde GERÇEKTEN var olan ilki.

    'use `model_dump` instead'                -> pydantic.main.BaseModel.model_dump (kardeş)
    'migrate to `@field_validator`'           -> pydantic.field_validator (paket seviyesi)
    'available as :meth:`_orm.Session.get`'  -> sqlalchemy.orm.Session.get
    'use `pydantic_extra_types` instead'      -> None (başka bir paket; doğrulanamaz)
    """
    # Mesajda nesnenin kendi adı da geçer (":meth:`_orm.Query.get`"); o atlanır. Sadece son
    # parçaya bakılmaz: Query.get'in önerisi Session.get, son parçaları aynı.
    own = f"{obj.parent.name}.{obj.name}" if obj.parent else obj.name
    for raw in BACKTICK_RE.findall(message):
        token = ".".join(part.lstrip("_") for part in raw.split("."))
        if not token or token == obj.name or token.endswith(own):
            continue
        if "." not in token:
            candidates = [f"{obj.parent.path}.{token}"] if obj.parent else []
            candidates.append(f"{package}.{token}")
        elif token.split(".")[0] == package:
            candidates = [token]
        else:
            candidates = [f"{package}.{token}"]
        for candidate in candidates:
            if _lookup(new_root, candidate) is not None:
                return candidate
    return None


def new_deprecations(old: griffe.Object, new: griffe.Object, package: str,
                     old_version: str, new_version: str) -> list[Change]:
    """Yeni sürümde deprecated olan ve eski sürümde de var olan herkese açık yollar.

    Eski sürümde de işaretli olanlar da raporlanır (açıklamada belirtilerek): Kütüphaneler
    büyük geçişlere hazırlık olarak işareti genelde bir önceki sürümde koyar (SQLAlchemy
    1.4'teki @deprecated_20 gibi). Yükseltme yapan kullanıcı için bunlar tam olarak bilmesi
    gerekenlerdir.
    """
    changes = []
    for member in walk(new):
        if is_private(member.path):
            continue
        target = _resolve(member)
        if target is None or not (target.is_function or target.is_class or _is_property(target)):
            continue
        found = deprecation_message(target)
        if found is None:
            continue
        old_member = _lookup(old, member.path)
        old_target = _resolve(old_member) if old_member is not None else None
        if old_target is None:
            continue  # yeni eklenmiş bir API; kullanıcının kodunda olamaz
        message, confidence = found
        description = " ".join(message.split()) or "Kullanımdan kaldırıldı"
        if deprecation_message(old_target) is not None:
            description += f" ({old_version} sürümünde de işaretliydi)"
        changes.append(Change(
            package=package, old_version=old_version, new_version=new_version,
            kind=ChangeKind.DEPRECATED, symbol=member.path,
            new_symbol=replacement_from_message(message, target, package, new),
            description=description, source="api_diff", confidence=confidence,
        ))
    return changes


def detect_moves(changes: list[Change], old: griffe.Object, new: griffe.Object) -> None:
    """Silindi görünen sınıf/fonksiyonlar yeni sürümde başka yerde TEK bir aday olarak
    duruyorsa 'taşındı' (RENAMED) olarak işaretler. Birden fazla aday varsa dokunmaz.

    Bütün bir modül silindiyse griffe sadece modülü raporlar; içindeki sınıf ve
    fonksiyonlar da tek tek kontrol edilir ve taşınanlar için ayrı kayıt eklenir.
    """
    index: dict[str, list[griffe.Object]] = {}
    for member in walk(new):
        if member.is_alias or is_private(member.path):
            continue
        if COMPAT_SEGMENTS & set(member.path.split(".")):
            continue
        if member.is_function or member.is_class:
            index.setdefault(member.name, []).append(member)

    def unique_candidate(old_obj: griffe.Object, removed_path: str) -> griffe.Object | None:
        # removed_path: kullanıcının artık import edemediği yol. Nesnenin asıl yeri
        # değişmemiş olabilir (from pydantic import EmailStr çalışmıyor ama
        # pydantic.networks.EmailStr duruyor); o zaman doğru öneri asıl yerdir.
        candidates = [
            c for c in index.get(old_obj.name, [])
            if c.path != removed_path and c.kind == old_obj.kind
        ]
        return candidates[0] if len(candidates) == 1 else None

    extra = []
    for change in changes:
        if change.kind != ChangeKind.REMOVED:
            continue
        old_obj = _lookup(old, change.symbol)
        old_obj = _resolve(old_obj) if old_obj is not None else None
        if old_obj is None:
            continue
        if old_obj.is_module:
            for member in walk(old_obj):
                if member.is_alias or not (member.is_function or member.is_class):
                    continue
                if member.parent is not old_obj or is_private(member.path):
                    continue  # sadece modülün kendi üst seviye sınıf/fonksiyonları
                target = unique_candidate(member, member.path)
                if target is not None:
                    extra.append(_moved(change, member.path, target.path))
            continue
        if old_obj.is_function or old_obj.is_class:
            target = unique_candidate(old_obj, change.symbol)
            if target is not None:
                change.kind = ChangeKind.RENAMED
                change.new_symbol = target.path
                change.description = f"Taşındı: {target.path}"
                change.confidence = 0.8
    changes += extra


def _moved(template: Change, symbol: str, new_symbol: str) -> Change:
    return Change(
        package=template.package, old_version=template.old_version,
        new_version=template.new_version, kind=ChangeKind.RENAMED, symbol=symbol,
        new_symbol=new_symbol, description=f"Taşındı: {new_symbol}",
        source="api_diff", confidence=0.8,
    )


def changed_constants(old: griffe.Object, new: griffe.Object, package: str,
                      old_version: str, new_version: str) -> list[Change]:
    """Değeri değişen sabitler: ZAMAN_ASIMI = 30 -> 5.

    griffe (2.x) nesne değerlerini henüz karşılaştırmıyor (kaynağında TODO olarak duruyor),
    bu yüzden burada yapılır. Gürültü olmasın diye sadece DÜZ değerler karşılaştırılır:
    sayı, metin, True/False/None ve bunlardan oluşan listeler. 'util.EMPTY_DICT' gibi
    ifadeler ve __all__, __version__ gibi dunder'lar atlanır.
    """
    changes = []
    for member in walk(old):
        if member.is_alias or not member.is_attribute or is_private(member.path):
            continue
        if member.name.startswith("__"):
            continue
        new_member = _lookup(new, member.path)
        if new_member is None or new_member.is_alias or not new_member.is_attribute:
            continue
        old_value, new_value = _literal(member.value), _literal(new_member.value)
        if old_value is _NOT_LITERAL or new_value is _NOT_LITERAL or old_value == new_value:
            continue
        changes.append(Change(
            package=package, old_version=old_version, new_version=new_version,
            kind=ChangeKind.BEHAVIOR, symbol=member.path, new_symbol=None,
            description=f"Değeri değişti: {member.value} -> {new_member.value}",
            source="api_diff", confidence=1.0,
        ))
    return changes


_NOT_LITERAL = object()


def _literal(value: object) -> object:
    if value is None:
        return _NOT_LITERAL
    try:
        return ast.literal_eval(str(value))
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return _NOT_LITERAL


# ---------------------------------------------------------------------------
# Hepsi bir arada
# ---------------------------------------------------------------------------


def _defines_all(module: griffe.Object) -> bool:
    """Modül __all__ tanımlıyor mu? griffe dinamik listeleri çözemediği için kaynak koddaki
    atamaya da bakılır. SQLAlchemy 1.4 listeyi bir fonksiyonun içinde 'global __all__' ile
    kuruyor (def __go(lcls): ... __all__ = sorted(...)); bu yüzden bütün modül taranır."""
    if module.exports is not None:
        return True
    return any(
        isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign))
        and any(isinstance(t, ast.Name) and t.id == "__all__"
                for t in (node.targets if isinstance(node, ast.Assign) else [node.target]))
        for node in ast.walk(_module_ast(module.filepath))
    )


def removed_all_lists(old: griffe.Object, new: griffe.Object, package: str,
                      old_version: str, new_version: str) -> list[Change]:
    """Eski sürümde __all__ tanımlayıp yenisinde tanımlamayan modüller. Modülün kendisi
    durduğu için griffe bunu görmez; ama 'for k in sqlalchemy.__all__' gibi kod kırılır."""
    changes = []
    # önce is_alias: takma adın is_module'üne bakmak griffe'yi onu çözmeye zorlar
    modules = [old, *(m for m in walk(old) if not m.is_alias and m.is_module)]
    for module in modules:
        if is_private(module.path) or not _defines_all(module):
            continue
        counterpart = _lookup(new, module.path)
        if counterpart is None or counterpart.is_alias or not counterpart.is_module \
                or _defines_all(counterpart):
            continue
        changes.append(Change(
            package=package, old_version=old_version, new_version=new_version,
            kind=ChangeKind.REMOVED, symbol=f"{module.path}.__all__", new_symbol=None,
            description="Modülün __all__ listesi kaldırıldı ('from x import *' ve x.__all__ "
                        "kullanımı etkilenir)",
            source="api_diff", confidence=1.0,
        ))
    return changes


def compare(old: griffe.Object, new: griffe.Object, package: str,
            old_version: str, new_version: str) -> list[Change]:
    changes = breaking_changes(old, new, package, old_version, new_version)
    detect_moves(changes, old, new)
    changes += new_deprecations(old, new, package, old_version, new_version)
    changes += changed_constants(old, new, package, old_version, new_version)
    changes += removed_all_lists(old, new, package, old_version, new_version)
    return sorted(changes, key=lambda c: (KIND_ORDER.index(c.kind), c.symbol))


class PythonSymbolResolver:
    """LLM'in sürüm notundan çıkardığı sembolü gerçek API yoluna çevirir.

    'BaseModel.dict'  -> ('pydantic.BaseModel.dict', 'pydantic.main.BaseModel.dict')
                          (görünen yol: kullanıcının yazdığı,  asıl yol: nesnenin gerçek yeri)
    Denenen sıra:
      1. Yazıldığı gibi veya paket adı eklenerek doğrudan arama
      2. Sonek eşleşmesi: '.Session.query' ile biten yollar; hepsi AYNI nesneyi
         gösteriyorsa (takma adlar) kabul edilir, farklı nesneler varsa belirsizdir -> None
    """

    def __init__(self, old_roots: list[griffe.Object], new_roots: list[griffe.Object]):
        self._old = old_roots
        self._new = new_roots
        self._paths: dict[int, list[tuple[str, str]]] = {}

    def old(self, symbol: str) -> tuple[str, str] | None:
        return self._resolve(symbol, self._old)

    def new(self, symbol: str | None) -> str | None:
        found = self._resolve(symbol, self._new) if symbol else None
        return found[0] if found else None

    def _resolve(self, symbol: str, roots: list[griffe.Object]) -> tuple[str, str] | None:
        symbol = symbol.strip().strip("`").lstrip("@~").removesuffix("()")
        if not symbol:
            return None
        for root in roots:
            candidates = [symbol] if symbol.split(".")[0] == root.name else []
            candidates.append(f"{root.name}.{symbol}")
            for candidate in candidates:
                obj = _lookup(root, candidate)
                if obj is not None:
                    target = _resolve(obj)
                    return candidate, (target.path if target is not None else candidate)
        matches = [
            (visible, canonical) for root in roots for visible, canonical in self._all(root)
            if visible.endswith("." + symbol)
        ]
        if not matches:
            return None
        # Birden fazla farklı nesne eşleşiyorsa: en çok yoldan dışa açılan nesne, ikinciden
        # en az İKİ KAT fazla yoldan açılıyorsa o seçilir. SQLAlchemy 1.4'te Engine.execute
        # 6 yoldan, future.Engine.execute 3 yoldan açılıyor -> seçilir. Tek başına 'execute'
        # ise 26 farklı nesneye uyuyor ve ilk ikisi 10'a 9 -> belirsiz.
        counts = Counter(canonical for _, canonical in matches).most_common()
        if len(counts) > 1 and counts[0][1] < 2 * counts[1][1]:
            return None
        best = counts[0][0]
        return min((m for m in matches if m[1] == best), key=lambda m: len(m[0]))

    def _all(self, root: griffe.Object) -> list[tuple[str, str]]:
        """Paketteki herkese açık bütün (görünen yol, asıl yol) çiftleri; bir kez hesaplanır."""
        if id(root) not in self._paths:
            pairs = []
            for member in walk(root):
                if is_private(member.path):
                    continue
                target = _resolve(member)
                pairs.append((member.path, target.path if target is not None else member.path))
                if member.is_alias and target is not None and target.is_class:
                    # from pydantic import BaseModel -> pydantic.BaseModel.dict de görünen yoldur
                    pairs += [(f"{member.path}.{name}", m.path)
                              for name, m in target.members.items()
                              if not name.startswith("_")]
            self._paths[id(root)] = pairs
        return self._paths[id(root)]


class PythonApiDiffer(ApiDiffer):
    def __init__(self, cache: Path | None = None, downloader: Downloader = install_wheel):
        # cache=None: her çağrıda core/cache.py'deki kurala göre bulunur
        # downloader: testlerde gerçek indirme yerine sahte paket klasörü verilebilir
        self._cache = cache
        self._downloader = downloader

    def _load(self, package: str, version: str) -> list[griffe.Object]:
        """Paketin bir sürümünü (gerekirse indirip) statik olarak okur."""
        root = self._cache or cache_root()
        folder = package_dir(root, package, version, self._downloader)
        names = import_names(folder, package)
        if not names:
            raise RuntimeError(f"{package} paketinde okunabilir bir Python modülü bulunamadı.")
        logging.getLogger("griffe").setLevel(logging.ERROR)  # griffe'nin ayrıntılı uyarıları
        return [load_static(name, folder) for name in names]

    def import_name(self, package: str, version: str) -> str:
        root = self._cache or cache_root()
        names = import_names(package_dir(root, package, version, self._downloader), package)
        return names[0] if names else canonicalize_name(package).replace("-", "_")

    def repository_url(self, package: str) -> str | None:
        return pypi_repository_url(package)

    def resolver(self, package: str, old: str, new: str) -> PythonSymbolResolver:
        return PythonSymbolResolver(self._load(package, old), self._load(package, new))

    def diff(self, package: str, old: str, new: str) -> list[Change]:
        root = self._cache or cache_root()
        cached = root / "diffs" / f"{canonicalize_name(package)}-{old}-{new}.json"
        if cached.exists():
            data = json.loads(cached.read_text(encoding="utf-8"))
            if data.get("schema") == CACHE_SCHEMA:
                return [Change.from_dict(c) for c in data["changes"]]

        old_roots = {r.name: r for r in self._load(package, old)}
        new_roots = {r.name: r for r in self._load(package, new)}
        names = [n for n in old_roots if n in new_roots]
        if not names:
            raise RuntimeError(f"{package} paketinde okunabilir bir Python modülü bulunamadı.")

        changes = []
        for name in names:
            changes += compare(old_roots[name], new_roots[name],
                               canonicalize_name(package), old, new)

        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps({
            "schema": CACHE_SCHEMA,
            "griffe": installed_version("griffe"),
            "changes": [c.to_dict() for c in changes],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        return changes
