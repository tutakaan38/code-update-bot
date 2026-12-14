# Değişiklik Günlüğü

Biçim [Keep a Changelog](https://keepachangelog.com/tr/1.1.0/), sürümler
[Semantic Versioning](https://semver.org/lang/tr/).

## [1.0.1] - 2026-12-19

İlk yayın. `v1.0` etiketi 12 Aralık'ta gönderilmişti (aşağıda); gönderilmiş etiket taşınmadığı
için yayın 1.0.1 olarak yapıldı. 1.0'a göre eklenenler:

- Token işin başında denetlenir: token yoksa ya da **depoya yazma izni yoksa** (GitHub: depo
  token'ın listesinde değil; GitLab: rol Developer'dan düşük) uzun doğrulamaya girmeden, ne
  yapılacağını söyleyen bir hata verilir.
- Kilit dosyası güncellenince risk yeniden hesaplanır; PR/MR başlığındaki özet, etiket ve draft
  kararı raporla aynı olur.
- Tip denetimi yapılamadıysa PR/MR açıklaması "tip denetimi geçiyor" demez.
- PR/MR açıklamasında yerel yol yerine sadece proje adı; rapor tablolarında `|` kaçışı; Node
  raporunda fast-check.
- Belgeler: [`docs/kurulum.md`](docs/kurulum.md), README sonuç tablosu, benchmark ölçümü.
- GitLab bileşeninin `bot-ref` varsayılanı ve örnekler `v1.0.1`.
- Yeni hazır şablon **module_all**: kaldırılmış `modül.__all__` (SQLAlchemy 2.0) → modülün
  genel, alt modül olmayan adları. flask-sqlalchemy'de bütün testleri ilk satırda düşüren
  kırılma artık LLM'siz düzeliyor.
- LLM codemod'larının ürettiği kod okunabilir olmalı: çağrı yığınını inceleyen
  (`sys._getframe` …) ya da 200 karakteri aşan yeni satırlar reddedilir ve hata LLM'e geri
  verilir. İsteme SQLAlchemy noktalı yükleyici yolu kuralı eklendi (`defaultload(A.b).joinedload(B.c)`).
  İstem sürümü 4: önbellekteki Python LLM codemod'ları bir kez yeniden üretilir.

Aşağıdaki özellik listesi bu yayının tamamını anlatır.

## [1.0.0] - 2026-12-12

İç sürüm (etiketlendi, duyurulmadı). Python ve Node.js/TypeScript projelerinde kütüphanelerin kırıcı güncellemelerini
bulur, kodu AST seviyesinde düzeltir, projenin testleri ve tip denetleyicisiyle izole bir
kopyada doğrular ve risk raporuyla GitHub'da PR, GitLab'da MR açar.

### Uçtan uca akış (`fix`)

- **Algılama** (`detect`): güncel olmayan bağımlılıklar. Python: `pyproject.toml`,
  `requirements*.txt`, `setup.py/cfg`, kilit dosyaları. Node: `package.json`, npm/pnpm/yarn
  kilit dosyaları, workspace'ler.
- **API farkı** (`diff`): iki sürümün genel API'si karşılaştırılır. Python'da griffe, Node'da
  TypeScript Compiler API ile `.d.ts`. `@types` paketleri DefinitelyTyped kuralıyla seçilir.
  İsteğe bağlı olarak sürüm notları LLM ile okunur (`--notes`).
- **Etki analizi** (`analyze`): projedeki kullanımlar. Python'da LibCST + pyright, Node'da tip
  denetleyicisi. Takma adlar, alt sınıflar ve test dosyaları da kapsanır; "kesin" ve "olası"
  ayrımı yapılır. İsteğe bağlı olarak test kapsamı ölçülür (`--coverage`).
- **Codemod**: hazır şablonlar (pydantic, SQLAlchemy, express yol kalıbı, birebir ad
  değişiklikleri) ve şablona uymayan değişiklikler için LLM'in yazdığı codemod'lar.
  - LLM codemod'ları statik denetimden geçer ve kısıtlı ayrı bir süreçte çalışır. Python'da
    yasaklı modüller ve öz-test, Node'da vm + `--permission` ile.
  - Sadece hedef satırlar değişebilir.
  - Codemod'lar önbelleğe yazılır ve elle düzenlenebilir.
- **Doğrulama**: proje geçici bir kopyaya alınır, yeni sürüm kurulur.
  - Testler üç kez çalıştırılır: eski sürüm, yeni sürüm düzeltmesiz, yeni sürüm + düzeltme.
    Sonuçlar test bazında karşılaştırılır.
  - Tip denetimi: pyright / `tsc --noEmit`.
  - Paketlerin kurulum betikleri çalışmaz (`--ignore-scripts`). Gizli ortam değişkenleri alt
    süreçlere geçmez.
- **Doğrulama döngüsü**: kırık kalan testlerin ve tip hatalarının satırları bulunur ve
  sorumlu codemod hatayla birlikte LLM'e geri verilir. Gerekirse yeni codemod yazılır ve aynı
  sorun arama kalıbıyla projenin başka yerlerinde de düzeltilir. En fazla 3 deneme yapılır;
  en iyi deneme kullanılır.
- **Diferansiyel test**: etkilenen saf fonksiyonlar ve sınıflar aynı girdilerle iki sürümde
  çağrılır. Python'da Hypothesis, Node'da fast-check + esbuild ile. Sonucu değişen girdiler
  raporlanır; Python'da bunlardan davranış testi dosyası üretilir.
- **Risk raporu**: DÜŞÜK / ORTA / YÜKSEK. Değişiklik bazında gerekçeler, testler, tip denetimi,
  davranış farkları ve elle yapılacak işler listelenir.

### Pull request / merge request

- `fix --pr` (GitHub) ve `fix --mr` (GitLab).
  - Dal `code-update-bot/<paket>-<sürüm>`, PR/MR açıklaması risk raporu.
  - Etiketler `dependencies`, `code-update-bot`, `risk: <seviye>`.
  - Yüksek riskte ya da doğrulanamayan düzeltmede draft açılır.
- Commit geçici bir git worktree'de yapılır; kullanıcının çalışma ağacına dokunulmaz. Bot
  yeniden çalışınca dal üzerine yazılır ve açık PR/MR güncellenir.
- Kilit dosyası (`package-lock.json`, `pnpm-lock.yaml`, `uv.lock`) aynı commit'te güncellenir ve
  doğrulanan sürüme sabitlenir.
- Token denetimleri:
  - Token işin başında denetlenir: token yoksa ya da depoya yazamıyorsa uzun doğrulamaya
    girmeden hata verilir.
  - Token komut satırına yazılmaz; git'e ortam değişkeniyle geçer.
- Monorepo alt klasörleri, CRLF dosyalar, alt gruplu GitLab projeleri ve alt yolda kurulu
  GitLab sunucuları desteklenir.
- `auto`: güncel olmayan bütün major bağımlılıklar için sırayla `fix --pr/--mr` çalıştırır.

### CI

- **GitHub Action** (`action.yml`) ve örnek haftalık iş akışı (`examples/github/`).
- **GitLab CI bileşeni** (`templates/code-update-bot.yml`) ve örnek pipeline (`examples/gitlab/`).
  Sadece zamanlanmış ya da elle başlatılan pipeline'larda çalışır.

### Ölçümler (benchmark: 4 Python + 4 Node projesi)

- Etki analizi recall: Python **%95,8** (362/378), Node **%77,3** (58/75).
- Diferansiyel testle testlerin yakalamadığı **3 davranış farkı** bulundu
  (openapi-python-client).
- 8 projenin hepsinde `fix --pr` uçtan uca çalıştı. Ayrıntı:
  [`benchmarks/README.md`](benchmarks/README.md).

### Bilinen sınırlar

- Tiplerde görünmeyen davranış değişiklikleri sadece sürüm notlarından (LLM) ya da bilinen
  kurallardan bulunur. express 5'te `req.body`, hata işleyici ve `app.listen` geri çağırması
  bu yüzden bulunamıyor (agent-viewer: 1/6).
- `any` tipli değişkenler üzerinden yapılan kullanımlar bulunamaz (llamaindex-ts akış okuma).
- SQLAlchemy'nin "olası" kayıtlarında precision düşük: aynı adlı başka metodlar.
- poetry.lock ve yarn 1 kilit dosyaları güncellenmez (PR açıklamasında not olarak kalır).
- GitHub'da açık PR'ın draft durumu REST API ile değiştirilemez.
