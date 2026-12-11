"""Kilit dosyasını (package-lock.json / pnpm-lock.yaml) PR için güncellemek.

Bot package.json'daki aralığı değiştirir; kilit dosyası eski sürümü gösterirse CI'daki
`npm ci` / `pnpm install --frozen-lockfile` kurulumu reddeder (opencommit fork'undaki ilk
gerçek PR'da "Install dependencies" adımı bu yüzden düştü). PR'ın commit'inden önce, geçici
worktree'de sadece kilit dosyası güncellenir:

  npm   npm install --package-lock-only --ignore-scripts <paket>@<sürüm>  (+ eşitleme)
  pnpm  pnpm add --lockfile-only --ignore-scripts <paket>@<sürüm>         (+ eşitleme)
  yarn  1'de "sadece kilit dosyası" kipi yok: PR açıklamasında elle yapılacak iş olarak kalır

Paket kodu çalışmaz (--ignore-scripts, node_modules kurulmaz); gizli ortam değişkenleri
(GITHUB_TOKEN, API anahtarları) npm'e geçmez.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .api_diff import node_environment
from .detector import find_lock
from .verifier import package_manager

TIMEOUT = 900


def update_lockfile(project: Path, package: str, version: str) -> tuple[list[Path], str]:
    """(değişen kilit dosyaları, not). Kilit dosyası yoksa ([], "").

    Kilit dosyası DOĞRULANAN sürüme sabitlenir: sadece `npm install --package-lock-only`
    aralığın en yenisini seçerdi (opencommit'te ^4.56.0 -> 4.104.0); CI bot'un denemediği bir
    sürümü test ederdi. Bu yüzden önce paket@sürüm eklenir, sonra botun yazdığı package.json
    geri konup kilit onunla eşitlenir (kilitteki 4.56.0 aralığa uyduğu için korunur)."""
    lock, root = find_lock(project)
    if lock is None:
        return [], ""
    try:
        manager = package_manager(lock, root)
    except RuntimeError as e:  # yarn berry
        return [], f"{lock.name} güncellenmedi: {e}"
    tool = manager[-1].split("@")[0]
    relative = project.resolve().relative_to(root.resolve()).as_posix()
    if tool == "npm":
        target = ["-w", relative] if relative != "." else []
        pin = ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit",
               "--no-fund", *target, f"{package}@{version}"]
        sync = ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit",
                "--no-fund"]
    elif tool == "pnpm":
        target = ["--filter", f"./{relative}"] if relative != "." else []
        pin = [*manager, *target, "add", "--lockfile-only", "--ignore-scripts",
               f"{package}@{version}"]
        sync = [*manager, "install", "--lockfile-only", "--ignore-scripts"]
    else:
        return [], (f"{lock.name} güncellenmedi (yarn 1'de sadece kilit dosyasını güncelleyen "
                    f"kip yok): `yarn install` çalıştırıp commit edin")
    before = lock.read_bytes()
    manifest = project / "package.json"
    written = manifest.read_bytes()  # botun yazdığı package.json
    try:
        _run(pin, root)
    finally:
        manifest.write_bytes(written)
    _run(sync, root)
    if lock.read_bytes() == before:
        return [], ""
    return [lock], (f"Kilit dosyası güncellendi: `{lock.name}` ({package} {version} sürümüne "
                    f"sabitlendi: `{' '.join(pin[:2] + pin[-1:])}`)")


def _run(command: list[str], cwd: Path) -> None:
    try:
        result = subprocess.run(command, cwd=cwd, env=node_environment(), capture_output=True,
                                text=True, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"{' '.join(command[:3])} çalıştırılamadı: {e}") from e
    if result.returncode != 0:
        tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-5:])
        raise RuntimeError(f"{' '.join(command[:3])} başarısız: {tail}")
