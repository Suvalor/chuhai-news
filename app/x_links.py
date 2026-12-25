"""X 来源标识。Article ID 只用于核对，不能拿去查 status 或当成帖子指标的来源。"""
import os
import re
from dataclasses import dataclass, replace
from urllib.parse import urlencode

_HANDLE = r"[a-zA-Z0-9_]{1,15}"
_ID = r"[0-9]{1,20}"
_DOMAIN = r"(?:https?://)?(?:(?:www|mobile)\.)?(?:x|twitter)\.com/"
_SUFFIX = r"/?(?:[?#]\S*)?"
_STATUS = re.compile(_DOMAIN + rf"({_HANDLE})/status/({_ID})" + _SUFFIX, re.I | re.ASCII)
_ARTICLE = re.compile(_DOMAIN + rf"i/article/({_ID})" + _SUFFIX, re.I | re.ASCII)
FALLBACK = "请提供已核实的 status_url，或用 Markdown 转整篇 JSON"


@dataclass(frozen=True)
class XLink:
    handle: str
    xid: str = ""
    article_id: str = ""
    category: str = ""

    @property
    def url(self):
        if self.article_id:
            return f"https://x.com/i/article/{self.article_id}"
        return f"https://x.com/{self.handle}/status/{self.xid}"

    @property
    def key(self):
        return f"x:article:{self.article_id}" if self.article_id else f"x:{self.xid}"


def parse_source(url, *, handle="", status_url="", category=""):
    url = url.strip() if isinstance(url, str) else ""
    if m := _STATUS.fullmatch(url):
        if status_url:
            raise ValueError("status_url 仅用于 Article 链接")
        return XLink(*m.groups(), category=category)
    if not (m := _ARTICLE.fullmatch(url)):
        raise ValueError("需要公开 x.com/<用户>/status/<ID> 或 x.com/i/article/<ID>，不接受编辑链接")
    status = _STATUS.fullmatch(status_url.strip()) if isinstance(status_url, str) else None
    if status_url and not status:
        raise ValueError("status_url 需要公开帖子链接")
    # 裸 Article URL 没有作者。默认只在本站公开账号中查找，绝不按标题或时间猜测。
    handle = handle or (status[1] if status else os.getenv("X_ARTICLE_HANDLE", "BujiasAmericano"))
    if not isinstance(handle, str) or not re.fullmatch("@?" + _HANDLE, handle.strip()):
        raise ValueError("Article 需要有效的作者 handle")
    handle = handle.strip().lstrip("@")
    if status and handle.lower() != status[1].lower():
        raise ValueError("handle 与 status_url 作者不一致")
    return XLink(handle, status[2] if status else "", m[1], category)


def parse_item(item, keys):
    if isinstance(item, dict):
        cat = item.get("category")
        return parse_source(item.get("url"), handle=item.get("handle"), status_url=item.get("status_url"),
                            category=cat.strip() if isinstance(cat, str) and cat.strip() in keys else "")
    if not isinstance(item, str):
        raise ValueError("需要链接字符串或 {url, category}")
    url, *parts = (s.strip() for s in re.split(r"[|\t]", item))
    cat = next((s for s in parts if s in keys), "")
    handle = next((s for s in parts if re.fullmatch("@" + _HANDLE, s)), "")
    return parse_source(url, category=cat, handle=handle)


def resolve(link, get_json):
    """用 v2 作者文章列表找承载帖。列表常只有 preview，连发布时间也可能是 1970 年。"""
    if link.xid:
        return link
    url = f"https://api.fxtwitter.com/2/profile/{link.handle}/articles"
    cursor, seen = "", set()
    for _ in range(3):
        try:
            page = get_json(url + ("?" + urlencode({"cursor": cursor}) if cursor else ""), timeout=15)
        except OSError as e:
            raise ValueError(f"无法读取 FxEmbed 作者文章列表，{FALLBACK}") from e
        if page.get("code", 200) != 200 or not isinstance(page.get("results"), list):
            raise ValueError(f"FxEmbed 作者文章列表不可用，{FALLBACK}")
        for post in page["results"]:
            if str((post.get("article") or {}).get("id")) != link.article_id:
                continue
            xid = str(post.get("id"))
            if re.fullmatch(_ID, xid):
                return replace(link, xid=xid)
        cursor = (page.get("cursor") or {}).get("bottom")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    raise ValueError(f"在 @{link.handle} 的文章列表中未找到对应原帖，{FALLBACK}")


def match_existing(rows, link, tweet):
    """在本地库或站点文章列表中优先匹配帖子，不能仅凭文章链接覆盖另一位作者的编辑稿。"""
    status_key = f"x:{link.xid}"
    aid = str((tweet.get("article") or {}).get("id") or "")
    author = tweet["author"]["screen_name"].lower()
    posts, articles = [], []
    for row in rows:
        eid = row["external_id"] if "external_id" in row.keys() else ""
        src = row["source_url"] or ""
        if eid == status_key or ((m := _STATUS.fullmatch(src)) and m[2] == link.xid):
            posts.append(row)
        elif aid and (eid == f"x:article:{aid}" or ((m := _ARTICLE.fullmatch(src)) and m[1] == aid)):
            handle = row["author"]
            if isinstance(handle, dict):
                handle = handle["handle"]
            if handle.lower() == author:
                articles.append(row)
    matches = posts or articles
    if len(matches) > 1:
        raise ValueError("多篇现有文章匹配同一来源，请人工核对 external_id")
    if not matches:
        return None
    row = matches[0]
    # 同一篇文章可能被其他帖子再次引用，不能用后者替换已绑定的原帖指标。
    if not posts and "external_id" in row.keys() and re.fullmatch(r"x:[0-9]+", row["external_id"]):
        raise ValueError("Article 已绑定其他帖子，请核实原帖 ID")
    return row
