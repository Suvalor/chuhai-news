"""P1：改名留 301、下架回 410、中文标题文章用评分给的英文 slug。"""
from contextlib import closing

from fastapi.testclient import TestClient

from app import db, importer, indexnow, ingest, score
from app.main import app


def art(ext, title, lang="en", status="published", **kw):
    return {"external_id": ext, "lang": lang, "cat": "ai", "title": title, "author": {"handle": "p1", "name": "P1"},
            "paras": [[f"{title} body."]], "status": status, **kw}


def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "p1.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    db.init()
    return closing(TestClient(app, follow_redirects=False))


def test_renamed_slug_redirects_301(tmp_path, monkeypatch):
    with client(tmp_path, monkeypatch) as c:
        old, _ = db.upsert_article(art("x:r1", "First Name"))
        a = db.get_article(old)
        db.update_article(a["id"], {"slug": "second-name"})
        db.update_article(a["id"], {"slug": "third-name"})  # 连续改名：最早的网址也一跳到位
        for path in (f"/a/{old}", "/a/second-name"):
            r = c.get(path)
            assert r.status_code == 301 and r.headers["location"] == "/a/third-name"
        r = c.get(f"/a/{old}.md")
        assert r.status_code == 301 and r.headers["location"] == "/a/third-name.md"
        assert c.get("/a/third-name").status_code == 200


def test_upsert_with_new_explicit_slug_keeps_old_url(tmp_path, monkeypatch):
    with client(tmp_path, monkeypatch) as c:
        old, _ = db.upsert_article(art("x:r2", "Old Title"))
        new, created = db.upsert_article(art("x:r2", "Old Title", slug="fresh-title"))
        assert not created and new == "fresh-title"
        assert c.get(f"/a/{old}").headers["location"] == "/a/fresh-title"


def test_archived_is_410_draft_and_unknown_404(tmp_path, monkeypatch):
    with client(tmp_path, monkeypatch) as c:
        gone, _ = db.upsert_article(art("x:g1", "Gone Post", status="archived"))
        draft, _ = db.upsert_article(art("x:d1", "Draft Post", status="draft"))
        r = c.get(f"/a/{gone}")
        assert r.status_code == 410 and 'content="noindex"' in r.text
        assert c.get(f"/a/{gone}.md").status_code == 410
        assert c.get(f"/a/{draft}").status_code == 404 and c.get("/a/never-existed").status_code == 404
        # 改名后又下架：旧网址同样 410，不跳到下架页
        db.update_article(db.get_article(gone, include_unpublished=True)["id"], {"slug": "gone-renamed"})
        assert c.get(f"/a/{gone}").status_code == 410


def test_live_slug_wins_over_old_redirect(tmp_path, monkeypatch):
    with client(tmp_path, monkeypatch) as c:
        old, _ = db.upsert_article(art("x:w1", "Shared Name"))
        db.update_article(db.get_article(old)["id"], {"slug": "moved-away"})
        db.upsert_article(art("x:w2", "Shared Name"))  # 新文章重新占用了旧 slug
        assert c.get(f"/a/{old}").status_code == 200


def test_score_slug_names_untranslatable_new_article_only(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "slug.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    reply = {"density": {"score": 15}, "scarcity": {"score": 15}, "practical": {"score": 12}, "logic": {"score": 12},
             "penalties": [], "reason": "r", "takeaway": "t", "slug": "Enterprise AI: Four Org Deadlocks!"}
    monkeypatch.setattr(importer, "deepseek", lambda system, payload, timeout=600: reply)
    db.init()
    assert score.tally(reply)["slug"] == "enterprise-ai-four-org-deadlocks"
    zh = {"external_id": "x:zh1", "lang": "zh", "category": "ai", "title": "企业AI落地的四个组织死结",
          "author": {"handle": "p1"}, "paragraphs": ["正文。"]}
    [r] = ingest.publish([zh], "https://chuhai.test")
    assert r["slug"] == "enterprise-ai-four-org-deadlocks"
    reply["slug"] = "something-else-entirely"  # 再推一次：已有文章不改网址
    [r] = ingest.publish([zh], "https://chuhai.test")
    assert r["slug"] == "enterprise-ai-four-org-deadlocks"
    en = {**zh, "external_id": "x:en1", "lang": "en", "title": "Readable English Title"}
    [r] = ingest.publish([en], "https://chuhai.test")
    assert r["slug"] == "readable-english-title"  # 标题能生成 slug 时不用模型给的


def test_low_score_never_archives_article_with_editor_take(tmp_path, monkeypatch):
    """人工写过编辑深度拆解的文章（可收录、有搜索价值）：重推或全量重打分都不因低分下架。"""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "keep.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    low = {"density": {"score": 5}, "scarcity": {"score": 5}, "practical": {"score": 5}, "logic": {"score": 5},
           "penalties": [], "reason": "r", "takeaway": "t"}  # 20/70 → 29 分
    monkeypatch.setattr(importer, "deepseek", lambda system, payload, timeout=600: low)
    db.init()
    edited, _ = db.upsert_article(art("x:k1", "Edited Post", editor_take="编辑部拆解。" * 120))
    plain, _ = db.upsert_article(art("x:k2", "Plain Post"))
    push = {"external_id": "x:k1", "lang": "en", "category": "ai", "title": "Edited Post",
            "author": {"handle": "p1"}, "paragraphs": ["Body."]}
    [r] = ingest.publish([push], "https://chuhai.test")  # webhook 重推不带 editor_take
    assert r["score"]["score"] == 29 and r["status"] == "published"
    score.backfill(everything=True, base="https://chuhai.test")
    assert db.get_article(edited)["status"] == "published" and db.get_article(edited)["score"] == 29
    assert db.get_article(plain, include_unpublished=True)["status"] == "archived"  # 没有拆解的照常下架
