"""Komut satırı arayüzü.

Örnekler:
    code-update-bot detect ./proje --ecosystem python
    code-update-bot diff pydantic 1.10.13 2.5.3
    code-update-bot diff pydantic 1.10.13 2.5.3 --json > fark.json
    code-update-bot diff SQLAlchemy 1.4.52 2.0.25 --output fark.json --limit 5
    code-update-bot diff pydantic 1.10.13 2.5.3 --notes-preview     # LLM'siz, sadece belgeler
    code-update-bot diff pydantic 1.10.13 2.5.3 --notes             # sürüm notlarıyla birleştir
    code-update-bot diff pydantic 1.10.13 2.5.3 --notes-file docs/migration.md --llm ollama
    code-update-bot analyze ./proje pydantic 1.10.13 2.5.3
    code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --python ./proje/.venv/bin/python
    code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --changes pydantic-sonuc.json
    code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --coverage --output etki.json
"""

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from .core.cache import ENV_VAR, cache_root
from .core.changelog import analyze_documents, chunk_text, merge
from .core.llm import client_from_settings
from .core.notes import DEFAULT_MAX_CHARS, collect_notes, pypi_repository_url
from .ecosystems import ECOSYSTEMS
from .ecosystems.python.coverage_map import default_python
from .models import Change, ChangeKind, OutdatedDependency, UpgradeStatus, Usage


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-update-bot",
        description="Kırıcı bağımlılık güncellemelerini bulur ve kodu düzeltir.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_ecosystem(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ecosystem", choices=sorted(ECOSYSTEMS), default="python")
        p.add_argument("--cache-dir", type=Path,
                       help="önbellek klasörü (varsayılan: ~/.cache/code-update-bot)")

    p = sub.add_parser("detect", help="Güncel olmayan bağımlılıkları listeler")
    p.add_argument("project", type=Path)
    add_ecosystem(p)

    p = sub.add_parser("diff", help="İki sürüm arasındaki API farkını çıkarır")
    p.add_argument("package")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--json", action="store_true", help="sonucu JSON olarak ekrana yaz")
    p.add_argument("--output", type=Path, help="sonucu JSON dosyasına yaz")
    p.add_argument("--limit", type=int, default=10, help="özette her türden kaç örnek")
    notes = p.add_argument_group("sürüm notları (LLM)")
    notes.add_argument("--notes", action="store_true",
                       help="sürüm notlarını ve geçiş rehberini otomatik bul, LLM ile analiz et")
    notes.add_argument("--notes-file", action="append", default=[], metavar="DOSYA_VEYA_ADRES",
                       help="analiz edilecek belge (birden fazla verilebilir)")
    notes.add_argument("--notes-preview", action="store_true",
                       help="LLM'i çağırmadan hangi belgelerin gönderileceğini göster")
    notes.add_argument("--llm", choices=["anthropic", "ollama"],
                       help="LLM sağlayıcısı (varsayılan: anthropic)")
    notes.add_argument("--model", help="model adı (varsayılan: claude-haiku-5-5 / llama3.1:8b)")
    notes.add_argument("--max-notes-chars", type=int, default=DEFAULT_MAX_CHARS,
                       help=f"LLM'e gidecek toplam metin sınırı (varsayılan: {DEFAULT_MAX_CHARS})")
    add_ecosystem(p)

    p = sub.add_parser("analyze", help="Değişikliklerin projede nerede kullanıldığını bulur")
    p.add_argument("project", type=Path)
    p.add_argument("package")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--changes", type=Path, metavar="DOSYA",
                   help="'diff --output' ile kaydedilmiş değişiklik listesi (ör. --notes ile "
                        "zenginleştirilmiş). Verilmezse API diff yeniden hesaplanır.")
    p.add_argument("--python", type=Path,
                   help="projenin sanal ortamındaki python (pyright ve coverage için; "
                        "varsayılan: proje/.venv)")
    p.add_argument("--no-pyright", action="store_true",
                   help="olası kullanımları pyright ile doğrulama")
    cov = p.add_mutually_exclusive_group()
    cov.add_argument("--coverage", action="store_true",
                     help="projenin testlerini coverage ile çalıştır (proje kodu çalışır!)")
    cov.add_argument("--coverage-file", type=Path, metavar="DOSYA",
                     help="hazır 'coverage json' çıktısını kullan")
    p.add_argument("--test-args", default="", metavar="ARGÜMANLAR",
                   help="--coverage ile pytest'e verilecek ek argümanlar (tek metin)")
    p.add_argument("--json", action="store_true", help="sonucu JSON olarak ekrana yaz")
    p.add_argument("--output", type=Path, help="sonucu JSON dosyasına yaz")
    add_ecosystem(p)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    eco = ECOSYSTEMS[args.ecosystem]
    if args.cache_dir:
        os.environ[ENV_VAR] = str(args.cache_dir.expanduser().resolve())

    try:
        if args.command == "detect":
            _print_outdated(eco.detector.find_outdated(args.project))
        elif args.command == "diff":
            if args.notes_preview:
                _preview_notes(args)
                return 0
            changes = eco.differ.diff(args.package, args.old, args.new)
            if args.notes or args.notes_file:
                changes = _with_notes(eco, args, changes)
            text = json.dumps([c.to_dict() for c in changes], ensure_ascii=False, indent=2)
            if args.json:
                print(text)
            else:
                if args.output:
                    args.output.write_text(text + "\n", encoding="utf-8")
                _print_changes(changes, args.limit)
                if args.output:
                    print(f"\nJSON yazıldı: {args.output}")
        elif args.command == "analyze":
            _analyze(eco, args)
    except NotImplementedError as e:
        print(f"Bu komut henüz hazır değil ({e}).")
        return 2
    except (FileNotFoundError, RuntimeError) as e:
        print(e)
        return 1

    return 0


def _load_changes(path: Path) -> list[Change]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise TypeError("liste bekleniyordu")
        return [Change.from_dict(item) for item in data]
    except (OSError, ValueError, TypeError, KeyError) as e:
        raise RuntimeError(f"{path} okunamadı; 'diff --output' ile üretilmiş bir dosya "
                           f"olmalı ({e}).") from e


def _analyze(eco, args) -> None:
    """Etki analizi: kullanım noktaları -> (pyright) -> (kapsam) -> rapor."""
    project = args.project.resolve()
    if args.changes:
        changes = _load_changes(args.changes)
    else:
        changes = eco.differ.diff(args.package, args.old, args.new)
    try:
        resolver = eco.differ.resolver(args.package, args.old, args.new)
    except NotImplementedError:
        resolver = None
    # absolute(), resolve() değil: sanal ortamdaki python bir sembolik bağlantıdır; çözülürse
    # sistem Python'una gider ve ortamdaki paketler görünmez
    python = args.python.expanduser().absolute() if args.python else default_python(project)
    if python is not None and not python.exists():
        raise FileNotFoundError(f"Python bulunamadı: {python}")

    usages = eco.analyzer.find_usages(project, changes, resolver=resolver)
    if not args.no_pyright:
        usages = eco.analyzer.verify_types(project, usages, python)
    if args.coverage or args.coverage_file:
        usages = eco.analyzer.add_coverage(project, usages, python=python,
                                           coverage_file=args.coverage_file,
                                           test_args=args.test_args.split())

    context = getattr(eco.analyzer, "context", None)
    result = {
        "package": args.package, "old_version": args.old, "new_version": args.new,
        "project": str(project), "files_scanned": getattr(context, "files_scanned", None),
        "usages": [u.to_dict() for u in usages],
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.json:
        print(text)
        return
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    _print_usages(args, usages, context)
    if args.output:
        print(f"\nJSON yazıldı: {args.output}")


def _log(message: str) -> None:
    """Bilgi mesajları stderr'e: --json çıktısı (stdout) temiz kalsın."""
    print(message, file=sys.stderr)


def _documents(args):
    return collect_notes(
        args.package, args.old, args.new, cache_root(),
        user_sources=args.notes_file, automatic=args.notes or args.notes_preview,
        max_chars=args.max_notes_chars, repository_url=pypi_repository_url,
    )


def _preview_notes(args) -> None:
    documents = _documents(args)
    if not documents:
        print("Sürüm notu veya geçiş rehberi bulunamadı. --notes-file ile belge verebilirsiniz.")
        return
    total = sum(len(d.text) for d in documents)
    chunks = sum(len(chunk_text(d.text)) for d in documents)
    print(f"{args.package} {args.old} -> {args.new} için LLM'e gidecek belgeler:\n")
    for document in documents:
        print(f"  {document.kind:10} {len(document.text):8,} karakter  {document.title}")
    print(f"\nToplam {total:,} karakter (yaklaşık {total // 4:,} token), {chunks} LLM çağrısı.")
    print("Sınır --max-notes-chars ile değiştirilebilir. Analiz için: --notes")


def _with_notes(eco, args, changes: list[Change]) -> list[Change]:
    """Sürüm notlarını LLM ile sınıflandırır ve API diff sonucuyla birleştirir."""
    llm = client_from_settings(args.llm, args.model)  # yapılandırma eksikse hemen dur
    documents = _documents(args)
    if not documents:
        _log("Sürüm notu veya geçiş rehberi bulunamadı; sadece API diff kullanılıyor.")
        return changes
    _log(f"Sürüm notları: {len(documents)} belge, "
         f"{sum(len(d.text) for d in documents):,} karakter ({llm.provider}/{llm.model})")

    def progress(index: int, total: int, title: str) -> None:
        _log(f"  [{index}/{total}] {title}")

    note_changes, rejected = analyze_documents(
        args.package, args.old, args.new, documents, llm, cache_root(),
        import_name=eco.differ.import_name(args.package, args.old), progress=progress,
    )
    merged, stats = merge(changes, note_changes,
                          eco.differ.resolver(args.package, args.old, args.new))
    _log(f"Sürüm notlarından: {stats['enriched']} kayıt zenginleştirildi, {stats['added']} yeni "
         f"kayıt eklendi ({stats['unverified']} tanesi API'de doğrulanamadı); alıntısı metinde "
         f"bulunamayan {rejected} kayıt atıldı.\n")
    return merged


STATUS_TEXT = {
    UpgradeStatus.PINNED: "sabitlenmiş",
    UpgradeStatus.BLOCKED: "aralık yeni sürümü engelliyor",
    UpgradeStatus.UNBOUNDED: "KORUMASIZ: üst sınır yok, yeni major sessizce kurulabilir",
}


def _print_outdated(deps: list[OutdatedDependency]) -> None:
    if not deps:
        print("Güncel olmayan bağımlılık bulunamadı.")
        return
    for dep in deps:
        major = "MAJOR" if dep.is_major else "minor"
        current = f"alt sınır {dep.current}" if dep.status == UpgradeStatus.UNBOUNDED \
            else f"şu an {dep.current}"
        print(f"[{major}] {dep.package}: {current} -> son {dep.latest}")
        print(f"        {dep.declared or '(sürüm yok)'}  ({dep.source})  {STATUS_TEXT[dep.status]}")
    majors = sum(d.is_major for d in deps)
    print(f"\nToplam {len(deps)} güncel olmayan bağımlılık, {majors} tanesi major.")


SOURCE_MARK = {"changelog": "[sürüm notu] ", "api_diff+changelog": "[+not] "}

KIND_TEXT = {
    ChangeKind.REMOVED: "Silinen",
    ChangeKind.RENAMED: "Taşınan / yeniden adlandırılan",
    ChangeKind.SIGNATURE: "İmzası değişen",
    ChangeKind.DEPRECATED: "Kullanımdan kaldırılan (deprecated)",
    ChangeKind.BEHAVIOR: "Davranışı değişen / değişebilen",
}


def _print_changes(changes: list[Change], limit: int) -> None:
    if not changes:
        print("Herkese açık API'de kırıcı değişiklik bulunamadı.")
        return
    counts = Counter(c.kind for c in changes)
    first = changes[0]
    print(f"{first.package} {first.old_version} -> {first.new_version}: "
          f"{len(changes)} değişiklik\n")
    for kind, title in KIND_TEXT.items():
        if not counts[kind]:
            continue
        print(f"{title}: {counts[kind]}")
        for change in [c for c in changes if c.kind == kind][:limit]:
            target = f" -> {change.new_symbol}" if change.new_symbol else ""
            mark = SOURCE_MARK.get(change.source, "")
            print(f"  {mark}{change.symbol}{target}")
            print(f"      {change.description[:110]}")
        if counts[kind] > limit:
            print(f"  ... ve {counts[kind] - limit} tane daha")
        print()
    print("Tamamı için: --json veya --output dosya.json")


VIA_TEXT = {
    "import": "import", "call": "çağrı", "attribute": "öznitelik", "reference": "referans",
    "inheritance": "kalıtım", "override": "ezme", "decorator": "dekoratör",
}

COVERAGE_TEXT = {True: "test: çalışıyor", False: "test: ÇALIŞMIYOR", None: ""}


def _print_usages(args, usages: list[Usage], context) -> None:
    """Dosya dosya, satır satır: hangi satır hangi değişiklikten etkileniyor."""
    scanned = getattr(context, "files_scanned", "?")
    print(f"{args.package} {args.old} -> {args.new} | {args.project}")
    if not usages:
        print(f"{scanned} dosya tarandı; değişikliklerden etkilenen kullanım bulunamadı.")
        return
    files = sorted({u.file for u in usages})
    certain = sum(u.certain for u in usages)
    print(f"{scanned} dosya tarandı; {len(files)} dosyada {len(usages)} kullanım "
          f"({certain} kesin, {len(usages) - certain} olası)\n")

    for file in files:
        print(file)
        previous = None
        for usage in [u for u in usages if u.file == file]:
            position = f"{usage.line}:{usage.column}"
            if (usage.line, usage.column) != previous:
                notes = [n for n in (COVERAGE_TEXT[usage.covered_by_tests],) if n]
                extra = f"   [{', '.join(notes)}]" if notes else ""
                print(f"  {position:8} {usage.snippet[:90]}{extra}")
                previous = (usage.line, usage.column)
            change = usage.change
            target = f" => {change.new_symbol}" if change.new_symbol else ""
            label = VIA_TEXT.get(usage.via, usage.via)
            if not usage.certain:
                label += ", OLASI"
            if usage.receiver_type:
                label += f", tip: {usage.receiver_type}"
            if usage.alternatives:
                others = ", ".join(a.rpartition(".")[0].rpartition(".")[2]
                                   for a in usage.alternatives[:3])
                more = "..." if len(usage.alternatives) > 3 else ""
                label += f"; aynı isim şunlarda da var: {others}{more}"
            print(f"  {'':8}   -> {KIND_TEXT[change.kind]}: {change.symbol}{target}  ({label})")
        print()

    counts = Counter(u.change.kind for u in usages)
    print("Türlere göre: " + ", ".join(f"{KIND_TEXT[k]} {counts[k]}" for k in KIND_TEXT
                                       if counts[k]))
    covered = [u.covered_by_tests for u in usages]
    if any(c is not None for c in covered):
        print(f"Test kapsamı: {covered.count(True)} kullanım testlerde çalışıyor, "
              f"{covered.count(False)} kullanım HİÇ çalışmıyor (düzeltilirse testler hatayı "
              f"yakalayamaz), {covered.count(None)} bilinmiyor.")
    if len(usages) - certain:
        print("OLASI: alıcının tipi kesinleşmedi; isim eşleşmesi. --python ile projenin "
              "ortamını vererek pyright'ın daha çok tipi çözmesini sağlayabilirsiniz.")
    if getattr(context, "parse_errors", None):
        print(f"Ayrıştırılamayan dosyalar (atlandı): {', '.join(context.parse_errors[:5])}")
    if getattr(context, "index", None) is not None and context.index.unmapped:
        print(f"{context.index.unmapped} değişiklik API yoluna çevrilemediği için aranamadı "
              f"(çoğunlukla API'de doğrulanamayan sürüm notu kayıtları).")
