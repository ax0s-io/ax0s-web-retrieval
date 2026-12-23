"""Reads that report `ok` but changed, dropped or mislabelled the page's data."""

import json

import pytest

from conftest import SITE, page
from retrieval import content, urls


def ld(*nodes):
    return f"<script type='application/ld+json'>{json.dumps({'@graph': list(nodes)})}</script>"


@pytest.mark.parametrize("charset", ["iso-8859-1", "latin-1", "us-ascii"])
def test_latin1_label_means_windows_1252(charset):
    # WHATWG Encoding: these labels all decode as windows-1252 in every browser.
    assert content.decode_html(b"<p>\x80 \x93q\x94</p>", f"text/html; charset={charset}") == "<p>€ “q”</p>"


@pytest.mark.parametrize("ctype,body", [
    ("text/plain; charset=shift_jis", "日本語のテキスト".encode("shift_jis")),
    ("text/csv; charset=windows-1252", "price,€5".encode("cp1252")),
    ("text/plain; charset=utf-16", "hello world".encode("utf-16")),
])
def test_non_html_text_honours_its_charset(web, svc, ctype, body):
    want = body.decode(ctype.partition("charset=")[2])
    assert svc().get(web.add("/t", body, ctype))["content"] == want


def test_unknown_python_codec_falls_back(web, svc):
    assert svc().get(web.add("/u", page(), "text/html; charset=undefined"))["outcome"] == "ok"


def test_json_with_a_byte_order_mark(web, svc):
    assert "\ufeff" not in svc().get(web.add("/j", b'\xef\xbb\xbf{"a": 1}', "application/json"))["content"]


@pytest.mark.parametrize("body,ctype,kind", [
    (b"%PDF-1.7 garbage", "application/pdf", "malformed_content"),
    (b"\x00\x01\x02" * 100, "application/octet-stream", "unsupported_content"),
])
def test_malformed_binary_fails_only_itself(web, svc, body, ctype, kind):
    assert svc().get(web.add("/b", body, ctype))["error"]["kind"] == kind


@pytest.mark.parametrize("body", [b"", b"<", b"<html", b"\xff\xfe<html>", b"<html>" + b"\0" * 5000, b"<table>" * 500 + b"<p>text here"])
def test_malformed_html_never_becomes_an_internal_error(web, svc, body):
    doc = svc().get(web.add("/m", body))
    assert (doc.get("error") or {}).get("kind") != "internal_error"


def test_windows_of_one_snapshot_join_to_the_same_text(web, svc):
    text = "\n\n".join(f"## Part {i}\n\n" + f"word{i} " * 200 for i in range(20))
    url, s = web.add("/long", text.encode(), "text/plain"), svc()
    parts, hashes, off = [], set(), 0
    while off is not None:
        doc = s.get(url, max_chars=1700, offset=off)
        parts.append(doc["content"])
        hashes.add(doc["content_sha256"])
        off = doc.get("next_offset")
    assert "".join(parts) == text.strip() and len(hashes) == 1 and web.hits["/long"] == 1


def test_native_markdown_keeps_code_indentation(web, svc):
    code = "```python\ndef f(x):\n    a = x\n\n    return a\n```"
    url = web.add("/md", f"# T\n\nSome text about this function, long enough to be cleaned.\n\n{code}\n\nMore text at the end of the document.".encode(), "text/markdown")
    assert code in svc().get(url)["content"]


def test_native_markdown_keeps_prose_between_json_examples(web, svc):
    md = '# API\n\nIntro\n\n```json\n{"a": 1}\n```\n\nIMPORTANT PROSE\n\n```json\n{"@type": "Thing"}\n```\n\nEnd'
    assert "IMPORTANT PROSE" in svc().get(web.add("/md", md.encode(), "text/markdown"))["content"]


def test_percent_escapes_that_are_not_utf8_survive():
    assert urls.normalize("http://a.example/?q=caf%E9") != urls.normalize("http://a.example/?q=caf%E8")


def test_two_legacy_encoded_urls_do_not_share_a_cache_entry(web, svc):
    web.add("/s?q=caf%E9", b"page one", "text/plain")
    web.add("/s?q=caf%E8", b"page two", "text/plain")
    s = svc()
    assert [s.get(SITE + f"/s?q=caf%E{n}").get("content") for n in (9, 8)] == ["page one", "page two"]


def test_keyless_query_is_not_rewritten():
    assert urls.normalize("http://a.example/file?raw") == "http://a.example/file?raw"


PAGE_WITH_META = ('<html><head><title>T</title><script type="application/ld+json">%s</script></head><body><article><p>'
                  + "Enough plain words for an article. " * 20 + "</p></article></body></html>")


@pytest.mark.parametrize("body", [b'{"emoji": "\\ud83d"}', b"[" * 100_000 + b"]" * 100_000], ids=["lone-surrogate", "deep"])
def test_odd_json_is_still_readable(web, svc, body):
    assert svc().get(web.add("/j", body, "application/json"))["outcome"] == "ok"


def test_half_an_emoji_in_metadata_can_be_encoded(web, svc):
    page = PAGE_WITH_META % r'{"@type": "Article", "author": {"name": "Ann \ud83d"}, "datePublished": "2024-01-01"}'
    out = svc().get(web.add("/a", page.encode()))
    json.dumps(out, ensure_ascii=False).encode()
    assert out["author"] == "Ann ?"


def test_json_values_are_not_changed(web, svc):
    out = svc().get(web.add("/j", b'{"id": 1.00000000000000000001, "k": 1, "k": 2}', "application/json"))["content"]
    assert "1.00000000000000000001" in out and out.count('"k"') == 2


def test_leading_empty_tsv_cell_is_kept(web, svc):
    out = svc().get(web.add("/t.tsv", b"\tQ1\tQ2\nrevenue\t1\t2\n", "text/tab-separated-values"))["content"]
    assert out.splitlines()[0] == "\tQ1\tQ2"


def test_published_at_comes_from_the_article_not_another_graph_node(web, svc):
    head = ld({"@type": "NewsArticle", "datePublished": "2026-03-01", "author": {"name": "Ann"}},
              {"@type": "VideoObject", "uploadDate": "2019-01-01", "author": {"name": "Bob"}})
    doc = svc().get(web.add("/a", page(head=head)))
    assert (doc["published_at"], doc["author"]) == ("2026-03-01", "Ann")


def test_a_masthead_clock_is_not_a_publication_date(web, svc):
    body = page().replace(b"<body>", b"<body><header><time datetime='2026-11-02'>Today</time></header>")
    assert svc().get(web.add("/a", body))["published_at"] is None


def test_extract_says_when_lists_were_cut(web, svc):
    url = web.add("/l", page("<ul>" + "".join(f"<li>{i}</li>" for i in range(300)) + "</ul>"))
    s = svc()
    out = s.run(s.extract(url, fields={"x": "li"}))
    assert len(out["fields"]["x"]) == 300 or "warning" in out or "truncated" in out


def test_extract_says_when_table_rows_were_cut(web, svc):
    url = web.add("/t", page("<table>" + "".join(f"<tr><td>{i}</td></tr>" for i in range(300)) + "</table>"))
    s = svc()
    out = s.run(s.extract(url, tables=True))
    assert len(out["tables"][0]["rows"]) == 300 or "warning" in out or out["tables"][0].get("truncated")


def test_nested_tables_stay_apart(web, svc):
    url = web.add("/n", page("<table><tr><td>a</td><td><table><tr><td>in1</td><td>in2</td></tr></table></td><td>z</td></tr></table>"))
    s = svc()
    assert len(s.run(s.extract(url, tables=True))["tables"][0]["rows"][0]) == 3


def test_extract_warnings_give_the_totals(web, svc):
    items = "<ul>" + "".join(f"<li>{i}</li>" for i in range(300)) + "</ul>" + "<table><tr><td>1</td></tr></table>" * 12
    s = svc()
    out = s.run(s.extract(web.add("/t", page(items)), fields={"x": "li", "t": "h1"}, tables=True))
    assert out["truncated"] and out["warning"] == "x: 300 matches, first 200 returned; 12 tables, first 10 returned"
    assert "truncated" not in s.run(s.extract(web.add("/u", page()), fields={"t": "h1"}))


def test_metadata_appended_to_markdown_is_dropped_but_examples_stay():
    dump = '\n\n```json\n{"@context": "https://schema.org",\n\n "@type": "Article"}\n```'
    text = "# Guide\n\nHow to mark up a page." + dump + "\n\nThat was an example."
    assert content.markdown_doc((text + dump).encode())["content"] == text


@pytest.mark.parametrize("url", ["http://a.example/?a=1&b=x+y%20z&c=1,2", "http://a.example/?a=&b", "http://a.example/?q=%2B"])
def test_ordinary_queries_are_left_alone(url):
    assert urls.normalize(url) == url


def test_tracking_parameters_go_and_unsafe_characters_are_encoded():
    assert urls.normalize('http://a.example/?utm_source=x&q=é "b"&&fbclid=1&UTM_Medium=y') == "http://a.example/?q=%C3%A9%20%22b%22"


def test_json_keeps_short_records_on_one_line():
    value = {"rows": [{"country": "Côte d'Ivoire", "value": 1.5, "tags": ["a", "x: {y}, [z] \\ \"q\""]}, {"country": "B", "value": None}], "note": "n" * 500, "e": []}
    want = "\n".join([
        "{",
        ' "rows": ' + json.dumps(value["rows"], ensure_ascii=False) + ",",
        ' "note": "' + "n" * 500 + '",',
        ' "e": []',
        "}"])
    for text in (json.dumps(value), json.dumps(value, indent=4), json.dumps(value, separators=(",", ":"))):
        assert content.json_doc(text.encode())["content"] == f"```json\n{want}\n```"
    many = {"rows": [{"id": i, "name": "x" * 90} for i in range(9)]}
    lines = content.json_doc(json.dumps(many).encode())["content"].splitlines()
    assert lines[3:12] == ["  " + json.dumps(r) + ("," if r["id"] < 8 else "") for r in many["rows"]]
    assert json.loads("\n".join(lines[1:-1])) == many