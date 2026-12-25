"""本地 Markdown → 单篇 WebHook JSON 草稿。无联网、翻译、推送或发布操作。"""
import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db, x_links  # noqa: E402
from app.importer import MIN_CHARS  # noqa: E402
from app.ingest import normalize, parse_block  # noqa: E402


def read_markdown(path):
    """首行 H1 为标题。保留段内换行、列表、链接、代码及图注，不经过 HTML 渲染。"""
    lines = path.read_text(encoding="utf-8-sig").strip().splitlines()
    if not lines or not lines[0].startswith("# ") or not (title := lines[0][2:].strip()):
        raise ValueError(f"{path} 首行需要 # 标题")
    blocks, paragraph = [], []

    def flush():
        if paragraph:
            blocks.append(("p", "\n".join(paragraph).strip(), ""))
            paragraph.clear()

    fence = ""
    for line in lines[1:]:
        s = line.strip()
        if fence:
            paragraph.append(line)
            if s.startswith(fence) and not s.strip(fence[0]):
                flush()
                fence = ""
        elif m := re.match(r"^(`{3,}|~{3,})", s):
            flush()
            fence = m[1]
            paragraph.append(line)
        elif not s:
            flush()
        elif re.match(r"^#{2,6}\s+", s) or "![" in s:
            flush()
            kind, text, src = parse_block(s)
            if "![" in s and (kind != "img" or s.count("![") != 1):
                raise ValueError("请将每张图片单独放一行，使用 ![图注](https://...)")
            blocks.append((kind, text, src))
        else:
            paragraph.append(line)
    if fence:
        raise ValueError("代码块没有结束标记")
    flush()
    return title, blocks


def convert(args):
    link = x_links.parse_source(args.source_url, handle=args.author)
    if link.handle.lower() != args.author.lstrip("@").lower():
        raise ValueError("来源链接与作者不一致")
    title, blocks = read_markdown(args.markdown)
    if sum(len(text) for kind, text, _ in blocks if kind != "img") < MIN_CHARS:
        raise ValueError(f"原文不足 {MIN_CHARS} 字符，请检查是否为完整文章")
    article = {"external_id": args.external_id or link.key, "source_url": link.url,
               "lang": args.lang, "category": args.category, "title": title,
               "author": {"handle": link.handle, "name": args.name}, "status": "draft",
               "summary": args.summary, "paragraphs": []}
    if args.published_at:
        if datetime.fromisoformat(args.published_at.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("published_at 需要时区")
        article["published_at"] = args.published_at
    cover = args.cover or next((src for k, _, src in blocks if k == "img"), "")
    if cover:
        article["cover"] = cover
    if args.translation:
        article["title_translated"], translated = read_markdown(args.translation)
        if len(translated) != len(blocks):
            raise ValueError("原文与译文段落数量不一致")
    for i, (kind, text, src) in enumerate(blocks):
        para = {"type": {"p": "paragraph", "h2": "heading", "img": "image"}[kind], "text": text}
        if kind == "img":
            para["src"] = src
        if args.translation:
            tk, tr, ts = translated[i]
            if tk != kind or ts != src or (text and not tr):
                raise ValueError(f"第 {i + 1} 段译文类型、图片地址或内容不匹配")
            para["translation"] = tr
        article["paragraphs"].append(para)

    # 离线只校验内置类目，不读取或修改站点数据库。
    normalize(article, category_keys=[key for key, *_ in db.DEFAULT_CATS])
    return {"articles": [article]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("markdown", type=Path)
    parser.add_argument("--translation", type=Path, help="段落结构一致的另一语言 Markdown")
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--author", required=True, help="原作者 X handle")
    parser.add_argument("--name", default="")
    parser.add_argument("--category", required=True)
    parser.add_argument("--lang", required=True, choices=["zh", "en"])
    parser.add_argument("--summary", default="")
    parser.add_argument("--cover")
    parser.add_argument("--published-at", help="带时区的原始发布时间")
    parser.add_argument("--external-id", help="旧稿必须使用后台核实的完整 ID")
    parser.add_argument("-o", "--output", type=Path, help="只创建新文件，默认写入 stdout")
    args = parser.parse_args(argv)
    try:
        data = json.dumps(convert(args), ensure_ascii=False, indent=2) + "\n"
        if len(data.encode()) > 5 * 1024 * 1024:
            raise ValueError("JSON 超过 WebHook 5 MiB 上限")
        if args.output:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(data)
        else:
            sys.stdout.write(data)
    except (OSError, ValueError) as e:
        parser.error(str(e))


if __name__ == "__main__":
    main()
