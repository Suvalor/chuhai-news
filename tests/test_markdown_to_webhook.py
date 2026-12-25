import json
import urllib.request

import jsonschema
import pytest

from app import db, ingest
from scripts.markdown_to_webhook import main


@pytest.fixture
def sample(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "unused.db")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: pytest.fail("network access"))
    md = tmp_path / "article.md"
    md.write_text("# 原始标题\n## 开篇\n" + "完整原文" * 375 +
                  "\n![图片](https://example.org/image.jpg)\n• 第一项\n• 末项\n\n~~~\n## 代码\n\nend\n~~~")
    return [str(md), "--author", "@writer", "--source-url", "https://x.com/i/article/123?ref=test",
            "--lang", "zh", "--category", "create", "--published-at", "2026-11-25T23:37:23Z"]


def test_offline_draft_round_trip(sample, capsys):
    main(sample)
    data = json.loads(capsys.readouterr().out)
    jsonschema.validate(data, ingest.SCHEMA)
    a, = data["articles"]
    assert a["external_id"] == "x:article:123" and a["source_url"] == "https://x.com/i/article/123"
    assert not set(a).intersection({"views", "likes", "saves", "title_translated"})
    assert not db.DB_PATH.exists()
    db.init()
    d = ingest.normalize(a)
    assert d["status"] == "draft" and d["title"] == "原始标题" and d["author"]["handle"] == "writer"
    assert d["paras"] == [["开篇", "", "h2"], ["完整原文" * 375, ""],
                          ["图片", "", "img", d["cover"]], ["• 第一项\n• 末项", ""],
                          ["~~~\n## 代码\n\nend\n~~~", ""]]


def test_paired_translation_and_explicit_id(sample, tmp_path):
    tr, out = tmp_path / "translation.md", tmp_path / "draft.json"
    tr.write_text("# Title\n## Intro\nText\n![caption](https://example.org/image.jpg)\nList\n\nCode")
    args = sample + ["--translation", str(tr), "--external-id", "legacy:x:99", "-o", str(out)]
    main(args)
    a, = json.loads(out.read_text())["articles"]
    assert a["external_id"] == "legacy:x:99" and a["title_translated"] == "Title"
    assert [p["translation"] for p in a["paragraphs"]] == ["Intro", "Text", "caption", "List", "Code"]
    with pytest.raises(SystemExit):
        main(args)  # no overwrite


@pytest.mark.parametrize("defect", ["short", "title", "image", "time", "translation", "category", "author", "fence"])
def test_fail_before_output(sample, tmp_path, defect):
    md, out = tmp_path / "article.md", tmp_path / "bad.json"
    if defect == "short":
        md.write_text("# Title\n" + "a" * 1499)
    elif defect == "title":
        md.write_text("正文" * 800)
    elif defect == "image":
        md.write_text(md.read_text().replace("https:", "http:"))
    elif defect == "time":
        sample.extend(["--published-at", "2026-11-25"])
    elif defect == "translation":
        tr = tmp_path / "translation.md"
        tr.write_text("# Title\nonly one")
        sample.extend(["--translation", str(tr)])
    elif defect == "category":
        sample.extend(["--category", "missing"])
    elif defect == "author":
        sample.extend(["--source-url", "https://x.com/other/status/123"])
    elif defect == "fence":
        md.write_text(md.read_text() + "\n~~~")
    with pytest.raises(SystemExit):
        main([*sample, "-o", str(out)])
    assert not out.exists()
