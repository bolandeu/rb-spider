"""Tests for `crawls resume --max-urls / --unlimited` and `export pages --breadcrumbs`."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from rb_spider.core import crawl as crawl_service
from rb_spider.core import export as export_service
from rb_spider.core import storage, structured
from rb_spider.core.errors import InvalidArguments
from rb_spider.core.extract import Page
from rb_spider.core.settings import Settings


def test_extract_breadcrumbs_jsonld_and_html_fallback() -> None:
    html_jsonld = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@graph": [
        {
          "@type": "BreadcrumbList",
          "itemListElement": [
            {"@type": "ListItem", "position": 2, "name": "Доставка", "item": "/dostavka/"},
            {"@type": "ListItem", "position": 1, "name": "Главная", "item": "https://example.com/"},
            {"@type": "ListItem", "position": 3, "name": "Из Китая", "item": {"@id": "https://example.com/dostavka-iz-kitaya/"}}
          ]
        }
      ]
    }
    </script>
    </head><body><h1>Из Китая</h1></body></html>
    """
    crumbs = structured.extract_breadcrumbs(html_jsonld, "https://example.com/dostavka-iz-kitaya/")
    assert crumbs == [
        {"name": "Главная", "url": "https://example.com/"},
        {"name": "Доставка", "url": "https://example.com/dostavka/"},
        {"name": "Из Китая", "url": "https://example.com/dostavka-iz-kitaya/"},
    ]

    html_nav = """
    <html><body>
      <nav aria-label="Breadcrumb">
        <a href="/">Home</a>
        <a href="/catalog/">Catalog</a>
      </nav>
    </body></html>
    """
    assert structured.extract_breadcrumbs(html_nav, "https://example.com/item") == [
        {"name": "Home", "url": "https://example.com/"},
        {"name": "Catalog", "url": "https://example.com/catalog/"},
    ]
    assert structured.extract_breadcrumbs("<html><body>No crumbs</body></html>") == []


def test_export_pages_with_breadcrumbs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPIDER_DATABASE_URL", "")
    monkeypatch.setattr(storage, "db_path", lambda: tmp_path / "spider.sqlite")
    with storage.database() as engine:
        crawl_id = crawl_service.register_crawl(engine, "https://example.com/", "demo", Settings())
        writer = storage.PageWriter(engine, crawl_id, store_html=True)
        html = (
            '<html><head><script type="application/ld+json">'
            '{"@type":"BreadcrumbList","itemListElement":['
            '{"position":1,"name":"Главная","item":"https://example.com/"},'
            '{"position":2,"name":"Услуги","item":"https://example.com/services/"}'
            "]}</script></head><body><h1>Услуги</h1></body></html>"
        )
        writer.add(
            Page(url="https://example.com/services/", status_code=200, content_type="text/html", bytes=len(html)),
            depth=1,
            body=html.encode("utf-8"),
        )
        writer.close()
        storage.finish_crawl(engine, crawl_id, "finished")

        with engine.connect() as conn:
            table = export_service.dataset(conn, crawl_id, "pages", include_breadcrumbs=True)
            buf = io.StringIO()
            export_service.write(table, "json", buf)
        rows = json.loads(buf.getvalue())
        assert len(rows) == 1
        assert rows[0]["breadcrumbs"] == [
            {"name": "Главная", "url": "https://example.com/"},
            {"name": "Услуги", "url": "https://example.com/services/"},
        ]

        with engine.connect() as conn, pytest.raises(InvalidArguments, match="pages only"):
            export_service.dataset(conn, crawl_id, "links", include_breadcrumbs=True)


def test_ensure_resumable_and_apply_resume_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPIDER_DATABASE_URL", "")
    monkeypatch.setattr(storage, "db_path", lambda: tmp_path / "spider.sqlite")
    settings = Settings()
    settings.crawl.max_urls = 1

    with storage.database() as engine:
        crawl_id = crawl_service.register_crawl(engine, "https://example.com/", "demo", settings)
        writer = storage.PageWriter(engine, crawl_id, store_html=False)
        writer.queued("https://example.com/", 0, False)
        writer.queued("https://example.com/about", 1, False)
        writer.add(Page(url="https://example.com/", status_code=200, content_type="text/html", bytes=10), depth=0)
        writer.close()
        storage.finish_crawl(engine, crawl_id, "finished")

        # Without --max-urls / --unlimited -> refused
        with pytest.raises(InvalidArguments, match="already finished"):
            crawl_service.ensure_resumable(engine, crawl_id)

        # Both flags -> refused
        with pytest.raises(InvalidArguments, match="not both"):
            crawl_service.ensure_resumable(engine, crawl_id, max_urls=10, unlimited=True)

        # Lower or equal limit -> refused
        with pytest.raises(InvalidArguments, match="already has 1 pages"):
            crawl_service.ensure_resumable(engine, crawl_id, max_urls=1)

        # Higher limit -> allowed & updates snapshot
        crawl_service.ensure_resumable(engine, crawl_id, max_urls=50)
        crawl_service.apply_resume_limit(engine, crawl_id, max_urls=50)
        row, snap = storage.get_crawl(engine, crawl_id)
        assert row.status == "running"
        assert (snap or {})["crawl"]["max_urls"] == 50

        # Unlimited -> sets max_urls to None
        storage.finish_crawl(engine, crawl_id, "finished")
        crawl_service.ensure_resumable(engine, crawl_id, unlimited=True)
        crawl_service.apply_resume_limit(engine, crawl_id, unlimited=True)
        _, snap2 = storage.get_crawl(engine, crawl_id)
        assert (snap2 or {})["crawl"]["max_urls"] is None
