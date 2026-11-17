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
