"""Reads that report `ok` but changed, dropped or mislabelled the page's data."""

import json

import pytest

from conftest import SITE, page
from retrieval import content, urls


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
