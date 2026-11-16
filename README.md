# Code Update Bot

Python ve Node.js projelerinde kütüphanelerin kırıcı güncellemelerini bulan, kodu AST seviyesinde düzelten, eksik testleri üreten ve risk raporuyla PR/MR açan bot.

## Kurulum

```bash
uv sync
```

## Kullanım

```bash
uv run code-update-bot detect ./proje --ecosystem python
uv run code-update-bot diff pydantic 1.10.13 2.5.0 --ecosystem python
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

## Geliştirme

```bash
uv run pytest
uv run ruff check
```
