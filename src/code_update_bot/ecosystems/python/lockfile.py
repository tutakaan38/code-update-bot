"""Kilit dosyasını (uv.lock) PR için güncellemek: `uv lock --upgrade-package <paket>==<sürüm>`
(doğrulanan sürüme sabitlenir).

Sadece o paket (ve gerektirdikleri) yükseltilir; diğer kilitli sürümler aynı kalır. poetry.lock
ve diğerleri henüz yok: PR açıklamasında elle yapılacak iş olarak kalır. Paket kodu çalışmaz
(uv lock kurulum yapmaz); gizli ortam değişkenleri geçmez.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .verifier import SECRET_RE

TIMEOUT = 900
OTHER_LOCKS = ("poetry.lock", "Pipfile.lock", "pdm.lock")


def update_lockfile(project: Path, package: str, version: str) -> tuple[list[Path], str]:
    lock = project / "uv.lock"
    if not lock.is_file():
        other = next((name for name in OTHER_LOCKS if (project / name).is_file()), None)
        return [], (f"{other} güncellenmedi (henüz desteklenmiyor): elle güncelleyip commit "
                    f"edin" if other else "")
    uv = shutil.which("uv")
    if uv is None:
        return [], "uv.lock güncellenmedi: uv bulunamadı (`uv lock --upgrade-package ...`)"
    env = {k: v for k, v in os.environ.items() if not SECRET_RE.search(k)}
    command = [uv, "lock", "--upgrade-package", f"{package}=={version}"]
    before = lock.read_bytes()
    try:
        result = subprocess.run(command, cwd=project, env=env, capture_output=True, text=True,
                                timeout=TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"uv lock çalıştırılamadı: {e}") from e
    if result.returncode != 0:
        tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-5:])
        raise RuntimeError(f"uv lock başarısız: {tail}")
    if lock.read_bytes() == before:
        return [], ""
    return [lock], f"Kilit dosyası güncellendi: `uv.lock` (`uv lock --upgrade-package {package}=={version}`)"
