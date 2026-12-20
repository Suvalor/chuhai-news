"""文章评分：推送时 DeepSeek 打分，服务器核算总分；<70 不上首页，<40 下架；评分失败照常发布。"""
import json
from contextlib import closing

from fastapi.testclient import TestClient

from app import db, importer, indexnow, ingest, score
from app.main import app


def raw_score(d, s, p, l, pens=()):
    return {"density": {"score": d, "comment": "密"}, "scarcity": {"score": s, "comment": "稀"},
            "practical": {"score": p, "comment": "实"}, "logic": {"score": l, "comment": "逻"},
            "penalties": list(pens), "reason": "理由", "takeaway": "结论"}


def test_tally_clamps_and_rescales():
    s = score.tally(raw_score(99, 20, 15, 15, [{"type": "ad", "points": 99}, {"type": "bogus", "points": 50}]))
    assert s["dims"]["density"]["score"] == 20 and [p["points"] for p in s["penalties"]] == [15]
    assert s["score"] == round((70 - 15) * 100 / 70) == 79 and s["grade"] == "A"
    assert score.tally(raw_score(0, 0, 0, 0, [{"type": "ai", "points": 20}]))["score"] < 0  # 允许负分


SCORES = {"Great Post": raw_score(18, 18, 13, 13),   # 62/70 → 89 S：首页可见
          "Okay Post": raw_score(14, 13, 10, 10),    # 47/70 → 67 B：不上首页，保留
          "Bad Post": raw_score(10, 5, 5, 8,          # 28-10=18/70 → 26 C：下架
                                [{"type": "emotion", "points": 10}])}


def test_publish_scores_and_applies_thresholds(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "score.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(importer, "deepseek", lambda system, payload, timeout=600:
                        SCORES[payload["article"].split("\n")[0]])
    db.init()
    arts = [{"external_id": f"x:s{i}", "lang": "en", "category": "ai", "title": t,
             "author": {"handle": "scorer"}, "paragraphs": [f"{t} body."]} for i, t in enumerate(SCORES)]
    res = {r["slug"]: r for r in ingest.publish(arts, "https://chuhai.test")}
    great, okay, bad = (res[db.slugify(t)] for t in SCORES)
    assert (great["score"]["score"], great["score"]["grade"], great["status"]) == (89, "S", "published")
    assert (okay["score"]["score"], okay["status"]) == (67, "published")
    assert (bad["score"]["score"], bad["status"]) == (26, "archived")
    with closing(TestClient(app)) as client:
        home = client.get("/").text
        assert "Great Post" in home and "Okay Post" not in home and "Bad Post" not in home
        page = client.get(f"/a/{okay['slug']}").text
        assert "67 / 100 · B" in page and "理由" in page and "结论" in page
        assert client.get(f"/a/{bad['slug']}").status_code == 410  # 下架回 410，Google 更快移除


def test_scoring_failure_still_publishes(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fail.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")

    def boom(*a, **k):
        raise TimeoutError("deepseek down")
    monkeypatch.setattr(importer, "deepseek", boom)
    db.init()
    r = ingest.publish([{"external_id": "x:f", "lang": "en", "category": "ai", "title": "Unscored Post",
                         "author": {"handle": "scorer"}, "paragraphs": ["Body."]}], "https://chuhai.test")[0]
    assert r["score"] is None and r["status"] == "published"
    assert db.get_article(r["slug"])["score"] is None


def test_backfill_scores_existing_and_archives_low(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "backfill.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    db.init()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)  # 先不评分入库，模拟存量文章
    for i, t in enumerate(SCORES):
        ingest.publish([{"external_id": f"x:b{i}", "lang": "en", "category": "ai", "title": t,
                         "author": {"handle": "scorer"}, "paragraphs": ["Body."]}], "https://chuhai.test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(importer, "deepseek", lambda system, payload, timeout=600:
                        SCORES[payload["article"].split("\n")[0]])
    score.backfill(base="https://chuhai.test")
    got = {a["title"]: (a["score"], a["status"]) for a in db.list_articles(status=None)}
    assert got == {"Great Post": (89, "published"), "Okay Post": (67, "published"), "Bad Post": (26, "archived")}


def test_admin_backfill_button(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "admin.db")
    monkeypatch.setattr(indexnow, "notify", lambda urls: None)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw-score")
    db.init()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    ingest.publish([{"external_id": "x:a0", "lang": "en", "category": "ai", "title": "Bad Post",
                     "author": {"handle": "scorer"}, "paragraphs": ["Body."]}], "https://chuhai.test")
    with closing(TestClient(app)) as client:
        assert client.post("/admin/score", follow_redirects=False).headers["location"] == "/admin/login"
        client.post("/admin/login", data={"password": "pw-score"})
        client.post("/admin/score")  # 没配密钥：不运行，只记日志
        assert db.get_article("bad-post")["status"] == "published"
        monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
        monkeypatch.setattr(importer, "deepseek", lambda system, payload, timeout=600:
                            SCORES[payload["article"].split("\n")[0]])
        assert client.post("/admin/score").status_code == 200  # 跟随跳转到 WebHook 日志页
        assert "补打完成 1/1 篇，下架 1 篇" in client.get("/admin/webhooks").text
    assert db.get_article("bad-post", include_unpublished=True)["status"] == "archived"


def test_deepseek_reply_with_trailing_text_and_retry(monkeypatch):
    reply = json.dumps(raw_score(18, 18, 13, 13)) + '\n{"extra": 1}'
    monkeypatch.setattr(importer, "http_json", lambda *a, **k: {"choices": [{"message": {"content": reply}}]})
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    assert importer.deepseek("s", {})["density"]["score"] == 18
    calls = []

    def flaky(system, payload, timeout=600):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("Invalid \\\\escape")
        return raw_score(18, 18, 13, 13)
    monkeypatch.setattr(importer, "deepseek", flaky)
    art = {"external_id": "x:r", "title": "T", "paras": [["Body.", ""]]}
    assert score.rate(art)["score"] == 89 and len(calls) == 2


def test_keep_threshold_is_40():
    assert score.apply({"status": "published"}, {"score": 40, "grade": "C"})["status"] == "published"
    assert score.apply({"status": "published"}, {"score": 39, "grade": "C"})["status"] == "archived"
