# Kurulum Rehberi

Bu rehber Code Update Bot'u üç şekilde kurmayı anlatır:

1. [Kendi bilgisayarında](#1-kendi-bilgisayarında) (komut satırı)
2. [GitHub'da](#2-github-github-action): haftalık çalışan GitHub Action, PR açar
3. [GitLab'da](#3-gitlab-ci-bileşeni): haftalık çalışan CI bileşeni, MR açar

> **Önce güvenlik.** Bot düzeltmeyi doğrulamak için projenin **testlerini çalıştırır**. Sadece
> güvendiğin projelerde kullan. İndirilen paketlerin kurulum betikleri çalışmaz
> (`--ignore-scripts`), LLM'in yazdığı codemod'lar kısıtlı bir ortamda çalışır. Token ve API
> anahtarlarını **asla** depoya, iş akışı dosyasına ya da ekran görüntüsüne koyma.

---

## 1. Kendi bilgisayarında

### Gereksinimler

| Araç | Sürüm | Ne için |
|---|---|---|
| Python | 3.12+ | Bot |
| [uv](https://docs.astral.sh/uv/) | 0.5+ | Botu ve Python projelerinin ortamlarını kurmak |
| Node.js | 22+ | Node projeleri (TypeScript analizcisi, `--permission` korumalı alanı) |
| git | 2.30+ | `--apply`, `--pr`, `--mr` |

### Kurulum

```bash
git clone <bot deposu> code-update-bot
cd code-update-bot
uv sync
uv run code-update-bot --help
```

### LLM (isteğe bağlı ama önerilir)

Şablonla çözülemeyen değişikliklerde codemod'ları LLM yazar. LLM olmadan (`--no-llm`) sadece hazır
şablonlar ve önbellekteki codemod'lar kullanılır.

```bash
# Claude: anahtarı ~/.bashrc'ye ekle (depoya değil)
echo 'export ANTHROPIC_API_KEY=...' >> ~/.bashrc && source ~/.bashrc
echo ${ANTHROPIC_API_KEY:+tanımlı}      # anahtarın kendisini yazdırma

# ya da yerel model
uv run code-update-bot fix ./proje --package pydantic --llm ollama --model llama3.1:8b
```

### Projeyi hazırlama

Bot "bugün hangi testler geçiyor?" sorusunu projenin **kendi ortamında** cevaplar.

- **Python:** proje `.venv`'inde eski kütüphane, test bağımlılıkları ve proje kurulu olmalı:
  ```bash
  cd ./proje
  uv venv .venv --python 3.11
  uv pip install --python .venv/bin/python -r requirements.txt pytest -e .
  ```
  Başka bir yerdeki ortam için `--python yol/bin/python`.
- **Node:** bağımlılıklar kurulu olmalı. Kilit dosyası değişmesin:
  ```bash
  npm ci --ignore-scripts        # ya da: npm install --ignore-scripts --no-save
  ```

### İlk çalıştırma

```bash
uv run code-update-bot detect ./proje                         # güncel olmayan bağımlılıklar
uv run code-update-bot fix ./proje --package pydantic         # düzelt + doğrula + rapor
uv run code-update-bot fix ./proje --package pydantic --apply # dosyalara da yaz
```

Çıktılar `./duzeltme-<proje>-<paket>-<sürüm>/` klasörüne yazılır: `rapor.md`, `duzeltme.patch`,
`sonuc.json`. Proje dosyaları sadece `--apply` ile değişir.

---

## 2. GitHub (GitHub Action)

### 2.1 Token

Bot dalı göndermek ve PR açmak için bir token kullanır.

- **GitHub Actions'ta** iş akışının kendi token'ı (`github.token`) yeterli. İş akışında
  `contents: write` ve `pull-requests: write` izinleri olmalı.
- **Kendi bilgisayarından `--pr` için** ince ayarlı (fine-grained) bir token oluştur:
  **Settings → Developer settings → Personal access tokens → Fine-grained tokens**

  | Alan | Değer |
  |---|---|
  | Repository access | *Only select repositories* → sadece botun çalışacağı depolar |
  | Contents | Read and write |
  | Pull requests | Read and write |
  | Expiration | kısa (ör. 30 gün) |

  Token'ı görünmeden ver:
  ```bash
  read -s GITHUB_TOKEN && export GITHUB_TOKEN
  uv run code-update-bot fix ./proje --package openai --pr
  ```
  Bot, işe başlamadan önce token'ın depoya yazma izni olduğunu denetler. İzin yoksa uzun
  doğrulamaya hiç girmeden anlaşılır bir hata verir.

> **Workflows izni verme.** Bot iş akışı dosyalarına (`.github/workflows`) dokunmaz; bu izne
> ihtiyacı yok. Eski bir commit'ten dal açıp gönderirken "refusing to allow a Personal Access
> Token to create or update workflow" hatası alırsan iş akışı dosyalarını ana dalla eşitle:
> `git rm -r -q --ignore-unmatch .github/workflows && git checkout origin/HEAD -- .github/workflows`

### 2.2 Depo ayarları

1. **Settings → Secrets and variables → Actions → New repository secret:**
   `ANTHROPIC_API_KEY` = anahtarın
2. **Settings → Actions → General → Workflow permissions:**
   *Allow GitHub Actions to create and approve pull requests* işaretli olmalı.

### 2.3 İş akışı

[`examples/github/code-update-bot.yml`](../examples/github/code-update-bot.yml) dosyasını projende
`.github/workflows/code-update-bot.yml` olarak kaydet. Özü:

```yaml
on:
  schedule:
    - cron: "17 5 * * 1"     # her pazartesi 08:17 (Türkiye)
  workflow_dispatch:
permissions:
  contents: write
  pull-requests: write
jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4          # Node projesi
        with: { node-version: 22 }
      - run: npm ci --ignore-scripts
      - uses: <sahip>/code-update-bot@v1.0.1
        with:
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
          max-prs: "3"
```

Elle denemek için: **Actions → Code Update Bot → Run workflow**.

**Bilinen GitHub kuralı:** `github.token` ile açılan PR'larda projenin kendi CI'ı tetiklenmez. Bot
PR'larında da testlerin çalışmasını istiyorsan bir GitHub App token'ı ya da ince ayarlı token'ı
secret olarak verip `github-token: ${{ secrets.CODE_UPDATE_BOT_TOKEN }}` ekle.

**Action girdileri:** `project`, `packages`, `skip`, `max-prs`, `draft` (auto/always/never),
`llm`, `model`, `anthropic-api-key`, `github-token`, `python-version`, `node-version`,
`extra-args`. Ayrıntı: [`action.yml`](../action.yml).

---

## 3. GitLab (CI bileşeni)

### 3.1 Proje erişim token'ı

**Settings → Access tokens → Add new token**

| Alan | Değer |
|---|---|
| Role | **Developer** (ya da Maintainer). Varsayılan *Guest* push yapamaz |
| Scopes | `api`, `write_repository` |
| Expiration | kısa |

GitLab.com'un ücretsiz planında proje erişim token'ları olmayabilir. O zaman kişisel token
(**Preferences → Access tokens**, aynı kapsamlar, kısa süre) kullan.

Kendi bilgisayarından:
```bash
read -s GITLAB_TOKEN && export GITLAB_TOKEN
uv run code-update-bot fix ./proje --package openai --mr
```

> `403 You are not allowed to push code to this project`: token'ın rolü Guest/Reporter ya da
> `write_repository` kapsamı yok. Bu ayarlar sonradan değişmez; yeni token oluştur.

### 3.2 CI/CD değişkenleri

**Settings → CI/CD → Variables** (ikisi de *Masked* + *Protected*):

| Anahtar | Değer |
|---|---|
| `CODE_UPDATE_BOT_TOKEN` | 3.1'deki token (CI'ın kendi `CI_JOB_TOKEN`'ı dal gönderemez, MR açamaz) |
| `ANTHROPIC_API_KEY` | isteğe bağlı; yoksa `--no-llm` |

### 3.3 Bot projesine erişim (job token izni)

Bileşen botu, bot'un GitLab projesinden işin kendi `CI_JOB_TOKEN`'ıyla kurar (ayrı token
gerekmez). Bot projesinde:

**Settings → CI/CD → Job token permissions → Add group or project** → botu kullanacak projeyi
ekle. Zamanlamanın sahibi olan kullanıcının da bot projesini okuma yetkisi olmalı
(`include: project` için).

### 3.4 `.gitlab-ci.yml`

[`examples/gitlab/.gitlab-ci.yml`](../examples/gitlab/.gitlab-ci.yml):

```yaml
include:
  - project: <grup>/code-update-bot
    ref: v1.0.1                     # bot-ref ile aynı sürüm
    file: templates/code-update-bot.yml
    inputs:
      max-mrs: 3

stages: [test]

code-update-bot:
  before_script:
    - npm ci --ignore-scripts       # projenin kurulumu
```

### 3.5 Zamanlama

**Build → Pipeline schedules → New schedule:** ör. `17 8 * * 1` (Europe/Istanbul), hedef dal
varsayılan dal. Elle denemek için **Build → Pipelines → Run pipeline**. İş sadece zamanlanmış ya
da elle başlatılan pipeline'larda çalışır; MR pipeline'larında çalışmaz.

**Bileşen girdileri:** `stage`, `project`, `packages`, `skip`, `max-mrs`, `draft`, `llm`, `model`,
`extra-args`, `bot-project`, `bot-ref`, `bot-source`, `image`, `uv-version`. Ayrıntı:
[`templates/code-update-bot.yml`](../templates/code-update-bot.yml).

---

## 4. PR/MR'da ne görürsün?

- **Dal:** `code-update-bot/<paket>-<sürüm>`. Dal bota aittir; bot yeniden çalışınca üzerine
  yazılır ve açık PR/MR güncellenir (ikinci PR açılmaz).
- **Açıklama:** risk raporu (etkilenen yerler, testler eski / yeni / yeni + düzeltme, tip
  denetimi, doğrulama döngüsü, davranış farkları, elle yapılacaklar).
- **Kilit dosyası** (`package-lock.json`, `pnpm-lock.yaml`, `uv.lock`) aynı commit'te güncellenir
  ve **doğrulanan sürüme sabitlenir**. yarn 1 ve poetry için açıklamada not olarak kalır.
- **Etiketler:** `dependencies`, `code-update-bot`, `risk: low|medium|high`.
- **Draft:** risk yüksekse ya da düzeltme doğrulanamadıysa (`--draft auto|always|never`).

## 5. Sık karşılaşılan hatalar

| Mesaj | Sebep | Çözüm |
|---|---|---|
| `GitHub token'ı bulunamadı` / `GITLAB_TOKEN` | Ortam değişkeni yok ya da başka terminal | `read -s GITHUB_TOKEN && export GITHUB_TOKEN` |
| `Permission to ... denied` (403, GitHub) | Token'ın depo listesinde bu depo yok, ya da **Update**'e basılmamış | Token'ı düzenle → depoyu ekle → Update |
| `You are not allowed to push code` (403, GitLab) | Token rolü Guest/Reporter ya da `write_repository` yok | Yeni token (Developer) |
| `commit edilmemiş değişiklik var` | Değişecek dosyalar HEAD'deki gibi değil | `git status`; commit et ya da `--force` |
| `origin/<dal>'de olmayan N commit` | Yerel dal gönderilmemiş | `git push` ya da `--force` |
| CI'da `npm ci` "not in sync" | Kilit dosyası güncellenmemiş (`--no-lock`?) | `--no-lock` olmadan çalıştır |
| Doğrulama "ortam yok" | Python projesinin `.venv`'i yok | 1. bölümdeki "Projeyi hazırlama" |
