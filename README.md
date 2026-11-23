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

# Sürüm notları ve geçiş rehberiyle birlikte (LLM)
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --notes-preview   # LLM'siz: hangi belgeler gidecek?
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --notes           # Claude ile (ANTHROPIC_API_KEY gerekir)
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --notes --llm ollama --model llama3.1:8b  # yerel model

# Etki analizi: değişiklikler projenin hangi dosya:satırlarında kullanılıyor?
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --python ./proje/.venv/bin/python
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --changes pydantic-sonuc.json  # --notes çıktısıyla
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --coverage --output etki.json

# Codemod: kesin kullanımları düzelten diff (proje dosyaları değiştirilmez)
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --diff
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --usages etki.json --patch duzeltme.patch
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --no-llm   # sadece hazır şablonlar
```

`analyze` üç aşamada çalışır:

1. **LibCST**: import'lar, çağrılar, dekoratörler, kalıtım, metot ezme ve alıcı tipi çıkarımı
   (`self.dict()`, `User.parse_obj()`, `def f(u: User): u.json()`). Tipi bilinmeyen alıcılar
   (`x.dict()`) "olası" olarak işaretlenir. Proje kodu çalıştırılmaz, sadece ayrıştırılır.
2. **pyright**: olası kullanımların alıcı tipini sorar; pydantic/SQLAlchemy değilse eler, öyleyse
   kesinleştirir. Kütüphane tiplerini görebilmesi için projenin ortamı `--python` ile verilmeli
   (varsayılan: `proje/.venv`). `--no-pyright` ile atlanabilir.
3. **coverage.py** (isteğe bağlı): `--coverage` projenin testlerini çalıştırır ve her kullanımın
   testlerde çalışıp çalışmadığını işaretler. **Proje kodu çalışır**, sadece güvendiğiniz projelerde
   kullanın. CI'da üretilmiş bir `coverage json` dosyası varsa `--coverage-file` ile verilebilir.

`codemod` her değişiklik için bir LibCST dönüştürücüsü bulur ve kesin kullanımlara uygular:

1. **Önbellek**: aynı yükseltme için daha önce üretilmiş codemod (`~/.cache/code-update-bot/codemods/`).
   Bu `.py` dosyaları incelenip elle düzenlenebilir; düzenlenen sürüm korunur ve kullanılır.
2. **Hazır şablon**: aynı sınıfta ad değişikliği (`.dict()` → `.model_dump()`) ve aynı adın başka
   modüle taşınması (`from a import X` → `from b import X`). LLM çağrılmaz.
3. **LLM**: geri kalanlar için örnek kullanımlarla LLM'den codemod istenir. LLM "otomatik
   düzeltilemez" de diyebilir; bu cevap da saklanır. Kod çalıştırılmadan önce denetlenir (izinli
   import'lar, `eval`/`open`/`getattr`/dunder yasak), örnek dosyalarda denenir ve hata verirse
   hata mesajıyla bir kez daha istenir.

Codemod'lar ayrı ve kısıtlı bir süreçte çalışır (`python -I`, boş ortam değişkenleri, geçici
klasör, CPU/bellek sınırı, dosya yazma ve süreç açma yasak) ve sadece hedef kullanımların bulunduğu
deyimleri ve import bölümünü değiştirebilir; dışına taşan değişiklik reddedilir. Olası
kullanımlar ve davranış değişiklikleri düzeltilmez (risk raporuna kalır).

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

Sürüm notu analizi için `export ANTHROPIC_API_KEY=...` (Claude) ya da `--llm ollama` (yerel model) gerekir.
LLM cevapları önbelleğe yazılır; aynı metin ikinci kez ücretlendirilmez.

İndirilen paketler, hesaplanan farklar ve LLM cevapları `~/.cache/code-update-bot` altında tutulur
(`--cache-dir` veya `CODE_UPDATE_BOT_CACHE` ile değiştirilebilir). Klasör istenildiği zaman silinebilir.

## Geliştirme

```bash
uv run pytest
uv run ruff check
uv run python benchmarks/run.py       # benchmark projelerini indir, kur, testlerini çalıştır
uv run python benchmarks/measure.py   # etki analizinin doğruluğu (ayrıntılar: benchmarks/README.md)
```
