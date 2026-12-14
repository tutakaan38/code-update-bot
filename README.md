# Code Update Bot

Python ve Node.js projelerinde kütüphanelerin kırıcı güncellemelerini bulan, kodu AST seviyesinde düzelten, eksik testleri üreten ve risk raporuyla PR/MR açan bot.

## Kurulum

```bash
uv sync
```

Ayrıntılı rehber (gereksinimler, LLM, GitHub Action, GitLab CI bileşeni, token izinleri, sık
hatalar): [`docs/kurulum.md`](docs/kurulum.md). Sürüm notları: [`CHANGELOG.md`](CHANGELOG.md).

## Sonuçlar (v1.0.1)

8 benchmark projesinde (4 Python + 4 Node) ölçüldü; ayrıntı [`benchmarks/README.md`](benchmarks/README.md).

| Ölçüt | Hedef | Sonuç |
|---|---|---|
| Etkilenen kullanım noktalarını bulma (recall) | Python ≥ %90, Node ≥ %85 | Python **%95,8** ✅, Node **%77,3** ❌ (bkz. bilinen sınırlar) |
| Diferansiyel testle yakalanan davranış değişikliği | ≥ 3 | **3** ✅ (openapi-python-client; testler yakalamıyor) |
| Uçtan uca çalışan proje | ≥ 8 | **8/8** ✅ (`fix --pr` sonuna kadar) |
| CI'dan ilk seferde geçen PR/MR | ≥ %50 | ölçülüyor |

Gerçek fork'larda açılan PR/MR'lar (bot LLM'li çalıştı):

| Proje | Yükseltme | Doğrulama | Risk | PR / MR |
|---|---|---|---|---|
| agent-viewer | express 4.22.3 → 5.2.1 | ✅ 424/424 test, 21 test düzeldi | DÜŞÜK | [PR #1](https://github.com/tutakaan38/Agent-Viewer/pull/1) |
| job-radar | express 4.22.3 → 5.3.0 | ✅ 184/184 test, 16 test düzeldi | DÜŞÜK | [PR #1](https://github.com/tutakaan38/job-radar/pull/1) |
| opencommit | openai 3.3.0 → 4.56.0 | ✅ 45/45 kullanım, tsc 18 hata giderildi | ORTA (PR) / DÜŞÜK (MR, kilit dosyası güncellendi) | [PR #1](https://github.com/tutakaan38/opencommit/pull/1), [MR !1](https://gitlab.com/ktutak03/opencommit/-/merge_requests/1) |
| pydantic-yaml | pydantic 1.10.13 → 2.5.3 | ❌ 10 test düzeldi, 2 kırık | YÜKSEK (draft) | [PR #1](https://github.com/tutakaan38/pydantic-yaml/pull/1) |
| sqlalchemy-mixins | SQLAlchemy 1.4.52 → 2.0.25 | ❌ 8 test düzeldi, 14 kırık | YÜKSEK (draft) | [PR #1](https://github.com/tutakaan38/sqlalchemy-mixins/pull/1) |

openapi-python-client, flask-sqlalchemy ve llamaindex-ts'te `fix --pr` uçtan uca çalıştırıldı
(yerel uzak depo, LLM'siz); gerçek fork PR'ları eklenecek.

## Kullanım

### Tek komutla (uçtan uca)

```bash
uv run code-update-bot fix ./proje --package pydantic                  # en son sürüme
uv run code-update-bot fix ./proje --package pydantic --to 2.5.3 --python ./proje/.venv/bin/python
uv run code-update-bot fix ./proje --package pydantic --to 2.5.3 --apply   # dosyalara yaz
```

`fix` bütün adımları sırayla çalıştırır:

1. **Sürümler:** şu anki sürüm projenin ortamından (`--from` ile verilebilir), hedef sürüm
   PyPI'daki en son kararlı sürüm (`--to`).
2. **API farkı** (+ `--notes` ile sürüm notları) ve **etki analizi**; etkilenen satırların test
   kapsamı ölçülür (`--no-coverage` ile atlanır).
3. **Codemod**, **doğrulama döngüsü** (izole kopya, yeni sürümlü ayrı ortam, pytest + pyright,
   en fazla 3 deneme) ve **diferansiyel test**.
4. **Davranış testleri:** diferansiyel testin girdileri ve eski sürümün sonuçlarıyla bir pytest
   dosyası (`tests/test_code_update_bot_<paket>.py`). Yeni sürümde sonucu değişen girdiler
   `xfail` ile işaretlenir.
5. **Çıktı klasörü** (`./duzeltme-<proje>-<paket>-<sürüm>/`, `--output-dir` ile değişir):
   `rapor.md` (risk raporu), `duzeltme.patch` (`git apply` ile uygulanır; üretilen test dosyası
   dahil), `sonuc.json` (her şey), üretilen test dosyasının kopyası.

Proje dosyaları sadece `--apply` ile değişir. `--apply` için proje git deposu olmalı ve değişecek
dosyalarda kaydedilmemiş değişiklik olmamalı (geri almak `git checkout` kadar kolay kalsın);
düzeltme daha önce geçen bir testi bozuyorsa yazılmaz. `--force` bu denetimleri atlar.
Doğrulanamayan sonuçta çıkış kodu 1'dir. **Proje kodu çalışır** (testler, diferansiyel test):
sadece güvendiğiniz projelerde.

### Pull request (GitHub)

```bash
export GITHUB_TOKEN=...      # ince ayarlı token: Contents + Pull requests yazma izni (repoya koymayın)
uv run code-update-bot fix ./proje --package openai --to 4.56.0 --pr          # dal + PR
uv run code-update-bot fix ./proje --package openai --pr --draft always       # her zaman draft
uv run code-update-bot auto ./proje --pr --max 3     # bütün major güncellemeler (CI'daki komut)
```

`--pr` düzeltmeyi (bağımlılık satırı, kod ve üretilen testler) `code-update-bot/<paket>-<sürüm>`
dalına commit edip GitHub'da PR açar; açıklama risk raporudur. Commit HEAD'den açılan geçici bir
git worktree'de yapılır: **çalışma ağacınıza ve dalınıza dokunulmaz**. Dal bota aittir: bot yeniden
çalışınca dal üzerine yazılır ve açık PR güncellenir (aynı güncelleme için ikinci PR açılmaz).
Yüksek riskte ya da doğrulanamayan düzeltmede PR **draft** açılır (`--draft auto|always|never`;
draft desteklemeyen depolarda normal PR + başlıkta `[DRAFT]`). Etiketler: `dependencies`,
`code-update-bot`, `risk: <seviye>`. Kilit dosyası da aynı commit'te güncellenir ve **doğrulanan
sürüme sabitlenir** (`package-lock.json`, `pnpm-lock.yaml`, `uv.lock`; paket kodu çalışmaz,
`--no-lock` kapatır); yoksa CI'daki `npm ci` "package.json ile kilit dosyası uyumsuz" diye
kurulumu reddeder. yarn 1 ve poetry için PR açıklamasında elle yapılacak iş olarak kalır. Depo `origin` adresinden okunur (`--repo sahip/ad`,
`--base dal`, `--remote`); proje bir alt klasör olabilir (monorepo). Güvenlik denetimleri:
değişecek dosyalarda commit edilmemiş değişiklik ya da HEAD'de push edilmemiş commit varsa PR
açılmaz (`--force` atlar). Token komut satırına yazılmaz; git'e ortam değişkeniyle geçer.

**GitHub Action:** depodaki `action.yml` bileşik bir Action'dır. Örnek haftalık iş akışı:
[`examples/github/code-update-bot.yml`](examples/github/code-update-bot.yml) (her pazartesi
`auto --pr`; API anahtarı `secrets.ANTHROPIC_API_KEY`'den; izinler `contents: write`,
`pull-requests: write`; raporlar iş akışı çıktısı olarak saklanır). Ayarlarda "Allow GitHub
Actions to create and approve pull requests" açık olmalı. `github.token` ile açılan PR'larda
projenin CI'ı tetiklenmez (GitHub kuralı); bunun için bir GitHub App ya da ince ayarlı kişisel
token verin. Bot projenin testlerini çalıştırır: Action'ı fork'lardan gelen `pull_request`
olaylarında kullanmayın.

### Merge request (GitLab)

```bash
read -s GITLAB_TOKEN && export GITLAB_TOKEN   # proje erişim token'ı: Developer, api + write_repository
uv run code-update-bot fix ./proje --package openai --to 4.56.0 --mr          # dal + GitLab MR
uv run code-update-bot auto ./proje --mr --forge gitlab --max 3                # CI'daki komut
```

`--mr`, `--pr` ile aynı işi GitLab'da yapar (git kısmı, denetimler ve kilit dosyası ortak): dal
`code-update-bot/<paket>-<sürüm>`, açıklama risk raporu, etiketler aynı. Draft MR, başlıktaki
`Draft:` önekidir; GitLab'da her projede desteklenir ve bot yeniden çalıştığında açık MR'ın draft
durumu da güncellenir. Forge `origin` adresinden (`github.com` / içinde `gitlab` geçen sunucu) ya da
CI ortamından anlaşılır; kendi sunucunuzdaki GitLab için `--forge gitlab`. Proje yolu alt gruplu
olabilir (`--repo grup/alt-grup/proje`). Token git'e ortam değişkeniyle geçer ve push, adresinde
salt okunur `CI_JOB_TOKEN` gömülü olan `origin` yerine temiz https adresine yapılır. Özel portlu
sunucu (`https://gitlab.sirket.com:8443/...`) desteklenir. Alt yolda kurulu sunucuda
(`https://kod.sirket.com/gitlab/grup/proje`) CI dışında `--repo grup/proje` verin; GitLab CI'da
proje yolu `CI_PROJECT_PATH`'ten alınır. Açık PR/MR güncellenirken risk değiştiyse eski
`risk: …` etiketi kaldırılır.

**GitLab CI bileşeni:** [`templates/code-update-bot.yml`](templates/code-update-bot.yml)
(`spec: inputs` ile CI/CD bileşeni). Örnek: [`examples/gitlab/.gitlab-ci.yml`](examples/gitlab/.gitlab-ci.yml)
(`include: project` + girdiler). Bot gizli bir GitLab projesinde durur
(`ktutak03/code-update-botv2`) ve işin `CI_JOB_TOKEN`'ıyla kurulur: bot projesinde **Settings →
CI/CD → Job token permissions** listesine botu kullanan projeyi ekleyin (`bot-project`, `bot-ref`
girdileri; başka bir kaynak için `bot-source`). Gerekli CI/CD değişkenleri (Masked + Protected):
`CODE_UPDATE_BOT_TOKEN` (proje erişim token'ı; `CI_JOB_TOKEN` dal gönderemez ve MR açamaz) ve
isteğe bağlı `ANTHROPIC_API_KEY`. Haftalık çalıştırma **Build → Pipeline schedules** ile ayarlanır;
iş sadece zamanlanmış ya da elle başlatılan pipeline'larda çalışır (MR pipeline'larında değil).
Raporlar pipeline çıktısı (artifact) olarak 30 gün saklanır.

Botu GitLab'daki gizli kopyaya göndermek (bir kez `git remote add`, her sürümde push + etiket):

```bash
git remote add gitlab https://gitlab.com/ktutak03/code-update-botv2.git
git push gitlab main && git push origin main
git tag -a v1.0.1 -m "v1.0.1" && git push gitlab v1.0.1 && git push origin v1.0.1
```

Gönderilmiş bir etiket taşınmaz (başkaları çekmiş olabilir); her yayın yeni bir sürüm numarası
alır ve `templates/code-update-bot.yml`'deki `bot-ref` varsayılanı ile örneklerdeki `ref` aynı
sürüme güncellenir (`tests/test_ci_templates.py` denetler).

### Adım adım

```bash
uv run code-update-bot detect ./proje                 # Python ya da Node: proje dosyalarından anlaşılır
uv run code-update-bot detect ./proje --ecosystem node   # açıkça seçmek için
uv run code-update-bot diff pydantic 1.10.13 2.5.3            # okunabilir özet
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --json     # tamamı JSON olarak
uv run code-update-bot diff SQLAlchemy 1.4.52 2.0.25 --output fark.json
uv run code-update-bot diff openai 3.3.0 4.0.0 --ecosystem node      # Node: .d.ts karşılaştırması
uv run code-update-bot diff express 4.22.3 5.2.1 --ecosystem node --notes   # tipler + sürüm notları

# Sürüm notları ve geçiş rehberiyle birlikte (LLM)
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --notes-preview   # LLM'siz: hangi belgeler gidecek?
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --notes           # Claude ile (ANTHROPIC_API_KEY gerekir)
uv run code-update-bot diff pydantic 1.10.13 2.5.3 --notes --llm ollama --model llama3.1:8b  # yerel model

# Etki analizi: değişiklikler projenin hangi dosya:satırlarında kullanılıyor?
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --python ./proje/.venv/bin/python
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --changes pydantic-sonuc.json  # --notes çıktısıyla
uv run code-update-bot analyze ./proje pydantic 1.10.13 2.5.3 --coverage --output etki.json
uv run code-update-bot analyze ./node-proje openai 3.3.0 4.0.0     # Node: ekosistem package.json'dan
uv run code-update-bot codemod ./node-proje express 4.22.3 5.2.1 --verify --diff  # tsc + npm test
uv run code-update-bot fix ./node-proje --package express --to 5.2.1

# Codemod: kesin kullanımları düzelten diff (proje dosyaları değiştirilmez)
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --diff
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --usages etki.json --patch duzeltme.patch
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --no-llm   # sadece hazır şablonlar

# Doğrulama: düzeltmeyi izole kopyada, yeni sürümün kurulu olduğu ayrı ortamda pyright + pytest
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --verify --python ./proje/.venv/bin/python
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --verify --test-args "tests -x" --keep
```

`detect` Python'da `pyproject.toml` / `requirements.txt` / `setup.py` dosyalarını ve PyPI'ı,
Node'da `package.json` dosyasını ve npm registry'yi okur. Node'da kurulu sürüm sırayla
`node_modules`, `package-lock.json`, `pnpm-lock.yaml` ve `yarn.lock`'tan alınır (monorepo'da kilit
dosyası üst klasörlerde de aranır). npm aralıkları (`^4.18.2`, `~4.18.2`, `4.x`, `>=4 <6`,
`^4 || ^5`) npm'in kurallarıyla değerlendirilir. Git, dosya ve çalışma alanı bağımlılıkları
(`github:...`, `file:...`, `workspace:*`) atlanır.

Node'da `diff` paketin iki sürümünü önbellekteki ayrı klasörlere `npm install --ignore-scripts` ile
kurar (paketin betikleri çalışmaz) ve tip tanımlarını (`.d.ts`) TypeScript Compiler API ile okur
(`ecosystems/node/js/analyze.ts`). Paket kendi tiplerini taşımıyorsa (express gibi) aynı
major.minor'a denk gelen `@types/<paket>` kullanılır; o da yoksa sürüm notlarına (changelog + LLM)
düşülür. `diff` bir proje klasörü almadığı için Node paketlerinde `--ecosystem node` yazılmalı.
Node.js ve npm gerekir; analizci ilk çalıştırmada önbellekte bir kez derlenir.

Node'da `analyze` projenin bütün `.ts/.tsx/.js/.jsx/.mjs/.cjs` dosyalarını (node_modules, dist,
build hariç) projenin kendi `node_modules`'u ve `tsconfig.json`'u ile bir TypeScript programına
yükler ve her tanımlayıcıyı tip denetleyicisiyle bildirimine kadar çözer: `import`/`require`,
`new`, çağrılar, tip başvuruları, `extends`, metot ezme, değişkene atanmış nesnelerin üyeleri ve
parametre tipine göre nesne özellikleri. Silinen bir sınıfın üyelerine erişim ve o sınıftan
türeyen proje sınıfları da bulunur. Paket projede kurulu değilse import edilen adlarla eşleştirilir
(üye erişimleri "olası"). Tiplerde görünmeyen bilinen davranış değişiklikleri
(`ecosystems/node/known.py`, ör. express 5'in yol kalıbı sözdizimi) ayrıca aranır.
Node'da `codemod` her değişiklik için bir ts-morph dönüşümü kullanır: hazır şablonlar
(express 5 yol kalıbı `'*'` → `'/{*splat}'`, `res.sendfile` → `res.sendFile` gibi ad
değişiklikleri) ya da LLM'in yazdığı `function transform(file, ctx)`. LLM kodu statik olarak
denetlenir, ayrı bir süreçte Node'un izin modeliyle (`--permission`: dosya yazma ve alt süreç
yasak) ve bir vm bağlamında çalışır; hedef deyimlerin ve import'ların dışına taşan değişiklik
reddedilir. `--verify` projeyi (monorepo'da çalışma alanını) node_modules'uyla birlikte geçici
bir klasöre kopyalar, kütüphaneyi orada npm / pnpm / yarn ile yükseltir (`--ignore-scripts`;
projede `@types/<paket>` varsa o da) ve `tsc --noEmit` + `npm test` sonuçlarını eski sürüm,
düzeltmesiz yeni sürüm ve düzeltmeli yeni sürüm için test bazında karşılaştırır. Test betiği
doğrudan jest ya da vitest ise JSON raporlayıcı kullanılır; değilse çıktıdan dosya bazında
(PASS/FAIL, TAP) okunur. `--difftest` (fix'te varsayılan) kullanımları içeren, dışa açık (export) ve saf görünen
fonksiyonları ve sabit değerleri bulur; parametre tiplerinden fast-check ile girdiler üretir
ve projenin iki kopyasında (eski node_modules + orijinal kod, yeni node_modules + düzeltme)
aynı girdilerle çağırıp sonuçları karşılaştırır. Kaynak dosyalar esbuild ile paketlenir; npm
paketleri paketin dışında kalır ve her kopyanın kendi node_modules'undan yüklenir. Node'da da
doğrulama döngüsü var (aşağıda): tsc hataları (`src/a.ts:12: TS2339 ...`) ve jest/vitest yığın
izleri hatanın satırını verir. Bağımlılık güncellemesi projede `@types/<paket>` varsa onun
aralığını da npm registry'den seçilen sürümle yazar (express 5.2.1 → `@types/express ^5.0.6`);
tek satırlık package.json da desteklenir. Node'da test kapsamı ve davranış testi üretimi henüz yok.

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
2. **Hazır şablon**: aynı sınıfta ad değişikliği (`.dict()` → `.model_dump()`), aynı adın başka
   modüle taşınması (`from a import X` → `from b import X`) ve geçiş rehberinden bilinen kalıplar
   (pydantic `class Config:` → `model_config = ConfigDict(...)`). LLM çağrılmaz.
3. **LLM**: geri kalanlar için örnek kullanımlarla LLM'den codemod istenir (varsayılan model
   `claude-sonnet-5-5`; sürüm notu analizinde `claude-haiku-5-5`). API farkı yerine geçen şeyi
   bulamadıysa LLM onu geçiş rehberinden ve koddan kendisi bulur (`DictStrAny` →
   `Dict[str, Any]`, `Field(const=True)` → `Literal[...]`). Her düzeltme testlerle doğrulandığı
   için LLM'den denemesi istenir; "otomatik düzeltilemez" cevabı bir kez gerekçesiyle sorgulanır,
   ikinci kez gelirse kabul edilip saklanır (istem değişince eski redler yeniden sorulur). Kod çalıştırılmadan önce denetlenir (izinli
   import'lar, `eval`/`open`/`getattr`/dunder yasak), örnek dosyalarda denenir ve hata verirse
   hata mesajıyla bir kez daha istenir.

Codemod'lar ayrı ve kısıtlı bir süreçte çalışır (`python -I`, boş ortam değişkenleri, geçici
klasör, CPU/bellek sınırı, dosya yazma ve süreç açma yasak) ve sadece hedef kullanımların bulunduğu
deyimleri ve import bölümünü değiştirebilir; dışına taşan değişiklik reddedilir. Olası
kullanımlar ve davranış değişiklikleri düzeltilmez (risk raporuna kalır).

Bağımlılık dosyasındaki aralık da yeni sürüme taşınır ve aynı diff'e eklenir
(`pydantic>=1.8,<2` → `pydantic>=2.5.3,<3`, Poetry'de `^1.6.1` → `^2.5.3`; yazım biçimi korunur).
Kilit dosyaları (`poetry.lock`, `uv.lock`) değiştirilmez, yeniden üretilmeleri gerektiği yazılır.
İstenmezse `--no-dependency-update`.

`--verify` düzeltmeyi doğrular. Proje dosyalarına ve projenin kendi ortamına dokunulmaz:

1. Proje geçici bir klasöre kopyalanır (git'in bildiği dosyalar; `.venv`, test artıkları hariç).
2. Testler projenin bugünkü ortamıyla çalışır: burada zaten kırık olanlar değerlendirme dışıdır.
3. Ayrı bir ortam kurulur: aynı paketler, kütüphanenin yeni sürümü
   (`~/.cache/code-update-bot/venvs/`, ikinci seferde hazır gelir).
4. Testler ve pyright yeni sürümle, önce düzeltmesiz sonra düzeltmeyle çalışır.
5. Test bazında karşılaştırma: düzelen, hâlâ kırık olan ve **düzeltmenin bozduğu** testler;
   pyright'ta düzeltmenin getirdiği yeni hatalar.

**Doğrulama döngüsü:** Doğrulama başarısız olursa hatalar LLM'e geri verilir ve düzeltme yeniden
doğrulanır (varsayılan en fazla 3 doğrulama, `--max-attempts N`):

- Kırık testlerin traceback'inden (Node'da yığın izinden) ya da tip denetleyicisinin hatasından
  (pyright / tsc) hatanın projedeki satırı bulunur ve orijinal satıra eşlenir.
- Satırı bir LLM codemod'u değiştirdiyse: aynı codemod hata mesajıyla yeniden istenir.
- Satırı bir hazır şablon değiştirdiyse ve testleri o bozduysa: şablon düzeltmeden çıkarılır.
- Satır hiçbir kullanıma ait değilse (etki analizinin kaçırdığı, ör. `Field(const=True)`): hatadan
  yeni bir codemod istenir; LLM bir arama kalıbı da verir ve projedeki aynı satırlar da düzeltilir.
- En iyi denemenin düzeltmesi kullanılır; düzeltme değişmiyorsa döngü durur. Hatadan doğan
  codemod'lar da önbelleğe yazılır: aynı hata başka bir projede LLM'e sorulmadan düzelir.

Doğrulanamazsa çıkış kodu 1'dir (CI'da kullanılabilir).

**Diferansiyel test (`--difftest`):** Testlerin yakalamadığı sessiz davranış değişikliklerini
arar. Değişen API'leri kullanan saf fonksiyonlar ve sınıflar (ör. pydantic modelleri) aynı
girdilerle eski sürüm + orijinal kod ve yeni sürüm + düzeltilmiş kod altında çağrılır; sonuçlar
karşılaştırılır (sonuç değişti / artık hata veriyor / artık hata vermiyor / hata türü değişti).

- Adaylar: kullanımı içeren modül fonksiyonları, staticmethod/classmethod'lar ve sınıflar
  (`Sinif(**veri)`); dosya, ağ, zaman, rastgelelik veya veritabanı kullananlar elenir.
- Girdiler botun ortamında Hypothesis ile, sabit tohumla üretilir ve düz veridir (JSON): iki
  ortamda birebir aynı girdi. Stratejileri LLM yazar (sadece `st.*` ifadeleri, AST ile denetlenir;
  önbelleğe alınır); LLM yoksa tip açıklamalarından türetilir.
- Eski sürümde iki kez çağrılıp sonucu değişen fonksiyonlar (deterministik olmayan) karşılaştırma
  dışı kalır; tek çağrı 2 sn ile sınırlı.

```bash
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --verify --difftest
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --no-llm --difftest --difftest-examples 50
``` Testler proje kodunu ve yeni kütüphaneyi
**çalıştırır**; sadece güvendiğiniz projelerde kullanın. API anahtarı, token gibi gizli ortam
değişkenleri test sürecine geçirilmez.

**Risk raporu (`--report DOSYA`):** Bütün sonuçlar tek bir Markdown raporda toplanır:

- **Özet:** genel risk (🔴 yüksek / 🟡 orta / 🟢 düşük) ve gerekçeleri, sayılar
- **Yapılması gerekenler:** öncelik sırasıyla, `dosya:satır` ile (önce düzeltmenin bozdukları,
  sonra kırık testler sebeplerine göre, davranış farkları, elle düzeltilecek kullanımlar...)
- **Değişiklik bazında:** her kütüphane değişikliği için kullanım sayısı, durum, risk
- **Testler**, **doğrulama döngüsü**, **davranış farkları**, **test kapsamı** (`analyze
  --coverage` ile), **codemod'lar**, **bağımlılık dosyası**

Risk kuralları açıklanabilir: düzeltilemeyen ve yeni sürümde kırılan kullanımlar, kırık kalan
testler, düzeltmenin bozduğu testler ve davranış farkları yüksek; olası kullanımlar, testi olmayan
düzeltmeler, kullanımdan kalkan ama hâlâ çalışan API'ler, etki analizinin kaçırdığı ve doğrulama
döngüsünde eklenen düzeltmeler, hata yüzünden yapılamayan davranış karşılaştırması ve doğrulanmamış
düzeltme orta.

`--pr` / `--mr` ile token (`GITHUB_TOKEN` / `GITLAB_TOKEN`) işin başında denetlenir: yoksa
düzeltme ve testler hiç başlamadan hata verilir.

```bash
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --verify --difftest --report rapor.md
uv run code-update-bot codemod ./proje pydantic 1.10.13 2.5.3 --verify --json > sonuc.json
uv run code-update-bot report sonuc.json --output rapor.md      # kaydedilmiş sonuçtan
```

## Klasör yapısı

```
src/code_update_bot/
├── models.py        ← ortak veri modeli (Change, Usage, Fix, RiskReport)
├── interfaces.py    ← dilden bağımsız arayüzler
├── cli.py           ← komut satırı
├── core/            ← iki dilin ortak kısımları: changelog, risk raporu, pr.py (GitHub PR)
└── ecosystems/
    ├── python/      ← griffe, LibCST, pyright, pytest
    └── node/        ← npm registry, kilit dosyaları + js/ (TypeScript Compiler API analizcisi)
tests/
benchmarks/          ← botun test edileceği gerçek projeler
action.yml           ← GitHub Action (auto --pr)
templates/           ← GitLab CI bileşeni (auto --mr)
examples/            ← örnek haftalık iş akışları (github/, gitlab/)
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
