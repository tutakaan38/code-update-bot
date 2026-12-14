"""Risk Reporter: yükseltmenin riskini değerlendirir ve Markdown rapor yazar.

Dilden bağımsızdır (Python ve Node aynı raporu kullanır): girdi, `codemod --json` çıktısındaki
sözlüktür. Raporun bölümleri:

  - Özet: genel risk seviyesi ve gerekçeleri, sayılar
  - Yapılması gerekenler: öncelik sırasıyla, dosya:satır ile
  - Değişiklik bazında: her kütüphane değişikliği için kullanım, düzeltme, kapsam, risk
  - Testler: doğrulama sonucu ve döngü
  - Davranış farkları: diferansiyel test
  - Test kapsamı, bağımlılık dosyası, yöntem

Risk kuralları açıklanabilir olsun diye basit tutuldu (her seviyenin gerekçesi rapora yazılır):

  Kullanım durumu                         Risk
  --------------------------------------  -----------------------------------------------
  düzeltildi                              Düşük (satır hiçbir testte çalışmıyorsa Orta)
  değişiklik gerekmiyor                   Düşük
  olası kullanım (tipi belirsiz)          Orta (kullanımdan kaldırma ise Düşük)
  davranış değişikliği                    Yüksek (testler satırı çalıştırıyorsa Orta)
  düzeltilemedi (elle)                    Yüksek (kullanımdan kaldırma ise Orta: kod çalışır)

  Doğrulama: testler başlayamadı / kırık kaldı / düzeltme bozdu -> Yüksek; yeni tip hatası ->
  Orta; doğrulama yapılmadı -> Orta. Diferansiyel test: davranış farkı -> Yüksek.
  Genel seviye: en yüksek kalem.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime

from ..models import RiskItem, RiskLevel, RiskReport

LEVEL_TEXT = {RiskLevel.HIGH: "YÜKSEK", RiskLevel.MEDIUM: "ORTA", RiskLevel.LOW: "DÜŞÜK"}
LEVEL_ICON = {RiskLevel.HIGH: "🔴", RiskLevel.MEDIUM: "🟡", RiskLevel.LOW: "🟢"}
ORDER = {RiskLevel.HIGH: 0, RiskLevel.MEDIUM: 1, RiskLevel.LOW: 2}
KIND_TEXT = {
    "removed": "kaldırıldı", "renamed": "taşındı / adı değişti", "signature": "imza değişti",
    "deprecated": "kullanımdan kalkıyor", "behavior": "davranış değişti",
}
STATUS_TEXT = {
    "fixed": "düzeltildi", "not_needed": "değişiklik gerekmiyor", "possible": "olası",
    "behavior": "davranış (kodla düzeltilmez)", "manual": "elle düzeltilmeli",
}
DIFF_TEXT = {
    "result_changed": "sonuç değişti", "now_raises": "artık hata veriyor",
    "no_longer_raises": "artık hata vermiyor", "exception_changed": "hata türü değişti",
}
STARTUP_ERROR = "<pytest başlatılamadı>"
MAX_LOCATIONS = 10
MAX_ROWS = 40


def _max(levels) -> RiskLevel:
    levels = list(levels)
    return min(levels, key=ORDER.get) if levels else RiskLevel.LOW


def _cell(text) -> str:
    """Markdown tablo hücresi: | ve satır sonları tabloyu bozmasın."""
    return " ".join(str(text).split()).replace("|", "\\|")


def _code(text, table: bool = False) -> str:
    """Satır içi kod. table=True: Markdown tablosu hücresinde; '|' kaçışlanır (TypeScript
    hatalarındaki `string | null` tabloyu sütunlara bölüyordu)."""
    text = " ".join(str(text).split())
    if table:
        text = text.replace("|", "\\|")
    return f"`{text}`" if "`" not in text else f"``{text}``"


def _more(items: list, limit: int) -> str:
    return f" ve {len(items) - limit} tane daha" if len(items) > limit else ""


# --------------------------------------------------------------------------------------
# 1. Kullanımların durumu
# --------------------------------------------------------------------------------------


def usage_status(data: dict) -> list[dict]:
    """Her kullanım için: durum (fixed/not_needed/possible/behavior/manual), risk, gerekçe."""
    fixed = {(f.get("symbol"), f.get("file"), line)
             for f in data.get("fixes") or [] for line in f.get("lines", [])}
    skipped = {(s.get("symbol"), s.get("file"), s.get("line")): s.get("reason", "")
               for s in data.get("skipped") or []}
    units = defaultdict(list)
    for unit in data.get("codemods") or []:
        units[unit.get("symbol")].append(unit)
    rows = []
    for usage in data.get("usages") or []:
        change = usage.get("change", {})
        symbol, kind = change.get("symbol", ""), change.get("kind", "")
        key = (symbol, usage.get("file"), usage.get("line"))
        covered = usage.get("covered_by_tests")
        reason = skipped.get(key, "")
        if key in fixed:
            status = "fixed"
        elif "gerekmiyor" in reason:
            status = "not_needed"
        elif "olası" in reason or not usage.get("certain", True):
            status = "possible"
        elif "davranış" in reason or kind == "behavior":
            status = "behavior"
        else:
            status = "manual"
            states = {u.get("status") for u in units.get(symbol, [])}
            reason = next((u.get("explanation") or u.get("error") for u in units.get(symbol, [])
                           if u.get("status") == "manual" and (u.get("explanation")
                                                               or u.get("error"))), "")
            if not reason:
                reason = ("LLM gerekli (LLM kapalıydı)" if "needs_llm" in states else
                          "codemod başarısız" if "failed" in states else
                          "codemod bu satırı değiştirmedi")
        level, why = _usage_risk(status, kind, covered)
        rows.append({"usage": usage, "symbol": symbol, "kind": kind, "status": status,
                     "level": level, "why": why, "reason": reason, "covered": covered})
    return rows


def _usage_risk(status: str, kind: str, covered) -> tuple[RiskLevel, str]:
    if status == "fixed":
        if covered is False:
            return RiskLevel.MEDIUM, "düzeltilen satır hiçbir testte çalışmıyor"
        return RiskLevel.LOW, "otomatik düzeltildi"
    if status == "not_needed":
        return RiskLevel.LOW, "değişiklik gerekmiyor"
    if status == "possible":
        if kind == "deprecated":
            return RiskLevel.LOW, "olası kullanım; değişiklik sadece kullanımdan kaldırma"
        return RiskLevel.MEDIUM, "olası kullanım: alıcının tipi belirsiz, elle kontrol edilmeli"
    if status == "behavior":
        if covered:
            return RiskLevel.MEDIUM, "davranış değişikliği; testler bu satırı çalıştırıyor"
        return RiskLevel.HIGH, "davranış değişikliği ve bu satırı çalıştıran test yok"
    if kind == "deprecated":
        return RiskLevel.MEDIUM, "düzeltilemedi ama kod çalışmaya devam eder (uyarı verir)"
    return RiskLevel.HIGH, "düzeltilemedi: yeni sürümde kod kırılır"


# --------------------------------------------------------------------------------------
# 2. Değerlendirme
# --------------------------------------------------------------------------------------


def describe_differences(inputs: int, kinds: dict[str, int], reason: str = "") -> str:
    """'30 girdiden 5 tanesinde sonuç değişti, 3 tanesinde artık hata veriyor'.
    Fark türü yoksa (ör. yeni sürümde yüklenemiyor) sebep."""
    if not kinds:
        return reason
    parts = [f"{count} tanesinde {DIFF_TEXT.get(kind, kind)}"
             for kind, count in sorted(kinds.items(), key=lambda kv: -kv[1])]
    return f"{inputs} girdiden " + ", ".join(parts)


def assess(data: dict) -> RiskReport:
    """`codemod --json` sonucundan risk değerlendirmesi."""
    report = RiskReport(data.get("package", ""), data.get("old_version", ""),
                        data.get("new_version", ""), project=data.get("project", ""))
    rows = usage_status(data)
    reasons: list[tuple[RiskLevel, str]] = []

    # Değişiklik bazında
    by_change: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_change[row["symbol"]].append(row)
    for symbol, change_rows in by_change.items():
        counts = Counter(r["status"] for r in change_rows)
        level = _max(r["level"] for r in change_rows)
        worst = [r for r in change_rows if r["level"] == level]
        locations = [f"{r['usage']['file']}:{r['usage']['line']}" for r in worst]
        report.items.append(RiskItem(level, symbol, "change", worst[0]["why"], locations,
                                     change_rows[0]["kind"], dict(counts)))

    # Doğrulama
    verification = data.get("verification")
    report.verified = None if verification is None else bool(verification.get("success"))
    if verification is not None:
        _assess_verification(verification, report, reasons)
    elif rows:
        reasons.append((RiskLevel.MEDIUM, "düzeltme testlerle doğrulanmadı (--verify)"))

    # Davranış farkları
    differential = data.get("differential") or {}
    for function in differential.get("functions", []):
        if function.get("status") != "different":
            continue
        report.items.append(RiskItem(
            RiskLevel.HIGH, function.get("function", ""), "behavior",
            describe_differences(function.get("inputs", 0), function.get("kinds") or {},
                                 function.get("reason", "")),
            [f"{function.get('file')}:{function.get('line')}"]))
        report.behavior_diffs.append(function.get("function", ""))

    errors = [f for f in differential.get("functions", []) if f.get("status") == "error"]
    if errors:
        text = (f"Davranış karşılaştırması {len(errors)} fonksiyon/değerde yapılamadı (hata): "
                "sessiz davranış farkı denenmedi.")
        reasons.append((RiskLevel.MEDIUM, text))

    # Etki analizinin kaçırdığı, doğrulama döngüsünde (çoğunlukla LLM) eklenen düzeltmeler:
    # satır bazında kapsam ölçülmedi, sadece testlerin çalıştırdığı kadarı denendi
    extra = verification_fix_files(data)
    if extra:
        text = (f"{len(extra)} dosyadaki düzeltme etki analizinin dışında, doğrulama "
                "döngüsünde eklendi; testlerin kapsamadığı kısmı denenmedi.")
        reasons.append((RiskLevel.MEDIUM, text))

    # Bağımlılık dosyası
    dependencies = data.get("dependencies") or {}
    if dependencies.get("manual"):
        report.items.append(RiskItem(RiskLevel.MEDIUM, "Bağımlılık dosyası", "dependencies",
                                     "; ".join(dependencies["manual"])))

    # Seviye, sonra kategori (testler, davranış, değişiklikler), sonra büyüklük (etkilenen sayısı)
    # "Düzeltmenin bozduğu" testler her zaman en önde: düzeltmenin kendisi sorunlu
    report.items.sort(key=lambda i: (ORDER[i.level], {"tests": 0, "behavior": 1}.get(
        i.category, 2), not i.title.startswith("Düzeltmenin bozduğu"),
        -sum(i.counts.values()), i.title))
    report.level = _max([i.level for i in report.items] + [lvl for lvl, _ in reasons])
    report.reasons = _reasons(report, rows, reasons)
    report.actions = _actions(report, rows, data)
    return report


def _assess_verification(v: dict, report: RiskReport, reasons: list) -> None:
    after = v.get("after")
    if not after:
        reasons.append((RiskLevel.HIGH, "doğrulama yapılamadı: "
                        + (v.get("output", "").splitlines() or ["?"])[0][:150]))
        return
    if not after.get("started", True):
        error = (after.get("error_lines") or {}).get(STARTUP_ERROR, after.get("summary", ""))
        frames = (after.get("frames") or {}).get(STARTUP_ERROR) or []
        report.items.append(RiskItem(
            RiskLevel.HIGH, "Testler yeni sürümle başlayamıyor", "tests", error,
            [f"{frames[-1][0]}:{frames[-1][1]}"] if frames else []))
        return
    # Aynı hata mesajı = aynı sebep: testler hata mesajına göre gruplanır, yerler örnek olur
    groups: dict[tuple, list[str]] = defaultdict(list)
    for test in v.get("regressions", []):
        groups[("bozdu", _test_error(after, test))].append(test)
    for test in v.get("still_failing", []):
        groups[("kırık", _test_error(after, test))].append(test)
    for (what, error), tests in sorted(groups.items(), key=lambda kv: (
            kv[0][0] != "bozdu", -len(kv[1]))):
        title = (f"Düzeltmenin bozduğu {len(tests)} test" if what == "bozdu"
                 else f"Kırık kalan {len(tests)} test")
        locations = list(dict.fromkeys(loc for loc in (_test_location(after, t) for t in tests)
                                       if loc))
        report.items.append(RiskItem(RiskLevel.HIGH, title, "tests",
                                     f"{error} (ör. {tests[0]})", locations,
                                     counts={"tests": len(tests)}))
    if v.get("type_errors_added"):
        report.items.append(RiskItem(
            RiskLevel.MEDIUM, f"Düzeltmenin getirdiği {len(v['type_errors_added'])} tip hatası",
            "typecheck", v.get("typechecker", "pyright"),
            [e.split(": ", 1)[0] for e in v["type_errors_added"]]))


def _test_error(after: dict, test: str) -> str:
    return (after.get("error_lines") or {}).get(test) or \
        ((after.get("messages") or {}).get(test, "").splitlines() or ["?"])[0]


def _test_location(after: dict, test: str) -> str:
    frames = (after.get("frames") or {}).get(test) or []
    return f"{frames[-1][0]}:{frames[-1][1]}" if frames else ""


def verification_fix_files(data: dict) -> list[str]:
    """Doğrulama döngüsünde eklenen düzeltmelerin dosyaları (sırayla, tekrarsız)."""
    return list(dict.fromkeys(f.get("file", "") for f in data.get("fixes") or []
                              if "(doğrulama)" in f.get("symbol", "")))


def _reasons(report: RiskReport, rows: list[dict], extra: list) -> list[str]:
    reasons = []
    tests = [i for i in report.items if i.category == "tests"]
    if any(i.title.startswith("Düzeltmenin bozduğu") for i in tests):
        reasons.append("Düzeltme, önceden geçen testleri bozuyor.")
    if any(i.title.startswith("Testler yeni sürümle başlayamıyor") for i in tests):
        reasons.append("Testler yeni sürümle hiç başlayamıyor.")
    failing = sum(int(i.title.split()[2]) for i in tests if i.title.startswith("Kırık kalan"))
    if failing:
        reasons.append(f"Düzeltmeye rağmen {failing} test kırık.")
    if report.behavior_diffs:
        reasons.append(f"{len(report.behavior_diffs)} fonksiyon/sınıfta davranış farkı "
                       "(testler bunları yakalamıyor).")
    manual = [r for r in rows if r["status"] == "manual" and r["level"] == RiskLevel.HIGH]
    if manual:
        reasons.append(f"{len(manual)} kullanım otomatik düzeltilemedi ve yeni sürümde kırılır.")
    behavior = [r for r in rows if r["status"] == "behavior"]
    if behavior:
        reasons.append(f"{len(behavior)} kullanımda davranış değişikliği (kodla düzeltilmez).")
    possible = [r for r in rows if r["status"] == "possible" and r["level"] != RiskLevel.LOW]
    if possible:
        reasons.append(f"{len(possible)} olası kullanım elle kontrol edilmeli.")
    uncovered = [r for r in rows if r["status"] == "fixed" and r["covered"] is False]
    if uncovered:
        reasons.append(f"Düzeltilen {len(uncovered)} satırı hiçbir test çalıştırmıyor.")
    reasons += [text for _, text in extra]
    if report.verified:
        reasons.append("Testler yeni sürümle ve düzeltmeyle geçiyor.")
    return reasons or ["Riskli bir bulgu yok."]


def _actions(report: RiskReport, rows: list[dict], data: dict) -> list[str]:
    actions = []
    for item in report.items:
        if item.category == "tests" and item.level == RiskLevel.HIGH:
            where = (f" ({', '.join(item.locations[:3])}{_more(item.locations, 3)})"
                     if item.locations else "")
            actions.append(f"{item.title}{where}: {item.detail}")
    for item in report.items:
        if item.category == "behavior":
            actions.append(f"Davranış farkını incele: {item.title} ({item.locations[0]}) - "
                           f"{item.detail}")
    manual = defaultdict(list)
    for row in rows:
        if row["status"] == "manual":
            manual[row["symbol"]].append(row)
    for symbol, change_rows in sorted(manual.items(), key=lambda kv: -len(kv[1])):
        places = [f"{r['usage']['file']}:{r['usage']['line']}" for r in change_rows]
        reason = change_rows[0]["reason"]
        actions.append(f"Elle düzelt: {symbol} ({len(places)} yer: {', '.join(places[:5])}"
                       f"{_more(places, 5)})" + (f" - {reason}" if reason else ""))
    behavior = [r for r in rows if r["status"] == "behavior" and not r["covered"]]
    if behavior:
        places = [f"{r['usage']['file']}:{r['usage']['line']}" for r in behavior]
        actions.append(f"Davranış değişikliği olan ve testi olmayan {len(places)} yer için test "
                       f"yaz: {', '.join(places[:5])}{_more(places, 5)}")
    possible = [r for r in rows if r["status"] == "possible" and r["level"] != RiskLevel.LOW]
    if possible:
        places = [f"{r['usage']['file']}:{r['usage']['line']}" for r in possible]
        actions.append(f"Olası {len(places)} kullanımın tipini kontrol et: "
                       f"{', '.join(places[:5])}{_more(places, 5)}")
    for item in report.items:
        if item.category in ("dependencies", "typecheck"):
            actions.append(f"{item.title}: {item.detail}" if item.category == "dependencies"
                           else f"{item.title}: {', '.join(item.locations[:5])}")
    uncovered = [r for r in rows if r["status"] == "fixed" and r["covered"] is False]
    if uncovered:
        places = [f"{r['usage']['file']}:{r['usage']['line']}" for r in uncovered]
        actions.append(f"Testi olmayan {len(places)} düzeltilmiş satırı gözden geçir: "
                       f"{', '.join(places[:5])}{_more(places, 5)}")
    extra = verification_fix_files(data)
    if extra:
        actions.append(f"Doğrulama döngüsünde eklenen {len(extra)} dosyadaki düzeltmeyi gözden "
                       f"geçir (hata yakalama, dönüş değerleri): "
                       f"{', '.join(extra[:5])}{_more(extra, 5)}")
    generated = data.get("generated_tests") or {}
    if generated.get("file"):
        where = "eklendi" if generated.get("applied") else "eklenmeli"
        actions.append(f"Üretilen davranış testleri projeye {where}: {generated['file']} "
                       f"({generated.get('same', 0)} korunan davranış"
                       + (f", {generated['changed']} değişen davranış (xfail)"
                          if generated.get("changed") else "") + ")")
    if report.verified is None and rows:
        actions.append("Düzeltmeyi doğrula: `codemod ... --verify`")
    if not data.get("differential") and rows:
        actions.append("Sessiz davranış farkları için: `codemod ... --difftest`")
    return actions


# --------------------------------------------------------------------------------------
# 3. Markdown
# --------------------------------------------------------------------------------------


def to_markdown(report: RiskReport, data: dict | None = None) -> str:
    """Risk raporunu Markdown'a çevirir. data: ayrıntılı bölümler için `codemod --json` sonucu."""
    data = data or {}
    rows = usage_status(data)
    lines = [(f"# Yükseltme risk raporu: {report.package} {report.old_version} → "
             f"{report.new_version}"), ""]
    meta = [f"Proje: `{report.project}`"] if report.project else []
    meta.append(f"Oluşturulma: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M')} UTC, Code Update Bot")
    lines += [" · ".join(meta), ""]

    # Özet
    files = {r["usage"]["file"] for r in rows}
    counts = Counter(r["status"] for r in rows)
    lines += ["## Özet", "", "| | |", "|---|---|",
              f"| **Genel risk** | {LEVEL_ICON[report.level]} **{LEVEL_TEXT[report.level]}** |",
              f"| Etkilenen yer | {len(rows)} kullanım, {len(files)} dosya |",
              "| Durum | " + (", ".join(f"{n} {STATUS_TEXT[s]}" for s, n in counts.most_common())
                             or "-") + " |"]
    extra_fixes = verification_fix_files(data)
    if extra_fixes:
        lines.append(f"| Doğrulamadan eklenen düzeltme | {len(extra_fixes)} dosyada "
                     "(etki analizinin kaçırdığı yerler) |")
    verification = data.get("verification")
    lines.append(f"| Testler | {_cell(_tests_summary(verification))} |")
    differential = data.get("differential")
    if differential:
        statuses = Counter(f.get("status") for f in differential.get("functions", []))
        other = sum(n for s, n in statuses.items() if s not in ("different", "same"))
        lines.append(f"| Davranış karşılaştırması | {statuses.get('different', 0)} farklı, "
                     f"{statuses.get('same', 0)} aynı, {other} denenemedi/hata |")
    dependencies = data.get("dependencies") or {}
    if dependencies.get("changes"):
        lines.append(f"| Bağımlılık dosyası | {_cell('; '.join(dependencies['changes']))} |")
    lines += ["", "**Neden bu seviye?**", ""] + [f"- {r}" for r in report.reasons] + [""]

    # Yapılacaklar
    lines += ["## Yapılması gerekenler", ""]
    lines += [f"{i}. {a}" for i, a in enumerate(report.actions[:20], start=1)] or ["Yok."]
    if len(report.actions) > 20:
        lines.append(f"\n…ve {len(report.actions) - 20} madde daha.")
    lines.append("")

    # Değişiklikler
    changes = [i for i in report.items if i.category == "change"]
    if changes:
        lines += ["## Değişiklik bazında", "",
                  "| Risk | Değişiklik | Tür | Kullanım | Durum | Gerekçe |",
                  "|---|---|---|---|---|---|"]
        for item in changes[:MAX_ROWS]:
            total = sum(item.counts.values())
            status = ", ".join(f"{n} {STATUS_TEXT.get(s, s)}" for s, n in
                               sorted(item.counts.items(), key=lambda kv: -kv[1]))
            lines.append(f"| {LEVEL_ICON[item.level]} {LEVEL_TEXT[item.level]} | "
                         f"{_code(item.title)} | {KIND_TEXT.get(item.kind, item.kind)} | {total} | "
                         f"{_cell(status)} | {_cell(item.detail)} |")
        if len(changes) > MAX_ROWS:
            lines.append(f"\n…ve {len(changes) - MAX_ROWS} değişiklik daha.")
        risky = [i for i in changes if i.level != RiskLevel.LOW]
        if risky:
            lines += ["", "### Riskli değişikliklerin yerleri", ""]
            for item in risky[:MAX_ROWS]:
                lines.append(f"- {_code(item.title)} ({LEVEL_TEXT[item.level].lower()}): "
                             + ", ".join(_code(loc) for loc in item.locations[:MAX_LOCATIONS])
                             + _more(item.locations, MAX_LOCATIONS))
        lines.append("")

    # Testler
    lines += _tests_section(verification, data.get("attempts") or [])

    # Davranış farkları
    if differential:
        lines += _differential_section(differential)

    generated = data.get("generated_tests") or {}
    if generated.get("file"):
        lines += ["## Üretilen davranış testleri", "",
                  f"Dosya: {_code(generated['file'])}"
                  + (" (projeye eklendi)" if generated.get("applied") else
                     " (projeye eklenmedi; `--apply` ile ya da yamayla eklenir)"), "",
                  (f"- {generated.get('same', 0)} test: aynı girdide eski sürümle aynı "
                   "sonucu veren davranışı kilitler.")]
        if generated.get("changed"):
            lines.append(f"- {generated['changed']} test `xfail`: yeni sürümde sonucu değişen "
                         "girdiler. Değişiklik bilinçliyse beklenen değeri güncelleyin.")
        lines += [("- Beklenen değerler eski sürümün orijinal kodla verdiği sonuçlardır "
                   "(diferansiyel testin girdileriyle)."), ""]

    # Kapsam
    lines += _coverage_section(rows)

    # Codemod'lar
    units = data.get("codemods") or []
    if units:
        lines += ["## Codemod'lar", "", "| Değişiklik | Yöntem | Durum | Düzeltilen | Açıklama |",
                  "|---|---|---|---|---|"]
        for unit in units[:MAX_ROWS]:
            method = {"template": "hazır şablon", "llm": "LLM", "user": "elle düzenlenmiş"}.get(
                unit.get("origin") or unit.get("method"), unit.get("method", ""))
            if unit.get("attempt", 1) > 1:
                method += f" (deneme {unit['attempt']})"
            state = {"ready": "hazır", "manual": "elle düzeltilmeli", "needs_llm": "LLM gerekli",
                     "failed": "başarısız"}.get(unit.get("status"), unit.get("status", ""))
            text = unit.get("explanation") or unit.get("error") or ""
            lines.append(f"| {_code(unit.get('symbol', ''), table=True)} | {method} | {state} | "
                         f"{unit.get('applied', 0)}/{unit.get('usages', 0)} | "
                         f"{_cell(text[:160])} |")
        lines.append("")

    # Bağımlılık
    if dependencies.get("changes") or dependencies.get("manual"):
        lines += ["## Bağımlılık dosyası", ""]
        lines += [f"- {_code(c)}" for c in dependencies.get("changes", [])]
        lines += [f"- ⚠️ {m}" for m in dependencies.get("manual", [])]
        lines.append("")

    node = (data or {}).get("ecosystem") == "node"
    lines += ["## Yöntem", "",
              ("- **Etki analizi:** API farkları (.d.ts, TypeScript Compiler API) ve sürüm "
               "notları (LLM) → projedeki kullanımlar (TypeScript tip denetleyicisi)."
               if node else
               "- **Etki analizi:** API farkları (griffe) ve sürüm notları (LLM) → projedeki "
               "kullanımlar (LibCST, pyright ile tip doğrulama)."),
              ("- **Düzeltme:** hazır şablonlar ve LLM'in yazdığı codemod'lar "
               f"({'ts-morph' if node else 'LibCST'}); kısıtlı ayrı süreçte, sadece hedef "
               "satırlar değişir."),
              ("- **Doğrulama:** projenin kopyasında, kütüphanenin yeni sürümüyle "
               + ("`tsc --noEmit` + `npm test`" if node else "pytest + pyright")
               + "; eski sürüm sonuçlarıyla test bazında karşılaştırma."),
              ("- **Davranış karşılaştırması:** etkilenen saf fonksiyon ve sınıflar aynı "
               f"girdilerle ({'fast-check' if node else 'Hypothesis'}) iki sürümde çağrılır."),
              ("- **Risk:** otomatik düzeltilemeyen veya kırılan her şey yüksek; olası "
              "kullanımlar, testi olmayan düzeltmeler, doğrulama döngüsünde eklenen "
              "düzeltmeler, yapılamayan davranış karşılaştırması ve doğrulanmamış düzeltme "
              "orta."),
              ""]
    return "\n".join(lines)


def _tests_summary(v: dict | None) -> str:
    if v is None:
        return "doğrulanmadı"
    runs = [v.get(k) for k in ("baseline", "before", "after")]
    if not runs[2]:
        return "doğrulanamadı: " + (v.get("output", "").splitlines() or [""])[0][:120]
    labels = ["eski", "yeni", "yeni + düzeltme"]
    parts = [f"{label}: {_short_run(run)}" for label, run in zip(labels, runs, strict=True)
             if run]
    verdict = "**geçiyor**" if v.get("success") else "**geçmiyor**"
    return f"{verdict} ({'; '.join(parts)})"


def _short_run(run: dict) -> str:
    if not run.get("started", True):
        return "başlayamadı"
    parts = [f"{run.get('passed', 0)} geçti"]
    if run.get("failed") or run.get("errors"):
        parts.append(f"{run.get('failed', 0) + run.get('errors', 0)} kırık")
    return ", ".join(parts)


def _tests_section(v: dict | None, attempts: list[dict]) -> list[str]:
    lines = ["## Testler", ""]
    if v is None:
        return lines + [("Doğrulama yapılmadı. Düzeltmeyi yeni sürümle denemek için "
                        "`codemod ... --verify`."), ""]
    after = v.get("after")
    if after:
        lines += ["| Çalıştırma | Sonuç |", "|---|---|"]
        for key, label in (("baseline", "Eski sürüm (projenin bugünkü hâli)"),
                           ("before", "Yeni sürüm, düzeltmesiz"),
                           ("after", "Yeni sürüm + düzeltme")):
            run = v.get(key)
            if run:
                lines.append(f"| {label} | {_cell(run.get('summary', ''))} |")
        lines += ["", (f"Düzelen: **{len(v.get('fixed', []))}**, kırık kalan: "
                  f"**{len(v.get('still_failing', []))}**, düzeltmenin bozduğu: "
                  f"**{len(v.get('regressions', []))}**, eski sürümde de kırık (değerlendirme "
                  f"dışı): {len(v.get('preexisting', []))}."), ""]
        if v.get("typecheck") == "tamam":
            added = v.get("type_errors_added", [])
            verdict = f"{len(added)} yeni hata" if added else "düzeltme yeni hata getirmedi"
            checker = v.get("typechecker", "pyright")
            lines += [f"{checker}: {verdict} ({v.get('type_errors_removed', 0)} hata giderildi).",
                      ""]
        elif v.get("typecheck"):
            lines += [f"{v.get('typechecker', 'pyright')}: {v['typecheck']}.", ""]
    else:
        lines += [f"Doğrulama yapılamadı: {v.get('output', '')[:300]}", ""]
    if len(attempts) > 1 or any(a.get("actions") for a in attempts):
        lines += ["### Doğrulama döngüsü", "", "| Deneme | Sonuç | Öncesinde yapılan |",
                  "|---|---|---|"]
        for attempt in attempts:
            actions = "; ".join(attempt.get("actions", [])) or "-"
            lines.append(f"| {attempt.get('attempt')} | {_cell(attempt.get('summary', ''))} | "
                         f"{_cell(actions[:300])} |")
        lines.append("")
    items = assess_tests_only(v)
    if items:
        lines += ["### Kırık testlerin sebepleri", ""]
        for item in items[:MAX_ROWS]:
            lines.append(f"- **{item.title}**: {_cell(item.detail)[:300]}")
            if item.locations:
                lines.append("  - Yerler: " + ", ".join(_code(loc) for loc in
                                                         item.locations[:MAX_LOCATIONS])
                             + _more(item.locations, MAX_LOCATIONS))
        lines.append("")
    return lines


def assess_tests_only(v: dict) -> list[RiskItem]:
    report = RiskReport("", "", "")
    _assess_verification(v, report, [])
    return [i for i in report.items if i.category == "tests"]


def _differential_section(d: dict) -> list[str]:
    lines = ["## Davranış farkları (diferansiyel test)", "",
             ("Etkilenen saf fonksiyon ve sınıflar aynı girdilerle eski sürüm + orijinal kod ve "
             "yeni sürüm + düzeltilmiş kod altında çağrıldı."), ""]
    functions = d.get("functions", [])
    different = [f for f in functions if f.get("status") == "different"]
    for function in different:
        what = describe_differences(function.get("inputs", 0), function.get("kinds") or {},
                                    function.get("reason", ""))
        lines += [f"### 🔴 {_code(function.get('function'))}", "",
                  (f"{_code(function.get('file', '') + ':' + str(function.get('line', '')))}: "
                  f"{what}."), ""]
        examples = function.get("examples") or []
        if examples:
            lines += ["| Girdi | Eski sürüm | Yeni sürüm |", "|---|---|---|"]
            for example in examples[:3]:
                lines.append(f"| {_code(example.get('input', '')[:150])} | "
                             f"{_cell(example.get('old', ''))[:150]} | "
                             f"{_cell(example.get('new', ''))[:150]} |")
            lines.append("")
    same = [f for f in functions if f.get("status") == "same"]
    if same:
        lines.append(f"**Aynı ({len(same)}):** "
                     + ", ".join(_code(f.get("function", "").rsplit(".", 1)[-1]) for f in same))
        warned = [f for f in same if f.get("reason")]
        lines += [f"- {_code(f.get('function', '').rsplit('.', 1)[-1])}: {f['reason']}"
                  for f in warned]
        lines.append("")
    other = [f for f in functions if f.get("status") not in ("different", "same")]
    if other:
        lines.append("**Karşılaştırılamayanlar:**")
        lines += [f"- {_code(f.get('function', ''))}: {_cell(f.get('reason', ''))[:200]}"
                  for f in other]
        lines.append("")
    if not functions:
        lines += ["Karşılaştırılabilecek saf fonksiyon veya sınıf bulunamadı.", ""]
    lines += [f"> {n}" for n in d.get("notes", [])]
    return lines + ([""] if d.get("notes") else [])


def _coverage_section(rows: list[dict]) -> list[str]:
    if not rows:
        return []
    covered = Counter("bilinmiyor" if r["covered"] is None else
                      ("evet" if r["covered"] else "hayır") for r in rows)
    lines = ["## Test kapsamı", ""]
    if covered.get("bilinmiyor") == len(rows):
        return lines + [("Kapsam ölçülmedi: etkilenen satırları hangi testlerin çalıştırdığını "
                        "görmek için `analyze --coverage --output etki.json`, sonra "
                        "`codemod --usages etki.json`."), ""]
    lines += [f"Etkilenen {len(rows)} satırın {covered.get('evet', 0)} tanesi testlerde "
              f"çalışıyor, {covered.get('hayır', 0)} tanesi hiç çalışmıyor"
              + (f", {covered['bilinmiyor']} bilinmiyor" if covered.get("bilinmiyor") else "")
              + ".", ""]
    uncovered = [r for r in rows if r["covered"] is False and r["status"] != "not_needed"]
    if uncovered:
        lines += ["Testi olmayan etkilenen satırlar (yükseltmeden sonra elle denenmeli):", ""]
        for row in uncovered[:20]:
            usage = row["usage"]
            lines.append(f"- {_code(usage['file'] + ':' + str(usage['line']))} "
                         f"{_code(usage.get('snippet', '')[:80])} — {STATUS_TEXT[row['status']]}")
        if len(uncovered) > 20:
            lines.append(f"- …ve {len(uncovered) - 20} satır daha")
        lines.append("")
    return lines


def render(data: dict) -> tuple[RiskReport, str]:
    """`codemod --json` sonucundan (değerlendirme, Markdown)."""
    report = assess(data)
    return report, to_markdown(report, data)


def load(path) -> dict:
    with open(path, encoding="utf-8") as file:
        return json.load(file)
