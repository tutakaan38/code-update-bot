# Code Update Bot

Python ve Node.js projelerinde kütüphanelerin kırıcı güncellemelerini bulan, kodu AST seviyesinde düzelten, eksik testleri üreten ve risk raporuyla PR/MR açan bot.

## Kurulum

```bash
uv sync
```

## Kullanım

```bash
uv run code-update-bot detect ./proje --ecosystem python
uv run code-update-bot diff pydantic 1.10.13 2.5.3            # okunabilir özet
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --json     # tamamı JSON olarak
uv run code-update-bot diff SQLAlchemy 1.4.52 2.0.25 --output fark.json
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.0 --ecosystem python
```

## Klasör yapısı

```
src/code_update_bot/
├── models.py        ← ortak veri modeli (Change, Usage, Fix, RiskReport)
├── interfaces.py    ← dilden bağımsız arayüzler
├── cli.py           ← komut satırı
├── core/            ← iki dilin ortak kısımları: changelog, risk raporu, PR
└── ecosystems/
    ├── python/      ← griffe, LibCST, pyright, pytest
    └── node/        ← Python sarmalayıcılar + js/ (ts-morph analizcisi)
tests/
benchmarks/          ← botun test edileceği gerçek projeler
```

İndirilen paketler ve hesaplanan farklar `~/.cache/code-update-bot` altında tutulur
(`--cache-dir` veya `CODE_UPDATE_BOT_CACHE` ile değiştirilebilir). Klasör istenildiği zaman silinebilir.

## Geliştirme

```bash
uv run pytest
uv run ruff check
```
