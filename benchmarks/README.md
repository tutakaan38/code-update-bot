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
| Node | express | 4 → 5 | | | | | |
| Node | express | 4 → 5 | | | | | |
| Node | openai | 3 → 4 | | | | | |
| Node | openai | 3 → 4 | | | | | |

Sonuçlar 17 Kasım 2026'da Python 3.11 ile ölçüldü. Node projeleri Hafta 3'te eklenecek.

### Projelere özel notlar

- **openapi-python-client:** Eski bir sürüm yazımı kullandığı için yeni kurulum araçlarıyla kurulamıyor; dönemin `poetry-core` sürümüyle kuruluyor (`install_mode = "pip-legacy"`). Bağımlılıklar projenin kendi `poetry.lock` dosyasından alındı. Üretilen kodun biçimini karşılaştıran 2 test, proje içindeki bir uyuşmazlık yüzünden bu sürümde zaten başarısız; pydantic'le ilgisi olmadığı için hariç tutuldu. v0.15.0 → v0.15.1 arasındaki fark neredeyse sadece pydantic 2 geçişi, bu yüzden en temiz "doğru cevap" bu projede.
- **flask-sqlalchemy:** Flask 2.2'nin uyarıları, uyarı sayan bir testi bozduğu için Flask 2.1.3'e sabitlendi. 3.0.5 sürümü de denendi ama SQLAlchemy 2.0 ile kırılmadığı için elendi.
- **sqlalchemy-mixins:** Bir test dosyası `nose` paketini import ediyor (kullanmıyor), bu yüzden kuruluyor. Testler sırasında 23 adet SQLAlchemy 2.0 kaldırma uyarısı tetikleniyor.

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
```

İlk çalıştırma projeleri indirip kurduğu için birkaç dakika sürebilir; sonrakiler hızlıdır. İndirilen projeler `benchmarks/repos/`, sanal ortamlar `benchmarks/.venvs/` altına gider ve repoya girmez.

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
| Elle | Resmi geçiş rehberlerindeki kalıplar için grep + botun her bulduğu satırın incelenmesi | hepsi |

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
