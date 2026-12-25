import urllib.robotparser
import hashlib
import hmac
import itertools
import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET

os.environ["CHUHAI_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["WEBHOOK_SECRET"] = "s3cret"
os.environ["ADMIN_PASSWORD"] = "pw-test"
os.environ["SITE_URL"] = "https://chuhai.test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

ART = {"external_id": "x:1", "source_url": "https://x.com/maralin/status/1", "lang": "en", "category": "cog",
       "title": "Notes on Taste", "title_translated": "关于品味的几条笔记",
       "author": {"handle": "maralin", "name": "Mara Lin", "bio_zh": "独立顾问"},
       "paragraphs": [{"text": "Taste is not a gift.", "translation": "品味不是天赋。"},
                      {"text": "Copy by hand.", "translation": "亲手临摹。"}]}
ART2 = {**ART, "external_id": "x:2", "title": "Pricing Is Positioning", "title_translated": "定价是定位",
        "category": "money", "paragraphs": ["Price is the first sentence."]}


@pytest.fixture(scope="module")
def c():
    with TestClient(app) as client:
        yield client


_seq = itertools.count()


def sign(body, secret="s3cret", ts=None):
    # 同一秒内推同样内容会被当成重放（409），测试里把时间戳错开
    ts = str(int(time.time()) - next(_seq) % 200 if ts is None else ts)
    sig = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"X-Chuhai-Timestamp": ts, "X-Chuhai-Signature": sig, "Content-Type": "application/json"}


def signed(c, payload, secret="s3cret", ts=None):
    body = json.dumps(payload).encode()
    return c.post("/api/webhook", content=body, headers=sign(body, secret, ts))


def test_webhook_rejects_bad_signature(c):
    assert signed(c, ART, secret="wrong").status_code == 401
    assert c.post("/api/webhook", json=ART, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_webhook_rejects_invalid_batch_atomically(c):
    bad = {**ART2, "external_id": "x:bad", "author": {"handle": "bad handle!"}}
    r = signed(c, {"articles": [{**ART, "external_id": "x:never"}, bad]})
    assert r.status_code == 422 and r.json()["index"] == 1
    assert c.get("/search", params={"q": "Notes"}).text.count("/a/notes-on-taste") == 0  # 第一篇也没写入


def test_webhook_upsert_is_idempotent(c):
    r = signed(c, ART)
    assert r.status_code == 200 and r.json()["results"][0] == {
        "external_id": "x:1", "slug": "notes-on-taste", "created": True, "url": "https://chuhai.test/a/notes-on-taste",
        "status": "published", "score": None}
    r = signed(c, {**ART, "title_translated": "关于品味"})
    assert r.json()["results"][0]["created"] is False
    assert c.post("/api/webhook", json=[ART2], headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert "关于品味" in c.get("/a/notes-on-taste").text


def test_pages(c):
    home = c.get("/")
    assert home.status_code == 200 and "Notes on Taste" in home.text and '"@type": "WebSite"' in home.text
    a = c.get("/a/notes-on-taste").text
    for s in ['<link rel="canonical" href="https://chuhai.test/a/notes-on-taste">', "Taste is not a gift.",
              "品味不是天赋。", '"@type": "Article"', 'type="text/markdown"', "https://x.com/maralin/status/1"]:
        assert s in a, s
    assert c.get("/c/cog").status_code == 200 and "Notes on Taste" in c.get("/c/cog").text
    assert "Mara Lin" in c.get("/u/maralin").text
    assert "notes-on-taste" in c.get("/search", params={"q": "品味"}).text
    assert c.get("/a/nope").status_code == 404 and c.get("/c/nope").status_code == 404
    assert re.search(r'href="/static/site\.css\?v=\d+"', a) and re.search(r'src="/static/site\.js\?v=\d+"', a)
    assert re.search(r'href="/static/admin\.css\?v=\d+"', c.get("/admin/login").text)
    md = c.get("/a/notes-on-taste.md")
    assert md.headers["content-type"].startswith("text/markdown") and md.text.startswith("# Notes on Taste")


def test_seo_geo_endpoints(c):
    robots = c.get("/robots.txt").text
    assert "User-agent: *\nDisallow: /ui/\nAllow: /" in robots
    assert "User-agent: OAI-SearchBot\n" in robots and "User-agent: GPTBot\n" in robots
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(robots.splitlines())
    assert rp.can_fetch("OAI-SearchBot", "/a/x") and rp.can_fetch("Googlebot", "/a/x") and not rp.can_fetch("GPTBot", "/a/x")
    # 豆包/头条搜索靠 Bytespider 抓取：放行，/ui/ 仍禁止；其他训练爬虫照旧禁止
    assert rp.can_fetch("Bytespider", "/a/x") and not rp.can_fetch("Bytespider", "/ui/x")
    assert not any(rp.can_fetch(b, "/a/x") for b in ("ClaudeBot", "CCBot", "Google-Extended"))
    assert "https://chuhai.test/sitemap.xml" in robots
    sm = ET.fromstring(c.get("/sitemap.xml").content)
    assert not rp.can_fetch("OAI-SearchBot", "/ui/zh") and not rp.can_fetch("Googlebot", "/ui/en")
    assert "https://chuhai.test/a/notes-on-taste" not in [e.text for e in sm.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert 'content="noindex,follow"' in c.get("/a/notes-on-taste").text
    md = c.get("/a/notes-on-taste.md")
    assert md.headers["link"] == '<https://chuhai.test/a/notes-on-taste>; rel="canonical"'
    assert md.headers["x-robots-tag"] == "noindex"
    ET.fromstring(c.get("/feed.xml").content)
    assert "https://chuhai.test/a/notes-on-taste.md" in c.get("/llms.txt").text
    full = c.get("/llms-full.txt").text  # 只有导读和链接，不给正文
    assert "https://chuhai.test/a/notes-on-taste.md" in full and "品味不是天赋。" not in full


def test_excel_ratio_converter_discovery(c):
    path = "/tools/excel-ratio-converter"
    url = f"https://chuhai.test{path}"
    home = c.get("/").text
    assert home.count(f'href="{path}"') == 2  # 页脚和手机固定导航
    footer = home.split("<footer", 1)[1].split("</footer>", 1)[0]
    assert f'href="{path}"' in footer and 'href="/feed.xml"' in footer
    assert 'href="/sitemap.xml"' not in footer and 'href="/llms.txt"' not in footer
    assert 'href="/llms.txt"' in c.get("/about").text
    page = c.get(path)
    assert page.status_code == 200 and f'<link rel="canonical" href="{url}">' in page.text
    assert '<h1>Excel 比例分摊计算器</h1>' in page.text and '"@type": "WebApplication"' in page.text
    assert 'id="sourceInput"' in page.text and "googletagmanager.com" not in page.text
    assert 'id="numberConvention"' in page.text and 'id="validationStatus"' in page.text
    assert 'id="reconciliationStatus"' in page.text
    english = c.get(path, headers={"Cookie": "ui=en"}).text
    assert '<h1>Excel Ratio Converter</h1>' in english
    assert 'Decimal comma: 1.234,56' in english and 'id="numberConvention"' in english
    locs = [e.text for e in ET.fromstring(c.get("/sitemap.xml").content).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert url in locs and url in c.get("/llms.txt").text


def test_guide_read_x_page(c):
    path = "/guide/read-x-in-chinese"
    url = f"https://chuhai.test{path}"
    footer = c.get("/").text.split("<footer", 1)[1].split("</footer>", 1)[0]
    assert f'href="{path}"' in footer
    page = c.get(path)
    assert page.status_code == 200 and f'<link rel="canonical" href="{url}">' in page.text
    assert "用中文读 X 长文，有哪几种网站？" in page.text and '"@type": "Article"' in page.text
    assert 'href="https://xnews.qiaomu.ai/" rel="noopener nofollow"' in page.text and 'href="/c/' in page.text
    assert "Reading X long-form posts in Chinese" in c.get(path, headers={"Cookie": "ui=en"}).text
    locs = [e.text for e in ET.fromstring(c.get("/sitemap.xml").content).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert url in locs and url in c.get("/llms.txt").text


def test_guide_google_ads_page(c):
    path = "/guide/google-ads-account"
    url = f"https://chuhai.test{path}"
    footer = c.get("/").text.split("<footer", 1)[1].split("</footer>", 1)[0]
    assert f'href="{path}"' in footer
    page = c.get(path)
    assert page.status_code == 200 and f'<link rel="canonical" href="{url}">' in page.text
    assert "谷歌广告（Google Ads）怎么开户" in page.text and '"@type": "Article"' in page.text and "¥798.64" in page.text
    en = c.get(path, headers={"Cookie": "ui=en"}).text
    assert "How to open and run a Google Ads account" in en and "CN¥25.30–798.64" in en
    locs = [e.text for e in ET.fromstring(c.get("/sitemap.xml").content).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert url in locs and url in c.get("/llms.txt").text


def test_like_counts_never_negative(c):
    assert c.post("/api/a/notes-on-taste/like").json() == {"likes": 1}
    assert c.post("/api/a/notes-on-taste/unlike").json() == {"likes": 0}
    assert c.post("/api/a/notes-on-taste/unlike").json() == {"likes": 0}
    assert c.post("/api/a/notes-on-taste/hack").status_code == 404


def test_fragment_next_and_rows(c):
    r = c.get("/fragment/next", params={"slug": "notes-on-taste", "ctx": "author", "exclude": "notes-on-taste"})
    assert r.status_code == 200 and 'data-art="pricing-is-positioning"' in r.text
    r = c.get("/fragment/next", params={"slug": "notes-on-taste", "exclude": "notes-on-taste,pricing-is-positioning"})
    assert r.status_code == 204
    assert 'data-slug="pricing-is-positioning"' in c.get("/fragment/rows", params={"slugs": "pricing-is-positioning"}).text


def test_admin_requires_login_and_edits(c):
    assert c.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"
    assert "口令不正确" in c.post("/admin/login", data={"password": "x"}).text
    c.post("/admin/login", data={"password": "pw-test"})
    page = c.get("/admin")
    assert page.status_code == 200 and "Notes on Taste" in page.text
    aid = re.search(r'href="/admin/a/(\d+)"><b>Notes on Taste</b>', page.text).group(1)
    form = {"id": aid, "title": "Notes on Taste, Revised", "author": "maralin", "cat": "cog", "lang": "en",
            "status": "published", "orig": "Para one.\n\nPara two.", "trans": "第一段。\n\n第二段。", "slug": "notes-on-taste"}
    assert c.post("/admin/a/save", data=form).status_code == 200
    assert "Notes on Taste, Revised" in c.get("/a/notes-on-taste").text
    c.post(f"/admin/a/{aid}/status", data={"status": "archived"})
    assert c.get("/a/notes-on-taste").status_code == 410  # 下架回 410
    c.post(f"/admin/a/{aid}/status", data={"status": "published"})
    c.post("/admin/logout")
    assert c.get("/admin", follow_redirects=False).status_code == 303


def test_mcp_over_http(c):
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "chuhainews"
    tools = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()
    assert {"search_articles", "get_article", "latest_articles", "list_categories", "list_authors"} <= {
        t["name"] for t in tools["result"]["tools"]}
    r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                        "params": {"name": "get_article", "arguments": {"slug": "pricing-is-positioning"}}}).json()
    text = r["result"]["content"][0]["text"]
    assert "Price is the first sentence." in text and "https://chuhai.test/a/pricing-is-positioning" in text


RICH = {"external_id": "x:rich", "lang": "zh", "category": "ai", "author": {"handle": "lieflat_3"},
        "title": "去AI味实验", "title_translated": "After five million characters and half a million judgments I built a skill to remove AI tone",
        "paragraphs": [{"text": "短开头。", "translation": "Short opening."},
                       {"type": "heading", "text": "第一部分", "translation": "Part one"},
                       {"type": "image", "src": "https://pbs.twimg.com/media/x.jpg", "text": "指标表", "translation": "Indicator table"},
                       {"text": "第二段正文" * 40, "translation": "Body."}]}


def test_headings_images_slug_and_excerpt(c):
    assert signed(c, {**RICH, "external_id": "x:bad-img", "paragraphs": [{"type": "image", "src": "http://a/b.jpg"}]}).status_code == 422
    r = signed(c, RICH).json()["results"][0]
    slug = r["slug"]
    assert slug == "after-five-million-characters-and-half-a-million-judgments-i-built-a"  # 按词截断
    page = c.get(f"/a/{slug}").text
    assert '<h2 class="sub has-t"><span class="o" lang="zh">第一部分</span>' in page
    assert '<img src="https://pbs.twimg.com/media/x.jpg" alt="指标表"' in page and "<figcaption" in page
    desc = re.search(r'<meta name="description" content="([^"]*)"', page).group(1)
    assert desc.startswith("短开头。第二段正文") and desc.endswith("…") and len(desc) == 160  # 跳过小标题和图
    md = c.get(f"/a/{slug}.md").text
    assert "### 第一部分" in md and "![指标表](https://pbs.twimg.com/media/x.jpg)" in md and "![Indicator table](" in md
    mcp = c.post("/mcp", headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
                 json={"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "get_article", "arguments": {"slug": slug}}})
    paras = json.loads(mcp.json()["result"]["content"][0]["text"])["paragraphs"]
    assert [p["type"] for p in paras] == ["paragraph", "heading", "image", "paragraph"] and paras[2]["src"].endswith("x.jpg")
    # 后台打开再原样保存，小标题和图片不能丢
    c.post("/admin/login", data={"password": "pw-test"})
    aid = re.search(r'href="/admin/a/(\d+)"><b>去AI味实验</b>', c.get("/admin").text).group(1)
    form = c.get(f"/admin/a/{aid}").text
    orig = re.search(r'<textarea name="orig"[^>]*>(.*?)</textarea>', form, re.S).group(1)
    trans = re.search(r'<textarea name="trans"[^>]*>(.*?)</textarea>', form, re.S).group(1)
    assert "## 第一部分" in orig and "![Indicator table](https://pbs.twimg.com/media/x.jpg)" in trans
    import html
    c.post("/admin/a/save", data={"id": aid, "title": "去AI味实验", "author": "lieflat_3", "cat": "ai", "lang": "zh",
                                  "status": "published", "slug": slug, "orig": html.unescape(orig), "trans": html.unescape(trans)})
    c.post("/admin/logout")
    assert c.get(f"/a/{slug}").text.count('class="sub has-t"') == 1 and 'alt="指标表"' in c.get(f"/a/{slug}").text


def test_webhook_schema_matches_ingest(c):
    from app.ingest import normalize
    schema = c.get("/api/webhook").json()
    art = schema["$defs"]["article"]["properties"]
    src = open("app/ingest.py").read()
    read = set(re.findall(r'raw\.get\("(\w+)"', src)) | set(re.findall(r'raw\["(\w+)"\]', src))
    assert read == set(art), read ^ set(art)  # 校验代码读的字段与文档一一对应，防止文档过期
    for ex in schema["examples"]:
        normalize(ex)
    assert signed(c, {"title": "x"}).json()["docs"] == "GET /api/webhook"


def mcp_call(c, name, args, token=None):
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    return c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": name, "arguments": args}}).json()["result"]


def test_source_counts_keep_local_increments(c):
    art = {**ART, "external_id": "x:counts", "title": "Counting Things", "views": 1000, "likes": 50, "saves": 7}
    assert signed(c, {**art, "likes": -1}).status_code == 422
    slug = signed(c, art).json()["results"][0]["slug"]
    c.post(f"/api/a/{slug}/like"); c.post(f"/api/a/{slug}/save")  # 本站读者 +1 赞 +1 收藏
    signed(c, {**art, "likes": 80})  # X 上涨到 80 赞；没带 saves/views 就不改
    a = json.loads(mcp_call(c, "get_article", {"slug": slug})["content"][0]["text"])
    assert (a["likes"], a["saves"], a["views"]) == (81, 8, 1000)


def test_mcp_publish_requires_token(c):
    art = {**ART, "external_id": "x:mcp", "title": "Pushed Over MCP", "likes": 3}
    r = mcp_call(c, "publish_articles", {"articles": [art]})
    assert r["isError"] and "Authorization" in r["content"][0]["text"]
    r = mcp_call(c, "publish_articles", {"articles": [art]}, token="wrong")
    assert r["isError"]
    r = mcp_call(c, "publish_articles", {"articles": [art, {**art, "external_id": "x:mcp2", "category": "Bad Cat"}]}, token="s3cret")
    assert r["isError"] and "第 1 篇" in r["content"][0]["text"]
    assert "Pushed Over MCP" not in c.get("/search", params={"q": "Pushed"}).text  # 整批未写入
    r = mcp_call(c, "publish_articles", {"articles": [art]}, token="s3cret")
    res = json.loads(r["content"][0]["text"])["results"][0]
    assert res["created"] and res["url"] == "https://chuhai.test/a/pushed-over-mcp"
    assert "Pushed Over MCP" in c.get("/a/pushed-over-mcp").text
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    tools = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]
    schema = next(t for t in tools if t["name"] == "publish_articles")["inputSchema"]
    assert "likes" in schema["properties"]["articles"]["items"]["properties"]  # 模型能看到完整字段说明


def test_admin_filters_by_category_and_author(c):
    for art in (ART, ART2, RICH):
        assert signed(c, art).status_code == 200
    c.post("/admin/login", data={"password": "pw-test"})
    titles = lambda qs: set(re.findall(r'href="/admin/a/\d+"><b>(.*?)</b>', c.get("/admin" + qs).text))
    assert "Notes on Taste" in titles("?cat=cog") and "Pricing Is Positioning" not in titles("?cat=cog")
    assert titles("?author=lieflat_3") == {"去AI味实验"}
    assert titles("?cat=money&author=lieflat_3") == set()
    page = c.get("/admin?cat=cog").text
    assert '<option value="cog" selected>' in page and 'href="/admin">清除</a>' in page
    c.post("/admin/logout")


def test_author_name_not_overwritten_by_empty_push(c):
    art = {**ART, "external_id": "x:noname", "title": "Second Note", "author": {"handle": "maralin"}}
    assert signed(c, ART).status_code == 200 and signed(c, art).status_code == 200
    page = c.get("/u/maralin").text
    assert "Mara Lin" in page and "独立顾问" in page  # 没带名字和简介，保持原样
    signed(c, {**art, "author": {"handle": "newbie"}, "external_id": "x:newbie"})
    assert ">newbie<" in c.get("/u/newbie").text  # 新作者没给名字时用 handle


def test_cover_image_for_share_cards(c):
    assert signed(c, RICH).status_code == 200
    assert signed(c, {**ART, "external_id": "x:badcover", "cover": "http://a/b.jpg"}).status_code == 422
    slug = signed(c, {**ART, "external_id": "x:cover", "title": "With Cover", "cover": "https://img.test/c.jpg"}).json()["results"][0]["slug"]
    page = c.get(f"/a/{slug}").text
    assert '<meta property="og:image" content="https://img.test/c.jpg">' in page and "summary_large_image" in page
    assert re.search(r'"image":\s*"https://img.test/c.jpg"', page)
    rich = c.get("/a/after-five-million-characters-and-half-a-million-judgments-i-built-a").text
    assert '<meta property="og:image" content="https://pbs.twimg.com/media/x.jpg">' in rich  # 没封面取正文第一张图
    plain = c.get("/a/notes-on-taste").text
    assert "og:image" not in plain and '<meta name="twitter:card" content="summary">' in plain


def test_signature_replay_and_stale_timestamp_rejected(c):
    body = json.dumps({**ART, "external_id": "x:replay", "title": "Replay Me"}).encode()
    h = sign(body)
    assert c.post("/api/webhook", content=body, headers=h).status_code == 200
    assert c.post("/api/webhook", content=body, headers=h).status_code == 409  # 原样重放
    assert signed(c, ART, ts=int(time.time()) - 3600).status_code == 401  # 过期时间戳
    old = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()  # 旧的无时间戳签名
    assert c.post("/api/webhook", content=body, headers={"X-Chuhai-Signature": "sha256=" + old}).status_code == 401


def test_unknown_category_rejected_and_created_in_admin(c):
    r = signed(c, {**ART, "external_id": "x:tols", "category": "tols"})
    assert r.status_code == 422 and "未知类目 tols" in r.json()["error"] and "tool" in r.json()["error"]
    c.post("/admin/login", data={"password": "pw-test"})
    assert c.post("/admin/categories", data={"key": "design", "zh": "设计", "en": "Design"}).status_code == 200
    assert c.post("/admin/categories", data={"key": "design", "zh": "x", "en": "x"}).status_code == 400  # 重复
    assert c.post("/admin/categories", data={"key": "Bad Key", "zh": "x", "en": "x"}).status_code == 400
    c.post("/admin/logout")
    assert signed(c, {**ART, "external_id": "x:design", "category": "design", "title": "On Design"}).status_code == 200
    assert "On Design" in c.get("/c/design").text


def test_interactions_deduped_per_visitor(c):
    signed(c, {**ART, "external_id": "x:dedupe", "title": "Like Once"})
    assert [c.post("/api/a/like-once/like").json()["likes"] for _ in range(3)] == [1, 1, 1]
    assert c.post("/api/a/like-once/unlike").json()["likes"] == 0
    assert [c.post("/api/a/like-once/view").json()["views"] for _ in range(3)] == [1, 1, 1]  # 每天一次
    assert c.post("/api/a/like-once/save").json()["saves"] == 1 and c.post("/api/a/like-once/save").json()["saves"] == 1


def test_failed_auth_rate_limited(c, monkeypatch):
    from app import admin, limits
    monkeypatch.setattr(admin.time, "sleep", lambda s: None)
    limits._fails.clear()
    for _ in range(limits.MAX_FAILS):
        assert c.post("/admin/login", data={"password": "nope"}).status_code == 200
    assert c.post("/admin/login", data={"password": "pw-test"}, follow_redirects=False).status_code == 429  # 口令对也先挡住
    for _ in range(limits.MAX_FAILS):
        signed(c, ART, secret="wrong")
    assert signed(c, ART).status_code == 429
    r = mcp_call(c, "publish_articles", {"articles": [ART]}, token="s3cret")
    assert r["isError"] and "过多" in r["content"][0]["text"]  # MCP 写入与 WebHook 同一来源共用计数
    limits._fails.clear()


def test_mcp_write_token_overrides_webhook_secret(c, monkeypatch):
    monkeypatch.setenv("MCP_WRITE_TOKEN", "mcp-only")
    art = {**ART, "external_id": "x:mcptoken", "title": "Separate Token"}
    assert mcp_call(c, "publish_articles", {"articles": [art]}, token="s3cret")["isError"]
    assert not mcp_call(c, "publish_articles", {"articles": [art]}, token="mcp-only").get("isError")
    from app import limits
    limits._fails.clear()


def test_json_articles_api(c):
    art = {**ART, "external_id": "x:json", "source_url": "https://x.com/maralin/status/99", "title": "Feeds For Agents",
           "title_translated": "给代理读的信源", "category": "money", "views": 7}
    assert signed(c, art).status_code == 200
    arts = c.get("/api/articles", params={"limit": 500}).json()["articles"]
    a = next(x for x in arts if x["slug"] == "feeds-for-agents")
    assert a["url"] == "https://chuhai.test/a/feeds-for-agents" and a["title_translated"] == "给代理读的信源"
    assert a["source_url"] == "https://x.com/maralin/status/99" and a["author"]["handle"] == "maralin" and a["summary"] and a["views"] == 7
    money = c.get("/api/articles", params={"category": "money"}).json()["articles"]
    assert money and {x["category"] for x in money} == {"money"}
    full = c.get("/api/articles/feeds-for-agents").json()
    assert full["paragraphs"][0] == {"type": "paragraph", "text": "Taste is not a gift.", "translation": "品味不是天赋。"}
    assert c.get("/api/articles/nope").status_code == 404


def test_editorial_intro_shown_in_page_md_and_llms(c):
    intro = "作者把定价当成定位来讲。对出海小团队，先定价再写落地页更省事。"
    assert signed(c, {**ART, "external_id": "x:intro", "title": "Intro Probe", "summary": intro}).status_code == 200
    page = c.get("/a/intro-probe").text
    assert '<aside class="intro"' in page and intro in page and f'<meta name="description" content="{intro}">' in page
    md = c.get("/a/intro-probe.md").text
    assert md.index("## 编者导读") < md.index(intro) < md.index("## 原文")
    assert "https://chuhai.test/a/intro-probe.md): Mara Lin — 作者把定价当成定位来讲。\n" in c.get("/llms.txt").text
    assert signed(c, {**ART, "external_id": "x:nointro", "title": "No Intro Probe"}).status_code == 200
    assert 'class="intro"' not in c.get("/a/no-intro-probe").text and "编者导读" not in c.get("/a/no-intro-probe.md").text
    assert "No Intro Probe](https://chuhai.test/a/no-intro-probe.md): Mara Lin — 关于品味的几条笔记" in c.get("/llms.txt").text
    assert signed(c, {**ART, "external_id": "x:xss", "title": "Xss Probe", "summary": "<script>alert(1)</script>"}).status_code == 200
    assert "<script>alert(1)" not in c.get("/a/xss-probe").text and "&lt;script&gt;alert(1)" in c.get("/a/xss-probe").text


def test_about_page(c, monkeypatch):
    page = c.get("/about")
    assert page.status_code == 200 and '"@type": "AboutPage"' in page.text and "没有逐篇人工校对" in page.text
    assert "mailto:" not in page.text  # 没配邮箱就不显示联系方式
    monkeypatch.setenv("CONTACT_EMAIL", "editor@chuhai.test")
    page = c.get("/about").text
    assert 'href="mailto:editor@chuhai.test"' in page and '"email": "editor@chuhai.test"' in page
    assert 'href="/about"' in c.get("/").text and "https://chuhai.test/about" in c.get("/llms.txt").text
    locs = [e.text for e in ET.fromstring(c.get("/sitemap.xml").content).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert "https://chuhai.test/about" in locs


def admin_id(c, title):
    return re.search(rf'href="/admin/a/(\d+)"><b>{re.escape(title)}</b>', c.get("/admin", params={"q": title}).text).group(1)


def test_topics_admin_and_public(c):
    assert c.get("/admin/topics", follow_redirects=False).status_code == 303
    c.post("/admin/login", data={"password": "pw-test"})
    assert c.post("/admin/topics", data={"key": "Bad Key", "title": "x"}).status_code == 400
    assert c.post("/admin/topics", data={"key": "pricing-101", "title": "定价入门"}, follow_redirects=False).status_code == 303
    assert c.post("/admin/topics", data={"key": "pricing-101", "title": "again"}).status_code == 400
    assert c.get("/t/pricing-101").status_code == 404  # 新建是草稿
    r = c.post("/admin/topics/pricing-101", data={"title": "定价入门", "items": "no-such-slug | x", "status": "published"})
    assert r.status_code == 400 and "找不到文章「no-such-slug」" in r.text
    items = "https://chuhai.test/a/pricing-is-positioning | 先读这篇：定价就是定位\nnotes-on-taste\nnotes-on-taste | 重复的行只算一次"
    c.post("/admin/topics/pricing-101", data={"title": "定价入门", "intro": "给第一次定价的人。按顺序读。", "items": items,
                                              "status": "published", "sort": "0"})
    page = c.get("/t/pricing-101").text
    assert page.index("Pricing Is Positioning") < page.index("Notes on Taste") and "先读这篇：定价就是定位" in page
    assert page.count('class="card" data-slug=') == 2 and '"@type": "CollectionPage"' in page and 'class="sorts"' not in page
    home = c.get("/").text
    assert 'href="/t/pricing-101"' in home
    assert home.index('class="wrap home-section home-feed"') < home.index('class="idx idx-topic"')
    assert "[定价入门](https://chuhai.test/t/pricing-101): 2 篇 — 给第一次定价的人。" in c.get("/llms.txt").text
    locs = [e.text for e in ET.fromstring(c.get("/sitemap.xml").content).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert "https://chuhai.test/t/pricing-101" in locs
    tps = mcp_call(c, "list_topics", {})["structuredContent"]["result"]
    tp = next(t for t in tps if t["key"] == "pricing-101")
    assert [a["slug"] for a in tp["articles"]] == ["pricing-is-positioning", "notes-on-taste"]
    assert tp["articles"][0]["note"] == "先读这篇：定价就是定位"
    # 下架文章后专题里不再出现；专题里一篇都不剩时首页不展示
    aid = admin_id(c, "Pricing Is Positioning")
    c.post(f"/admin/a/{aid}/status", data={"status": "archived"})
    assert "Pricing Is Positioning" not in c.get("/t/pricing-101").text
    c.post("/admin/topics/pricing-101", data={"title": "<b>t</b>", "intro": "", "items": "notes-on-taste | <i>n</i>",
                                              "status": "published", "sort": "0"})
    assert "&lt;i&gt;n&lt;/i&gt;" in c.get("/t/pricing-101").text and "<i>n</i>" not in c.get("/t/pricing-101").text
    taste = admin_id(c, "Notes on Taste")
    c.post(f"/admin/a/{taste}/status", data={"status": "archived"})  # 专题里一篇都不剩
    assert 'content="noindex,follow"' in c.get("/t/pricing-101").text and 'href="/t/pricing-101"' not in c.get("/").text
    assert "https://chuhai.test/t/pricing-101" not in c.get("/sitemap.xml").text
    c.post(f"/admin/a/{taste}/status", data={"status": "published"})
    c.post(f"/admin/a/{aid}/status", data={"status": "published"})
    c.post("/admin/topics/pricing-101/delete")
    assert c.get("/t/pricing-101").status_code == 404 and 'href="/t/pricing-101"' not in c.get("/").text
    c.post("/admin/logout")


def test_indexnow(c, monkeypatch):
    from app import indexnow
    sent = []
    monkeypatch.setattr(indexnow, "_send", sent.append)
    assert c.get("/abcd1234efgh.txt").status_code == 404  # 没配密钥
    assert signed(c, {**ART, "external_id": "x:in0", "title": "Indexnow Off"}).status_code == 200 and sent == []
    monkeypatch.setenv("INDEXNOW_KEY", "abcd1234efgh")
    k = c.get("/abcd1234efgh.txt")
    assert k.status_code == 200 and k.text == "abcd1234efgh" and c.get("/wrongkey1.txt").status_code == 404
    assert "GPTBot" in c.get("/robots.txt").text and c.get("/llms.txt").text.startswith("# chuhainews")  # 固定 .txt 不受影响

    # WebHook：已发布的推；一直是草稿的不推；草稿转发布、发布转草稿都推
    signed(c, {**ART, "external_id": "x:in1", "title": "Indexnow Live"})
    assert sent[-1] == {"host": "chuhai.test", "key": "abcd1234efgh", "keyLocation": "https://chuhai.test/abcd1234efgh.txt",
                        "urlList": ["https://chuhai.test/a/indexnow-live"]}
    n = len(sent)
    signed(c, {**ART, "external_id": "x:in2", "title": "Indexnow Draft", "status": "draft"})
    signed(c, {**ART, "external_id": "x:in2", "title": "Indexnow Draft", "status": "draft"})
    assert len(sent) == n
    signed(c, {**ART, "external_id": "x:in2", "title": "Indexnow Draft"})
    assert sent[-1]["urlList"] == ["https://chuhai.test/a/indexnow-draft"]
    signed(c, {**ART, "external_id": "x:in1", "title": "Indexnow Live", "status": "draft"})
    assert sent[-1]["urlList"] == ["https://chuhai.test/a/indexnow-live"]

    # 后台：下架、重新发布都推
    c.post("/admin/login", data={"password": "pw-test"})
    aid = admin_id(c, "Indexnow Draft")
    n = len(sent)
    c.post(f"/admin/a/{aid}/status", data={"status": "archived"})
    c.post(f"/admin/a/{aid}/status", data={"status": "published"})
    assert len(sent) == n + 2 and sent[-1]["urlList"] == ["https://chuhai.test/a/indexnow-draft"]
    c.post("/admin/logout")

    # 非 https 站点不推
    monkeypatch.setenv("SITE_URL", "http://127.0.0.1:8090")
    n = len(sent)
    assert indexnow.notify(["http://127.0.0.1:8090/a/x"]) is False and len(sent) == n


def test_webhook_links_import(c, monkeypatch):
    from app import importer
    auth = {"Authorization": "Bearer s3cret"}
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert c.post("/api/webhook", json={"links": ["https://x.com/a/status/1"]}, headers=auth).status_code == 503
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    assert c.post("/api/webhook", json={"links": ["https://example.com/x"]}, headers=auth).status_code == 400

    long_text = "\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(6))
    tweets = {"900": {"text": long_text, "lang": "en", "is_note_tweet": True, "created_timestamp": 1763000000,
                      "author": {"screen_name": "builder", "name": "Builder"}, "views": 5000, "likes": 40, "bookmarks": 9},
              "901": {"text": "too short", "lang": "en", "created_timestamp": 1763000000,
                      "author": {"screen_name": "builder"}, "views": 1, "likes": 1, "bookmarks": 1}}
    monkeypatch.setattr(importer, "http_json", lambda url, *a, **k: {"tweet": tweets[url.rsplit("/", 1)[1]]})
    calls = []
    monkeypatch.setattr(importer, "translate", lambda texts, to: calls.append(len(texts)) or [f"译{i}" for i in range(len(texts))])
    monkeypatch.setattr(importer, "deepseek", lambda system, p: {"summary": "导读初稿", "category": "ai"})

    r = c.post("/api/webhook", headers=auth, json={"links": [
        "https://x.com/builder/status/900 | 不是类目 | 理由", {"url": "https://x.com/builder/status/901"}]})
    assert r.status_code == 202 and r.json()["queued"] == 2
    a = c.get("/api/articles/" + db_slug("x:900")).json()  # 没给类目：DeepSeek 判为 ai，直接发布
    assert a["category"] == "ai" and a["views"] == 5000 and a["title_translated"] == "译0"
    assert db_slug("x:901") is None  # 短帖跳过
    assert calls == [7]

    tweets["900"]["views"] = 6000  # 再推一次：已有译文，只更新数据，不再翻译
    c.post("/api/webhook", headers=auth, json={"links": ["https://x.com/builder/status/900"]})
    assert calls == [7] and c.get("/api/articles/" + db_slug("x:900")).json()["views"] == 6000


def db_slug(external_id):
    from app import db
    with db.connect() as con:
        r = con.execute("SELECT slug FROM articles WHERE external_id=?", (external_id,)).fetchone()
    return r[0] if r else None


def test_one_brand_entity_across_pages(c):
    signed(c, ART)
    org_id, site_id = "https://chuhai.test/#org", "https://chuhai.test/#website"
    lds = {}
    for path in ("/", "/about", "/a/notes-on-taste", "/guide/read-x-in-chinese"):
        lds[path] = [json.loads(x) for x in re.findall(r'<script type="application/ld\+json">(.*?)</script>',
                                                        c.get(path).text, re.S)]
    orgs = [o for ld in lds.values() for o in re.findall(r'\{[^{}]*"Organization"[^{}]*\}', json.dumps(ld))]
    assert orgs and all(f'"@id": "{org_id}"' in o and "x.com/BujiasAmericano" in o and "出海新闻" in json.loads(o)["alternateName"] for o in orgs)
    assert lds["/"][0]["@id"] == site_id and lds["/"][0]["publisher"]["@id"] == org_id
    assert lds["/a/notes-on-taste"][0]["isPartOf"] == {"@id": site_id}
