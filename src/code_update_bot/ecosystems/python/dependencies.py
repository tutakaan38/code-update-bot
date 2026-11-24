"""Bağımlılık dosyalarındaki sürüm aralığını yeni sürüme taşır.

Kod yeni sürüme uyarlandıktan sonra bağımlılık satırı eski kalırsa iki sorun çıkar:
  - "pydantic>=1.8,<2" yeni sürümün kurulmasını engeller,
  - alt sınır yalan söyler: kod artık 1.x'te olmayan API'leri kullanıyor.

Kural: geliştiricinin yazım biçimi korunur, sınırlar yeni sürüme taşınır.

  ==1.10.13        ->  ==2.5.3          sabit sürüm
  >=1.8,<2         ->  >=2.5.3,<3       üst sınır vardı: bir sonraki major'a taşınır
  >=0.8.0          ->  >=2.0.25         üst sınır yoktu: eklenmez, alt sınır yükselir
  ^1.6.1 (Poetry)  ->  ^2.5.3
  ~1.4   (Poetry)  ->  ~2.5.3
  ^1.4 || ^2.0     ->  (dokunulmaz, elle bakılmalı)

Alt sınır, botun doğruladığı sürümdür (yeni sürüm). 0.x paketlerde "bir sonraki major"
bir sonraki minor'dır: 0.15.1 -> <0.16.

Dosyalar satır satır işlenir, sadece sürüm ifadesi değişir; yorumlar, boşluklar, tırnaklar
ve diğer satırlar olduğu gibi kalır. Kilit dosyaları (poetry.lock, uv.lock...) değiştirilmez;
yeniden üretilmeleri gerektiği not edilir.
"""

from __future__ import annotations

import re
from pathlib import Path

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from ...models import DependencyUpdate

OPERATOR = r"(?:===|==|!=|<=|>=|~=|<|>)"
VERSION = r"[\w.*+!-]+"
SPEC_RE = re.compile(rf"{OPERATOR}\s*{VERSION}(?:\s*,\s*{OPERATOR}\s*{VERSION})*")
LOCK_FILES = {
    "poetry.lock": "poetry lock --no-update", "uv.lock": "uv lock",
    "pdm.lock": "pdm lock --update-reuse", "Pipfile.lock": "pipenv lock",
}


def candidate_files(project: Path) -> list[Path]:
    files = [project / name for name in ("pyproject.toml", "setup.py", "setup.cfg")]
    files += sorted(project.glob("requirements*.txt")) + sorted(project.glob("requirements/*.txt"))
    return [f for f in files if f.is_file()]


def _name_pattern(package: str) -> str:
    """'flask-sqlalchemy' -> Flask_SQLAlchemy, flask.sqlalchemy ... hepsini yakalar."""
    parts = re.split(r"[-_.]+", canonicalize_name(package))
    return r"[-_.]+".join(re.escape(p) for p in parts)


def _next_major(version: Version) -> str:
    major, minor = (version.release + (0, 0))[:2]
    return f"0.{minor + 1}" if major == 0 else str(major + 1)


def new_pep440(spec: str, version: Version) -> str | None:
    """PEP 440 aralığı ('>=1.8,<2') için yeni aralık; değiştirilemiyorsa None."""
    try:
        specifiers = list(SpecifierSet(spec))
    except InvalidSpecifier:
        return None
    if not specifiers or any(s.operator in ("!=", "===") for s in specifiers):
        return None
    spaced = bool(re.search(rf"{OPERATOR}\s", spec))  # ">= 1.0" yazımı korunsun
    sep = ", " if re.search(r",\s", spec) else ","

    def fmt(op: str, value: str) -> str:
        return f"{op} {value}" if spaced else f"{op}{value}"

    if len(specifiers) == 1 and specifiers[0].operator == "==" and "*" not in specifiers[0].version:
        return fmt("==", str(version))
    upper = any(s.operator in ("<", "<=", "~=") or
                (s.operator == "==" and "*" in s.version) for s in specifiers)
    if upper:
        return sep.join([fmt(">=", str(version)), fmt("<", _next_major(version))])
    return fmt(">=", str(version))


def new_poetry(constraint: str, version: Version) -> str | None:
    text = constraint.strip()
    if "||" in text or "|" in text or text in ("", "*"):
        return None
    if text.startswith("^"):
        return f"^{version}"
    if text.startswith("~") and not text.startswith("~="):
        return f"~{version}"
    if re.fullmatch(VERSION, text):  # Poetry'de yalın sürüm = tam eşleşme
        return str(version)
    return new_pep440(text, version)


def update_declarations(project: Path, package: str, version: str) -> DependencyUpdate:
    """Paketin bütün bağımlılık satırlarını yeni sürüme taşıyan değişiklikler."""
    target = Version(version)
    name = _name_pattern(package)
    # Paket adı: önünde/arkasında başka bir ad karakteri olmamalı ("pydantic-core",
    # "pydantic.mypy" eşleşmesin); ardından isteğe bağlı [ekstralar]
    pep508 = re.compile(rf"(?<![\w.-])(?i:{name})(?![\w-]|\.\w)\s*(\[[^\]]*\])?\s*(?={OPERATOR})")
    poetry = re.compile(rf'^(\s*["\']?(?i:{name})["\']?\s*=\s*(?:\{{[^}}]*?\bversion\s*=\s*)?")'
                        r'([^"]*)(")')
    update = DependencyUpdate(package=package, version=version)
    for path in candidate_files(project):
        relative = str(path.relative_to(project))
        before = path.read_text(encoding="utf-8")
        lines = before.splitlines(keepends=True)
        for index, line in enumerate(lines):
            new_line = None
            if path.name == "pyproject.toml" and (m := poetry.match(line)):
                old_spec = m.group(2)
                new_spec = new_poetry(old_spec, target)
                if new_spec is not None:
                    new_line = line[:m.start(2)] + new_spec + line[m.end(2):]
            elif m := pep508.search(line):
                spec_match = SPEC_RE.match(line, m.end())
                if spec_match is None:
                    continue
                old_spec = spec_match.group(0)
                new_spec = new_pep440(old_spec, target)
                if new_spec is not None:
                    new_line = line[:spec_match.start()] + new_spec + line[spec_match.end():]
            else:
                continue
            if new_spec is None:
                update.manual.append(f"{relative}:{index + 1}: '{old_spec.strip()}' "
                                     "otomatik değiştirilemedi, elle güncellenmeli")
            elif new_line != line:
                update.changes.append(f"{relative}:{index + 1}: {old_spec.strip()} -> {new_spec}")
                lines[index] = new_line
        after = "".join(lines)
        if after != before:
            update.files[relative] = after
    for lock, command in LOCK_FILES.items():
        if update.files and (project / lock).is_file():
            update.manual.append(f"{lock} değişmedi: bağımlılık dosyası güncellendikten sonra "
                                 f"yeniden üretilmeli ({command})")
    return update

