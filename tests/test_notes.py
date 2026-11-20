"""Sürüm notu ve geçiş rehberi bulma testleri. İnternet kullanmaz.

Girdiler gerçek depolardan örneklendi: pydantic (HISTORY.md, docs/migration.md) ve
SQLAlchemy (doc/build/changelog/*.rst, ':version:' biçimi).
"""

import io
import json

import pytest
from packaging.version import Version

from code_update_bot.core import notes
from code_update_bot.core.notes import (
    NoteDocument,
    changelog_between,
    classify_path,
    github_url_from_links,
    html_to_text,
    limit_total,
    select_files,
    split_version_sections,
    user_document,
    version_from_tag,
)

# --- Depo adresi ve etiketler -------------------------------------------------


def test_github_deposu_proje_baglantilarindan_bulunur():
    links = {  # SQLAlchemy'nin PyPI bağlantıları
        "Changelog": "https://docs.sqlalchemy.org/latest/changelog/index.html",
        "Issue Tracker": "https://github.com/sqlalchemy/sqlalchemy/issues",
        "Source Code": "https://github.com/sqlalchemy/sqlalchemy",
    }
    assert github_url_from_links(links) == "https://github.com/sqlalchemy/sqlalchemy"
    assert github_url_from_links({}, "https://github.com/a/b.git") == "https://github.com/a/b"
    assert github_url_from_links({"Docs": "https://ornek.com"}) is None


@pytest.mark.parametrize(("tag", "version"), [
    ("v2.5.3", "2.5.3"), ("rel_2_0_25", "2.0.25"), ("2.0.0b1", "2.0.0b1"), ("pydantic-2.0", "2.0"),
])
def test_etiketten_surum(tag, version):
    assert version_from_tag(tag) == Version(version)


# --- Dosya seçimi -------------------------------------------------------------


def test_dosya_turu_ve_konumu():
    assert classify_path("HISTORY.md") == "changelog"
    assert classify_path("docs/migration.md") == "migration"
    assert classify_path("doc/build/changelog/whatsnew_20.rst") == "whatsnew"
    # Kaynak kod klasöründeki iç notlar ve testler alınmaz
    assert classify_path("lib/sqlalchemy/dialects/type_migration_guidelines.txt") is None
    assert classify_path("tests/CHANGELOG.md") is None
    assert classify_path("docs/concepts/models.md") is None  # adında ilgili bir kelime yok


def test_sadece_aradaki_seriye_ait_belgeler_secilir():
    paths = [  # SQLAlchemy deposundan
        "CHANGES.rst",
        "doc/build/changelog/changelog_14.rst",
        "doc/build/changelog/changelog_20.rst",
        "doc/build/changelog/migration_14.rst",
        "doc/build/changelog/migration_20.rst",
        "doc/build/changelog/whatsnew_20.rst",
    ]
    chosen = select_files(paths, "1.4.52", "2.0.25")
    assert ("migration", "doc/build/changelog/migration_20.rst") in chosen
    assert ("whatsnew", "doc/build/changelog/whatsnew_20.rst") in chosen
    assert all("_14" not in path for _, path in chosen)  # eski serinin belgeleri alınmaz
    kinds = [kind for kind, _ in chosen]
    assert kinds == sorted(kinds, key=notes.KIND_ORDER.index)  # öncelik sırası


# --- Sürüm notundan aradaki bölümler ------------------------------------------

HISTORY_MD = """## v2.5.3 (2023-12-22)
* düzeltme

## v2.0 (2023-06-30)
### Kırıcı değişiklikler
* `.dict()` yerine `.model_dump()`

## v2.0b1 (2023-06-01)
* beta

## v1.10.13 (2023-09-27)
* eski seri

## v1.10.12
* daha eski
"""

SQLALCHEMY_RST = """=============
2.0 Changelog
=============

.. changelog::
    :version: 2.0.25
    :released: January 2, 2024

    .. change::
        yeni sürüm notu

.. changelog::
    :version: 2.0.0b1

    .. change::
        Engine.execute kaldırıldı
"""


def test_markdown_bolumleri():
    sections = split_version_sections(HISTORY_MD)
    assert [v for v, _ in sections] == [
        Version("2.5.3"), Version("2.0"), Version("2.0b1"), Version("1.10.13"), Version("1.10.12"),
    ]
    assert "Kırıcı değişiklikler" in sections[1][1]  # alt başlık bir önceki sürüme ait


def test_aradaki_bolumler_eskiden_yeniye():
    text = changelog_between(HISTORY_MD, "1.10.13", "2.5.3")
    assert "eski seri" not in text and "daha eski" not in text
    assert text.index("beta") < text.index("model_dump") < text.index("düzeltme")


def test_sqlalchemy_version_bicimi():
    text = changelog_between(SQLALCHEMY_RST, "1.4.52", "2.0.25")
    assert text.index("Engine.execute") < text.index("yeni sürüm notu")


def test_rst_alti_cizili_baslik():
    text = "2.0.1\n=====\n\nyeni\n\n1.9.0\n=====\n\neski\n"
    assert changelog_between(text, "1.9.0", "2.0.1").strip().endswith("yeni")


# --- Sınır, kullanıcı belgesi, HTML -------------------------------------------


def test_toplam_sinir_oncelik_sirasina_gore_keser():
    docs = [NoteDocument("a", "migration", "x" * 60), NoteDocument("b", "changelog", "y" * 60)]
    limited = limit_total(docs, 100)
    assert [len(d.text) for d in limited] == [60, 40]
    assert limit_total(docs, 50)[0].text == "x" * 50 and len(limit_total(docs, 50)) == 1


def test_kullanici_dosyasi(tmp_path):
    path = tmp_path / "notlar.md"
    path.write_text("# 2.0\n`dict` kaldırıldı", encoding="utf-8")
    document = user_document(str(path))
    assert document.kind == "user" and "kaldırıldı" in document.text
    with pytest.raises(RuntimeError, match="bulunamadı"):
        user_document(str(tmp_path / "yok.md"))


def test_html_metne_cevrilir():
    html = "<html><style>x{}</style><body><h2>Geçiş</h2><p>Bir <code>dict</code> paragraf</p></body>"
    assert html_to_text(html) == "Geçiş\nBir dict paragraf"


# --- Hepsi bir arada ve GitHub Releases yedeği -----------------------------------


def test_belge_yoksa_github_releases_kullanilir(monkeypatch):
    releases = [
        {"tag_name": "v1.0.0", "body": "Pydantic 2 desteği; `parse_raw` kaldırıldı"},
        {"tag_name": "v0.11.2", "body": "eski"},
    ]
    responses = iter([io.BytesIO(json.dumps(releases).encode()), io.BytesIO(b"[]")])
    monkeypatch.setattr(notes.urllib.request, "urlopen", lambda *a, **k: next(responses))
    monkeypatch.setattr(notes, "repo_documents", lambda *a: [])

    documents = notes.collect_notes(
        "pydantic-yaml", "0.11.2", "1.0.0", cache=None,
        repository_url=lambda p: "https://github.com/NowanIlfideme/pydantic-yaml",
    )
    assert [d.title for d in documents] == ["GitHub Release v1.0.0"]
    assert "parse_raw" in documents[0].text


def test_kullanici_belgesi_once_gelir(monkeypatch, tmp_path):
    path = tmp_path / "kendi.md"
    path.write_text("kendi notum", encoding="utf-8")
    monkeypatch.setattr(notes, "repo_documents",
                        lambda *a: [NoteDocument("docs/migration.md", "migration", "rehber")])
    documents = notes.collect_notes(
        "x", "1.0", "2.0", cache=tmp_path, user_sources=[str(path)],
        repository_url=lambda p: "https://github.com/a/b",
    )
    assert [d.kind for d in documents] == ["user", "migration"]
