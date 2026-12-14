# Benchmark projeleri

Botun test edileceği gerçek açık kaynak projeler. Projelerin kodu repoya kopyalanmaz; her birinin adresi, sabit commit'i ve kurulum tarifi [`projects.toml`](projects.toml) dosyasında durur. [`run.py`](run.py) betiği hepsini indirip kendi sanal ortamlarında test eder.

## Seçim kriterleri

Bir projenin benchmark'a girmesi için dört şartı sağlaması gerekiyor:

1. **Eski kütüphane sürümüyle bütün testleri geçmeli.** Botun başlangıç noktası yeşil olmalı.
2. **Yeni kütüphane sürümüyle testleri kırılmalı.** Kırılmıyorsa botun düzeltecek bir şeyi yoktur.
3. **Testler dış servis gerektirmemeli.** Veritabanı sunucusu, Docker veya internet gerekmeden çalışmalı (SQLAlchemy projeleri SQLite kullanıyor).
4. **Projenin kendi geliştiricileri sonradan yeni sürüme geçmiş olmalı.** Onların yaptığı değişiklik, botun düzeltmesini karşılaştırmak için "doğru cevap" olur (`upstream_after`).

## Projeler

| Ekosistem | Kütüphane | Yükseltme | Proje | Sürüm | Eski sürümle | Yeni sürümle | Doğru cevap |
|---|---|---|---|---|---|---|---|
| Python | pydantic | 1.10 → 2.5 | [pydantic-yaml](https://github.com/NowanIlfideme/pydantic-yaml) | v0.11.2 | ✅ 12 geçti, 2 atlandı, 1 xfail | ❌ 8 hata | v1.0.0 |
| Python | pydantic | 1.10 → 2.5 | [openapi-python-client](https://github.com/openapi-generators/openapi-python-client) | v0.15.0 | ✅ 445 geçti, 4 atlandı | ❌ testler başlayamıyor (`const` kaldırıldı) | v0.15.1 |
| Python | SQLAlchemy | 1.4 → 2.0 | [flask-sqlalchemy](https://github.com/pallets-eco/flask-sqlalchemy) | 2.5.1 | ✅ 73 geçti | ❌ 29 başarısız, 39 hata | 3.1.0 |
| Python | SQLAlchemy | 1.4 → 2.0 | [sqlalchemy-mixins](https://github.com/absent1706/sqlalchemy-mixins) | v1.5.3 | ✅ 76 geçti | ❌ 22 başarısız | v2.0.0 |
| Node | express | 4.22 → 5.2 | [Agent-Viewer](https://github.com/jmmana/Agent-Viewer) | `ea61fcc` | ✅ 424 geçti (node:test 55 + vitest 369) | ❌ 6 başarısız | `60eeb32` |
| Node | express | 4.22 → 5.3 | [job-radar](https://github.com/wellingtonfjr/job-radar) (`backend/`) | `da70da2` | ✅ 184 geçti | ❌ 2 test dosyası çalışamıyor | `d6dfd21` |
| Node | openai | 3.3 → 4.56 | [opencommit](https://github.com/di-sukharev/opencommit) | `1b29f3a` | ✅ 7 geçti, 14 tip hatası | ❌ 29 tip hatası (testler geçiyor) | `2dded4c` (v3.1.0) |
| Node | openai | 3.3 → 4.0 | [LlamaIndexTS](https://github.com/run-llama/LlamaIndexTS) (`packages/core`) | `b0bb410` | ✅ 29 geçti | ❌ 3 test dosyası derlenemiyor | `ac69adb` |

Python sonuçları 17 Kasım 2026'da Python 3.11 ile, Node sonuçları 30 Kasım 2026'da Node.js 22
ile ölçüldü.

### Projelere özel notlar

- **openapi-python-client:** Eski bir sürüm yazımı kullandığı için yeni kurulum araçlarıyla kurulamıyor; dönemin `poetry-core` sürümüyle kuruluyor (`install_mode = "pip-legacy"`). Bağımlılıklar projenin kendi `poetry.lock` dosyasından alındı. Üretilen kodun biçimini karşılaştıran 2 test, proje içindeki bir uyuşmazlık yüzünden bu sürümde zaten başarısız; pydantic'le ilgisi olmadığı için hariç tutuldu. v0.15.0 → v0.15.1 arasındaki fark neredeyse sadece pydantic 2 geçişi, bu yüzden en temiz "doğru cevap" bu projede.
- **flask-sqlalchemy:** Flask 2.2'nin uyarıları, uyarı sayan bir testi bozduğu için Flask 2.1.3'e sabitlendi. 3.0.5 sürümü de denendi ama SQLAlchemy 2.0 ile kırılmadığı için elendi.
- **sqlalchemy-mixins:** Bir test dosyası `nose` paketini import ediyor (kullanmıyor), bu yüzden kuruluyor. Testler sırasında 23 adet SQLAlchemy 2.0 kaldırma uyarısı tetikleniyor.

**Node projeleri (Hafta 3):**

- **Nasıl bulundu?** Web aramasıyla express 4 → 5 ve openai v3 → v4 geçişini kendi deposunda yapmış projeler arandı; her aday indirilip geçiş commit'inin bir öncesinde testleri çalıştırıldı, sonra kütüphane yükseltilip testlerin kırıldığı doğrulandı. Elenenler: testi olmayanlar (anything-llm, StudyMatePlus, sonolus-express), geçişi başka büyük değişikliklerle karışık olanlar (ChainForge: openai 3 → 7 ve sağlayıcıların yeniden yazımı), testleri veritabanı isteyenler (mctl-pairdesk'in testlerinin çoğu).
- **Etiket yok, commit var:** Bu projelerde geçişten hemen önceki sürüm bir etiket değil; `ref` commit SHA'sı. `run.py` sadece o commit'i indirir.
- **Kurulum betikleri çalışmaz:** Bütün kurulumlar `--ignore-scripts` ile (paketlerin `postinstall` betikleri çalışmaz). LlamaIndexTS'in yerel derlenen `tiktoken-node` paketi bu yüzden derlenmiyor; testler onsuz geçiyor.
- **Agent-Viewer:** Geçiş davranış değişiklikleri içeriyor: `app.options('*')` yol kalıbı (path-to-regexp 8), gövdesiz isteklerde `req.body`'nin `undefined` olması, varsayılan sorgu ayrıştırıcısı, async hataların hata işleyiciye gelmesi, `app.listen` hataları. Tip denetimi iki sürümde de temiz: kırılmayı **testler** yakalıyor.
- **job-radar:** Upstream geçişi tek satır (`app.get("*")` → `app.get("/{*splat}")`). Express 5 ile iki test dosyası açılışta çöküyor; içlerindeki 15 test hiç çalışmıyor.
- **opencommit:** Birim testleri openai kodunu çalıştırmıyor; yükseltmeyi **tip denetimi** yakalıyor (14 → 29 hata). Projenin `tsconfig.json`'ı kaynak kodu kapsamadığı için denetim [`tsconfig/opencommit.json`](tsconfig/opencommit.json) ile yapılıyor. `package-lock.json` `package.json` ile uyumsuz (`npm ci` reddediyor), bu yüzden `npm install` kullanılıyor. Upstream geçişi büyük bir yeniden düzenlemeyle (v3.1.0) birlikte yapıldığı için doğru cevap openai v3 API kalıplarından çıkarıldı.
- **LlamaIndexTS:** pnpm çalışma alanı (monorepo); kurulum depo kökünde, testler `packages/core`'da. Temmuz 2023'teki ilk dönem: çekirdek paket `OpenAIApi`'yi alt sınıflayıp axios yerine fetch adaptörüyle kullanıyor. Hedef sürüm 4.0.0 (upstream geçişi 4.0.0-beta.6 ile yapıldı; API aynı).

## Çalıştırma

Repo kök dizininde:

```bash
# Eski sürümle: bütün testler geçmeli
uv run python benchmarks/run.py

# Yeni sürümle: testler kırılmalı
uv run python benchmarks/run.py --upgrade

# Tek proje
uv run python benchmarks/run.py --only pydantic-yaml

# Sanal ortamları sıfırdan kur
uv run python benchmarks/run.py --fresh

# Sadece Node projeleri (node ve npm gerekli)
uv run python benchmarks/run.py --ecosystem node
uv run python benchmarks/run.py --ecosystem node --upgrade

# Node projelerinin doğru cevap listelerini yeniden üret
uv run python benchmarks/node_ground_truth.py
```

İlk çalıştırma projeleri indirip kurduğu için birkaç dakika sürebilir; sonrakiler hızlıdır. İndirilen projeler `benchmarks/repos/`, sanal ortamlar `benchmarks/.venvs/` altına gider ve repoya girmez. Node projelerinin `node_modules` klasörleri kendi klasörlerinde (`benchmarks/repos/<proje>/...`). Node projelerinde yükseltme `--no-save` ile yapılıyor (package.json değişmiyor); her kurulumdan önce depodaki izlenen dosyalar commit'teki hâline döndürülüyor.

> Not: Betik, indirilen projelerin testlerini senin bilgisayarında çalıştırır. Hepsi tanınmış açık kaynak projeler ve sabit commit'lerden indiriliyor, ama yine de kendi kodun dışında kod çalıştırdığını bil.

## Etki analizinin ölçümü (`measure.py`)

Plan hedefi: **projedeki gerçek kullanım noktalarının en az %90'ı bulunsun.**

```bash
uv run python benchmarks/measure.py                      # hepsi
uv run python benchmarks/measure.py --only flask-sqlalchemy --show-all
uv run python benchmarks/measure.py --changes-dir notlar/  # --notes (LLM) çıktılarıyla
```

`--changes-dir` ile her proje için `diff ... --notes --output notlar/<proje>.json` ile üretilmiş
değişiklik listeleri verilebilir; böylece sürüm notlarının (LLM) katkısı ayrıca ölçülür.

### Doğru cevap listeleri (`ground_truth/<proje>.json`)

Her madde "bu satır yükseltmeden etkileniyor: yeni sürümde kırılıyor ya da kullanımdan kalkmış
bir API kullanıyor" demek. Listeler botun mantığından **bağımsız** kaynaklarla hazırlandı
(her dosyanın `method` alanında ayrıntısı var):

| Kaynak | Ne verir | Projeler |
|---|---|---|
| Çalışma anı (yeni sürüm) | Testler yeni kütüphaneyle çalıştırıldı; her hatanın projedeki en içteki satırı. İlk kırılma geçici bir kopyada düzeltilip tekrar çalıştırıldı. | hepsi (pydantic projelerinde import anında ilk kırılma) |
| Çalışma anı (`SQLALCHEMY_WARN_20=1`) | SQLAlchemy 1.4'ün 2.0 uyarıları | SQLAlchemy projeleri |
| Upstream | Geliştiricilerin geçiş sırasında değiştirdiği satırlar | openapi-python-client |
| Elle | Resmi geçiş rehberlerindeki kalıplar için grep + botun her bulduğu satırın incelenmesi | Python projeleri |
| Upstream (blok) | Geçiş commit'inde değişen her blok bir madde (`line`–`end_line`), [`node_ground_truth.py`](node_ground_truth.py) | agent-viewer, job-radar, llamaindex-ts |
| Geçiş rehberi kalıpları | openai-node v3 → v4 rehberindeki kaldırılan sınıf/tip/metot adları | opencommit |

Node listeleri Hafta 3 Çarşamba günü botun bulduklarıyla karşılaştırıldı. Botun bulup kalıp
listesinin kaçırdığı 4 opencommit satırı (takma adla içe aktarılmış `Configuration`, silinen
sınıfın üyesi, test dosyası) elle doğrulanıp `node_ground_truth.py` içindeki `EXTRA_ITEMS` ile
doğru cevaba eklendi (`source: "inceleme"`).

### Node etki analizi (Hafta 3 Çarşamba)

`uv run python benchmarks/measure.py` (önce `run.py` ile eski sürümler kurulmuş olmalı):

| Proje | recall | precision | madde | Not |
|---|---|---|---|---|
| opencommit | %100 | %100 | 44/44 | Takma adlar (`Configuration as OpenAiApiConfiguration`) ve test dosyaları dahil |
| llamaindex-ts | %50 | %100 | 12/24 | Kaçırılanların 8'i `handleOpenAIStream.ts`: `response: any` üzerinden akış okuması (tip yok); 2'si yanıt biçimi (`response.data.choices`); 1'i `export * from "openai"`; 1'i bulunan `new Configuration({` deyiminin kapanış satırı (ayrı madde) |
| job-radar | %100 | %100 | 1/1 | express 5 yol kalıbı kuralı (`known.py`): `app.get("*")` |
| agent-viewer | %17 | %100 | 1/6 | Bulunan: `app.options('*')`. Kaçırılanlar `req.body`, hata işleyici, `app.listen` geri çağırması: tiplerde görünmeyen davranış değişiklikleri (`--notes` ile sürüm notlarından) |

Node projelerinde bulunan her satır doğru cevapta (precision %100); hiç "olası" kayıt yok,
çünkü tipler projenin kendi `node_modules`'undan çözülüyor.

### Node API farkı (Hafta 3 Salı)

`code-update-bot diff <paket> <eski> <yeni> --ecosystem node` sonuçları (1 Aralık 2026):

| Geçiş | Tip kaynağı | Sonuç | Doğru cevapla ilişkisi |
|---|---|---|---|
| express 4.22.3 → 5.2.1 / 5.3.0 | `@types/express` 4.17.25 → 5.0.6 | 7 değişiklik: 3 silinen (`req.param`, `res.sendfile`, `express.query`), 4 imza (`app.param(fn)` biçimi, `res.redirect(url, status)`, `app.router`) | Benchmark projelerindeki kırılmalar (`'*'` yol kalıbı, `req.body`) **davranış** değişikliği; tiplerde görünmez. Bunlar için `--notes` (History.md + LLM) gerekir. |
| openai 3.3.0 → 4.56.0 | paketin kendi tipleri | 70 değişiklik: 67 silinen, 3 taşınan | opencommit kalıp listesindeki 14 sınıf/tip adının 14'ü de bulunuyor (`OpenAIApi`, `Configuration`, `CreateChatCompletionRequest`, ...). |
| openai 3.3.0 → 4.0.0 | paketin kendi tipleri | 70 değişiklik: 65 silinen, 5 taşınan | llamaindex-ts'in kullandığı `OpenAIApi`, `Configuration`, `CreateChatCompletionRequest` silinenler arasında. |

### Node codemod ve doğrulama (Hafta 3 Perşembe)

`code-update-bot codemod <proje> <paket> <eski> <yeni> --verify` (LLM'siz, sadece hazır şablonlar):

| Proje | Codemod | Doğrulama (eski → yeni → yeni + düzeltme) | Sonuç |
|---|---|---|---|
| job-radar | `app.get("*")` → `app.get("/{*splat}")` (şablon; upstream'in yaptığının aynısı) | 184 geçti → 16 kırık → 184 geçti | DOĞRULANDI, 16 test düzeldi |
| agent-viewer | `app.options('*')` → `app.options('/{*splat}')` (şablon) | 424 geçti → 6 test dosyası çöktü → 424 geçti | DOĞRULANDI, 22 test düzeldi |
| opencommit | openai değişiklikleri LLM ister | Testler (7) openai kodunu çalıştırmıyor; kırılmayı tsc yakalıyor. Proje tsconfig'i `src/`'yi kapsamadığı için bot düzeltilen dosyaları da içeren ek bir ayar dosyası yazıyor | LLM ile denenecek |
| llamaindex-ts | openai değişiklikleri LLM ister | 29 geçti → 3 test dosyası derlenemiyor (pnpm çalışma alanı kopyalanıp yükseltiliyor) | LLM ile denenecek |

Sahte bir LLM codemod'u ile opencommit'te denendi: `ChatCompletionRequestMessage` tipini
`OpenAI.Chat.ChatCompletionMessageParam` yapan dönüşüm 12 dosyada 28 kullanıma uygulandı; doğrulama kalan
tsc hatalarını (`Configuration`, `OpenAIApi`, ...) "hâlâ kırık", dönüşümün getirdiği 2 tip
hatasını "yeni tip hatası" olarak doğru ayırdı.

### Node diferansiyel test (Hafta 3 Cuma)

`codemod ... --difftest` aday seçimi (dışa açık, saf, üst düzey fonksiyon ya da sabit değer):

| Proje | Aday | Neden az |
|---|---|---|
| opencommit | `src/prompts.INIT_DIFF_PROMPT` (değer) | Modül yüklenirken ayar doğrulaması `process.exit(1)` çağırıyor (API anahtarı yok): "eski sürümde yüklenemedi". Diğer kullanımlar `export` edilmemiş ya da `await` içeriyor |
| llamaindex-ts | yok | Bütün kullanımlar sınıf metotlarında (`OpenAIEmbedding`, `OpenAI`, `OpenAIWrapper`) |
| job-radar | yok | `createApp` `node:fs` kullanıyor |
| agent-viewer | yok | Kullanım modül düzeyinde (`app.options(...)`) |

Bu projelerde davranış farkı, testler ve `tsc` ile yakalanıyor. Diferansiyel testin farkı
bulduğu durum `tests/test_node_difftest.py`'de: kütüphanenin yeni sürümü `label()`'ın
sonucunu sessizce değiştiriyor (testler yok); fonksiyon fast-check girdileriyle iki sürümde
çağrılıp her girdide "sonuç değişti" bulunuyor.

`reviewed` listesi, doğru cevapta olmayan bot satırlarının elle verilmiş etiketleri:
**U** = doğru API ama bu satır etkilenmiyor (ör. imza "sadece isimle" oldu, çağrı zaten isimle),
**N** = yanlış eşleşme (ör. `app.config.get()` bir sözlük çağrısı).

### Sonuç (23 Kasım 2026)

| Proje | Recall | Recall (API) | Precision | Precision (kesin) | Madde |
|---|---|---|---|---|---|
| pydantic-yaml | 97,8% | 97,8% | 100,0% | 100,0% | 45/46 |
| openapi-python-client | 96,9% | 99,6% | 99,6% | 100,0% | 249/257 |
| flask-sqlalchemy | 92,3% | 92,3% | 17,1% | 63,6% | 12/13 |
| sqlalchemy-mixins | 90,3% | 96,6% | 57,0% | 89,8% | 56/62 |
| **Toplam** | **95,8%** | **98,6%** | 79,2% | **97,6%** | 362/378 |

- **Recall (API)**: davranış maddeleri hariç (koda bakarak bulunabilecek olanlar).
- **Precision (kesin)**: botun "kesin" dediği satırlar. Hafta 2'de otomatik düzeltme sadece bunlara uygulanacak.
- SQLAlchemy projelerinde **olası** kayıtların precision'ı düşük: `app.config.get()`, `d.clear()`,
  `client.get()` gibi çağrılar SQLAlchemy metodlarıyla aynı isimde ve tip bilgisi yok.

Kaçırılan 16 madde (sadece API diff ile; çoğu sürüm notlarında yazıyor, `--notes` ile ölçülmeli):

| Tür | Sayı | Örnek |
|---|---|---|
| Davranış değişikliği | 11 | `Optional[str]` alanı v2'de zorunlu; `joinedload('metin')` 2.0'da hata; hata mesajı biçimi; model artık dict'e eşit değil |
| `**kwargs` arkasındaki parametre | 3 | `sessionmaker(autocommit=True)`, `contains_eager(alias=...)`, `Field(min_items=...)` |
| Protokol / dinamik kullanım | 2 | `__get_validators__` kancası; `obj.relation` (setattr ile eklenmiş) |

## Codemod denemesi: openapi-python-client (23 Kasım 2026)

Şablonların ürettiği diff, projenin kendi pydantic 2 geçişiyle (`v0.15.0` → `v0.15.1`) karşılaştırıldı:

```bash
uv run code-update-bot analyze benchmarks/repos/openapi-python-client pydantic 1.10.11 2.5.3 \
    --python <ortam>/bin/python --output /tmp/etki.json
uv run code-update-bot codemod benchmarks/repos/openapi-python-client pydantic 1.10.11 2.5.3 \
    --usages /tmp/etki.json --no-llm --patch /tmp/oapc.patch
```

| Ölçü | Sonuç |
|---|---|
| `.construct()` → `.model_construct()` | 214/214 (upstream da 214) |
| `parse_obj`, `schema`, `update_forward_refs` | 4/4, 1/1, 3/3 |
| Eklenen satırların upstream ile aynı olanı | 196/196 (biçim farkı yok sayılınca; upstream `black` ile satır bölmüş) |
| `git apply --check` | temiz |
| LLM'e kalan | `Config` sınıfları (26), `pydantic.Extra` import'u (26), `.dict()` imza değişikliği (1) |

## Doğrulama denemesi: 4 proje (24 Kasım 2026)

Sadece hazır şablonlarla (`--no-llm`) üretilen düzeltme, her projede `--verify` ile denendi:

```bash
uv run code-update-bot codemod benchmarks/repos/<proje> <kütüphane> <eski> <yeni> \
    --usages /tmp/etki.json --no-llm --verify --python benchmarks/.venvs/<proje>/bin/python
```

| Proje | Eski sürüm | Yeni sürüm | Yeni + düzeltme | Düzeltmenin bozduğu | Kırık kalmasının ana sebebi |
|---|---|---|---|---|---|
| pydantic-yaml | 12 geçti | 8 hata | 8 hata | 0 | `pydantic.main.ROOT_KEY` kaldırıldı |
| openapi-python-client | 445 geçti | başlayamadı | başlayamadı | 0 | `Field(const=True)`: `const` parametresi kaldırıldı |
| flask-sqlalchemy | 73 geçti | 29 başarısız, 39 hata | 29 başarısız, 39 hata | 0 | `sqlalchemy.__all__` kaldırıldı |
| sqlalchemy-mixins | 76 geçti | 22 başarısız | 22 başarısız | 0 | Yükleme seçeneklerinde metin adlar artık kabul edilmiyor |

- Eski sürüm sonuçları `projects.toml`'daki `expected` ile aynı: kopya ve ortam doğru kuruluyor.
- Şablonlar hiçbir testi bozmadı; pyright'ta yeni hata yok. sqlalchemy-mixins'te uyarı sayısı
  39'dan 30'a indi (kullanımdan kalkan API'ler gerçekten değişti).
- Hiçbir projede testler henüz geçmiyor: kalan kırılmaların hiçbiri şablon kapsamında değil
  (kaldırılan API'ler ve parametre düzeyindeki değişiklikler). Bunlar LLM'e (Çarşamba: doğrulama
  döngüsü) ve argüman düzeyinde analize kalıyor. Doğrulamanın ürettiği hata özeti bu döngünün girdisi.
- Bağımlılık satırları: `>=1.8,<2` → `>=2.5.3,<3`, `^1.6.1` → `^2.5.3` (upstream `^2.1.1` yazmış:
  bot doğruladığı sürümü alt sınır yapıyor), `>=0.8.0` → `>=2.0.25`, `>= 1.0` → `>= 2.0.25`
  (iki dosyada).
- Süre: proje başına 17–42 sn (ortam önbellekteyken).

## Doğrulama döngüsü denemesi: openapi-python-client (28 Kasım 2026)

LLM cevapları bu denemede **elle yazıldı** (ortamda API anahtarı yoktu): döngünün LLM'e
gönderdiği her istem kaydedildi ve bir LLM'in vereceği makul cevap yazıldı. Döngünün mekanizması
(hatadan satır bulma, LLM'e geri bildirim, arama kalıbıyla genişletme, yeniden doğrulama) gerçekten
çalıştı; gerçek Claude ile deneme ayrıca yapılmalı.

| Deneme | Sonuç | Döngünün yaptığı |
|---|---|---|
| 1 | Testler başlayamadı: `const is removed, use Literal instead` (header.py:21) | Etki analizinde olmayan bu satır için yeni codemod istendi; arama kalıbı (`Field\(.*\bconst\s*=`) aynı hatayı 22. satırda da buldu |
| 2 | Testler başlayamadı: `Field 'name' ... overridden by a non-annotated attribute` (header.py:7) | Yeni codemod: tip açıklaması ekleme; kalıp 3 satır buldu |
| 3 | 306 test geçti, 139 kırık, **0 bozulan** | (3 deneme sınırı) |

- header.py'deki iki satırın sonucu upstream'in (v0.15.1) yazdığıyla birebir aynı:
  `name: str = Field(default="")`, `param_in: ParameterLocation = Field(default=..., alias="in")`.
- 5 LLM çağrısı: 3'ü ilk üretimde (Extra, Config, dict: bu denemede cevap yazılmadı), 2'si döngüde.
- Süre: 77 sn (ortam önbellekteyken; eski ve yeni sürüm testleri bir kez çalıştı).
- Kalan 139 test büyük ölçüde `class Config` → `model_config` dönüşümüne bağlı (ilk üretimdeki
  Config birimi: gerçek LLM ile ele alınacak).

## Diferansiyel test denemesi (28 Kasım 2026)

`--difftest` dört projede denendi. openapi-python-client'ta düzeltme olarak doğrulama döngüsünün
ürettiği yama kullanıldı (const ve tip açıklaması); diğerlerinde sadece şablonlar (`--no-llm`).

| Proje | Aday | Sonuç |
|---|---|---|
| openapi-python-client | 20 şema modeli | **3 sınıfta davranış farkı**, 17 aynı (LLM'siz: 3 sınıf denenemedi; elle yazılmış LLM stratejileriyle hepsi denendi) |
| pydantic-yaml | 3 | `semver` isteğe bağlı paketi proje ortamında kurulu değil (2), 1 sınıf düz veriyle üretilemiyor |
| flask-sqlalchemy | 1 | aynı, ama bütün girdiler aynı sonucu verdi: değişen koda ulaşılmamış olabilir |
| sqlalchemy-mixins | 1 | aynı |

openapi-python-client'ta bulunan farklar (testler bunları yakalamıyor):

- `Reference(ref="")`: pydantic 1'de çalışıyor, 2'de `ValidationError: $ref Field required`.
  Sebep: `Config.allow_population_by_field_name` pydantic 2'de `populate_by_name` oldu; eski ad
  artık etkisiz. Alan adıyla model oluşturma sessizce bozuldu.
- `Components()` ve `OpenAPI(...)`: pydantic 2'de `... is not fully defined; you should define
  PathItem, then call model_rebuild()`. İleriye dönük referanslar elle tamamlanmalı.

SQLAlchemy projelerinde aday az: etkilenen kodun neredeyse tamamı veritabanı oturumu veya örnek
gerektiriyor (bilinçli olarak elenir). Süre: proje başına birkaç saniye (ortam önbellekteyken).

## Risk raporu denemesi (28 Kasım 2026)

| Proje | Komut | Genel risk | Öne çıkanlar |
|---|---|---|---|
| sqlalchemy-mixins | `analyze --coverage` + `codemod --no-llm --verify --difftest --report` | 🔴 Yüksek | 22 kırık testin 21'i tek sebepten (`eagerload.py:63/65`, metin adlı yükleme seçenekleri); 4 kullanım LLM gerektiriyor; 56 olası kullanım; etkilenen 105 satırın 30'u hiçbir testte çalışmıyor (çoğu `examples/`) |
| openapi-python-client | `codemod --verify --difftest` (döngüdeki LLM cevapları elle) + `report sonuc.json` | 🔴 Yüksek | 139 kırık test 10 sebebe gruplandı (108'i `Config` dönüşümü); 3 davranış farkı; 27 kullanım düzeltilemedi; bir test hâlâ eski `parse_obj`'u taklit ediyor (testin de güncellenmesi gerekiyor) |

## Uçtan uca deneme ve bump-pydantic kıyası (28 Kasım 2026)

`fix` komutu 4 projede baştan sona çalıştırıldı (API farkı → etki analizi + kapsam → codemod →
doğrulama döngüsü → diferansiyel test → davranış testleri → rapor). pydantic projelerinde aynı
kopyaya [bump-pydantic](https://github.com/pydantic/bump-pydantic) 0.8.0 uygulandı ve **aynı
Verifier** ile ölçüldü. Komut:

```bash
uv run python benchmarks/compare.py              # LLM'siz (bu tablo)
uv run python benchmarks/compare.py --llm        # Claude ile (ANTHROPIC_API_KEY gerekir)
```

Bu denemede LLM yoktu (API anahtarı yok): bot sadece hazır şablonları kullandı. Aşağıdaki
sonuç botun **alt sınırı**.

| Proje | Araç | Dosya | Satır | Doğru cevap satırı | Yeni sürümde testler (düzeltmeyle) | Bozulan | Süre |
|---|---|---|---|---|---|---|---|
| pydantic-yaml | bot (LLM'siz) | 7 | 33 | 11/46 | 8 hata (`ROOT_KEY` import'u) | 0 | 35 sn |
| pydantic-yaml | bump-pydantic | 5 | 49 | 8/46 | 8 hata (`ROOT_KEY` import'u) | 0 | 8 sn |
| openapi-python-client | bot (LLM'siz) | 35 | 664 | 221/257 | başlayamıyor (`Field(const=...)`) | - | 113 sn |
| openapi-python-client | bump-pydantic | 27 | 1106 | 54/257 | başlayamıyor (`Field(const=...)`) | - | 106 sn |
| flask-sqlalchemy | bot (LLM'siz) | 1 | 3 | 1/13 | 29 başarısız, 39 hata, 5 geçti | 0 | 39 sn |
| sqlalchemy-mixins | bot (LLM'siz) | 16 | 48 | 16/62 | 22 başarısız, 54 geçti | 0 | 77 sn |

Sütunlar: değişen `.py` dosyası ve satırı (botun ürettiği test dosyası ve bağımlılık satırı
hariç; bump-pydantic bunları yapmıyor). "Doğru cevap satırı": `ground_truth/` listesindeki
etkilenen satırlardan aracın değiştirdikleri (sadece dokunulup dokunulmadığına bakar,
doğruluğuna değil; doğruluğu testler söyler). Süre: botta bütün adımlar (3 test çalıştırması,
kapsam, diferansiyel test dahil), bump-pydantic'te sadece dönüşüm.

**Ne çıktı?**

- **Hiçbir araç LLM'siz bir projeyi yeşile çeviremedi.** pydantic projelerinde ikisi de aynı
  tek engelde kalıyor: `pydantic.main.ROOT_KEY` (kaldırıldı) ve `Field(const=True)` (yerine
  `Literal` gerekiyor). Bunlar ad/modül değişikliği değil, anlamı bilmeyi gerektiren
  dönüşümler: LLM ya da elle düzeltme. Çarşamba'daki döngü denemesinde (LLM cevapları elle)
  openapi-python-client'ın 306 testi bu sayede düzelmişti.
- **İki araç birbirini tamamlıyor.** bump-pydantic sınıf düzeyindeki kalıpları dönüştürüyor
  (`class Config` → `model_config`, validator'lar için TODO yorumu, `Optional` alanlara `= None`);
  çağrı yerlerine dokunmuyor. Bot çağrı yerlerini düzeltiyor (`.dict()` → `.model_dump()`,
  `parse_obj` → `model_validate`, `update_forward_refs` → `model_rebuild`, taşınan import'lar).
  openapi-python-client'ta ikisinin birlikte dokunduğu doğru cevap satırı 248/257.
- **Kıyastan öğrenilen şablon:** bump-pydantic'in `Config` dönüşümü bota hazır şablon olarak
  eklendi (`config_dict`): sadece düz atamalı, bilinen anahtarlı `Config` sınıfları; anahtarlar
  geçiş rehberine göre yeniden adlandırılıyor. Projenin kendi anahtarlarını taşıyan `Config`'lere
  (pydantic-yaml'daki `min_version`) dokunulmuyor: ilk denemede bunlar `ConfigDict`'e yazılınca
  pyright 5 yeni tip hatası buldu ve döngü şablonu geri çekti. bump-pydantic bu sınıfları da
  dönüştürüyor. Şablonla openapi-python-client'ta 26 `Config` dönüştü (221/257, önceden 194).
- **Bozulan test yok:** botun düzeltmeleri dört projede de daha önce geçen hiçbir testi bozmadı.
- **bump-pydantic tek bir ayrıştırılamayan dosyada duruyor:** openapi-python-client'taki bir
  Jinja şablonu (`.py` uzantılı) yüzünden bütün çalışma hata verdi; kıyas için o dosya
  `--ignore` ile hariç tutuldu. Bot ayrıştırılamayan dosyaları atlıyor.

**Davranış testleri:** openapi-python-client'ta 59 test (50 korunan davranış, 9 `xfail`),
sqlalchemy-mixins'te 10 test üretildi. Eski sürümde hepsi geçiyor (beklenenler oradan);
sqlalchemy-mixins'teki 10 test SQLAlchemy 2.0 + düzeltmeyle de geçiyor. pydantic-yaml ve
flask-sqlalchemy'de test üretilmedi: aday fonksiyonlar ya isteğe bağlı bir pakete (`semver`)
ihtiyaç duyuyor ya da diferansiyel test "girdiler değişen koda ulaşmadı" uyarısı verdi (bu
fonksiyonlar için test yazılmıyor).

**Denemede bulunan ve düzeltilen hatalar:**

1. **CRLF satır sonlu dosyalarda yama uygulanamıyordu** (sqlalchemy-mixins): bot dosyaları `\n`
   ile okuyup yazıyordu; yama `git apply` ile reddediliyordu, izole kopyada da bütün dosya
   değişmiş görünüyordu. Artık satır sonu yamada ve yazarken korunuyor (`core/newlines.py`),
   son satırda satır sonu olmayan dosyalar için git'in beklediği işaret ekleniyor.
2. **Önbellekteki şablon codemod'u güncellenmiyordu:** botun şablonu değişse bile önbellekteki
   eski kod kullanılıyordu. Artık şablon değişince önbellek yenileniyor (elle düzenlenmiş
   codemod'lara dokunulmuyor).
3. **Döngünün mesajı yanıltıcıydı:** şablon tip hatası yüzünden çıkarıldığında "testleri bozdu"
   yazıyordu; artık "yeni tip hatası getirdi" yazıyor.
4. **Diferansiyel test cümlesi bozuktu:** "26 girdinin 26 girdide artık hata veriyor" yerine
   "26 girdiden 26 tanesinde artık hata veriyor".

### LLM'li ilk deneme (29 Kasım 2026, kullanıcının makinesinde)

`compare.py --llm` LLM'siz sonuçla neredeyse aynı çıktı (openapi-python-client 222/257,
pydantic-yaml 14/46, testler değişmedi). Sebep `sonuc.json` dosyalarında görüldü: LLM
(`claude-haiku-5-5`) 28 birimin 24'ünde "elle düzeltilmeli" dedi. İstemdeki "API yerine bir şey
konmadan kaldırıldıysa reddet" kuralı, pydantic geçişindeki değişikliklerin çoğunu (`ROOT_KEY`,
`DictStrAny`, `const`) kapsıyordu. Düzeltmeler:

- İstem (v2): "yerine geçen belirtilmemiş" sadece API farkının bulamadığı anlamına geliyor; LLM
  geçiş rehberinden ve koddan kendisi bulmalı. Red sadece kodda olmayan bilgi gerekiyorsa.
- İlk red, gerekçesiyle bir kez sorgulanıyor (deneme hakkından sayılmıyor).
- Kod yazan işlerde varsayılan model `claude-sonnet-5-5`.
- Önbellekteki eski istemin redleri yok sayılıyor; çalışan codemod'lar korunuyor.
- İkinci deneme de aynı çıktı: `claude-sonnet-5-5` zorunlu araç kullanımını (`tool_choice`)
  kabul etmiyor, her istek 400 döndü. LLM istemcisi artık bu hatada "structured outputs"a
  (`output_config.format`) geçiyor; şemalar bu biçime çevriliyor.

### Dört projede LLM'li ölçüm (30 Kasım 2026) ve bulunan iki sorun

| Proje | Eski sürüm | Yeni sürüm, düzeltmesiz | Yeni sürüm + bot | Düzelen | Bozulan |
|---|---|---|---|---|---|
| openapi-python-client | 445 geçiyor | testler başlayamıyor | 435 geçiyor, 10 kırık | 435 | 0 |
| sqlalchemy-mixins | 76 geçiyor | 22 kırık | 19 kırık | 3 | 0 |
| flask-sqlalchemy | 73 geçiyor | 68 kırık | 68 kırık | 0 | 0 |
| pydantic-yaml | 12 geçiyor | 8 test dosyası yüklenemiyor | 8 dosya yüklenemiyor | 0 | 0 |

`sonuc.json` incelemesinde iki sorun çıktı; ikisi de düzeltildi, sayılar yeniden ölçülmeli:

1. **Doğrulama döngüsü bazı testleri, testin kendisini değiştirerek geçirdi:**
   - flask-sqlalchemy: `pytest.warns` kaldırıldı.
   - sqlalchemy-mixins: kütüphanenin `sort`/`where` çağrıları elle yazılmış sorgulara çevrildi; düzelen 3 testin 2'si böyle.
   - openapi-python-client: modele `= None` varsayılanı eklemek yerine 6 test dosyasındaki `Config(...)` çağrılarına `None` verildi.

   Artık doğrulama döngüsünün codemod'ları test dosyalarına dokunamıyor; testteki satır LLM'e sadece bağlam olarak gösteriliyor. API değişikliği birimleri testlerdeki kütüphane kullanımını düzeltmeye devam ediyor (ör. testteki `.dict()`). Hata testte görünse bile LLM'e gösterilen konum, traceback'teki en derin **test olmayan** proje satırı. İstem v3; eski kurallarla yazılmış doğrulama codemod'ları önbellekten yeniden soruluyor.
2. **Önceden toplanamayan testler "bozulan" sayılıyordu** (pydantic-yaml): düzeltmesiz çalıştırmada test modülleri import edilemediği için test adları yoktu. Düzeltmeden sonra ilk kez çalışan testlerden başarısız olanlar "düzeltmenin bozduğu" sayıldı ve döngü ilerleme gösteren 3. denemeyi bırakıp 1. denemeyi seçti. Artık modülü daha önce toplanamamış testler "hâlâ kırık" ya da "düzelen" sayılıyor.

Ayrıca doğrulama birimlerinin talimatları (ilk token, arama kalıbı) 600 karakterlik açıklama alanında kesiliyordu; ayrı bir istem bloğuna taşındı.

## v1.0 ölçümü ve uçtan uca PR/MR denemesi (11–14 Aralık 2026)

### Etki analizi (`measure.py`, 14 Aralık)

| Proje | Ekosistem | recall | precision | madde |
|---|---|---|---|---|
| pydantic-yaml | Python | %97,8 | %100 | 45/46 |
| openapi-python-client | Python | %96,9 | %99,6 | 249/257 |
| flask-sqlalchemy | Python | %92,3 | %17,1 | 12/13 |
| sqlalchemy-mixins | Python | %90,3 | %57,0 | 56/62 |
| **Python toplam** | | **%95,8** | | 362/378 |
| opencommit | Node | %100 | %100 | 44/44 |
| job-radar | Node | %100 | %100 | 1/1 |
| llamaindex-ts | Node | %50 | %100 | 12/24 |
| agent-viewer | Node | %17 | %100 | 1/6 |
| **Node toplam** | | **%77,3** | | 58/75 |

Node hedefi (≥ %85) tutmadı. Kaçırılan 17 maddenin hepsi tiplerde görünmüyor:

- agent-viewer'da 5: express 5'in `req.body`, hata işleyici, `app.listen` geri çağırması ve
  sorgu ayrıştırıcısı davranış değişiklikleri. Bunlar sadece sürüm notlarından (LLM, `--notes`)
  ya da yeni bilinen kurallardan (`node/known.py`) bulunabilir.
- llamaindex-ts'te 12: `response: any` üzerinden akış okuması, yanıt biçimi
  (`response.data.choices`) ve `export * from "openai"`.

### `fix --pr` uçtan uca (8 proje)

**Gerçek fork'lar, kullanıcının makinesinde, LLM'li:**

| Proje | Doğrulama | Risk | Draft | PR / MR |
|---|---|---|---|---|
| agent-viewer | ✅ 424 test geçiyor, 21 düzeldi | DÜŞÜK | hayır | tutakaan38/Agent-Viewer#1 |
| job-radar | ✅ 184 test geçiyor, 16 düzeldi | DÜŞÜK | hayır | tutakaan38/job-radar#1 |
| opencommit | ✅ 45/45 kullanım, 3. denemede | ORTA / DÜŞÜK | hayır | tutakaan38/opencommit#1, ktutak03/opencommit!1 |
| pydantic-yaml | ❌ 10 düzeldi, 2 kırık | YÜKSEK | evet | tutakaan38/pydantic-yaml#1 |
| sqlalchemy-mixins | ❌ 8 düzeldi, 14 kırık | YÜKSEK | evet | tutakaan38/sqlalchemy-mixins#1 |

**Yerel uzak depo + sahte GitHub API, LLM'siz (14 Aralık):** Bu çalıştırmalarda bütün akış
sonuna kadar çalıştı: commit, push, PR, etiketler ve kilit dosyası.

| Proje | Doğrulama | Risk | Not |
|---|---|---|---|
| openapi-python-client | ❌ (LLM birimleri yok) | YÜKSEK, draft | 36 dosya; `poetry.lock` güncellenmedi (not düşüldü); eski ortamda proje derlenemediği için diferansiyel test yapılamadı |
| flask-sqlalchemy | ❌ 68 kırık | YÜKSEK, draft | `sqlalchemy.__all__` kaldırıldı (`__init__.py:112`): ilk kırılma bütün testleri düşürüyor; LLM birimleri gerekli |
| llamaindex-ts | ✅ (tip denetimi yapılamadı) | YÜKSEK, draft | Pakette TypeScript kurulu değil: PR açıklamasına "tip denetimi yapılamadı" yazılıyor (bu deneme sırasında eklendi); `pnpm-lock.yaml` güncellendi |

Bu denemeler sırasında düzeltilenler:

- Kilit dosyası güncellenince risk yeniden hesaplanır. Açıklamanın başlığı ve etiket artık
  raporla aynı (ör. job-radar'da ORTA → DÜŞÜK).
- PR açıklamasındaki "Değişen dosya" sayısına kilit dosyası da dahil.
- Node raporunda davranış karşılaştırması aracı "fast-check" olarak yazılıyor (Hypothesis değil).
- Token işin başında **depoya yazma izni** için de denetleniyor. Gerçek denemelerdeki iki hata
  bundan çıktı: yanlış token (GitHub 403) ve Guest rolündeki GitLab token'ı.

### En çok hata veren noktalar (14 Aralık)

| Proje | Sorun | Düzeltme | Sonuç |
|---|---|---|---|
| flask-sqlalchemy | `sqlalchemy.__all__` kaldırıldı; `_include_sqlalchemy` ilk satırda bütün testleri düşürüyordu (68 kırık) | Hazır şablon `module_all`: `dir(modül)`'deki genel, alt modül olmayan adlar (alt modüller dahil edilince `SQLAlchemy.engine` özelliği tetikleniyordu) | İlk kırılma LLM'siz düzeliyor. Bir sonraki kırılma (`obj.relation`: `sqlalchemy.orm.relation` kaldırıldı, dinamik öznitelik) doğrulama döngüsünde LLM ile ele alınır |
| sqlalchemy-mixins | LLM, eksik kök sınıfı `sys._getframe` ile yığından arayan ~800 karakterlik satırlar yazmıştı. Her segmente aynı strateji verildiği için 14 test "Loader strategies ... conflict" ile kırık | Okunabilirlik denetimi (yığın incelemesi ve 200 karakteri aşan yeni satırlar reddedilir, hata LLM'e döner) + istemde SQLAlchemy noktalı yol kuralı (`defaultload` ara segmentler) | LLM'li yeniden çalıştırmayla ölçülecek (istem sürümü 4) |
| pydantic-yaml | 2 kırık test: testler pydantic 1'e özgü hata türünü bekliyor (`JSONDecodeError`, SecretStr doğrulaması) | Düzeltilmedi: test dosyaları doğrulama düzeltmeleriyle değiştirilmez; elle güncellenmeli | Bilinen sınır |
