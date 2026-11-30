"""Differential Tester: etkilenen saf fonksiyonların eski ve yeni sürümdeki davranışını karşılaştırır.

Testler her şeyi yakalamaz: bir fonksiyonun testi yoksa ya da testler sadece birkaç girdiyi
deniyorsa, yükseltme fonksiyonun SONUCUNU sessizce değiştirebilir (hata vermeden). Örnek:
pydantic 2'de `model.dict()` ile `model.model_dump()` aynı görünür ama varsayılan değerlerin,
takma adların veya tip dönüşümlerinin davranışı değişmiş olabilir.

Akış:
  1. ADAYLAR   Etki analizinin bulduğu kullanımları içeren proje fonksiyonları. Sadece
               "saf görünenler": dosya, ağ, zaman, rastgelelik, veritabanı, yazdırma yok;
               örnek gerektirmeyen (modül fonksiyonu, staticmethod, classmethod).
  2. GİRDİLER  Her parametre için bir Hypothesis stratejisi:
                 - LLM: fonksiyonun kaynağına bakıp anlamlı girdiler (geçerli bir OpenAPI
                   belgesi gibi) üreten strateji ifadeleri yazar ("st.*" dışında bir şey yok;
                   AST ile denetlenir),
                 - LLM yoksa: tip açıklamalarından (int, str, list[str], dict[str, Any] ...).
               Girdiler BOTUN ortamında, sabit tohumla üretilir ve düz veridir (JSON): iki
               ortamda birebir aynı girdi kullanılır.
  3. ÇALIŞTIR  Aynı girdilerle: eski ortam + orijinal kod, yeni ortam + düzeltilmiş kod.
               Eski ortamda her girdi iki kez çağrılır: sonuç farklıysa fonksiyon deterministik
               değildir ve karşılaştırma dışı kalır.
  4. KARŞILAŞTIR Sonuçlar normalleştirilir (pydantic modeli -> alanları, nesne -> türü + alanları)
               ve karşılaştırılır: sonuç değişti / artık hata veriyor / artık hata vermiyor /
               hata türü değişti.

Proje kodu ÇALIŞIR (testler gibi): sadece güvenilen projelerde. Gizli ortam değişkenleri
alt süreçlere geçmez.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from ...interfaces import DifferentialTester
from ...models import DifferentialResult, FunctionComparison, Usage
from .impact import project_files

MAX_FUNCTIONS = 20
DEFAULT_EXAMPLES = 30
CALL_TIMEOUT = 2  # saniye, tek bir çağrı
RUN_TIMEOUT = 300  # saniye, bir ortamdaki bütün çağrılar

# Yan etki işaretleri: bu adlara yapılan çağrılar fonksiyonu "saf değil" yapar
IMPURE_CALLS = {
    "open", "print", "input", "exec", "eval", "compile", "breakpoint", "exit", "quit",
    "__import__", "setattr", "delattr",
}
IMPURE_MODULES = {
    "os", "sys", "subprocess", "socket", "shutil", "pathlib", "requests", "httpx", "urllib",
    "aiohttp", "time", "random", "secrets", "uuid", "logging", "tempfile", "threading",
    "multiprocessing", "asyncio", "signal", "smtplib", "sqlite3", "webbrowser", "builtins",
}
IMPURE_METHODS = {
    # dosya / akış
    "write", "writelines", "read", "readline", "readlines", "write_text", "write_bytes",
    "read_text", "read_bytes", "unlink", "mkdir", "rmdir", "touch", "rename", "flush",
    # veritabanı (SQLAlchemy oturumu, sorgular)
    "commit", "rollback", "execute", "add", "add_all", "delete", "merge", "query",
    "scalars", "scalar", "refresh", "expire", "close", "begin", "connect",
    # zaman / rastgelelik
    "now", "today", "utcnow", "random", "randint", "choice", "shuffle", "uuid4",
    # ağ
    "get", "post", "put", "patch", "request", "send", "recv",
}


@dataclass
class Candidate:
    """Karşılaştırılacak bir fonksiyon."""

    module: str  # "openapi_python_client.utils"
    qualname: str  # "fix_reserved_words" veya "GeneratorData.from_dict"
    file: str  # proje köküne göre
    line: int
    source: str
    params: list[tuple[str, str, bool]]  # (ad, tip açıklaması metni veya "", varsayılanı var mı)
    root: str  # import kökü (proje köküne göre; "" = kök, "src")
    kind: str = "function"  # "function" | "class" (sınıf: Sinif(**veri) ile oluşturulur)
    changes: list[str] = field(default_factory=list)  # içindeki kullanımların sembolleri
    context: str = ""  # LLM için: aynı dosyadaki taban sınıfların kaynağı

    @property
    def name(self) -> str:
        return f"{self.module}.{self.qualname}"


def import_root(relative: Path, project: Path) -> tuple[str, str]:
    """(modül adı, import kökü). impact.module_name ile aynı kural: dosyanın klasöründen yukarı
    doğru __init__.py içeren klasörler pakettir; ilk __init__.py'siz klasör köktür."""
    parts = list(relative.with_suffix("").parts)
    root = len(parts) - 1
    while root > 0 and (project.joinpath(*parts[:root]) / "__init__.py").exists():
        root -= 1
    module_parts = parts[root:]
    if module_parts and module_parts[-1] == "__init__":
        module_parts = module_parts[:-1]
    return ".".join(module_parts), "/".join(parts[:root])


def _call_name(func: ast.expr) -> tuple[str, str]:
    """(kök ad, son ad): os.path.join -> ("os", "join"); x.write -> ("x", "write")."""
    last = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    node = func
    while isinstance(node, ast.Attribute):
        node = node.value
    root = node.id if isinstance(node, ast.Name) else ""
    return root, last


def impurity(function: ast.FunctionDef, imported: dict[str, str]) -> str | None:
    """Fonksiyon saf görünmüyorsa sebebi; saf görünüyorsa None.

    imported: dosyadaki import'lar (yerel ad -> modül), ör. {"Path": "pathlib", "dt": "datetime"}.
    """
    if isinstance(function, ast.AsyncFunctionDef):
        return "async"
    for node in ast.walk(function):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return "üreteç (yield)"
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return "global/nonlocal değişken değiştiriyor"
        if isinstance(node, ast.Call):
            root, last = _call_name(node.func)
            module = imported.get(root, root)
            top = module.split(".")[0]
            if isinstance(node.func, ast.Name) and last in IMPURE_CALLS:
                return f"{last}() çağırıyor"
            if top in IMPURE_MODULES:
                return f"{module}.{last}() çağırıyor"
            if last in IMPURE_METHODS and isinstance(node.func, ast.Attribute):
                return f".{last}() çağırıyor"
            if module.startswith("datetime") and last in ("now", "today", "utcnow"):
                return f"{last}() çağırıyor"
    return None


def _imports(tree: ast.Module) -> dict[str, str]:
    names = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names[(alias.asname or alias.name).split(".")[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _params(function: ast.FunctionDef, skip_first: bool) -> list[tuple[str, str, bool]] | None:
    """Çağrılabilecek parametreler (ada göre verilir); *args/**kwargs, sadece-konum veya
    zorunlu sadece-anahtar parametreler varsa None."""
    args = function.args
    if args.vararg or args.kwarg or args.posonlyargs:
        return None
    positional = args.args[1:] if skip_first else args.args
    first_default = len(positional) - len(args.defaults)
    params = [(a.arg, ast.unparse(a.annotation) if a.annotation else "", i >= first_default)
              for i, a in enumerate(positional)]
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if default is None:
            return None
        params.append((arg.arg, ast.unparse(arg.annotation) if arg.annotation else "", True))
    return params


def _class_fields(cls: ast.ClassDef) -> list[tuple[str, str, bool]]:
    """Sınıf gövdesindeki tip açıklamalı alanlar (pydantic modeli, dataclass, attrs)."""
    fields = []
    for item in cls.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            name, annotation = item.target.id, ast.unparse(item.annotation)
            if name.startswith("_") or annotation.startswith(("ClassVar", "typing.ClassVar")):
                continue
            fields.append((name, annotation, item.value is not None))
    return fields


def _is_mixin(class_name: str) -> bool:
    return class_name.endswith("Mixin")


def find_candidates(project: Path, usages: list[Usage]) -> tuple[list[Candidate], list[str]]:
    """Kullanımları içeren saf fonksiyonlar + atlananların gerekçeleri."""
    by_file: dict[str, list[Usage]] = {}
    for usage in usages:
        by_file.setdefault(usage.file, []).append(usage)
    known = {str(p.relative_to(project)) for p in project_files(project)}
    candidates: dict[tuple[str, str], Candidate] = {}
    skipped: dict[str, str] = {}
    for file, file_usages in sorted(by_file.items()):
        if file not in known or "test" in Path(file).name.lower() or \
                any(part in ("tests", "test", "testing") for part in Path(file).parts):
            continue  # test dosyaları karşılaştırılmaz
        source = (project / file).read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        imported = _imports(tree)
        module, root = import_root(Path(file), project)
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        for cls in classes.values():
            lines = range(cls.lineno, (cls.end_lineno or cls.lineno) + 1)
            inside = [u for u in file_usages if u.line in lines]
            label = f"{module}.{cls.name}"
            if not inside or _is_mixin(cls.name):
                continue
            fields = _class_fields(cls)
            init = next((i for i in cls.body if isinstance(i, ast.FunctionDef)
                         and i.name == "__init__"), None)
            if init is not None:
                params = _params(init, skip_first=True)
                if params is None:
                    skipped[label] = "__init__: *args/**kwargs"
                    continue
                fields = params
                reason = impurity(init, imported)
                if reason:
                    skipped[label] = f"saf değil: __init__ {reason}"
                    continue
            if not fields:
                skipped[label] = "oluşturmak için alan/parametre bulunamadı"
                continue
            bases = [ast.get_source_segment(source, classes[b.id]) or ""
                     for b in cls.bases if isinstance(b, ast.Name) and b.id in classes]
            candidate = candidates.setdefault((file, cls.name), Candidate(
                module, cls.name, file, cls.lineno, ast.get_source_segment(source, cls) or "",
                fields, root, kind="class", context="\n\n".join(bases)))
            for usage in inside:
                if usage.change.symbol not in candidate.changes:
                    candidate.changes.append(usage.change.symbol)
        for qualname, function, kind in _callables(tree):
            lines = range(function.lineno, (function.end_lineno or function.lineno) + 1)
            inside = [u for u in file_usages if u.line in lines]
            if not inside:
                continue
            label = f"{module}.{qualname}"
            if kind == "method":
                skipped[label] = "örnek (self) gerektiren metod"
                continue
            if "." in qualname and _is_mixin(qualname.split(".")[0]):
                skipped[label] = "mixin sınıfının metodu (kendi başına çağrılamaz)"
                continue
            reason = impurity(function, imported)
            if reason:
                skipped[label] = f"saf değil: {reason}"
                continue
            params = _params(function, skip_first=kind == "classmethod")
            if params is None:
                skipped[label] = "*args/**kwargs veya zorunlu anahtar parametre"
                continue
            candidate = candidates.setdefault((file, qualname), Candidate(
                module, qualname, file, function.lineno, ast.get_source_segment(source, function)
                or "", params, root))
            for usage in inside:
                if usage.change.symbol not in candidate.changes:
                    candidate.changes.append(usage.change.symbol)
    ordered = sorted(candidates.values(), key=lambda c: (-len(c.changes), c.name))
    notes = [f"{name}: {reason}" for name, reason in sorted(skipped.items())]
    if len(ordered) > MAX_FUNCTIONS:
        notes += [f"{c.name}: sınır ({MAX_FUNCTIONS} fonksiyon)" for c in ordered[MAX_FUNCTIONS:]]
    return ordered[:MAX_FUNCTIONS], notes


def _callables(tree: ast.Module):
    """(qualname, fonksiyon, tür): modül fonksiyonları ve sınıfların (iç içe olmayan) metodları."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node, "function"
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if item.name.startswith("__"):
                    continue  # __init__, __init_subclass__ ...: sınıf adayı olarak ele alınır
                decorators = {ast.unparse(d) for d in item.decorator_list}
                if "staticmethod" in decorators:
                    kind = "function"
                elif "classmethod" in decorators:
                    kind = "classmethod"
                else:
                    kind = "method"
                yield f"{node.name}.{item.name}", item, kind


# --------------------------------------------------------------------------------------
# 2. GİRDİLER
# --------------------------------------------------------------------------------------

STRATEGY_PROMPT_VERSION = 1
MAX_EXPRESSION_CHARS = 2000
ALLOWED_EXPRESSION_NAMES = {"st", "None", "True", "False"}

SYSTEM_PROMPT = """You design property-based test inputs (Hypothesis strategies) for differential \
testing of Python code before and after a library upgrade. You never write code with side effects."""

PROMPT_TEMPLATE = """Library upgrade: {package} {old} -> {new}
The {kind} below uses APIs that changed: {changes}.
We call it with the SAME inputs under the old and the new library version and compare the \
results, to find silent behavior changes.

{kind_title} `{name}` (module {module}):
```python
{source}
```
{context}
Write one Hypothesis strategy expression per {param_word} so that the inputs exercise the code \
paths that depend on the changed APIs (realistic values, edge cases such as empty strings, \
None for optional values, numbers given as strings, unknown extra keys).

Rules:
- Each value is a single Python expression using ONLY `st` (hypothesis.strategies), literals, \
lists, dicts and the | operator. No lambdas, no imports, no other names.
- Generated values must be plain JSON data: None, bool, int, float, str, list, dict with string \
keys. Objects (models, sessions, files, dates) are NOT possible: if the {kind} cannot be called \
with plain data, set testable=false and explain why.
- Keep values small (max_size around 5 for collections, 20 for text).
{optional}
Parameters: {params}"""

SCHEMA = {
    "type": "object",
    "properties": {
        "testable": {"type": "boolean"},
        "reason": {"type": "string"},
        "strategies": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "required": ["testable", "reason"],
}


class UnsafeStrategy(ValueError):
    """LLM'in strateji ifadesi izin verilen biçimde değil."""


def check_expression(expression: str) -> ast.Expression:
    """Strateji ifadesini çalıştırmadan denetler: sadece st.*(...) çağrıları, sabitler, liste,
    sözlük, demet ve | operatörü."""
    if len(expression) > MAX_EXPRESSION_CHARS:
        raise UnsafeStrategy("ifade çok uzun")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        raise UnsafeStrategy(f"sözdizimi hatası: {e.msg}") from e
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Constant, ast.List, ast.Tuple, ast.Dict,
                             ast.Set, ast.keyword, ast.Load, ast.UnaryOp, ast.USub, ast.UAdd,
                             ast.BinOp, ast.BitOr)):
            if isinstance(node, ast.BinOp) and not isinstance(node.op, ast.BitOr):
                raise UnsafeStrategy("sadece | operatörü kullanılabilir")
            continue
        if isinstance(node, ast.Name):
            if node.id not in ALLOWED_EXPRESSION_NAMES:
                raise UnsafeStrategy(f"'{node.id}' kullanılamaz")
            continue
        if isinstance(node, ast.Attribute):
            if not (isinstance(node.value, ast.Name) and node.value.id == "st") \
                    or node.attr.startswith("_"):
                raise UnsafeStrategy("sadece st.<strateji> erişilebilir")
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Attribute):
                raise UnsafeStrategy("sadece st.<strateji>(...) çağrılabilir")
            continue
        raise UnsafeStrategy(f"{type(node).__name__} kullanılamaz")
    return tree


def eval_strategy(expression: str):
    from hypothesis import strategies as st

    tree = check_expression(expression)
    return eval(compile(tree, "<strateji>", "eval"), {"st": st, "__builtins__": {}})  # check_expression ile denetlendi


def _json_strategy():
    from hypothesis import strategies as st

    leaves = (st.none() | st.booleans() | st.integers(-100, 100)
              | st.floats(-1e3, 1e3, allow_nan=False) | st.text(max_size=10))
    return st.recursive(leaves, lambda children: st.lists(children, max_size=3)
                        | st.dictionaries(st.text(max_size=5), children, max_size=3),
                        max_leaves=8)


def _split_top(text: str) -> list[str]:
    """'str, Dict[str, int]' -> ['str', 'Dict[str, int]'] (köşeli parantez içi bölünmez)."""
    parts, depth, current = [], 0, ""
    for char in text:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    if current.strip():
        parts.append(current.strip())
    return parts


def annotation_strategy(text: str):
    """Tip açıklaması metninden strateji; bilinmeyen tip (proje sınıfı gibi) için None."""
    from hypothesis import strategies as st

    text = text.strip().strip("'\"")
    text = re.sub(r"^(typing|t)\.", "", text)
    if text in ("", "Any", "object", "Json", "JsonValue"):
        return _json_strategy()
    if "|" in text and "[" not in text.split("|")[0]:
        options = [annotation_strategy(part) for part in text.split("|")]
        return st.one_of(*options) if all(o is not None for o in options) else None
    simple = {
        "int": st.integers(-1000, 1000), "float": st.floats(-1e6, 1e6, allow_nan=False),
        "str": st.text(max_size=20), "bool": st.booleans(), "None": st.none(),
        "dict": st.dictionaries(st.text(max_size=10), _json_strategy(), max_size=4),
        "list": st.lists(_json_strategy(), max_size=4),
        "StrictStr": st.text(max_size=20), "StrictInt": st.integers(-1000, 1000),
        "AnyUrl": st.sampled_from(["https://example.com", "http://x.org/a?b=1", "not a url"]),
        "HttpUrl": st.sampled_from(["https://example.com", "http://x.org/a?b=1", "not a url"]),
        "EmailStr": st.sampled_from(["a@example.com", "not-an-email"]),
    }
    if text in simple:
        return simple[text]
    match = re.fullmatch(r"(\w+)\[(.*)\]", text, re.DOTALL)
    if not match:
        return None
    outer, inner = match.group(1), _split_top(match.group(2))
    if outer == "Optional" and len(inner) == 1:
        strategy = annotation_strategy(inner[0])
        return st.none() | strategy if strategy is not None else st.none()
    if outer == "Union":
        options = [annotation_strategy(i) for i in inner]
        known = [o for o in options if o is not None]
        return st.one_of(*known) if known else None
    if outer == "Literal":
        try:
            values = [ast.literal_eval(i) for i in inner]
        except (ValueError, SyntaxError):
            return None
        return st.sampled_from(values)
    if outer in ("List", "list", "Sequence", "Set", "set", "FrozenSet", "Tuple", "tuple",
                 "Iterable", "Collection") and inner:
        item = annotation_strategy(inner[0])
        return st.lists(item, max_size=4) if item is not None else None
    if outer in ("Dict", "dict", "Mapping", "MutableMapping") and len(inner) == 2:
        value = annotation_strategy(inner[1])
        return st.dictionaries(st.text(max_size=10), value, max_size=4) \
            if value is not None else None
    return None


@dataclass
class InputPlan:
    source: str  # "llm" | "annotations" | "none"
    strategies: dict = field(default_factory=dict)  # parametre -> strateji nesnesi
    reason: str = ""


def plan_from_annotations(candidate: Candidate) -> InputPlan:
    strategies, missing = {}, []
    for name, annotation, has_default in candidate.params:
        strategy = annotation_strategy(annotation)
        if strategy is not None:
            strategies[name] = strategy
        elif not has_default:
            missing.append(f"{name}: {annotation or '?'}")
    if missing:
        return InputPlan("none", reason="düz veriyle üretilemeyen parametre: " + ", ".join(missing))
    return InputPlan("annotations", strategies)


def _cache_file(cache: Path, candidate: Candidate, package: str, old: str, new: str) -> Path:
    identity = f"{STRATEGY_PROMPT_VERSION}|{candidate.name}|{candidate.source}|{candidate.context}"
    key = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return cache / "difftest" / package.lower() / f"{old}-{new}" / \
        f"{candidate.qualname.replace('.', '_')[:50]}-{key}.json"


def plan_from_llm(candidate: Candidate, client, cache: Path, package: str, old: str,
                  new: str) -> InputPlan:
    """LLM'den strateji ifadeleri (önbellekli). Geçersiz ifadeler tip açıklamasına düşer."""
    cache_file = _cache_file(cache, candidate, package, old, new)
    answer = None
    if cache_file.exists():
        try:
            answer = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            answer = None
    if answer is None:
        if client is None:
            return plan_from_annotations(candidate)
        is_class = candidate.kind == "class"
        params = ", ".join(f"{n}: {a or 'no annotation'}" + (" (optional)" if d else "")
                           for n, a, d in candidate.params)
        prompt = PROMPT_TEMPLATE.format(
            package=package, old=old, new=new, kind="class" if is_class else "function",
            kind_title="Class" if is_class else "Function", name=candidate.qualname,
            module=candidate.module, changes=", ".join(candidate.changes[:6]),
            source=candidate.source[:6000],
            context=(f"Base classes in the same file:\n```python\n{candidate.context[:3000]}\n```\n"
                     if candidate.context else ""),
            param_word="field (it is constructed as Class(**values))" if is_class else
            "parameter (it is called with keyword arguments)",
            optional="- Optional fields/parameters may be left out.\n", params=params)
        answer = client.extract(SYSTEM_PROMPT, prompt, SCHEMA, tool="write_strategies",
                                description="Return Hypothesis strategies for the inputs.")
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(answer, ensure_ascii=False, indent=2), encoding="utf-8")
    if not answer.get("testable"):
        return InputPlan("none", reason="LLM: " + " ".join(str(answer.get("reason", "")).split()))
    fallback = plan_from_annotations(candidate)
    strategies, problems = {}, []
    names = {n for n, _, _ in candidate.params}
    for name, expression in (answer.get("strategies") or {}).items():
        if name not in names:
            continue
        try:
            strategies[name] = eval_strategy(str(expression))
        except Exception as e:  # noqa: BLE001 - UnsafeStrategy, Hypothesis'in argüman hataları
            problems.append(f"{name}: {e}")
            if name in fallback.strategies:
                strategies[name] = fallback.strategies[name]
    for name, strategy in fallback.strategies.items():
        strategies.setdefault(name, strategy)  # LLM'in vermediği parametreler: tip açıklaması
    required = [n for n, _, d in candidate.params if not d and n not in strategies]
    if required:
        return InputPlan("none", reason="strateji yok: " + ", ".join(required)
                         + (f" ({'; '.join(problems)})" if problems else ""))
    return InputPlan("llm", strategies, "; ".join(problems))


def generate_inputs(plan: InputPlan, examples: int, required: set[str] | None = None,
                    seed: int = 0) -> list[dict]:
    """Hypothesis ile deterministik, JSON'a çevrilebilir girdiler (tekrarsız).
    required: her girdide bulunacak parametreler (varsayılanı olmayanlar); diğerleri bazen
    verilmez (varsayılan değer de denenmiş olur)."""
    from hypothesis import HealthCheck, Phase, given, settings
    from hypothesis import seed as hypothesis_seed
    from hypothesis import strategies as st

    collected: list[dict] = []
    seen: set[str] = set()

    required = required or set()
    must = {k: v for k, v in plan.strategies.items() if k in required}
    optional = {k: v for k, v in plan.strategies.items() if k not in required}

    @hypothesis_seed(seed)
    @settings(max_examples=examples, database=None, derandomize=True, deadline=None,
              phases=[Phase.explicit, Phase.generate], suppress_health_check=list(HealthCheck))
    @given(st.fixed_dictionaries(must, optional=optional))
    def collect(values):
        try:
            text = json.dumps(values, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            return
        if text not in seen:
            seen.add(text)
            collected.append(values)

    collect()
    return collected


# --------------------------------------------------------------------------------------
# 3. ÇALIŞTIR: proje ortamında çalışan betik (projenin ortamında hypothesis gerekmez)
# --------------------------------------------------------------------------------------

# Sonuçları karşılaştırılabilir düz veriye çeviren kod. Hem karşılaştırma betiğinde hem de
# üretilen davranış testlerinde (testgen.py) AYNI metin kullanılır: test, karşılaştırmanın
# gördüğü değeri görür.
NORMALIZE = r'''
ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")

def normalize(value, depth=0):
    if depth > 8:
        return "<derin>"
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, enum.Enum):
        return {"__enum__": type(value).__name__, "value": normalize(value.value, depth + 1)}
    if isinstance(value, (list, tuple)):
        return [normalize(v, depth + 1) for v in value[:50]]
    if isinstance(value, (set, frozenset)):
        return sorted((normalize(v, depth + 1) for v in value), key=repr)[:50]
    if isinstance(value, dict):
        return {str(k): normalize(v, depth + 1) for k, v in sorted(value.items(), key=lambda kv: repr(kv[0]))[:50]}
    if isinstance(value, bytes):
        return {"__bytes__": value[:200].hex()}
    kind = type(value).__name__
    dump = getattr(value, "model_dump", None) or (getattr(value, "dict", None) if hasattr(value, "__fields__") else None)
    if callable(dump):  # pydantic 2: model_dump, pydantic 1: dict
        try:
            return {"__type__": kind, "fields": normalize(dump(), depth + 1)}
        except Exception:
            pass
    if dataclasses.is_dataclass(value):
        return {"__type__": kind, "fields": {f.name: normalize(getattr(value, f.name, None), depth + 1) for f in dataclasses.fields(value)}}
    if hasattr(value, "__attrs_attrs__"):
        return {"__type__": kind, "fields": {a.name: normalize(getattr(value, a.name, None), depth + 1) for a in value.__attrs_attrs__}}
    return {"__type__": kind, "repr": ADDRESS.sub("", repr(value))[:300]}
'''

HARNESS = r'''
import dataclasses, enum, importlib, json, math, re, signal, sys, warnings
warnings.simplefilter("ignore")
spec = json.load(open(sys.argv[1], encoding="utf-8"))
for root in reversed(spec["roots"]):
    sys.path.insert(0, root)
''' + NORMALIZE + r'''

class CallTimeout(BaseException):
    pass

def on_alarm(signum, frame):
    raise CallTimeout()

if hasattr(signal, "SIGALRM"):
    signal.signal(signal.SIGALRM, on_alarm)

def call(target, kwargs):
    if hasattr(signal, "setitimer"):
        signal.setitimer(signal.ITIMER_REAL, spec["timeout"])
    try:
        return {"ok": normalize(target(**kwargs))}
    except CallTimeout:
        return {"error": "Timeout", "message": "süre aşıldı"}
    except Exception as e:
        return {"error": type(e).__name__, "message": ADDRESS.sub("", str(e))[:300]}
    finally:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)

results = {}
for item in spec["functions"]:
    try:
        target = importlib.import_module(item["module"])
        for part in item["qualname"].split("."):
            target = getattr(target, part)
    except BaseException as e:
        results[item["id"]] = {"import_error": f"{type(e).__name__}: {ADDRESS.sub('', str(e))[:300]}"}
        continue
    outputs = []
    for kwargs in item["inputs"]:
        first = call(target, kwargs)
        if spec["repeat"]:
            second = call(target, kwargs)
            if json.dumps(first, sort_keys=True) != json.dumps(second, sort_keys=True):
                first["nondeterministic"] = True
        outputs.append(first)
    results[item["id"]] = {"outputs": outputs}
json.dump(results, open(sys.argv[2], "w", encoding="utf-8"))
'''


def run_harness(python: Path, cwd: Path, roots: list[Path], functions: list[dict],
                workdir: Path, label: str, repeat: bool) -> dict:
    """Betiği verilen ortamda çalıştırır; {id: {"outputs": [...]} | {"import_error": ...}}."""
    from .verifier import clean_environment

    script = workdir / "cub_difftest_harness.py"
    script.write_text(HARNESS, encoding="utf-8")
    spec_file, out_file = workdir / f"spec-{label}.json", workdir / f"sonuc-{label}.json"
    spec_file.write_text(json.dumps({"roots": [str(r) for r in roots], "functions": functions,
                                     "timeout": CALL_TIMEOUT, "repeat": repeat}),
                         encoding="utf-8")
    try:
        proc = subprocess.run([str(python), str(script), str(spec_file), str(out_file)],
                              cwd=cwd, env=clean_environment(python), capture_output=True,
                              text=True, timeout=RUN_TIMEOUT, check=False)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{label}: {RUN_TIMEOUT} sn içinde bitmedi") from e
    if proc.returncode != 0 or not out_file.exists():
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
        raise RuntimeError(f"{label}: karşılaştırma betiği çalışmadı: " + " | ".join(tail))
    return json.loads(out_file.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------
# 4. KARŞILAŞTIR
# --------------------------------------------------------------------------------------

DIFF_TEXT = {
    "result_changed": "sonuç değişti",
    "now_raises": "artık hata veriyor",
    "no_longer_raises": "artık hata vermiyor",
    "exception_changed": "hata türü değişti",
}


def _show(output: dict) -> str:
    if "error" in output:
        return f"{output['error']}: {output.get('message', '')}"[:300]
    return json.dumps(output.get("ok"), ensure_ascii=False, sort_keys=True)[:300]


def compare_outputs(old: dict, new: dict) -> str | None:
    """İki çıktı arasındaki farkın türü; aynıysa None. Hata mesajları karşılaştırılmaz
    (sürümler arasında metin değişir), hata TÜRÜNÜN adı karşılaştırılır."""
    if "error" in old and "error" in new:
        return None if old["error"] == new["error"] else "exception_changed"
    if "error" in new:
        return "now_raises"
    if "error" in old:
        return "no_longer_raises"
    same = json.dumps(old.get("ok"), sort_keys=True) == json.dumps(new.get("ok"), sort_keys=True)
    return None if same else "result_changed"


def compare_function(candidate: Candidate, inputs: list[dict], old: dict, new: dict,
                     plan: InputPlan):
    from ...models import BehaviorDiff

    result = FunctionComparison(candidate.name, candidate.file, candidate.line, "same",
                                inputs=len(inputs), strategy=plan.source,
                                changes=list(candidate.changes), kind=candidate.kind,
                                module=candidate.module, qualname=candidate.qualname)
    if "import_error" in old:
        result.status, result.reason = "error", f"eski sürümde yüklenemedi: {old['import_error']}"
        return result
    if "import_error" in new:
        result.status = "different"
        result.reason = f"yeni sürümde yüklenemiyor: {new['import_error']}"
        result.differences = len(inputs)
        return result
    nondeterministic = 0
    all_errors = True
    for values, before, after in zip(inputs, old["outputs"], new["outputs"], strict=False):
        if before.get("nondeterministic"):
            nondeterministic += 1
            continue
        all_errors &= "error" in before and "error" in after
        kind = compare_outputs(before, after)
        expected = ({"error": before["error"]} if "error" in before
                    else {"ok": before.get("ok")})
        result.cases.append({"input": values, "old": expected, "same": kind is None})
        if kind is None:
            continue
        result.differences += 1
        result.kinds[kind] = result.kinds.get(kind, 0) + 1
        if len(result.examples) < 5:
            result.examples.append(BehaviorDiff(
                kind, json.dumps(values, ensure_ascii=False, sort_keys=True)[:400],
                _show(before), _show(after)))
    if nondeterministic and nondeterministic >= len(inputs) / 2:
        result.status = "nondeterministic"
        result.reason = f"eski sürümde aynı girdiye farklı sonuçlar ({nondeterministic} girdi)"
    elif result.differences:
        result.status = "different"
    elif all_errors and inputs:
        result.reason = ("bütün girdilerde iki sürüm de hata verdi (girdiler değişen koda "
                         "ulaşmamış olabilir)")
    elif len(inputs) > 1 and len({json.dumps(o, sort_keys=True)
                                  for o in old["outputs"]}) == 1:
        result.reason = (f"bütün girdiler aynı sonucu verdi ({_show(old['outputs'][0])[:60]}): "
                         "değişen koda ulaşılmamış olabilir")
    return result


# --------------------------------------------------------------------------------------
# Diferansiyel test
# --------------------------------------------------------------------------------------


class PythonDifferentialTester(DifferentialTester):
    def __init__(self, cache: Path | None = None):
        self._cache = cache

    def compare(self, project: Path, usages: list[Usage], changes: dict[str, str], *,
                python: Path | None, package: str, old_version: str, new_version: str,
                llm=None, examples: int = DEFAULT_EXAMPLES, keep: bool = False,
                progress=None) -> DifferentialResult:
        from ...core.cache import cache_root
        from ...core.llm import LLMError
        from .codemod import _LazyLLM
        from .environment import (
            EnvironmentSetupError,
            build_environment,
            find_project_install,
            link_project,
            version_mismatch,
        )
        from .verifier import apply_changes, copy_project

        log = progress or (lambda message: None)
        project = project.resolve()
        cache = self._cache or cache_root()
        result = DifferentialResult()
        if python is None:
            result.notes.append("projenin sanal ortamı gerekli (--python veya proje/.venv)")
            return result
        candidates, result.skipped = find_candidates(project, usages)
        if not candidates:
            result.notes.append("karşılaştırılabilecek saf fonksiyon veya sınıf bulunamadı")
            return result
        try:
            problem = version_mismatch(python, package, old_version)
        except EnvironmentSetupError as e:
            problem = str(e)
        if problem:
            result.notes.append(problem)
            return result

        # 2. girdiler (botun ortamında)
        lazy = _LazyLLM(llm)
        specs, plans = [], {}
        for index, candidate in enumerate(candidates):
            try:
                plan = plan_from_llm(candidate, lazy.get() if llm else None, cache, package,
                                     old_version, new_version)
            except LLMError as e:
                result.notes.append(f"{candidate.name}: LLM hatası, tip açıklamaları "
                                    f"kullanıldı ({str(e).splitlines()[0][:120]})")
                plan = plan_from_annotations(candidate)
            if llm and lazy.error and not any("LLM" in n for n in result.notes):
                result.notes.append(f"LLM kullanılamadı: {lazy.error}")
            required = {n for n, _, has_default in candidate.params if not has_default}
            inputs = generate_inputs(plan, examples, required) if plan.strategies or \
                not candidate.params else []
            if not candidate.params:
                inputs = [{}]
            if not inputs:
                result.functions.append(FunctionComparison(
                    candidate.name, candidate.file, candidate.line, "untestable",
                    reason=plan.reason or "girdi üretilemedi", strategy=plan.source,
                    changes=list(candidate.changes), kind=candidate.kind))
                continue
            log(f"  {candidate.name}: {len(inputs)} girdi ({plan.source})")
            plans[str(index)] = (candidate, plan, inputs)
            specs.append({"id": str(index), "module": candidate.module,
                          "qualname": candidate.qualname, "inputs": inputs})
        if not specs:
            return result

        # 3. iki ortamda çalıştır
        workdir = Path(tempfile.mkdtemp(prefix="cub-difftest-"))
        try:
            old_copy, new_copy = workdir / "eski" / project.name, workdir / "yeni" / project.name
            old_venv = python.parent.parent
            skip = [old_venv] if project in old_venv.absolute().parents else []
            copy_project(project, old_copy, skip)
            copy_project(project, new_copy, skip)
            apply_changes(new_copy, changes)
            env = build_environment(python, project, package, new_version, cache, progress=log)
            link_project(env, find_project_install(python, project), project, new_copy)
            roots = sorted({c.root for c, _, _ in plans.values()})
            log(f"Diferansiyel test: {len(specs)} fonksiyon/sınıf, eski sürüm")
            old = run_harness(python, old_copy, [old_copy / r for r in roots], specs, workdir,
                              "eski", repeat=True)
            log(f"Diferansiyel test: {package} {new_version} + düzeltme")
            new = run_harness(env.python, new_copy, [new_copy / r for r in roots], specs,
                              workdir, "yeni", repeat=False)
            for key, (candidate, plan, inputs) in plans.items():
                result.functions.append(compare_function(candidate, inputs, old.get(key, {}),
                                                         new.get(key, {}), plan))
            if keep:
                result.workdir = str(workdir)
        except (EnvironmentSetupError, RuntimeError, OSError) as e:
            result.notes.append(f"Diferansiyel test çalıştırılamadı: {e}")
        finally:
            if not keep:
                shutil.rmtree(workdir, ignore_errors=True)
        order = {"different": 0, "error": 1, "nondeterministic": 2, "same": 3, "untestable": 4}
        result.functions.sort(key=lambda f: (order.get(f.status, 9), f.function))
        return result
