"""LLM'in yazdığı codemod kodunu ÇALIŞTIRMADAN önce denetler.

Codemod'lar Python kodudur ve kullanıcının bilgisayarında çalışır. LLM bir hata yapabilir ya da
okuduğu sürüm notlarına gizlenmiş bir talimatla zararlı kod üretebilir. Bu yüzden kod önce
statik olarak incelenir; sadece "LibCST ile ağaç dönüştürmek" için gereken yapılar kabul edilir.

Bu, katmanlı savunmanın ilk katmanıdır. İkinci katman codemod_runner.py: kod ayrı ve izole bir
süreçte, kısıtlı builtin'lerle, zaman ve bellek sınırıyla çalışır. Hiçbir katman tek başına
kusursuz değildir; birlikte "LLM'in yanlışlıkla dosya silmesi / ağa çıkması" riskini pratikte
kapatırlar.

Kurallar:
  - import sadece izin listesinden: libcst'nin belirli alt modülleri, typing, re, ...
    (libcst'nin bazı alt modülleri os/subprocess import ediyor; 'from libcst.tool import os'
    gibi dolaylı yollar bu yüzden kapalı)
  - yasak isimler: eval, exec, compile, open, __import__, getattr, globals, ...
  - dunder özniteliklere erişim yok (x.__class__, f.__globals__ ...); tek istisna __init__
  - alt çizgili özniteliklere sadece self._x / cls._x biçiminde erişilebilir
  - tehlikeli modül adları öznitelik olarak da kullanılamaz (cst.tool.os, x.subprocess ...)
  - 'global' yok; kod 'Codemod' adında bir sınıf tanımlamalı
"""

from __future__ import annotations

import ast

MAX_CODE_CHARS = 30_000

ALLOWED_MODULES = {
    "libcst", "libcst.matchers", "libcst.metadata", "libcst.helpers",
    "typing", "typing_extensions", "re", "dataclasses", "collections", "itertools",
    "functools", "enum", "textwrap", "string", "keyword",
}

# Bunlar öznitelik adı olarak da yasak: bir izinli modülün içinden bu modüllere ulaşılmasın
DANGEROUS_NAMES = {
    "os", "sys", "subprocess", "shutil", "socket", "pathlib", "importlib", "builtins", "ctypes",
    "io", "signal", "threading", "multiprocessing", "pickle", "marshal", "tempfile", "glob",
    "urllib", "http", "ssl", "asyncio", "inspect", "gc", "code", "codeop", "pty", "resource",
    "posix", "nt", "select", "mmap", "fcntl", "runpy", "zipimport", "pkgutil", "site",
    "sysconfig", "platform", "webbrowser", "system", "popen", "spawn", "execv", "fork",
}

FORBIDDEN_NAMES = {
    "eval", "exec", "compile", "open", "input", "__import__", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "breakpoint", "help", "memoryview", "exit", "quit",
    "__builtins__", "__loader__", "__spec__", "__file__", "__build_class__", "type",
}

ALLOWED_DUNDER_ATTRIBUTES = {"__init__"}


class UnsafeCodemod(ValueError):
    """Codemod kodu güvenlik denetiminden geçmedi."""


def _module_allowed(name: str) -> bool:
    return name in ALLOWED_MODULES


def check_code(code: str) -> None:
    """Kod kurallara uymuyorsa UnsafeCodemod fırlatır (mesaj Türkçe ve satır numaralı)."""
    if len(code) > MAX_CODE_CHARS:
        raise UnsafeCodemod(f"Kod çok uzun ({len(code)} karakter, sınır {MAX_CODE_CHARS}).")
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise UnsafeCodemod(f"Sözdizimi hatası, satır {e.lineno}: {e.msg}") from e

    problems = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, ast.Import):
            problems += [f"satır {line}: '{a.name}' import edilemez"
                         for a in node.names if not _module_allowed(a.name)]
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module or not _module_allowed(node.module):
                problems.append(f"satır {line}: 'from {node.module or '.'}' import edilemez")
            problems += [f"satır {line}: '{a.name}' import edilemez" for a in node.names
                         if a.name.startswith("_") or a.name in DANGEROUS_NAMES or a.name == "*"]
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append(f"satır {line}: '{node.id}' kullanılamaz")
        elif isinstance(node, ast.Attribute):
            name = node.attr
            own = isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")
            if name.startswith("__") and name.endswith("__"):
                if name not in ALLOWED_DUNDER_ATTRIBUTES:
                    problems.append(f"satır {line}: '.{name}' özniteliğine erişilemez")
            elif name.startswith("_") and not own:
                problems.append(f"satır {line}: '.{name}' özniteliğine erişilemez "
                                f"(sadece self._x biçimi)")
            elif name in DANGEROUS_NAMES:
                problems.append(f"satır {line}: '.{name}' özniteliğine erişilemez")
        elif isinstance(node, ast.Global):
            problems.append(f"satır {line}: 'global' kullanılamaz")
        elif isinstance(node, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor, ast.AsyncWith)):
            problems.append(f"satır {line}: async kod kullanılamaz")

    if not any(isinstance(n, ast.ClassDef) and n.name == "Codemod" for n in tree.body):
        problems.append("'Codemod' adında bir sınıf tanımlanmalı")
    if problems:
        raise UnsafeCodemod("Codemod güvenlik denetiminden geçmedi:\n  " + "\n  ".join(problems))
