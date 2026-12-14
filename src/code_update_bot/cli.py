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
    code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --diff
    code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --usages etki.json --patch duzeltme.patch
    code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --no-llm      # sadece hazır şablonlar
    code-update-bot fix ./proje --package pydantic                       # uçtan uca
    code-update-bot fix ./proje --package pydantic --to 2.5.3 --apply    # dosyalara yaz
    code-update-bot fix ./proje --package pydantic --pr                  # dal + GitHub PR
    code-update-bot fix ./proje --package pydantic --mr                  # dal + GitLab MR
    code-update-bot auto ./proje --pr                                    # bütün major'lar (CI)
"""

import argparse
import json
import os
import shlex
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from .core import newlines
from .core.cache import ENV_VAR, cache_root
from .core.changelog import analyze_documents, chunk_text, merge
from .core.llm import client_from_settings
from .core.notes import DEFAULT_MAX_CHARS, collect_notes
from .core.pr import (
    PullRequestError,
    PullRequestPlan,
    decide_draft,
    open_pull_request,
    require_token,
)
from .core.risk_report import describe_differences
from .core.risk_report import load as load_result
from .core.risk_report import render as render_report
from .ecosystems import ECOSYSTEMS
from .ecosystems.python.codemod import unified_diff
from .ecosystems.python.coverage_map import default_python
from .ecosystems.python.environment import version_mismatch
from .ecosystems.python.testgen import (
    find_tests_directory,
    generated_tests_name,
    new_file_diff,
    render_tests,
)
from .interfaces import NoTypeInformation
from .models import (
    Change,
    ChangeKind,
    OutdatedDependency,
    RiskLevel,
    UpgradeStatus,
    Usage,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-update-bot",
        description="Kırıcı bağımlılık güncellemelerini bulur ve kodu düzeltir.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_ecosystem(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ecosystem", choices=["auto", *sorted(ECOSYSTEMS)], default="auto",
                       help="python ya da node (varsayılan: projedeki dosyalardan anlaşılır)")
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
    notes.add_argument("--model", help="model adı (varsayılan: sürüm notları için "
                       "claude-haiku-5-5, kod yazan işler için claude-sonnet-5-5; ollama: "
                       "llama3.1:8b)")
    notes.add_argument("--max-notes-chars", type=int, default=DEFAULT_MAX_CHARS,
                       help=f"LLM'e gidecek toplam metin sınırı (varsayılan: {DEFAULT_MAX_CHARS})")
    add_ecosystem(p)

    def add_analysis(p: argparse.ArgumentParser) -> None:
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

    p = sub.add_parser("analyze", help="Değişikliklerin projede nerede kullanıldığını bulur")
    add_analysis(p)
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

    p = sub.add_parser("codemod", help="Kesin kullanımlar için codemod üretir ve diff gösterir "
                                       "(proje dosyalarını değiştirmez)")
    add_analysis(p)
    p.add_argument("--usages", type=Path, metavar="DOSYA",
                   help="'analyze --output' ile kaydedilmiş kullanımlar (analiz tekrarlanmaz)")
    p.add_argument("--llm", choices=["anthropic", "ollama"],
                   help="şablona uymayan değişiklikler için LLM (varsayılan: anthropic)")
    p.add_argument("--model", help="model adı")
    p.add_argument("--no-llm", action="store_true",
                   help="LLM'i hiç çağırma: sadece hazır şablonlar ve önbellek")
    p.add_argument("--refresh", action="store_true",
                   help="önbellekteki codemod'ları yok say, yeniden üret")
    p.add_argument("--diff", action="store_true", help="değişiklikleri diff olarak göster")
    p.add_argument("--patch", type=Path, metavar="DOSYA",
                   help="birleşik diff'i dosyaya yaz ('git apply DOSYA' ile uygulanabilir)")
    p.add_argument("--no-dependency-update", action="store_true",
                   help="bağımlılık dosyasındaki sürüm aralığını değiştirme")
    p.add_argument("--report", type=Path, metavar="DOSYA",
                   help="risk raporunu Markdown olarak yaz (etkilenen yerler, kapsam, testler, "
                        "davranış farkları, risk seviyesi)")
    verify = p.add_argument_group("doğrulama")
    verify.add_argument("--verify", action="store_true",
                        help="düzeltmeyi projenin izole kopyasında, yeni sürümün kurulu olduğu "
                             "ayrı bir ortamda pyright + pytest ile doğrula (proje kodu çalışır!)")
    verify.add_argument("--test-args", default="", metavar="ARGÜMANLAR",
                        help="pytest'e verilecek ek argümanlar (tek metin, ör. \"tests -x\")")
    verify.add_argument("--keep", action="store_true",
                        help="izole kopyayı silme (incelemek için yolu yazdırılır)")
    verify.add_argument("--difftest", action="store_true",
                        help="diferansiyel test: etkilenen saf fonksiyon ve sınıfları aynı "
                             "girdilerle eski sürüm (orijinal kod) ve yeni sürüm (düzeltilmiş "
                             "kod) altında çağırıp sonuçları karşılaştır (proje kodu çalışır!)")
    verify.add_argument("--difftest-examples", type=int, default=30, metavar="N",
                        help="diferansiyel testte fonksiyon başına girdi sayısı (varsayılan 30)")
    verify.add_argument("--max-attempts", type=int, default=3, metavar="N",
                        help="doğrulama döngüsü: başarısız olursa hatalar LLM'e geri verilir ve "
                             "düzeltme yeniden doğrulanır; en fazla N doğrulama (varsayılan 3, "
                             "1: döngü yok)")
    p.add_argument("--json", action="store_true", help="sonucu JSON olarak ekrana yaz")
    add_ecosystem(p)

    p = sub.add_parser(
        "fix", help="Uçtan uca: sürümleri bulur, kodu düzeltir, doğrular, davranış testi üretir, "
                    "risk raporu yazar (proje kodu çalışır!)",
        description="Bütün adımlar tek komutta: API farkı -> etkilenen yerler (+ test kapsamı) "
                    "-> codemod -> doğrulama döngüsü (izole kopyada pytest + pyright) -> "
                    "diferansiyel test -> davranış testleri -> risk raporu. Sonuçlar çıktı "
                    "klasörüne yazılır; proje dosyaları sadece --apply ile değişir.")
    p.add_argument("project", type=Path)
    p.add_argument("--package", required=True, help="yükseltilecek paket (ör. pydantic)")
    p.add_argument("--to", dest="new", metavar="SÜRÜM",
                   help="hedef sürüm (varsayılan: PyPI'daki en son kararlı sürüm)")
    p.add_argument("--from", dest="old", metavar="SÜRÜM",
                   help="şu anki sürüm (varsayılan: projenin ortamında kurulu olan)")
    p.add_argument("--python", type=Path,
                   help="projenin sanal ortamındaki python (varsayılan: proje/.venv)")
    p.add_argument("--changes", type=Path, metavar="DOSYA",
                   help="'diff --output' ile kaydedilmiş değişiklik listesi")
    p.add_argument("--output-dir", type=Path, metavar="KLASÖR",
                   help="rapor, yama, JSON ve testlerin yazılacağı klasör (varsayılan: "
                        "./duzeltme-<proje>-<paket>-<sürüm>)")
    p.add_argument("--apply", action="store_true",
                   help="düzeltmeyi ve üretilen testleri proje dosyalarına yaz (proje git "
                        "deposu olmalı ve değişecek dosyalarda kaydedilmemiş değişiklik "
                        "olmamalı)")
    p.add_argument("--force", action="store_true",
                   help="--apply ile: git denetimini atla")
    p.add_argument("--llm", choices=["anthropic", "ollama"],
                   help="LLM sağlayıcısı (varsayılan: anthropic)")
    p.add_argument("--model", help="model adı")
    p.add_argument("--no-llm", action="store_true",
                   help="LLM'i hiç çağırma: sadece hazır şablonlar, önbellek ve tip açıklamaları")
    p.add_argument("--notes", action="store_true",
                   help="sürüm notlarını ve geçiş rehberini de LLM ile analiz et")
    p.add_argument("--refresh", action="store_true", help="önbellekteki codemod'ları yok say")
    p.add_argument("--test-args", default="", metavar="ARGÜMANLAR",
                   help="pytest'e verilecek ek argümanlar (tek metin)")
    p.add_argument("--max-attempts", type=int, default=3, metavar="N",
                   help="doğrulama döngüsünde en fazla deneme (varsayılan 3)")
    p.add_argument("--difftest-examples", type=int, default=30, metavar="N",
                   help="diferansiyel testte fonksiyon başına girdi (varsayılan 30)")
    p.add_argument("--no-difftest", action="store_true",
                   help="diferansiyel testi ve davranış testi üretimini atla")
    p.add_argument("--no-coverage", action="store_true",
                   help="etkilenen satırların test kapsamını ölçme")
    p.add_argument("--no-pyright", action="store_true",
                   help="olası kullanımları pyright ile doğrulama")
    p.add_argument("--no-dependency-update", action="store_true",
                   help="bağımlılık dosyasındaki sürüm aralığını değiştirme")
    p.add_argument("--keep", action="store_true", help="izole kopyaları silme")
    p.add_argument("--json", action="store_true", help="sonucu JSON olarak ekrana yaz")
    _add_pr_options(p)
    add_ecosystem(p)

    p = sub.add_parser(
        "auto", help="Güncel olmayan (major) bütün bağımlılıklar için fix (+ --pr); CI için",
        description="detect + her major güncelleme için fix. GitHub Action'ın haftalık "
                    "çalıştırdığı komut. Proje kodu çalışır: sadece güvenilen projelerde.")
    p.add_argument("project", type=Path)
    p.add_argument("--only", nargs="+", metavar="PAKET", help="sadece bu paketler")
    p.add_argument("--skip", nargs="+", metavar="PAKET", default=[], help="bu paketleri atla")
    p.add_argument("--include-minor", action="store_true",
                   help="major olmayan güncellemeleri de dene (varsayılan: sadece major)")
    p.add_argument("--max", type=int, default=5, metavar="N",
                   help="bir çalıştırmada en fazla N paket (varsayılan 5)")
    p.add_argument("--output-root", type=Path, metavar="KLASÖR",
                   help="paket başına çıktı klasörlerinin yeri (varsayılan: .)")
    p.add_argument("--python", type=Path,
                   help="projenin sanal ortamındaki python (varsayılan: proje/.venv)")
    p.add_argument("--llm", choices=["anthropic", "ollama"])
    p.add_argument("--model")
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("--max-attempts", type=int, default=3, metavar="N")
    p.add_argument("--no-difftest", action="store_true")
    p.add_argument("--test-args", default="", metavar="ARGÜMANLAR")
    _add_pr_options(p)
    add_ecosystem(p)

    p = sub.add_parser("report", help="Kaydedilmiş 'codemod --json' sonucundan risk raporu")
    p.add_argument("result", type=Path, help="'codemod ... --json > sonuc.json' çıktısı")
    p.add_argument("--output", type=Path, metavar="DOSYA",
                   help="Markdown'ı dosyaya yaz (verilmezse ekrana)")
    add_ecosystem(p)

    return parser


def _add_pr_options(p: argparse.ArgumentParser) -> None:
    group = p.add_argument_group("pull request (GitHub) / merge request (GitLab)")
    group.add_argument("--pr", "--mr", dest="pr", action="store_true",
                       help="düzeltmeyi code-update-bot/<paket>-<sürüm> dalına commit edip "
                            "GitHub'da PR / GitLab'da MR aç (token: GITHUB_TOKEN ya da "
                            "GITLAB_TOKEN). Çalışma ağacına dokunulmaz; aynı daldan açık "
                            "PR/MR varsa güncellenir")
    group.add_argument("--forge", choices=["auto", "github", "gitlab"], default="auto",
                       help="auto: origin adresinden (github.com / gitlab) ya da CI ortamından; "
                            "kendi sunucusundaki GitLab için gitlab")
    group.add_argument("--repo", metavar="SAHİP/AD",
                       help="GitHub deposu ya da GitLab projesi (grup/alt-grup/ad; "
                            "varsayılan: origin adresinden)")
    group.add_argument("--base", metavar="DAL",
                       help="PR'ın hedef dalı (varsayılan: deponun varsayılan dalı)")
    group.add_argument("--remote", default="origin", help="dalın gönderileceği uzak depo")
    group.add_argument("--draft", choices=["auto", "always", "never"], default="auto",
                       help="draft PR: auto = yüksek risk ya da doğrulanamayan düzeltme "
                            "(varsayılan)")
    group.add_argument("--no-lock", action="store_true",
                       help="kilit dosyasını (package-lock.json, pnpm-lock.yaml, uv.lock) "
                            "PR'da güncelleme")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    eco = ECOSYSTEMS[resolve_ecosystem(args)]
    if args.cache_dir:
        os.environ[ENV_VAR] = str(args.cache_dir.expanduser().resolve())

    try:
        if args.command == "detect":
            _print_outdated(eco.detector.find_outdated(args.project))
        elif args.command == "diff":
            if args.notes_preview:
                _preview_notes(eco, args)
                return 0
            try:
                changes = eco.differ.diff(args.package, args.old, args.new)
            except NoTypeInformation as e:
                # Tip tanımı olmayan paket: API farkı çıkarılamaz, sürüm notlarına düşülür
                _log(f"{e}\nAPI farkı yerine sürüm notları (changelog + LLM) kullanılıyor.")
                changes, args.notes = [], True
            for line in getattr(eco.differ, "messages", []):
                _log(line)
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
        elif args.command == "codemod":
            return _codemod(eco, args)
        elif args.command == "fix":
            return _fix(eco, args)
        elif args.command == "auto":
            return _auto(eco, args)
        elif args.command == "report":
            return _report(args)
    except NotImplementedError as e:
        print(f"Bu komut henüz hazır değil ({e}).")
        return 2
    except (FileNotFoundError, RuntimeError) as e:  # PullRequestError da RuntimeError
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


def _python_for(args, project: Path) -> Path | None:
    # absolute(), resolve() değil: sanal ortamdaki python bir sembolik bağlantıdır; çözülürse
    # sistem Python'una gider ve ortamdaki paketler görünmez
    python = args.python.expanduser().absolute() if args.python else default_python(project)
    if python is not None and not python.exists():
        raise FileNotFoundError(f"Python bulunamadı: {python}")
    return python


def _warn_version(python: Path, package: str, expected: str) -> None:
    """Projenin ortamındaki sürüm, komutta verilen eski sürüm değilse uyarır."""
    try:
        problem = version_mismatch(python, package, expected)
    except RuntimeError:
        return
    if problem:
        _log(f"UYARI: {problem}\n  pyright tipleri bu ortamdan okuyor; sonuçlar etkilenebilir.")


def _find_usages(eco, args, project: Path, changes: list[Change] | None = None) -> list[Usage]:
    """analyze, codemod ve fix'in ortak adımı: değişiklikler -> kullanımlar -> (pyright)."""
    if changes is not None:
        pass
    elif args.changes:
        changes = _load_changes(args.changes)
    else:
        changes = eco.differ.diff(args.package, args.old, args.new)
    try:
        resolver = eco.differ.resolver(args.package, args.old, args.new)
    except NotImplementedError:
        resolver = None
    python = _python_for(args, project)
    if python is not None and eco.name == "python":
        _warn_version(python, args.package, args.old)
    usages = eco.analyzer.find_usages(project, changes, resolver=resolver)
    for line in getattr(eco.analyzer, "messages", []):
        _log(line)
    if not args.no_pyright:
        usages = eco.analyzer.verify_types(project, usages, python)
    return usages


def _analyze(eco, args) -> None:
    """Etki analizi: kullanım noktaları -> (pyright) -> (kapsam) -> rapor."""
    project = args.project.resolve()
    usages = _find_usages(eco, args, project)
    if args.coverage or args.coverage_file:
        usages = eco.analyzer.add_coverage(project, usages, python=_python_for(args, project),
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


def _load_usages(path: Path, args) -> list[Usage]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (data.get("package"), data.get("old_version"), data.get("new_version")) != \
                (args.package, args.old, args.new):
            raise ValueError(f"dosya {data.get('package')} {data.get('old_version')} -> "
                             f"{data.get('new_version')} için")
        return [Usage.from_dict(item) for item in data["usages"]]
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        raise RuntimeError(f"{path} okunamadı; aynı paket ve sürümlerle 'analyze --output' ile "
                           f"üretilmiş bir dosya olmalı ({e}).") from e


UNIT_TEXT = {
    "ready": "hazır", "manual": "ELLE düzeltilmeli", "needs_llm": "LLM gerekli",
    "failed": "BAŞARISIZ",
}
ORIGIN_TEXT = {"template": "şablon", "llm": "LLM", "user": "elle düzenlenmiş"}


@dataclass
class Run:
    """codemod ve fix komutlarının ortak boru hattının sonucu."""

    usages: list
    fixes: list
    results: list
    skipped: list
    files: dict
    deps: object
    verification: object
    attempts: list
    attempts_best: int
    differential: object
    patch: str
    data: dict


def _pipeline(eco, args, project: Path, usages: list[Usage]) -> Run:
    """kullanımlar -> codemod (önbellek / şablon / LLM) -> (doğrulama döngüsü) ->
    (diferansiyel test) -> diff + JSON sonucu."""
    def factory():
        llm = client_from_settings(args.llm, args.model, purpose="code")
        _log(f"Şablona uymayan değişiklikler için LLM: {llm.provider}/{llm.model}")
        return llm

    def progress(index: int, total: int, unit) -> None:
        _log(f"  [{index}/{total}] {unit.change.symbol} ({unit.method}, "
             f"{len(unit.usages)} kullanım)")

    generator = eco.codemods
    fixes = generator.generate_and_apply(project, usages, llm=None if args.no_llm else factory,
                                         refresh=args.refresh, progress=progress)
    results = getattr(generator, "results", [])
    skipped = getattr(generator, "skipped", [])

    files, deps = _collect_files(eco, args, project, generator)
    verification, attempts, attempts_best = None, [], 0
    if args.verify:
        _log("Doğrulama: testler proje kodunu ve yeni kütüphaneyi çalıştırır.")
        python = _python_for(args, project)

        def verify(previous):
            return eco.verifier.verify(
                project, {file: after for file, (_, after) in files.items()},
                python=python, package=args.package, new_version=args.new,
                old_version=args.old, test_args=shlex.split(args.test_args), keep=args.keep,
                progress=_log, previous=previous)

        verification = verify(None)
        attempts.append({"attempt": 1, "verification": verification, "round": None})
        best = (_score(verification), 1, verification,
                generator.snapshot() if hasattr(generator, "snapshot") else None)
        while (not verification.success and len(attempts) < args.max_attempts
               and hasattr(generator, "repair") and verification.after is not None):
            problems = generator.collect_problems(verification)
            if not problems:
                break
            number = len(attempts) + 1
            _log(f"Doğrulama döngüsü: deneme {number}/{args.max_attempts}, "
                 f"{len(problems)} sorun ele alınıyor")
            round_, fixes = generator.repair(problems, attempt=number, package=args.package,
                                             old_version=args.old, new_version=args.new,
                                             progress=_log)
            if not round_.changed:
                attempts[-1]["stopped"] = "düzeltme değişmedi (ele alınabilecek sorun kalmadı)"
                attempts[-1]["round"] = round_
                break
            files, deps = _collect_files(eco, args, project, generator)
            verification = verify(verification)
            attempts.append({"attempt": number, "verification": verification, "round": round_})
            # Eşitlikte sonraki deneme: aynı puandaki sonraki deneme daha fazla düzeltme içerir
            # (ör. testler yine başlayamıyor ama hata bir sonraki satıra ilerlemiş)
            if _score(verification) <= best[0]:
                best = (_score(verification), number, verification, generator.snapshot())
        if best[1] != len(attempts):
            # Son deneme daha kötü: en iyi denemenin düzeltmesine dön
            fixes = generator.restore(best[3])
            files, deps = _collect_files(eco, args, project, generator)
            verification = best[2]
        attempts_best = best[1]
        for fix in fixes:
            fix.verified = verification.success
    differential = None
    if args.difftest and eco.difftester is not None:
        _log("Diferansiyel test: proje kodu ve yeni kütüphane çalışır.")
        differential = eco.difftester.compare(
            project, usages, {file: after for file, (_, after) in files.items()},
            python=_python_for(args, project), package=args.package, old_version=args.old,
            new_version=args.new, llm=None if args.no_llm else factory,
            examples=args.difftest_examples, keep=args.keep, progress=_log)
    patch = "".join(unified_diff(before, after, file, newlines.detect(project / file))
                    for file, (before, after) in sorted(files.items()))
    results = getattr(generator, "results", [])

    data = {
        "package": args.package, "old_version": args.old, "new_version": args.new,
        "project": str(project), "ecosystem": eco.name,
        "usages": [u.to_dict() for u in usages],
        "codemods": [{
            "symbol": r.change.symbol, "kind": r.change.kind.value, "method": r.method,
            "status": r.status, "origin": r.origin, "cached": r.cached,
            "explanation": r.explanation, "codemod": r.codemod_path, "error": r.error,
            "usages": r.usages, "applied": r.applied, "conflicts": r.conflicts,
            "errors": r.errors, "attempt": getattr(r, "attempt", 1),
            "trigger": getattr(r, "trigger", ""),
        } for r in results],
        "skipped": [{"file": u.file, "line": u.line, "symbol": u.change.symbol,
                     "reason": reason} for u, reason in skipped],
        "fixes": [{"file": f.file, "symbol": f.change.symbol if f.change else "",
                   "origin": f.origin, "codemod": f.codemod_path, "diff": f.diff,
                   "lines": [u.line for u in f.usages], "verified": f.verified}
                  for f in fixes],
        "dependencies": asdict(deps) if deps else None,
        "verification": _verification_dict(verification) if verification else None,
        "attempts": [_attempt_dict(a) for a in attempts],
        "differential": asdict(differential) if differential else None,
        "patch": patch,
    }
    return Run(usages, fixes, results, skipped, files, deps, verification, attempts,
               attempts_best, differential, patch, data)


def _codemod(eco, args) -> int:
    """Codemod üretimi: kullanımlar -> codemod (önbellek / şablon / LLM) -> diff -> (doğrulama)."""
    project = args.project.resolve()
    if args.usages:
        usages = _load_usages(args.usages, args)
    else:
        usages = _find_usages(eco, args, project)
    run = _pipeline(eco, args, project, usages)
    fixes, results, skipped, deps = run.fixes, run.results, run.skipped, run.deps
    verification, attempts, attempts_best = run.verification, run.attempts, run.attempts_best
    differential, patch, data = run.differential, run.patch, run.data
    if args.patch:
        args.patch.write_text(patch, encoding="utf-8")

    report = None
    if args.report:
        report, markdown = render_report(data)
        args.report.write_text(markdown, encoding="utf-8")
    if args.json:
        if report is not None:
            data["risk"] = {"level": report.level.value, "reasons": report.reasons,
                            "actions": report.actions}
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if verification is None or verification.success else 1

    print(f"{args.package} {args.old} -> {args.new}: {len(usages)} kullanım, "
          f"{len(results)} codemod birimi\n")
    for r in results:
        source = ORIGIN_TEXT.get(r.origin, r.method) + (", önbellekten" if r.cached else "")
        if getattr(r, "attempt", 1) > 1:
            source += f", deneme {r.attempt}"
        print(f"  [{UNIT_TEXT[r.status]}] {r.change.symbol}  ({source})")
        if getattr(r, "trigger", ""):
            print(f"      doğrulamadan: {r.trigger}")
        if r.status == "ready":
            extra = f", {r.conflicts} çakışma" if r.conflicts else ""
            print(f"      {r.applied}/{r.usages} kullanım düzeltildi{extra}")
        if r.explanation and r.origin != "template":
            print(f"      {r.explanation}")
        for error in ([r.error] if r.error else []) + r.errors[:3]:
            print(f"      hata: {error}")
        if r.codemod_path:
            print(f"      codemod: {r.codemod_path}")
    if skipped:
        reasons = Counter(reason for _, reason in skipped)
        print(f"\nDüzeltilmeyen {len(skipped)} kullanım:")
        for reason, count in reasons.most_common():
            print(f"  {count:4}  {reason}")
    if deps is not None and (deps.changes or deps.manual):
        print(f"\nBağımlılık dosyası ({args.package} {args.new}):")
        for line in deps.changes:
            print(f"  {line}")
        for line in deps.manual:
            print(f"  ELLE: {line}")

    code_files = len({fix.file for fix in fixes})
    dep_files = len(deps.files) if deps is not None else 0
    print(f"\n{len(fixes)} düzeltme, {code_files} kod dosyası"
          + (f" + {dep_files} bağımlılık dosyası." if dep_files else "."), end=" ")
    print("Proje dosyaları DEĞİŞTİRİLMEDİ.")
    if verification is not None:
        if len(attempts) > 1 or attempts[0].get("round") is not None:
            _print_attempts(attempts, attempts_best, args)
        _print_verification(verification, args)
    if differential is not None:
        _print_differential(differential, args)
    if args.diff and patch:
        print("\n" + patch)
    if report is not None:
        print(f"\nRisk raporu yazıldı: {args.report}  (genel risk: "
              f"{RISK_TEXT[report.level]})")
        for reason in report.reasons[:3]:
            print(f"  - {reason}")
    if args.patch:
        print(f"Birleşik diff yazıldı: {args.patch}  (incelemek için: git apply --stat "
              f"{args.patch}; uygulamak için: git apply {args.patch})")
    elif not args.diff and patch:
        print("Değişiklikleri görmek için --diff, kaydetmek için --patch DOSYA.")
    return 0 if verification is None or verification.success else 1


GENERATED_MARK = "Code Update Bot tarafından üretilen davranış testleri"


def _fix(eco, args) -> int:
    """Uçtan uca: sürümler -> API farkı -> kullanımlar (+ kapsam) -> codemod -> doğrulama
    döngüsü -> diferansiyel test -> davranış testleri -> rapor + yama + JSON -> (--apply)."""
    project = args.project.resolve()
    if not project.is_dir():
        raise FileNotFoundError(f"Proje klasörü bulunamadı: {project}")
    if args.pr:
        require_token(project, args.forge, args.remote, args.repo)  # dakikalarca çalışmadan önce
    python = _python_for(args, project)
    # codemod komutunun seçenekleri: fix'te hepsi açık (ayrıntı için codemod --help)
    args.verify, args.difftest = True, not args.no_difftest
    args.notes_file, args.max_notes_chars = [], DEFAULT_MAX_CHARS

    # 1. Sürümler
    if args.old is None:
        try:
            args.old = eco.detector.installed_version(python, project, args.package)
        except NotImplementedError:
            args.old = None
        if args.old is None:
            raise RuntimeError(f"{args.package} projenin ortamında bulunamadı ({python}); "
                               "şu anki sürümü --from ile verin.")
    if args.new is None:
        args.new = eco.detector.latest_version(args.package)
    if _not_newer(args.old, args.new):
        print(f"{args.package} {args.old} zaten {args.new} veya daha yeni; yapılacak bir şey yok.")
        return 0
    _log(f"[1/6] {args.package} {args.old} -> {args.new}: API farkı")
    if args.changes:
        changes = _load_changes(args.changes)
    else:
        changes = eco.differ.diff(args.package, args.old, args.new)
    if args.notes:
        changes = _with_notes(eco, args, changes)

    # 2. Etkilenen yerler ve test kapsamı
    _log(f"[2/6] Etki analizi: {len(changes)} değişiklik projede aranıyor")
    usages = _find_usages(eco, args, project, changes)
    if usages and not args.no_coverage and eco.name == "python":  # Node'da kapsam henüz yok
        _log("      Test kapsamı: projenin testleri coverage ile çalışıyor (eski sürüm)")
        try:
            usages = eco.analyzer.add_coverage(project, usages, python=python,
                                               coverage_file=None,
                                               test_args=shlex.split(args.test_args))
        except (RuntimeError, OSError) as e:
            _log(f"      Kapsam ölçülemedi, devam ediliyor: {str(e).splitlines()[0][:200]}")
    if not usages:
        print(f"{args.package} {args.old} -> {args.new}: projede etkilenen kullanım bulunamadı.")
        return 0

    # 3-5. Codemod, doğrulama döngüsü, diferansiyel test
    _log(f"[3/6] Codemod: {len(usages)} kullanım")
    _log("[4/6] Doğrulama ve [5/6] diferansiyel test sırayla çalışacak")
    run = _pipeline(eco, args, project, usages)
    data = run.data

    # 6. Davranış testleri
    tests_text, tests_file, counts = None, "", Counter()
    if run.differential is not None and eco.name == "python":  # Node: henüz yok
        tests_text, counts = render_tests(run.differential, args.package, args.old, args.new)
    if tests_text:
        folder = find_tests_directory(project)
        tests_file = f"{folder}/{generated_tests_name(args.package)}" if folder else \
            generated_tests_name(args.package)
        existing = project / tests_file
        if existing.exists() and GENERATED_MARK not in existing.read_text(encoding="utf-8"):
            _log(f"      {tests_file} projede var ve bot üretmemiş: üzerine yazılmayacak")
            tests_file = ""
    _log("[6/6] Davranış testleri: " + (f"{counts['same'] + counts['changed']} test"
                                          if tests_file else "üretilecek test yok"))
    patch = run.patch
    if tests_file:
        existing = project / tests_file
        patch += (unified_diff(existing.read_text(encoding="utf-8"), tests_text, tests_file,
                               newlines.detect(existing))
                  if existing.exists() else new_file_diff(tests_text, tests_file))
        data["generated_tests"] = {"file": tests_file, "same": counts["same"],
                                   "changed": counts["changed"], "applied": False}
    data["patch"] = patch

    # Uygulama (isteğe bağlı)
    writes = {file: after for file, (_, after) in run.files.items()}
    if tests_file:
        writes[tests_file] = tests_text
    applied, apply_problem = False, ""
    if args.apply and writes:
        apply_problem = _apply_problem(project, sorted(writes), run.verification, args.force)
        if not apply_problem:
            for file, text in writes.items():
                target = project / file
                target.parent.mkdir(parents=True, exist_ok=True)
                newlines.write(target, text)  # var olan dosyanın satır sonu korunur
            applied = True
            if tests_file:
                data["generated_tests"]["applied"] = True
    data["applied"] = applied

    # Çıktılar
    out = (args.output_dir or Path.cwd() / f"duzeltme-{project.name}-{args.package}-"
           f"{args.new}").resolve()
    out.mkdir(parents=True, exist_ok=True)
    report, markdown = render_report(data)
    data["risk"] = {"level": report.level.value, "reasons": report.reasons,
                    "actions": report.actions}
    pull, pr_problem = None, ""
    if getattr(args, "pr", False):
        pr_files = dict(run.files)
        if tests_file:
            existing = project / tests_file
            pr_files[tests_file] = (existing.read_text(encoding="utf-8")
                                    if existing.exists() else "", tests_text)
        verified = None if run.verification is None else run.verification.success
        def report_for(updated_locks: list[str]) -> str:
            """Kilit dosyası PR'da güncellendiyse onun 'elle güncellenmeli' maddesi düşer."""
            nonlocal report, markdown
            manual = (data.get("dependencies") or {}).get("manual") or []
            kept = [m for m in manual if not any(m.startswith(f"{name} ")
                                                 for name in updated_locks)]
            if kept != manual:
                data["dependencies"]["manual"] = kept
                report, markdown = render_report(data)
                data["risk"] = {"level": report.level.value, "reasons": report.reasons,
                                "actions": report.actions}
                # Risk değişebilir (ör. ORTA -> DÜŞÜK): açıklama başlığı, etiket ve draft
                # kararı raporla aynı olsun (açıklama, PR/MR açılmadan hemen önce üretilir)
                level = report.level.value
                plan.risk = level
                plan.draft = decide_draft(level, verified, args.draft)
                plan.labels = [*plan.labels[:-1], f"risk: {level}"]
            # PR/MR açıklamasında bilgisayarın yerel yolu görünmesin: sadece proje adı
            _, public = render_report({**data, "project": project.name})
            return public

        plan = PullRequestPlan(
            args.package, args.old, args.new, pr_files, report_for, report.level.value, verified,
            draft=decide_draft(report.level.value, verified, args.draft),
            labels=["dependencies", "code-update-bot", f"risk: {report.level.value}"],
            typecheck_skipped=bool(run.verification and
                                   str(run.verification.typecheck).startswith("atlandı")),
            lock=None if args.no_lock or eco.lockfile is None else
            (lambda folder: eco.lockfile(folder, args.package, args.new)))
        try:
            pull = open_pull_request(project, plan, repo=args.repo, base=args.base,
                                     remote=args.remote, force=args.force, forge=args.forge,
                                     log=_log)
            data["pull_request"] = {"kind": pull.noun, "url": pull.url, "number": pull.number,
                                    "created": pull.created, "draft": pull.draft,
                                    "branch": pull.branch, "commit": pull.commit}
        except PullRequestError as e:
            pr_problem = str(e)
            data["pull_request"] = {"error": pr_problem}
    (out / "rapor.md").write_text(markdown, encoding="utf-8")
    (out / "sonuc.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                    encoding="utf-8")
    (out / "duzeltme.patch").write_text(patch, encoding="utf-8")
    if tests_file:
        (out / Path(tests_file).name).write_text(tests_text, encoding="utf-8")
    success = run.verification is None or run.verification.success
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if success else 1
    _print_fix_summary(args, project, run, report, out, tests_file, counts, applied,
                       apply_problem)
    if pull is not None:
        state = "açıldı" if pull.created else "güncellendi"
        print(f"{pull.noun} {state}{' (draft)' if pull.draft else ''}: {pull.url}  "
              f"(dal {pull.branch})")
        for note in pull.notes:
            print(f"  Not: {note}")
    elif pr_problem:
        print(f"PR/MR açılamadı: {pr_problem}")
        return 1
    return 0 if success else 1


def _auto(eco, args) -> int:
    """Güncel olmayan major bağımlılıklar için sırayla fix (GitHub Action'ın komutu).
    Bir paketin hatası diğerlerini durdurmaz. Çıkış: --pr ile her paket için PR açıldıysa
    (ya da yapılacak iş yoksa) 0; --pr olmadan her düzeltme doğrulandıysa 0."""
    project = args.project.resolve()
    if args.pr:
        require_token(project, args.forge, args.remote, args.repo)
    deps = eco.detector.find_outdated(project)
    chosen = [d for d in deps if (args.include_minor or d.is_major)
              and (not args.only or d.package in args.only) and d.package not in args.skip]
    if not chosen:
        print("Yükseltilecek (major) bağımlılık yok." if deps else
              "Güncel olmayan bağımlılık bulunamadı.")
        return 0
    if len(chosen) > args.max:
        _log(f"{len(chosen)} paket var; bu çalıştırmada ilk {args.max} tanesi (--max)")
        chosen = chosen[:args.max]
    root = (args.output_root or Path.cwd()).resolve()
    results: list[tuple[str, str]] = []
    worst = 0
    for dep in chosen:
        _log(f"\n=== {dep.package} {dep.current} -> {dep.latest} ===")
        argv = ["fix", str(project), "--package", dep.package, "--to", dep.latest,
                "--ecosystem", eco.name, "--output-dir",
                str(root / f"duzeltme-{project.name}-{dep.package.replace('/', '_')}-"
                           f"{dep.latest}"),
                "--max-attempts", str(args.max_attempts), "--test-args", args.test_args,
                "--draft", args.draft, "--remote", args.remote, "--forge", args.forge]
        for flag, value in (("--python", args.python), ("--llm", args.llm),
                            ("--model", args.model), ("--repo", args.repo),
                            ("--base", args.base)):
            if value:
                argv += [flag, str(value)]
        for flag, on in (("--no-llm", args.no_llm), ("--no-difftest", args.no_difftest),
                         ("--pr", args.pr), ("--no-lock", args.no_lock)):
            if on:
                argv.append(flag)
        fix_args = _build_parser().parse_args(argv)
        try:
            python = _python_for(fix_args, project)
            installed = eco.detector.installed_version(python, project, dep.package)
        except (NotImplementedError, FileNotFoundError, RuntimeError):
            installed = None
        # Kurulu sürüm bulunamazsa (CI'da node_modules yok) bağımlılık dosyasındaki sürüm
        fix_args.old = installed or dep.current
        try:
            code = _fix(eco, fix_args)
        except (FileNotFoundError, RuntimeError) as e:  # bir paketin hatası diğerini durdurmasın
            print(f"{dep.package}: {e}")
            code = 1
        status = {0: "tamam"}.get(code, "doğrulanamadı")
        pull = _saved_pull_request(fix_args.output_dir)
        if args.pr and pull.get("url"):
            # PR açıldıysa iş tamam: doğrulanamayan düzeltme draft PR'da incelenir. CI'ın her
            # hafta kırmızı olmasın diye bu bir hata sayılmaz.
            status, code = (pull.get("kind", "PR") + " " + ("(draft) " if pull.get("draft")
                                                            else "") + pull["url"]), 0
        elif args.pr and pull.get("error"):
            status, code = f"PR/MR açılamadı: {pull['error'][:150]}", 1
        elif code and not fix_args.output_dir.joinpath("sonuc.json").exists():
            status = "hata"
        results.append((dep.package, status))
        worst = max(worst, code)
    print("\nÖzet:")
    for package, status in results:
        print(f"  {package}: {status}")
    return worst


def _saved_pull_request(folder: Path) -> dict:
    try:
        data = json.loads((folder / "sonuc.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data.get("pull_request") or {}


def _not_newer(old: str, new: str) -> bool:
    from packaging.version import InvalidVersion, Version

    try:
        return Version(new) <= Version(old)
    except InvalidVersion:
        return old == new


def _apply_problem(project: Path, files: list[str], verification, force: bool) -> str:
    """--apply neden yapılamaz ('' = yapılabilir)."""
    if verification is not None and verification.regressions and not force:
        return (f"düzeltme {len(verification.regressions)} testi bozuyor; yine de yazmak için "
                "--force")
    if force:
        return ""
    import subprocess

    try:
        proc = subprocess.run(["git", "-C", str(project), "status", "--porcelain", "--",
                               *files], capture_output=True, text=True, timeout=60,
                              check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "git çalıştırılamadı; değişiklikleri geri alabilmek için git gerekli (--force)"
    if proc.returncode != 0:
        return ("proje bir git deposu değil; değişiklikleri geri alabilmek için git gerekli "
                "(yine de yazmak için --force)")
    dirty = [line[3:] for line in proc.stdout.splitlines() if not line.startswith("??")]
    if dirty:
        return (f"değişecek dosyalarda kaydedilmemiş değişiklik var: {', '.join(dirty[:5])}"
                " (önce commit edin ya da --force)")
    return ""


def _print_fix_summary(args, project, run, report, out, tests_file, counts, applied,
                       apply_problem) -> None:
    usages = run.usages
    certain = sum(1 for u in usages if u.certain)
    covered = sum(1 for u in usages if u.covered_by_tests)
    measured = any(u.covered_by_tests is not None for u in usages)
    print(f"\n{args.package} {args.old} -> {args.new}  ({project.name})")
    print(f"  Etkilenen yer:  {len(usages)} (kesin {certain}, olası {len(usages) - certain})"
          + (f"; testlerle çalışan: {covered}" if measured else ""))
    fixed = sum(len(f.usages) for f in run.fixes)
    code_files = len({f.file for f in run.fixes})
    origins = Counter(r.origin for r in run.results if r.status == "ready")
    origin_text = ", ".join(f"{ORIGIN_TEXT.get(k, k)} {v}" for k, v in sorted(origins.items()))
    manual = sum(1 for r in run.results if r.status != "ready")
    print(f"  Düzeltme:       {fixed} yer, {code_files} dosya"
          + (f" ({origin_text} birim)" if origin_text else "")
          + (f"; düzeltilemeyen birim: {manual}" if manual else "")
          + (f"; atlanan kullanım: {len(run.skipped)}" if run.skipped else ""))
    v = run.verification
    if v is not None:
        tries = f" (deneme {run.attempts_best}/{len(run.attempts)})" if len(run.attempts) > 1 \
            else ""
        print(f"  Doğrulama:      {'DOĞRULANDI' if v.success else 'doğrulanamadı'}: "
              f"{_attempt_line(v)}{tries}")
    d = run.differential
    if d is not None:
        status = Counter(f.status for f in d.functions)
        if d.functions:
            print(f"  Davranış:       {len(d.functions)} fonksiyon/sınıf: "
                  f"{status.get('same', 0)} aynı, {status.get('different', 0)} farklı"
                  + "".join(f", {status[k]} {t}" for k, t in
                            (("error", "hata"), ("untestable", "denenemedi"),
                             ("nondeterministic", "deterministik değil")) if status.get(k)))
        elif d.notes:
            print(f"  Davranış:       {d.notes[0][:150]}")
    if tests_file:
        print(f"  Üretilen test:  {tests_file} ({counts['same']} korunan davranış"
              + (f", {counts['changed']} xfail" if counts["changed"] else "") + ")")
    print(f"  Risk:           {RISK_TEXT[report.level]}")
    for reason in report.reasons[:3]:
        print(f"    - {reason}")
    if report.actions:
        print("  Yapılması gerekenler:")
        for number, action in enumerate(report.actions[:5], 1):
            print(f"    {number}. {action[:220]}")
        if len(report.actions) > 5:
            print(f"    ... ve {len(report.actions) - 5} madde daha (raporda)")
    print(f"\nÇıktılar: {out}/")
    print("  rapor.md, sonuc.json, duzeltme.patch"
          + (f", {Path(tests_file).name}" if tests_file else ""))
    if applied:
        print(f"Düzeltme proje dosyalarına YAZILDI. İncelemek: git -C {project} diff; geri "
              f"almak: git -C {project} checkout -- . (yeni test dosyasını da silin)")
    else:
        if apply_problem:
            print(f"--apply yapılmadı: {apply_problem}")
        print("Proje dosyaları DEĞİŞTİRİLMEDİ. Uygulamak için --apply ya da: "
              f"git -C {project} apply {out / 'duzeltme.patch'}")



DIFF_KIND_TEXT = {
    "result_changed": "sonuç değişti", "now_raises": "artık hata veriyor",
    "no_longer_raises": "artık hata vermiyor", "exception_changed": "hata türü değişti",
}


def _print_differential(result, args) -> None:
    print(f"\nDavranış karşılaştırması (diferansiyel test): eski sürüm + orijinal kod / "
          f"{args.package} {args.new} + düzeltme")
    groups: dict[str, list] = {}
    for item in result.functions:
        groups.setdefault(item.status, []).append(item)
    for item in groups.get("different", []):
        kind = {"class": "sınıf", "value": "değer"}.get(item.kind, "fonksiyon")
        if item.kinds:
            print(f"  [FARK] {item.function} ({kind}, {item.file}:{item.line}): "
                  f"{describe_differences(item.inputs, item.kinds)}")
        else:
            print(f"  [FARK] {item.function} ({kind}): {item.reason}")
        for example in item.examples[:2]:
            print(f"      girdi: {example.input[:150]}")
            print(f"      eski:  {' '.join(example.old.split())[:150]}")
            print(f"      yeni:  {' '.join(example.new.split())[:150]}")
    same = groups.get("same", [])
    if same:
        names = ", ".join(i.function.rsplit(".", 1)[-1] for i in same[:8])
        more = f" ve {len(same) - 8} tane daha" if len(same) > 8 else ""
        print(f"  [aynı] {len(same)} fonksiyon/sınıf: {names}{more}")
        for item in same:
            if item.reason:
                print(f"      {item.function.rsplit('.', 1)[-1]}: {item.reason}")
    for status, title in (("nondeterministic", "deterministik değil"), ("error", "hata"),
                          ("untestable", "denenemedi")):
        for item in groups.get(status, []):
            print(f"  [{title}] {item.function}: {item.reason[:160]}")
    if not result.functions and not result.notes:
        print("  Karşılaştırılacak fonksiyon yok.")
    for note in result.notes:
        print(f"  Not: {note}")
    if result.skipped:
        print(f"  Aday olmayan {len(result.skipped)} fonksiyon/sınıf (saf değil, örnek "
              "gerektiriyor...): --json ile listelenir")
    if result.workdir:
        print(f"  Kopyalar korundu: {result.workdir}")


RISK_TEXT = {RiskLevel.HIGH: "YÜKSEK", RiskLevel.MEDIUM: "ORTA", RiskLevel.LOW: "DÜŞÜK"}


def _report(args) -> int:
    try:
        data = load_result(args.result)
    except (OSError, ValueError) as e:
        raise RuntimeError(f"{args.result} okunamadı: {e}") from e
    if not isinstance(data, dict) or "package" not in data:
        raise RuntimeError(f"{args.result}: 'codemod ... --json' çıktısı değil.")
    report, markdown = render_report(data)
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
        print(f"Risk raporu yazıldı: {args.output}  (genel risk: {RISK_TEXT[report.level]})")
    else:
        print(markdown)
    return 0


def _collect_files(eco, args, project: Path, generator):
    """Dosya -> (önce, sonra): codemod'lar + bağımlılık satırı."""
    files = dict(getattr(generator, "sources", {}))
    deps = None if args.no_dependency_update else _dependency_update(eco, args, project, files)
    if deps is not None:
        for file, after in deps.files.items():
            files[file] = ((project / file).read_text(encoding="utf-8"), after)
    return files, deps


def _score(v) -> tuple:
    """Doğrulama sonucunun kötülüğü (küçük daha iyi): döngü en iyi denemeyi seçer.

    Sıra: başarı, bozulan test, GEÇEN test sayısı (çok olan iyi), kırık, yeni tip hatası.
    Geçen test sayısı şart: bir deneme test modüllerini import edilemez yaparsa o
    modüllerin testleri sonuçta görünmez ve "kırık" sayısı aldatıcı biçimde düşer."""
    if v.after is None or not v.after.started:
        return (1, 1, 10**9, 0, 10**9, 10**9)
    passed = sum(1 for outcome in v.after.outcomes.values() if outcome == "passed")
    return (0 if v.success else 1, 0, len(v.regressions), -passed, len(v.still_failing),
            len(v.type_errors_added))


def _attempt_line(v) -> str:
    if v.after is None:
        return v.output.splitlines()[0][:120] if v.output else "doğrulanamadı"
    if not v.after.started:
        error = next(iter(v.after.error_lines.values()), "")
        return "testler başlayamadı" + (f": {error[:110]}" if error else "")
    return (f"hâlâ kırık {len(v.still_failing)}, düzeltmenin bozduğu {len(v.regressions)}, "
            f"düzelen {len(v.fixed)}" + (f", yeni tip hatası {len(v.type_errors_added)}"
                                          if v.type_errors_added else ""))


def _print_attempts(attempts: list[dict], best: int, args) -> None:
    print(f"\nDoğrulama döngüsü (en fazla {args.max_attempts} deneme):")
    for item in attempts:
        round_ = item["round"]
        if round_ is not None and item["attempt"] > 1:
            for action in round_.actions:
                print(f"    {action}")
        print(f"  Deneme {item['attempt']}: {_attempt_line(item['verification'])}")
        if item.get("stopped"):
            print(f"    Döngü durdu: {item['stopped']}")
            for problem in round_.unresolved[:5] if round_ else []:
                print(f"      - {problem}")
        elif round_ is not None and round_.unresolved and item["attempt"] > 1:
            print("    Ele alınamayanlar:")
            for problem in round_.unresolved[:5]:
                print(f"      - {problem}")
    if best != len(attempts):
        print(f"  Sonraki denemeler daha iyi sonuç vermedi: deneme {best}'in düzeltmesi "
              "kullanıldı.")


def _attempt_dict(item: dict) -> dict:
    round_ = item["round"]
    v = item["verification"]
    return {"attempt": item["attempt"], "summary": _attempt_line(v), "success": v.success,
            "still_failing": len(v.still_failing), "regressions": len(v.regressions),
            "fixed": len(v.fixed), "stopped": item.get("stopped", ""),
            "actions": round_.actions if round_ else [],
            "unresolved": round_.unresolved if round_ else []}


def _dependency_update(eco, args, project: Path, files: dict):
    try:
        deps = eco.detector.update_declarations(project, args.package, args.new)
    except NotImplementedError:
        return None
    for file in [f for f in deps.files if f in files]:
        # Aynı dosyayı bir codemod da değiştirdi (ör. setup.py): üst üste yazılmasın
        del deps.files[file]
        deps.manual.append(f"{file}: codemod da bu dosyayı değiştirdi; bağımlılık satırı "
                           "elle güncellenmeli")
    return deps


def _verification_dict(v) -> dict:
    data = asdict(v)
    for key in ("baseline", "before", "after"):
        if data.get(key):
            data[key].pop("outcomes", None)  # yüzlerce test: JSON'u şişirmesin
    return data


def _print_verification(v, args) -> None:
    print(f"\nDoğrulama (izole kopya, {args.package} {args.new} ayrı ortamda):")
    for run in (v.baseline, v.before, v.after):
        if run is not None:
            print(f"  {run.label:24} {run.summary}")
    if v.after is not None and v.after.started:
        print(f"  Düzelen test: {len(v.fixed)}   hâlâ kırık: {len(v.still_failing)}   "
              f"düzeltmenin bozduğu: {len(v.regressions)}   eski sürümde de kırık "
              f"(değerlendirme dışı): {len(v.preexisting)}")
        for title, tests in (("Düzeltmenin BOZDUĞU testler", v.regressions),
                             ("Hâlâ kırık testler", v.still_failing)):
            if tests:
                print(f"  {title}:")
                for test_id in tests[:5]:
                    first = v.after.messages.get(test_id, "").splitlines()[:1]
                    print(f"    - {test_id}" + (f"\n        {first[0][:150]}" if first else ""))
                if len(tests) > 5:
                    print(f"    ... ve {len(tests) - 5} tane daha")
    if v.typecheck == "tamam":
        if v.type_errors_added:
            print(f"  {v.typechecker}: düzeltme {len(v.type_errors_added)} yeni hata getirdi:")
            for error in v.type_errors_added[:5]:
                print(f"    - {error}")
        else:
            print(f"  {v.typechecker}: düzeltme yeni hata getirmedi ({v.type_errors_removed} hata "
                  "giderildi)")
    elif v.typecheck:
        print(f"  {v.typechecker}: {v.typecheck}")
    if (v.after is not None and not v.after.started) or (v.after is None and v.output):
        print("  Ayrıntı:")
        for line in v.output.splitlines()[-15:]:
            print(f"    {line}")
    for note in v.notes:
        print(f"  Not: {note}")
    if v.workdir:
        print(f"  İzole kopya korundu: {v.workdir}")
    print("  SONUÇ: " + ("DOĞRULANDI" if v.success else "DOĞRULANAMADI"))


def _log(message: str) -> None:
    """Bilgi mesajları stderr'e: --json çıktısı (stdout) temiz kalsın."""
    print(message, file=sys.stderr)


def _documents(eco, args):
    return collect_notes(
        args.package, args.old, args.new, cache_root(),
        user_sources=args.notes_file, automatic=args.notes or args.notes_preview,
        max_chars=args.max_notes_chars, repository_url=eco.differ.repository_url,
    )


def _preview_notes(eco, args) -> None:
    documents = _documents(eco, args)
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
    documents = _documents(eco, args)
    if not documents:
        _log("Sürüm notu veya geçiş rehberi bulunamadı; sadece API diff kullanılıyor.")
        return changes
    _log(f"Sürüm notları: {len(documents)} belge, "
         f"{sum(len(d.text) for d in documents):,} karakter ({llm.provider}/{llm.model})")

    def progress(index: int, total: int, title: str) -> None:
        _log(f"  [{index}/{total}] {title}")

    import_name = eco.differ.import_name(args.package, args.old)
    note_changes, rejected = analyze_documents(
        args.package, args.old, args.new, documents, llm, cache_root(),
        import_name=import_name, language=eco.differ.path_language,
        example=eco.differ.path_example(import_name), progress=progress,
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


PYTHON_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")


def resolve_ecosystem(args) -> str:
    """--ecosystem auto: projede package.json var ve Python proje dosyası yoksa node."""
    chosen = getattr(args, "ecosystem", "auto") or "auto"
    if chosen != "auto":
        return chosen
    project = getattr(args, "project", None)
    if isinstance(project, Path) and (project / "package.json").is_file() \
            and not any((project / marker).exists() for marker in PYTHON_MARKERS):
        return "node"
    return "python"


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


SOURCE_MARK = {"changelog": "[sürüm notu] ", "api_diff+changelog": "[+not] ", "known": "[bilinen] "}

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
        print(getattr(context, "uncertain_hint", None) or
              "OLASI: alıcının tipi kesinleşmedi; isim eşleşmesi. --python ile projenin "
              "ortamını vererek pyright'ın daha çok tipi çözmesini sağlayabilirsiniz.")
    if getattr(context, "parse_errors", None):
        print(f"Ayrıştırılamayan dosyalar (atlandı): {', '.join(context.parse_errors[:5])}")
    if getattr(context, "index", None) is not None and context.index.unmapped:
        print(f"{context.index.unmapped} değişiklik API yoluna çevrilemediği için aranamadı "
              f"(çoğunlukla API'de doğrulanamayan sürüm notu kayıtları).")
