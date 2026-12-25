"""Offline regression cases. Synthetic content and metrics only."""
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import db, importer, indexnow, score, x_links
from app.ingest import normalize
from app.main import app
from scripts import import_x

AID, SID = "2125537726758014977", "2125735632526102850"
ARTICLE = f"https://x.com/i/article/{AID}"
STATUS = f"https://x.com/BujiasAmericano/status/{SID}"
PROFILE = "https://api.fxtwitter.com/2/profile/BujiasAmericano/articles"
DETAIL = f"https://api.fxtwitter.com/2/status/{SID}"
AUTH = {"Authorization": "Bearer offline"}


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init()
    monkeypatch.setenv("WEBHOOK_SECRET", "offline")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "mock")
    monkeypatch.delenv("X_ARTICLE_HANDLE", raising=False)
    monkeypatch.setattr(indexnow, "notify", Mock())
    monkeypatch.setattr(score, "rate", Mock(return_value=None))
    monkeypatch.setattr(importer, "translate", Mock(side_effect=lambda texts, to: ["tr" + t if t else "" for t in texts]))
    monkeypatch.setattr(importer, "deepseek", Mock(return_value={"summary": "导读", "category": "ai"}))
    tweet = {"id": SID, "author": {"screen_name": "BujiasAmericano"}, "lang": "zh", "created_timestamp": 1795649843,
             "text": "分享 " + ARTICLE, "views": 800, "likes": 19, "bookmarks": 7, "reposts": 30,
             "article": {"id": AID, "title": "全文标题", "content": {"blocks": [
                 {"type": "header-two", "text": "开头"}, {"type": "unstyled", "text": "正文" * 760},
                 {"type": "unordered-list-item", "text": "结尾"}]}}}
    routes = {
        PROFILE: {"code": 200, "results": [{"id": SID, "article": {"id": AID, "content": {"blocks": []}},
                                            "views": 9999, "author": tweet["author"]}]},
        DETAIL: {"code": 200, "status": tweet},
        STATUS.replace("x.com", "api.fxtwitter.com"): {"code": 200, "tweet": tweet}}
    monkeypatch.setattr(importer, "http_json", Mock(side_effect=lambda url, **kw: routes[url]))
    return routes, tweet


def submit(*links):
    return TestClient(app).post("/api/webhook", headers=AUTH, json={"links": list(links)})


def rows():
    return db.list_articles(status=None, with_body=True)


def test_article_and_status_use_full_detail_and_one_translation(offline):
    r = submit(ARTICLE + "?s=20 | create | 备注", {"url": ARTICLE + "#read"}, STATUS)
    assert r.status_code == 202 and r.json() == {"ok": True, "queued": 2}
    a, = rows()
    assert (a["external_id"], a["cat"], a["title"]) == ("x:" + SID, "create", "全文标题")
    assert a["paras"][0] == ["开头", "tr开头", "h2"] and a["paras"][-1][0] == "• 结尾"
    assert (a["src_views"], a["src_likes"], a["src_saves"]) == (800, 19, 7)
    assert a["published_at"] == "2026-11-25T23:37:23+00:00"
    importer.translate.assert_called_once()
    assert [c.args[0] for c in importer.http_json.call_args_list] == [PROFILE, DETAIL]


def test_status_precedes_editorial_article_and_preserves_local_counts(offline):
    _, tweet = offline
    for eid, url, handle in [("editorial", ARTICLE, "news"), ("legacy", STATUS + "?s=20", "BujiasAmericano")]:
        db.upsert_article(normalize(dict(external_id=eid, title=eid, source_url=url, category="tool",
                                         author={"handle": handle}, status="draft", title_translated="译",
                                         paragraphs=[{"text": "保留", "translation": "keep"}],
                                         views=50, likes=8, saves=3)))
    with db.connect() as con:
        con.execute("UPDATE articles SET views=views+2, likes=likes+1, saves=saves+5 WHERE external_id='legacy'")
    tweet.update(likes=0, bookmarks=None)
    assert submit({"url": ARTICLE, "status_url": STATUS}).status_code == 202
    assert {a["external_id"] for a in rows()} == {"legacy", "editorial"}
    assert db.get_article(slug="editorial", include_unpublished=True)["views"] == 50
    a = db.get_article(slug="legacy", include_unpublished=True)
    assert (a["views"], a["likes"], a["saves"]) == (802, 1, 8)
    assert a["status"] == "draft" and a["paras"] == [["保留", "keep"]] and a["cat"] == "tool"
    importer.translate.assert_not_called()
    score.rate.assert_not_called()
    indexnow.notify.assert_not_called()


@pytest.mark.parametrize("url", ["https://x.com/i/compose/articles/edit/123", "https://evilx.com/i/article/123",
                                 "https://a.test/?url=" + STATUS, ARTICLE + "oops", ARTICLE + "/edit"])
def test_bad_link_rejects_whole_batch_before_fetch(offline, url):
    r = submit(STATUS, url)
    assert r.status_code == 400 and "links[1]" in r.json()["error"]
    importer.http_json.assert_not_called()


@pytest.mark.parametrize("defect", ["different_article", "different_post", "preview", "empty", "short",
                                    "missing", "wrong_author", "bad_code", "bad_image"])
def test_unverified_and_incomplete_articles_are_never_published(offline, defect):
    routes, t = offline
    t["text"] = "分享文字" * 500 + ARTICLE
    art = t["article"]
    if defect == "different_article":
        art["id"] = "9"
    elif defect == "different_post":
        t["id"] = "9"
    elif defect == "preview":
        art.pop("content")
        art["preview_text"] = "预览" * 800
    elif defect == "empty":
        art["content"]["blocks"] = []
    elif defect == "short":
        art["content"]["blocks"] = [{"type": "unstyled", "text": "x" * 1499}]
    elif defect == "missing":
        t.pop("article")
    elif defect == "wrong_author":
        t["author"] = {"screen_name": "someone"}
    elif defect == "bad_code":
        routes[DETAIL]["code"] = 404
    elif defect == "bad_image":
        art["content"]["blocks"].append({"type": "atomic", "entityRanges": [{"key": 1}]})
        art["content"]["entityMap"] = {"1": {"type": "MEDIA", "data": {"mediaItems": [{"mediaId": "5"}]}}}
    assert submit(ARTICLE).status_code == 202
    assert rows() == []
    importer.translate.assert_not_called()
    with db.connect() as con:
        log = con.execute("SELECT * FROM webhook_log ORDER BY id DESC LIMIT 1").fetchone()
    assert log["status"] == 422 and AID in log["message"]


def test_profile_uses_bottom_cursor_and_custom_handle(offline):
    routes, _ = offline
    routes[PROFILE + "?cursor=a%2Bb"] = routes.pop(PROFILE)
    routes[PROFILE] = {"results": [{"id": "100", "article": {"id": "111"}}], "cursor": {"bottom": "a+b"}}
    assert submit({"url": ARTICLE, "handle": "@BujiasAmericano"}).status_code == 202
    assert len(rows()) == 1


def test_unresolved_article_does_not_stop_other_links(offline):
    routes, _ = offline
    routes[PROFILE] = {"results": [], "cursor": {"bottom": "again"}}
    routes[PROFILE + "?cursor=again"] = routes[PROFILE]
    assert submit(ARTICLE, STATUS).status_code == 202
    assert len(rows()) == 1 and importer.http_json.call_count == 3
    with db.connect() as con:
        assert any("Markdown" in r[0] for r in con.execute("SELECT message FROM webhook_log WHERE status=422"))


@pytest.mark.parametrize("first, second", [(STATUS, ARTICLE), (ARTICLE, STATUS)])
def test_replay_other_link_only_refreshes_metrics(offline, first, second):
    _, t = offline
    submit(first)
    t["views"] = 50
    submit(second)
    a, = rows()
    assert a["views"] == 50 and a["source_url"] == first
    importer.translate.assert_called_once()


def test_local_link_file_and_legacy_articles(offline, tmp_path):
    _, tweet = offline
    path = tmp_path / "links.txt"
    path.write_text(f"# some links\n| {ARTICLE} | ai | @BujiasAmericano |\n{ARTICLE}\ttool\n{STATUS}\tcreate")
    links = import_x.read_links(path, "https://example.org", db.category_keys())
    assert [l.category for l in links] == ["ai", "create"]
    link = x_links.resolve(links[0], importer.http_json)
    payload, report = import_x.build(link, importer.fetch(link), None, "", "", 1500, False)
    assert report["status"] == "ready_new" and payload["status"] == "draft"
    assert payload["source_url"] == ARTICLE and payload["external_id"] == "x:" + SID
    assert payload["paragraphs"][-1]["text"] == "• 结尾"
    old = [{"source_url": ARTICLE, "author": {"handle": "editor"}}, {"source_url": STATUS}]
    assert x_links.match_existing(old, link, tweet) == old[1]


def test_legacy_article_draft_and_missing_metrics(offline):
    _, tweet = offline
    db.upsert_article(normalize(dict(external_id="x:article:" + AID, source_url=ARTICLE + "/?s=2",
                                     title="旧稿", author={"handle": "BujiasAmericano"}, category="tool",
                                     status="draft", paragraphs=["旧稿"], views=80)))
    tweet.pop("views")
    assert submit(STATUS).status_code == 202
    a, = rows()
    assert a["external_id"] == "x:article:" + AID and a["views"] == 80
    assert a["status"] == "draft" and a["cat"] == "tool" and a["title"] == "全文标题"


def test_status_and_article_have_distinct_id_spaces(offline):
    links = importer.parse_links([ARTICLE, f"twitter.com/user/status/{AID}", f"x.com/other/status/{AID}?lang=en"])
    assert [l.key for l in links] == [f"x:article:{AID}", f"x:{AID}"]
    for batch in ([], [ARTICLE] * 101):
        with pytest.raises(ValueError):
            importer.parse_links(batch)


def test_different_carrier_cannot_supply_metrics(offline):
    routes, tweet = offline
    submit(ARTICLE)
    other = STATUS.replace(SID, "44")
    routes[other.replace("x.com", "api.fxtwitter.com")] = {"tweet": {**tweet, "id": "44", "views": 999}}
    submit(other)
    a, = rows()
    assert a["views"] == 800 and a["external_id"] == "x:" + SID


def test_no_mixed_authors_or_untrusted_metric_values(offline):
    _, tweet = offline
    assert submit({"url": ARTICLE, "handle": "someone", "status_url": STATUS}).status_code == 400
    submit(ARTICLE)
    tweet.update(views=True, likes=-1)
    submit(ARTICLE)
    a, = rows()
    assert (a["views"], a["likes"]) == (800, 19)


def test_missing_profile_uses_fallback_and_never_queries_article_as_post(offline):
    importer.http_json.side_effect = OSError("offline")
    submit(ARTICLE)
    assert importer.http_json.call_count == 1 and importer.http_json.call_args.args == (PROFILE,)
    with db.connect() as con:
        assert "Markdown" in con.execute("SELECT message FROM webhook_log WHERE status=422").fetchone()[0]


def test_empty_translation_does_not_pass_integrity_check():
    with pytest.raises(ValueError, match="内容为空"):
        importer.translate(["title"], "zh", call=lambda *_: {"items": [" "]})
