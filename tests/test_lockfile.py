"""PR için kilit dosyası güncelleme (npm, pnpm, uv). npm registry / PyPI'a erişir."""

import json
import shutil
import subprocess

import pytest

from code_update_bot.ecosystems.node.lockfile import update_lockfile as node_lock
from code_update_bot.ecosystems.python.lockfile import update_lockfile as python_lock

needs_npm = pytest.mark.skipif(shutil.which("npm") is None, reason="npm yok")


def node_project(tmp_path, spec="^2.0.0"):
    (tmp_path / "package.json").write_text(json.dumps(
        {"name": "demo", "version": "1.0.0", "dependencies": {"ms": "2.0.0"}}, indent=2) + "\n")
    subprocess.run(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit",
                    "--no-fund"], cwd=tmp_path, check=True, capture_output=True)
    # bot package.json'u yazdı (aralık), kilit hâlâ eski sürümde
    (tmp_path / "package.json").write_text(json.dumps(
        {"name": "demo", "version": "1.0.0", "dependencies": {"ms": spec}}, indent=2) + "\n")
    return tmp_path


@needs_npm
def test_npm_kilidi_dogrulanan_surume_sabitlenir(tmp_path):
    project = node_project(tmp_path)
    written = (project / "package.json").read_text()
    changed, note = node_lock(project, "ms", "2.1.1")
    lock = json.loads((project / "package-lock.json").read_text())
    assert changed == [project / "package-lock.json"]
    # aralığın en yenisi (2.1.3) değil, doğrulanan sürüm
    assert lock["packages"]["node_modules/ms"]["version"] == "2.1.1"
    assert lock["packages"][""]["dependencies"]["ms"] == "^2.0.0"
    assert (project / "package.json").read_text() == written  # botun yazdığı korunur
    assert not (project / "node_modules").exists()  # kurulum yapılmadı
    assert "2.1.1 sürümüne sabitlendi" in note
    # CI'daki gibi: npm ci kabul eder
    result = subprocess.run(["npm", "ci", "--ignore-scripts", "--dry-run"], cwd=project, check=False,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@needs_npm
def test_kilit_yoksa_bir_sey_yapilmaz(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies": {"ms": "^2.0.0"}}')
    assert node_lock(tmp_path, "ms", "2.1.1") == ([], "")


def test_yarn_1_icin_not(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies": {"ms": "^2.0.0"}}')
    (tmp_path / "yarn.lock").write_text("# yarn lockfile v1\n")
    changed, note = node_lock(tmp_path, "ms", "2.1.1")
    assert changed == [] and "yarn install" in note


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv yok")
def test_uv_kilidi(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["six>=1.15"]\n')
    subprocess.run(["uv", "lock", "--upgrade-package", "six==1.15.0"], cwd=tmp_path, check=True,
                   capture_output=True)
    changed, note = python_lock(tmp_path, "six", "1.16.0")
    assert changed == [tmp_path / "uv.lock"]
    assert 'name = "six"\nversion = "1.16.0"' in (tmp_path / "uv.lock").read_text()
    assert "uv lock --upgrade-package six==1.16.0" in note


def test_poetry_icin_not(tmp_path):
    (tmp_path / "poetry.lock").write_text("")
    changed, note = python_lock(tmp_path, "six", "1.16.0")
    assert changed == [] and "poetry.lock" in note


@needs_npm
def test_pnpm_kilidi(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"name": "demo", "version": "1.0.0", "packageManager": "pnpm@9.15.0",
         "dependencies": {"ms": "2.0.0"}}, indent=2) + "\n")
    result = subprocess.run(["npx", "-y", "pnpm@9", "install", "--lockfile-only",
                             "--ignore-scripts"], cwd=tmp_path, capture_output=True, check=False)
    if result.returncode != 0:
        pytest.skip("pnpm indirilemedi")
    manifest = json.loads((tmp_path / "package.json").read_text())
    manifest["dependencies"]["ms"] = "^2.0.0"
    (tmp_path / "package.json").write_text(json.dumps(manifest, indent=2) + "\n")
    written = (tmp_path / "package.json").read_text()
    changed, note = node_lock(tmp_path, "ms", "2.1.1")
    text = (tmp_path / "pnpm-lock.yaml").read_text()
    assert "pnpm-lock.yaml" in note
    assert changed == [tmp_path / "pnpm-lock.yaml"]
    assert "specifier: ^2.0.0\n        version: 2.1.1" in text
    assert (tmp_path / "package.json").read_text() == written
