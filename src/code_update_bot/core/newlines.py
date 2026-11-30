"""Satır sonlarının korunması (CRLF / LF).

Bot dosyaları `read_text` ile okur: Python satır sonlarını "\\n"e çevirir ve bütün analiz,
codemod ve diff bu metinle çalışır. Dosya YAZILIRKEN (izole kopya, --apply) ve yama
ÜRETİLİRKEN orijinal satır sonu geri konmalı; yoksa Windows satır sonlu (CRLF) bir dosyada
tek satırlık düzeltme bütün dosyayı değiştirmiş görünür ve yama `git apply` ile uygulanamaz.
"""

from __future__ import annotations

import difflib
from pathlib import Path

NO_NEWLINE = "\\ No newline at end of file\n"


def detect(path: Path) -> str:
    """Dosyanın satır sonu: dosyada CRLF varsa "\\r\\n", yoksa (veya dosya yoksa) "\\n"."""
    try:
        with open(path, "rb") as file:
            return "\r\n" if b"\r\n" in file.read() else "\n"
    except OSError:
        return "\n"


def restore(text: str, newline: str) -> str:
    """"\\n"li metni dosyanın satır sonuna çevirir."""
    return text if newline == "\n" else text.replace("\r\n", "\n").replace("\n", newline)


def write(path: Path, text: str, newline: str | None = None) -> None:
    """Metni yazar; satır sonu verilmezse dosyanın mevcut satır sonu korunur."""
    newline = newline or detect(path)
    with open(path, "w", encoding="utf-8", newline="") as file:
        file.write(restore(text, newline))


def unified_diff(before: str, after: str, file: str, newline: str = "\n",
                 new_file: bool = False) -> str:
    """`git apply` ile uygulanabilen birleşik diff: satır sonları dosyanınki gibi, son satırda
    satır sonu yoksa git'in beklediği işaret eklenir."""
    lines = difflib.unified_diff(
        restore(before, newline).splitlines(keepends=True),
        restore(after, newline).splitlines(keepends=True),
        fromfile="/dev/null" if new_file else f"a/{file}", tofile=f"b/{file}")
    out = []
    for line in lines:
        if line.endswith("\n"):
            out.append(line)
        else:
            out.append(line + "\n" + NO_NEWLINE)
    return "".join(out)
