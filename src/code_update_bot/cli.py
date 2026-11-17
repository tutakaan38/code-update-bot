"""Komut satırı arayüzü.

Örnekler:
    code-update-bot detect ./proje --ecosystem python
    code-update-bot diff pydantic 1.10.13 2.5.0 --ecosystem python
    code-update-bot analyze ./proje pydantic 1.10.13 2.5.0 --ecosystem python
"""

import argparse
from pathlib import Path

from .ecosystems import ECOSYSTEMS
from .models import OutdatedDependency, UpgradeStatus


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-update-bot",
        description="Kırıcı bağımlılık güncellemelerini bulur ve kodu düzeltir.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_ecosystem(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ecosystem", choices=sorted(ECOSYSTEMS), default="python")

    p = sub.add_parser("detect", help="Güncel olmayan bağımlılıkları listeler")
    p.add_argument("project", type=Path)
    add_ecosystem(p)

    p = sub.add_parser("diff", help="İki sürüm arasındaki API farkını çıkarır")
    p.add_argument("package")
    p.add_argument("old")
    p.add_argument("new")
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

    try:
        if args.command == "detect":
            _print_outdated(eco.detector.find_outdated(args.project))
        elif args.command == "diff":
            for change in eco.differ.diff(args.package, args.old, args.new):
                print(f"[{change.kind.value}] {change.symbol}: {change.description}")
        elif args.command == "analyze":
            changes = eco.differ.diff(args.package, args.old, args.new)
            for usage in eco.analyzer.find_usages(args.project, changes):
                print(f"{usage.file}:{usage.line}  {usage.snippet}")
    except NotImplementedError as e:
        print(f"Bu komut henüz hazır değil ({e}).")
        return 2
    except FileNotFoundError as e:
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
