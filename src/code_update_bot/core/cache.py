"""Botun önbellek klasörü.

İndirilen paketler ve hesaplanan API farkları burada tutulur. Test edilen projenin
ya da botun reposunun İÇİNE hiçbir şey yazılmaz.

Öncelik sırası:
    1. Komut satırı:     code-update-bot ... --cache-dir /bir/yer   (ortam değişkenini ayarlar)
    2. Ortam değişkeni:  CODE_UPDATE_BOT_CACHE=/bir/yer
    3. İşletim sisteminin önbellek klasörü:
         Linux:   ~/.cache/code-update-bot   (XDG_CACHE_HOME varsa onun altında)
         macOS:   ~/Library/Caches/code-update-bot
         Windows: %LOCALAPPDATA%\\code-update-bot\\Cache

Klasörün tamamı istenildiği zaman silinebilir; bot gerektiğinde yeniden oluşturur.
"""

import os
import sys
from pathlib import Path

ENV_VAR = "CODE_UPDATE_BOT_CACHE"


def cache_root() -> Path:
    override = os.environ.get(ENV_VAR)
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "code-update-bot" / "Cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "code-update-bot"
    xdg = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(xdg) / "code-update-bot"
