"""文章评分：DeepSeek 按四项打分并给出扣分与推荐原因，服务器核算总分。

四项满分合计 70（不评个人匹配度），折算成百分制。低于 70 不上首页，低于 40 下架（archived），
已写编辑深度拆解的文章除外。
补打存量文章：python -m app.score（只打未评分的），python -m app.score --all（全部重打）。
"""
import json
import os
import sys
import threading

from . import db, indexnow

DIMS = {"density": 20, "scarcity": 20, "practical": 15, "logic": 15}
PENALTIES = {"ai": 20, "emotion": 10, "ad": 15}
HOME_MIN, KEEP_MIN = 70, 40
MAX_CHARS = 30000

SYSTEM = (
    "你是严苛的 X（Twitter）长文评审官，帮读者判断一篇文章是真干货还是流量垃圾。不给人情分，不和稀泥。\n"
    "按下面四项打分（整数）：\n"
    "density 信息密度 0-20：干货与水分的比例。每段都有实质信息得高分；靠情绪铺垫、车轱辘话凑字数得低分。\n"
    "scarcity 稀缺性与一手度 0-20：是否为作者亲历复盘、独家数据、反直觉洞察。二手搬运、热点拼凑或明显 AI 洗稿给 5 分以下。\n"
    "practical 可复用/实操性 0-15：是否给出具体步骤、工具、框架或可验证的结论。只有正确但无用的大道理给低分。\n"
    "logic 逻辑与诚实度 0-15：论证是否严谨，是否坦诚局限。严重幸存者偏差、以偏概全或强行归因给低分。\n"
    "发现毒点再扣分，没有就不扣：ai = AI 味/洗稿味过重（满屏排比、空洞总结、翻译腔）10-20；"
    "emotion = 情绪煽动/贩卖焦虑（标题党、制造恐慌、刻意引战）10；ad = 软广/引流钩子（铺垫只为卖课、推付费群或带货）15。\n"
    "每项点评一句话，短、准、狠，直指原文的具体问题或亮点。"
    "reason 写推荐或不推荐的原因，1-2 句；takeaway 用一句话说完这篇文章真正有价值的核心，毫无价值就写「无实质内容」。全部用简体中文。\n"
    "slug 是例外：用 3-8 个英文单词概括文章主题，做网址用。\n"
    '只输出 JSON：{"density": {"score": 0, "comment": ""}, "scarcity": {...}, "practical": {...}, "logic": {...}, '
    '"penalties": [{"type": "ai|emotion|ad", "points": 10, "reason": ""}], "reason": "", "takeaway": "", "slug": ""}')


def grade(total):
    return "S" if total >= 85 else "A" if total >= 70 else "B" if total >= 50 else "C"


def tally(raw):
    """模型输出 → 校验过的结果。分项截到上限，扣分只认三类；总分由服务器算，不信模型。"""
    dims = {}
    for k, top in DIMS.items():
        v = raw.get(k) or {}
        dims[k] = {"score": min(top, max(0, int(v.get("score", 0)))), "comment": str(v.get("comment", ""))[:200]}
    pens = [{"type": p["type"], "points": min(PENALTIES[p["type"]], max(0, int(p.get("points", 0)))),
             "reason": str(p.get("reason", ""))[:200]}
            for p in raw.get("penalties") or [] if isinstance(p, dict) and p.get("type") in PENALTIES]
    raw_total = sum(d["score"] for d in dims.values()) - sum(p["points"] for p in pens)
    total = round(raw_total * 100 / sum(DIMS.values()))  # 满分 70 折算成百分；扣分可以扣到负分
    return {"score": total, "grade": grade(total), "dims": dims, "penalties": pens,
            "reason": str(raw.get("reason", ""))[:300], "takeaway": str(raw.get("takeaway", ""))[:300],
            "slug": db.slugify(str(raw.get("slug") or ""))}


def article_text(d):
    lines = [d["title"], d.get("summary", "")] + [p[0] for p in d["paras"] if len(p) < 3 or p[2] != "img"]
    return "\n".join(s for s in lines if s)[:MAX_CHARS]


def rate(d):
    """给一篇已校验的文章打分；没配 DEEPSEEK_API_KEY 或调用失败返回 None（文章照常入库，不评分）。"""
    if not os.getenv("DEEPSEEK_API_KEY"):
        return None
    from .importer import deepseek  # importer 依赖 ingest，放到这里避免循环导入
    for attempt in range(2):  # 线上约一成回复 JSON 不合法，重试一次
        try:
            return tally(deepseek(SYSTEM, {"article": article_text(d)}, timeout=60))
        except Exception as e:  # 评分失败不能挡住发布
            err = e
    db.log_webhook(False, 502, f"评分失败（{d['external_id']}）：{err}")
    return None


def apply(d, s):
    """把评分写进入库数据；低于 KEEP_MIN 的已发布文章改成下架。"""
    if s:
        d["score"], d["score_detail"] = s["score"], json.dumps(s, ensure_ascii=False)
        d["slug_hint"] = s.get("slug", "")  # 只在新建且标题生成不出英文 slug 时用
        if s["score"] < KEEP_MIN and d.get("status", "published") == "published" and not _edited(d):
            d["status"] = "archived"
    return d


def _edited(d):
    """编辑部写过深度拆解的文章不因低分自动下架；webhook 重推不带 editor_take，所以也查库里的。"""
    if (d.get("editor_take") or "").strip():
        return True
    if not d.get("external_id"):
        return False
    with db.connect() as con:
        row = con.execute("SELECT editor_take FROM articles WHERE external_id=?", (d["external_id"],)).fetchone()
    return bool(row and row["editor_take"].strip())


_lock = threading.Lock()


def backfill(everything=False, base=None):
    if not _lock.acquire(blocking=False):  # 后台按钮连点时只跑一份
        db.log_webhook(False, 409, "评分：已有补打分在运行，这次跳过")
        return
    try:
        _backfill(everything, base)
    finally:
        _lock.release()


def _backfill(everything, base):
    base = base or os.getenv("SITE_URL", "").rstrip("/")
    rows = [a for a in db.list_articles(status=None, limit=100000, with_body=True)
            if a["status"] != "draft" and (everything or a.get("score") is None)]
    done, archived = 0, []
    for a in rows:
        if not (s := rate(a)):
            continue
        was = a["status"]
        apply(a, s)
        db.update_article(a["id"], {k: a[k] for k in ("score", "score_detail", "status")})
        done += 1
        if was == "published" and a["status"] == "archived":
            archived.append(f"{base}/a/{a['slug']}")
        print(f"{s['score']:>4} {s['grade']} {a['status']:<9} {a['slug']}", flush=True)
    indexnow.notify(archived)
    msg = f"评分：补打完成 {done}/{len(rows)} 篇，下架 {len(archived)} 篇" + "".join(f"\n{u}" for u in archived)
    db.log_webhook(done == len(rows), 200, msg)
    print(msg)


if __name__ == "__main__":
    db.init()
    backfill(everything="--all" in sys.argv)
