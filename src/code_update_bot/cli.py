"""Komut satırı arayüzü.

Örnekler:
    code-update-bot detect ./proje --ecosystem python
    code-update-bot diff pydantic 1.10.13 2.5.3
    code-update-bot diff pydantic 1.10.13 2.5.3 --json > fark.json
    code-update-bot diff SQLAlchemy 1.4.52 2.0.25 --output fark.json --limit 5
    code-update-bot analyze ./proje pydantic 1.10.13 2.5.0 --ecosystem python
"""

import argparse
import json
import os
from collections import Counter
from pathlib import Path

from .core.cache import ENV_VAR
from .ecosystems import ECOSYSTEMS
from .models import Change, ChangeKind, OutdatedDependency, UpgradeStatus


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
    add_ecosystem(p)

    p = sub.add_parser("analyze", help="Değişikliklerin projede nerede kullanıldığını bulur")
    p.add_argument("project", type=Path)
    p.add_argument("package")
    p.add_argument("old")
    p.add_argument("new")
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
            changes = eco.differ.diff(args.package, args.old, args.new)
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
            changes = eco.differ.diff(args.package, args.old, args.new)
            for usage in eco.analyzer.find_usages(args.project, changes):
                print(f"{usage.file}:{usage.line}  {usage.snippet}")
    except NotImplementedError as e:
        print(f"Bu komut henüz hazır değil ({e}).")
        return 2
    except (FileNotFoundError, RuntimeError) as e:
        print(e)
        return 1

    return 0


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


KIND_TEXT = {
    ChangeKind.REMOVED: "Silinen",
    ChangeKind.RENAMED: "Taşınan / yeniden adlandırılan",
    ChangeKind.SIGNATURE: "İmzası değişen",
    ChangeKind.DEPRECATED: "Kullanımdan kaldırılan (deprecated)",
    ChangeKind.BEHAVIOR: "Davranışı değişebilen (varsayılan değer / sabit)",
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
            print(f"  {change.symbol}{target}")
            print(f"      {change.description[:110]}")
        if counts[kind] > limit:
            print(f"  ... ve {counts[kind] - limit} tane daha")
        print()
    print("Tamamı için: --json veya --output dosya.json")
