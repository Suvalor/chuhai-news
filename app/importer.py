"""链接导入：fxtwitter 取原文与指标 → DeepSeek 只出译文、导读和类目 → 走 ingest.publish 入库。

WebHook 收到 {"links": [...]} 时在后台调用 run()，直接发布；本地脚本 scripts/import_x.py 共用这里的取文与翻译函数。
DeepSeek 打不开链接，取文只靠 fxtwitter（免费、非官方）。
"""
import json
import os
import re
import threading
import urllib.request
from datetime import datetime, timezone
from functools import lru_cache

from . import db, x_links
from .ingest import BatchError, normalize, publish, source_counts

MIN_CHARS = 1500  # 原文少于这个字符数不算长文，跳过

UA = {"User-Agent": "chuhainews-import/1.0"}
SYSTEM_TRANSLATE = (
    "你是 chuhainews 的译者。把 items 数组里的每一项译成目标语言（to: zh = 简体中文，en = English）。"
    "规则：逐项翻译，输出项数和顺序与输入完全一致；只输出译文，不输出原文；保留数字、金额、专有名词、产品名、@用户名和链接；"
    "以「• 」或「1. 」这类序号开头的项保留该前缀；语气口语化，不加译者注。"
    '只输出 JSON：{"items": ["译文", ...]}')
SYSTEM_SUMMARY = (
    "你是 chuhainews 编辑部。读下面的长文，用简体中文写编者导读初稿：2～3 句，80～200 字，"
    "写作者的核心判断，以及它对做出海或 AI 实操的人意味着什么。不要写「本文介绍了」，不用冒号引出结论。"
    "再从 categories（key → 名称）里选一个最贴切的类目 key。"
    '只输出 JSON：{"summary": "...", "category": "key"}')


def http_json(url, data=None, headers=None, timeout=60):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={**UA, **({"Content-Type": "application/json"} if body else {}),
                                                         **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def article_paras(art):
    """X Article（Draft.js 块）→ [(kind, text, src)]。小标题→h2，列表加「• 」/序号，atomic 里的图片→img。"""
    content = art["content"]
    em = content.get("entityMap") or {}
    em = {str(e["key"]): e["value"] for e in em} if isinstance(em, list) else em
    imgs = {str(m.get("media_id")): (m.get("media_info") or {}).get("original_img_url") for m in art.get("media_entities") or []}
    out, n = [], 0
    for b in content["blocks"]:
        kind, text = b.get("type"), (b.get("text") or "").strip()
        n = n + 1 if kind == "ordered-list-item" else 0
        if kind == "atomic":
            for r in b.get("entityRanges") or []:
                v = em.get(str(r.get("key"))) or {}
                if not v:
                    raise ValueError("Article 缺少嵌入内容")
                if v.get("type") != "MEDIA":
                    continue
                items = (v.get("data") or {}).get("mediaItems") or []
                if not items:
                    raise ValueError("Article 图片列表为空")
                for it in items:
                    src = imgs.get(str(it.get("mediaId")))
                    if not src or not src.startswith("https://"):
                        raise ValueError("Article 图片缺失或不是 HTTPS 链接")
                    out.append(("img", "", src))
        elif text:
            if kind.startswith("header"):
                out.append(("h2", text, ""))
            else:
                out.append(("p", f"{n}. {text}" if n else "• " + text if kind == "unordered-list-item" else text, ""))
    return out


def note_paras(t):
    text = re.sub(r"\s*https://t\.co/\w+\s*$", "", t.get("text") or "")
    out = [("p", p.strip(), "") for p in re.split(r"\n\s*\n", text) if p.strip()]
    photos = [m["url"] for m in (t.get("media") or {}).get("all") or [] if m.get("type") == "photo"]
    return out + [("img", "", u) for u in photos if u.startswith("https://")]


def note_title(text, limit=110):
    first = (text or "").strip().split("\n")[0]
    s = re.split(r"(?<=[.!?。！？])\s", first, maxsplit=1)[0]
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0] + "…"
def deepseek(system, payload, timeout=600):
    r = http_json("https://api.deepseek.com/chat/completions", {
        "model": os.getenv("DEEPSEEK_MODEL", "deepseek-flash"), "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]},
        {"Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"]}, timeout=timeout)
    # 模型偶尔在 JSON 后面多吐内容（线上见过 "Extra data"），只取第一个对象
    return json.JSONDecoder().raw_decode(r["choices"][0]["message"]["content"].strip())[0]


def chunks(items, max_items=60, max_chars=8000):
    cur, size = [], 0
    for i, s in enumerate(items):
        if cur and (len(cur) >= max_items or size + len(s) > max_chars):
            yield cur
            cur, size = [], 0
        cur.append(i)
        size += len(s)
    if cur:
        yield cur


def translate(texts, to, call=deepseek):
    """逐项翻译；空串不送。每批返回条数必须与输入一致，不一致重试两次后报错。"""
    out = [""] * len(texts)
    todo = [i for i, s in enumerate(texts) if s.strip()]
    for part in chunks([texts[i] for i in todo]):
        src = [texts[todo[j]] for j in part]
        for attempt in range(3):
            got = call(SYSTEM_TRANSLATE, {"to": to, "items": src}).get("items")
            if isinstance(got, list) and len(got) == len(src) and all(isinstance(x, str) and x.strip() for x in got):
                break
            if attempt == 2:
                raise ValueError(f"译文条数对不上或内容为空（送 {len(src)} 条，回 {len(got) if isinstance(got, list) else '非数组'}）")
        for j, s in zip(part, got):
            out[todo[j]] = s.strip()
    return out

# ---------- 组装 ----------

def fetch(link):
    """只对已解析的帖子 ID 请求详情，独立验证作者和文章，避免取到分享文案。"""
    if not link.xid:
        raise ValueError("Article 尚未定位原帖")
    path = f"2/status/{link.xid}" if link.article_id else f"{link.handle}/status/{link.xid}"
    try:
        data = http_json(f"https://api.fxtwitter.com/{path}")
    except OSError as e:
        raise ValueError(f"无法读取 FxEmbed 帖子详情，{x_links.FALLBACK}") from e
    t = data.get("status" if link.article_id else "tweet")
    if data.get("code", 200) != 200 or not isinstance(t, dict) or not t or str(t.get("id", link.xid)) != link.xid:
        raise ValueError(f"FxEmbed 未返回对应帖子，{x_links.FALLBACK}")
    art = t.get("article")
    if link.article_id:
        author = (t.get("author") or {}).get("screen_name") or ""
        if ("id" not in t or not isinstance(art, dict) or str(art.get("id")) != link.article_id
                or author.lower() != link.handle.lower()):
            raise ValueError(f"帖子、作者或 Article ID 不符，{x_links.FALLBACK}")
    if art is not None:
        blocks = (art.get("content") or {}).get("blocks")
        if not (art.get("title") or "").strip() or not isinstance(blocks, list) or not blocks:
            raise ValueError(f"Article 缺少标题或正文块，{x_links.FALLBACK}")
    elif re.search(r"(?:x|twitter)\.com/i/article/[0-9]+", t.get("text") or "") and not t.get("is_note_tweet"):
        raise ValueError(f"分享帖没有 Article 正文，{x_links.FALLBACK}")
    return t


def metrics(t):
    return source_counts({"views": t.get("views"), "likes": t.get("likes"), "saves": t.get("bookmarks")})


def assemble(t, url):
    """fxtwitter 帖子 → (WebHook 载荷初稿, 段落, 报告信息)。external_id、类目、导读、状态由调用方填。"""
    art = t.get("article")
    paras = article_paras(art) if art else note_paras(t)
    info = {"kind": "Article" if art else "长帖" if t.get("is_note_tweet") else "短帖",
            "chars": sum(len(p[1]) for p in paras), "paras": len(paras), "images": sum(p[0] == "img" for p in paras)}
    payload = {
        "source_url": url, "lang": "zh" if (t.get("lang") or "").startswith("zh") else "en",
        "title": (art or {}).get("title") or note_title(t.get("text")), "title_translated": "",
        "author": {"handle": t["author"]["screen_name"], "name": t["author"].get("name", "")},
        "paragraphs": [{"type": {"h2": "heading", "img": "image"}.get(k, "paragraph"), "text": s, "translation": "",
                        **({"src": src} if k == "img" else {})} for k, s, src in paras],
        "published_at": datetime.fromtimestamp(t["created_timestamp"], timezone.utc).isoformat(),
        "cover": ((art or {}).get("cover_media") or {}).get("media_info", {}).get("original_img_url")
        or next((p[2] for p in paras if p[0] == "img"), ""),
        **metrics(t)}
    return {k: v for k, v in payload.items() if v is not None}, paras, info


def fill_translation(payload, paras):
    """补全文译文；缺导读或类目时，再调一次 DeepSeek 出导读初稿和类目（只填空着的那项）。"""
    got = translate([payload["title"]] + [p[1] for p in paras], "en" if payload["lang"] == "zh" else "zh")
    payload["title_translated"] = got[0]
    for para, tr in zip(payload["paragraphs"], got[1:]):
        para["translation"] = tr
    if not payload.get("summary") or not payload.get("category"):
        body = "\n\n".join(p[1] for p in paras if p[0] != "img")[:12000]
        r = deepseek(SYSTEM_SUMMARY, {"title": payload["title"], "text": body,
                                      "categories": {c["key"]: c["zh"] for c in db.categories()}})
        payload["summary"] = payload.get("summary") or str(r.get("summary") or "").strip()[:600]
        payload["category"] = payload.get("category") or str(r.get("category") or "").strip()


# ---------- WebHook 链接导入（站内后台跑） ----------

def parse_links(items):
    """验证整批，再按输入类型和 ID 去重。跨类型去重在解析出帖子 ID 后进行。"""
    if not isinstance(items, list) or not 0 < len(items) <= 100:
        raise ValueError("links 必须是 1–100 条")
    keys, links = set(db.category_keys()), {}
    for i, item in enumerate(items):
        try:
            link = x_links.parse_item(item, keys)
        except ValueError as e:
            raise ValueError(f"links[{i}] {e}") from e
        links.setdefault(link.key, link)
    return list(links.values())


def existing(link, t):
    """先找承载帖（含旧 external_id 和草稿），再查同作者的 Article。编辑稿也可能引用同一 URL。"""
    aid = str((t.get("article") or {}).get("id") or "")
    with db.connect() as con:
        rows = con.execute(
            "SELECT id, source_url, external_id, author FROM articles WHERE external_id IN (?, ?) "
            "OR source_url LIKE ? OR (? != '' AND source_url LIKE ?)",
            (f"x:{link.xid}", f"x:article:{aid}", f"%/status/{link.xid}%", aid, f"%/i/article/{aid}%")
        ).fetchall()
    match = x_links.match_existing(rows, link, t)
    return db.get_article(id=match["id"], include_unpublished=True) if match else None


def import_one(link, t, base):
    url, cat = link.url, link.category
    old = existing(link, t)
    if old and (old["has_trans"] or old["editor_take"] or old["status"] == "archived"):
        db.refresh_counts(old["id"], metrics(t))
        db.log_webhook(True, 200, f"Import：{url} 只更新数据", [old["external_id"]])
        return
    payload, paras, info = assemble(t, url)
    if info["chars"] < MIN_CHARS:
        raise ValueError(f"原文 {info['chars']} 字符，低于 {MIN_CHARS}")
    if old:
        payload["source_url"] = old["source_url"] or url
    payload.update(external_id=old["external_id"] if old else f"x:{link.xid}", category=cat or (old or {}).get("cat", ""),
                   summary=(old or {}).get("summary", ""), status=(old or {}).get("status", "published"))
    normalize({**payload, "category": payload["category"] or db.category_keys()[0]})
    fill_translation(payload, paras)
    publish([payload], base, via="Import")


_lock = threading.Lock()


def run(links, base):
    """同一时间只跑一批。逐篇失败写日志；队列在进程内，重启后可重推。"""
    with _lock:
        # 同批同作者只读一次列表页，详情与指标不缓存。
        profile_page = lru_cache(maxsize=16)(http_json)
        seen = set()
        for link in links:
            try:
                link = x_links.resolve(link, profile_page)
                if link.xid in seen:
                    db.log_webhook(True, 200, f"Import：{link.url} 同批原帖重复，跳过", [f"x:{link.xid}"])
                    continue
                import_one(link, fetch(link), base)
                seen.add(link.xid)
            except BatchError:
                pass  # publish 已写日志
            except ValueError as e:
                db.log_webhook(False, 422, f"Import：{link.url} 跳过：{e}")
            except Exception as e:
                db.log_webhook(False, 500, f"Import：{link.url} 失败：{e}")
