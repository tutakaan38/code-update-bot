"""Davranış testleri: diferansiyel testin girdilerinden kalıcı pytest testleri üretir.

Diferansiyel test bir kez çalışır ve sonucu rapora yazar; ama yükseltmeden SONRA da davranışın
korunduğunu bilmek isteriz (bir sonraki değişiklik aynı fonksiyonu bozabilir). Bu modül her
karşılaştırılan fonksiyon/sınıf için şu testleri yazar:

  - Girdi: diferansiyel testin ürettiği girdilerden (JSON, bu yüzden Python sabiti olarak
    yazılabilir) en fazla MAX_SAME_CASES tanesi.
  - Beklenen: ESKİ sürümün orijinal kodla verdiği sonuç (normalleştirilmiş) ya da attığı hatanın
    türü. Yani test "yükseltmeden önceki davranış" ile karşılaştırır.
  - Diferansiyel testin "girdiler değişen koda ulaşmamış olabilir" dediği fonksiyonlar
    (bütün girdiler aynı sonucu ya da hep hata verdi) atlanır: davranışı kilitlemezler.
  - Yeni sürümde sonucu değişen girdiler de yazılır ama `xfail` ile işaretlenir: davranış
    değişikliği bilinçli mi, hata mı, kararı geliştirici verir (rapordaki "Davranış farkları").

Normalleştirme kodu, karşılaştırma betiğindekiyle AYNI metindir (difftest.NORMALIZE): test,
diferansiyel testin gördüğü değeri görür. Üretilen dosya projenin kendi test ortamında, başka
bir bağımlılık olmadan (sadece pytest) çalışır.
"""

from __future__ import annotations

import pprint
import re
from collections import Counter
from pathlib import Path

from ...core import newlines
from ...models import DifferentialResult
from .difftest import NORMALIZE

MAX_SAME_CASES = 10  # fonksiyon başına davranışı koruyan girdi
MAX_CHANGED_CASES = 3  # fonksiyon başına davranışı değişen (xfail) girdi
MAX_LITERAL_CHARS = 2000  # bundan uzun girdi/sonuç teste yazılmaz (okunamaz olur)

HEADER = '''"""Code Update Bot tarafından üretilen davranış testleri.

{package} {old} -> {new} yükseltmesi için. Her test, bir fonksiyonu (veya sınıfı) diferansiyel
testin ürettiği bir girdiyle çağırır ve sonucu ESKİ sürümün ({package} {old}) orijinal kodla
verdiği sonuçla karşılaştırır. Amaç: yükseltmeden sonra davranışın korunduğunu kilitlemek.

- Sonuçlar karşılaştırılmadan önce normalleştirilir (pydantic modeli -> alanları, nesne -> türü
  + alanları); hata veren girdilerde sadece hatanın TÜRÜ karşılaştırılır.
- xfail ile işaretli testler: yeni sürümde sonucu DEĞİŞEN girdiler. Değişiklik bilinçliyse
  beklenen değeri güncelleyin ya da testi silin; değilse kodu düzeltin.

Elle düzenlenebilir. Yeniden üretmek için: code-update-bot fix ... --package {package}
"""

import dataclasses
import enum
import importlib
import math
import re

import pytest
'''

FOOTER = '''

def _load(module, qualname):
    target = importlib.import_module(module)
    for part in qualname.split("."):
        target = getattr(target, part)
    return target


def _call(target, kwargs):
    try:
        return {{"ok": normalize(target(**kwargs))}}
    except Exception as e:  # noqa: BLE001 - beklenen hata türü karşılaştırılıyor
        return {{"error": type(e).__name__}}


CASES = {cases}


@pytest.mark.parametrize(("module", "qualname", "kwargs", "expected"), CASES)
def test_davranis_korunuyor(module, qualname, kwargs, expected):
    actual = _call(_load(module, qualname), kwargs)
    assert actual == expected
'''


def _literal(value) -> str | None:
    text = pprint.pformat(value, width=88, sort_dicts=True)
    return None if len(text) > MAX_LITERAL_CHARS else text


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return text.replace("\n", "\n" + pad)


def build_cases(result: DifferentialResult) -> tuple[list[str], Counter]:
    """pytest.param(...) satırları ve sayımlar (korunan / değişen / atlanan)."""
    params: list[str] = []
    counts: Counter = Counter()
    for item in result.functions:
        if item.status not in ("same", "different") or not item.module or not item.cases:
            continue
        if item.status == "same" and item.reason:
            # "bütün girdiler aynı sonucu verdi" / "hepsi hata verdi": girdiler değişen koda
            # ulaşmamış olabilir; böyle bir test davranışı kilitlemez, sadece gürültüdür
            counts["weak_functions"] += 1
            continue
        short = item.qualname or item.function.rsplit(".", 1)[-1]
        same = [c for c in item.cases if c["same"]][:MAX_SAME_CASES]
        changed = [c for c in item.cases if not c["same"]][:MAX_CHANGED_CASES]
        for number, case in enumerate(same + changed, 1):
            kwargs, expected = _literal(case["input"]), _literal(case["old"])
            if kwargs is None or expected is None:
                counts["skipped"] += 1
                continue
            test_id = re.sub(r"[^0-9A-Za-z_.]", "_", f"{short}-{number}")
            marks = ""
            if not case["same"]:
                marks = (",\n        marks=pytest.mark.xfail(reason=\"yeni sürümde sonuç "
                         "değişti (risk raporu: Davranış farkları)\", strict=False)")
                counts["changed"] += 1
            else:
                counts["same"] += 1
            params.append(
                f"    pytest.param(\n        {item.module!r}, {item.qualname!r},\n"
                f"        {_indent(kwargs, 8)},\n        {_indent(expected, 8)},\n"
                f"        id={test_id!r}{marks},\n    ),")
    return params, counts


def render_tests(result: DifferentialResult, package: str, old: str, new: str
                 ) -> tuple[str | None, Counter]:
    """Test dosyasının metni (üretilecek test yoksa None) ve sayımlar."""
    params, counts = build_cases(result)
    if not params:
        return None, counts
    cases = "[\n" + "\n".join(params) + "\n]"
    text = (HEADER.format(package=package, old=old, new=new)
            + NORMALIZE.rstrip() + "\n"
            + FOOTER.format(cases=cases))
    return text, counts


def find_tests_directory(project: Path) -> str:
    """Projede test dosyalarının en çok bulunduğu klasör (proje köküne göreli, '' = kök).
    Üretilen dosya oraya konursa projenin kendi pytest ayarıyla toplanır."""
    from .impact import project_files

    places: Counter = Counter()
    for path in project_files(project):
        if path.name.startswith("test_") and path.suffix == ".py":
            places[path.parent.relative_to(project).as_posix()] += 1
    if places:
        # Eşitlikte kısa yol (ör. "tests" > "tests/unit")
        best = min(places, key=lambda p: (-places[p], len(p), p))
        return "" if best == "." else best
    for name in ("tests", "test"):
        if (project / name).is_dir():
            return name
    return "tests"


def generated_tests_name(package: str) -> str:
    slug = re.sub(r"[^0-9a-z]+", "_", package.lower()).strip("_")
    return f"test_code_update_bot_{slug}.py"


def new_file_diff(text: str, file: str) -> str:
    """Yeni dosya için birleşik diff ('git apply' dosyayı oluşturur)."""
    return newlines.unified_diff("", text, file, new_file=True)
