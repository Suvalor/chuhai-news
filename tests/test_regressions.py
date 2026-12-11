"""修复提交里还没有测试的回归：长文段落上限（bd7a86d、aae2641）、站点地图不收会 404 的作者页（a2d20eb、2a51b36）。"""
from contextlib import closing
from datetime import datetime, timezone
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from app import db, indexnow, ingest
from app.main import app

NOW = datetime.now(timezone.utc).isoformat()
LOC = "{http://www.sitemaps.org/schemas/sitemap/0.9}loc"


def test_long_article_has_no_paragraph_cap(tmp_path, monkeypatch):
    # 2026-11-21 实测长 X Article 切出 468 段，被 400 段上限拒收；之后上限取消，文档也不能再写回上限
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "long.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    db.init()
    with closing(TestClient(app)) as client:
        assert "maxItems" not in client.get("/api/webhook").json()["$defs"]["article"]["properties"]["paragraphs"]
        paras = [{"text": f"Paragraph {i}.", "translation": f"第 {i} 段。"} for i in range(1200)]
        raw = {"external_id": "x:long", "lang": "en", "category": "ai", "title": "Very Long Post",
               "author": {"handle": "longwriter", "name": "Long Writer"}, "paragraphs": paras}
        slug = ingest.publish([raw], "https://chuhai.test")[0]["slug"]
        assert len(db.get_article(slug)["paras"]) == 1200
        page = client.get(f"/a/{slug}")
        assert page.status_code == 200 and "Paragraph 1199." in page.text


def test_sitemap_author_pages_never_404(tmp_path, monkeypatch):
    # 作者页只算已发布文章；草稿作者的页面是 404，站点地图收了它就会被 Search Console 报 soft 404
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sitemap-authors.db")
    db.init()
    rows = [("pub", "published"), ("pub", "published"), ("ghost", "draft"), ("ghost", "draft"), ("ghost", "draft")]
    for n, (handle, status) in enumerate(rows):
        db.upsert_article({"external_id": f"sm:{n}", "title": f"T{n}", "slug": f"sm-{n}", "lang": "en",
                           "author": {"handle": handle, "name": handle}, "cat": "ai", "summary": "s",
                           "paras": [["body", "正文"]], "published_at": NOW, "status": status})
    with closing(TestClient(app)) as client:
        locs = [e.text for e in ET.fromstring(client.get("/sitemap.xml").content).iter(LOC)]
        authors = [u.split("://", 1)[1].split("/", 1)[1] for u in locs if "/u/" in u]
        assert authors == ["u/pub"]
        for path in authors:
            assert client.get("/" + path).status_code == 200
        assert client.get("/u/ghost").status_code == 404


def test_read_page_shows_keyboard_hint_not_dict_method(tmp_path, monkeypatch):
    # 2026-12-11 线上文章页输出 "<built-in method keys of dict object ...>"：模板 t.keys 取到了 dict.keys
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "keys.db")
    db.init()
    db.upsert_article({"external_id": "k:1", "title": "T", "slug": "k-1", "lang": "en",
                       "author": {"handle": "kw", "name": "kw"}, "cat": "ai", "summary": "s",
                       "paras": [["body", "正文"]], "published_at": NOW, "status": "published"})
    with closing(TestClient(app)) as client:
        page = client.get("/a/k-1").text
        assert "built-in method" not in page
        assert "← → 切换" in page
