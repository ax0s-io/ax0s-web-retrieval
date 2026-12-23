"""Live-read recovery: document formats, redirects, certificate chains, stand-ins and the browser. No network."""

import asyncio
import contextlib
import datetime
import io
import json
import os
import shutil
import ssl
import zipfile
from types import SimpleNamespace

import pytest
import pypdfium2 as pdfium

from retrieval import content, documents, service_read, sources, tls_chain
from retrieval.config import Settings
from retrieval.net import FetchError, Response, RobotsRules
from retrieval.render import Chrome, RenderError
from retrieval.service import Service
from retrieval.service_common import Failure

URL = "https://example.com/doc"
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
SHELL = '<html><body><div id="app"></div><script src="/app.js"></script></body></html>'
CHALLENGE = "<html><head><title>Just a moment...</title></head><body><script>window._cf_chl_opt={}</script></body></html>"
ARTICLE = "<html><body><article><h1>Whales</h1>" + "<p>The blue whale is the largest animal known to have existed.</p>" * 12 + "</article></body></html>"


def zipped(files: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


@pytest.fixture
def make(tmp_path):
    made = []

    def build(**over):
        svc = Service(Settings(**{"data_dir": str(tmp_path), "egress_proxy": "", "respect_robots": False, **over}))
        made.append(svc)
        return svc

    yield build
    for svc in made:
        asyncio.run(svc.close())


def serve(svc, monkeypatch, pages):
    """pages: url -> bytes | (status, type, body) | FetchError. Returns the list of fetched URLs."""
    seen = []

    async def get(url, **kw):
        seen.append(url)
        page = next((v for k, v in pages.items() if url == k or (k.endswith("*") and url.startswith(k[:-1]))), (404, "text/plain", b""))
        if isinstance(page, Exception):
            raise page
        status, kind, body = page if isinstance(page, tuple) else (200, "text/html", page)
        return Response(url, url, status, kind, body if isinstance(body, bytes) else body.encode())

    monkeypatch.setattr(svc.fetcher, "get", get)
    return seen


def read(svc, url=URL, **kw):
    return asyncio.run(svc.read([url], **kw))["results"][0]


# ---- document formats ------------------------------------------------------------------------------

DOCX = zipped({
    "word/document.xml": f"""<w:document {W}><w:body>
      <w:p><w:pPr><w:pStyle w:val="H1"/></w:pPr><w:r><w:t>Annual report</w:t></w:r></w:p>
      <w:p><w:r><w:t xml:space="preserve">Revenue rose </w:t></w:r><w:r><w:t>12%.</w:t></w:r><w:del><w:r><w:delText>secret</w:delText></w:r></w:del></w:p>
      <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/></w:numPr></w:pPr><w:r><w:t>First</w:t></w:r></w:p>
      <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/></w:numPr></w:pPr><w:r><w:t>Second</w:t></w:r></w:p>
      <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Year</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Total</w:t></w:r></w:p></w:tc></w:tr>
      <w:tr><w:tc><w:p><w:r><w:t>2025</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>7</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
    </w:body></w:document>""",
    "word/styles.xml": f'<w:styles {W}><w:style w:styleId="H1"><w:name w:val="heading 1"/></w:style></w:styles>',
    "docProps/core.xml": '<c xmlns:dc="d"><dc:title>FY25</dc:title><dc:creator>Finance</dc:creator></c>',
})
XLSX = zipped({
    "xl/workbook.xml": f'<workbook {S}><sheets><sheet name="Sales" sheetId="1" r:id="r1"/><sheet name="Private" state="hidden" r:id="r2"/></sheets></workbook>',
    "xl/_rels/workbook.xml.rels": '<R><Relationship Id="r1" Target="worksheets/s1.xml"/><Relationship Id="r2" Target="worksheets/s2.xml"/></R>',
    "xl/sharedStrings.xml": f"<sst {S}><si><t>Region</t></si><si><t>North</t></si></sst>",
    "xl/styles.xml": f'<styleSheet {S}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>',
    "xl/worksheets/s1.xml": f"""<worksheet {S}><sheetData>
      <row><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>Date</t></is></c><c r="D1" t="inlineStr"><is><t>Units</t></is></c></row>
      <row><c r="A2" t="s"><v>1</v></c><c r="B2" s="1"><v>45292</v></c><c r="D2"><v>0.30000000000000004</v></c></row></sheetData></worksheet>""",
    "xl/worksheets/s2.xml": f'<worksheet {S}><sheetData><row><c r="A1" t="inlineStr"><is><t>hidden cell</t></is></c></row></sheetData></worksheet>',
})
A = 'xmlns:a="a" xmlns:p="p" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
PPTX = zipped({
    "ppt/presentation.xml": f'<p:presentation {A}><p:sldIdLst><p:sldId id="256" r:id="r2"/><p:sldId id="257" r:id="r1"/></p:sldIdLst></p:presentation>',
    "ppt/_rels/presentation.xml.rels": '<R><Relationship Id="r1" Target="slides/slide1.xml"/><Relationship Id="r2" Target="slides/slide2.xml"/></R>',
    "ppt/slides/slide1.xml": f"<p:sld {A}><p:sp><p:txBody><a:p><a:r><a:t>Shown last</a:t></a:r></a:p></p:txBody></p:sp></p:sld>",
    "ppt/slides/slide2.xml": f'<p:sld {A}><p:sp><p:nvPr><p:ph type="title"/></p:nvPr><p:txBody><a:p><a:r><a:t>Plan</a:t></a:r></a:p></p:txBody></p:sp></p:sld>',
})
EPUB = zipped({
    "mimetype": "application/epub+zip",
    "META-INF/container.xml": '<container><rootfiles><rootfile full-path="OEBPS/c.opf"/></rootfiles></container>',
    "OEBPS/c.opf": """<package xmlns:dc="d"><metadata><dc:title>Moby</dc:title><dc:creator>Melville</dc:creator></metadata>
      <manifest><item id="b" href="ch%202.xhtml"/><item id="a" href="ch1.xhtml"/></manifest><spine><itemref idref="a"/><itemref idref="b"/></spine></package>""",
    "OEBPS/ch1.xhtml": "<?xml version='1.0'?><!DOCTYPE html><html><body><h1>Loomings</h1><p>Call me Ishmael.</p></body></html>",
    "OEBPS/ch 2.xhtml": "<html><body><p>The carpet-bag.</p></body></html>",
})
NOTEBOOK = json.dumps({"nbformat": 4, "metadata": {"language_info": {"name": "python"}}, "cells": [
    {"cell_type": "markdown", "source": ["# Fit\n", "A line."]},
    {"cell_type": "code", "source": "print(1)", "outputs": [{"output_type": "stream", "text": ["1\n"]},
                                                              {"output_type": "display_data", "data": {"image/png": "AAAA"}}]}]}).encode()


@pytest.mark.parametrize("body,backend,wanted,absent", [
    (DOCX, "docx", ["# Annual report", "Revenue rose 12%.", "- First\n- Second", "| Year | Total |\n| --- | --- |\n| 2025 | 7 |"], "secret"),
    (XLSX, "xlsx", ["## Sales", "| Region | Date |  | Units |", "| North | 2024-01-01 |  | 0.3 |"], "hidden cell"),
    (PPTX, "pptx", ["## Slide 1: Plan\n\n## Slide 2\n\nShown last"], "None"),
    (EPUB, "epub", ["# Loomings\n\nCall me Ishmael.\n\nThe carpet-bag."], "xml"),
    (NOTEBOOK, "notebook", ["# Fit\nA line.\n\n```python\nprint(1)\n```\n\nOutput:\n```\n1\n```"], "AAAA"),
])
def test_documents_become_markdown(make, monkeypatch, body, backend, wanted, absent):
    svc = make()
    serve(svc, monkeypatch, {URL: (200, "application/octet-stream", body)})
    doc = read(svc)
    assert (doc["outcome"], doc["backend"]) == ("ok", backend)
    for text in wanted:
        assert text in doc["content"]
    assert absent not in doc["content"]


def test_hostile_office_files_are_refused(make, monkeypatch):
    svc = make()
    entity = f'<!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><w:document {W}><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>'
    bomb = zipped({"word/document.xml": b"<a>" + b" " * (50 * 1024 * 1024) + b"</a>"})
    assert len(bomb) < 100_000
    for body in (zipped({"word/document.xml": entity}), zipped({"word/document.xml": entity.encode("utf-16")}), bomb, DOCX[:-40]):
        serve(svc, monkeypatch, {URL: (200, "application/zip", body)})
        doc = read(svc, fresh=True)
        assert doc["error"]["kind"] in ("malformed_content", "too_large", "unsupported_content")
    serve(svc, monkeypatch, {URL: (200, "application/zip", zipped({"a.txt": "hello"}))})
    assert read(svc, fresh=True)["error"]["kind"] == "unsupported_content"


@pytest.mark.parametrize("body,ctype", [
    ("Größe und Übung, naïve café".encode("utf-16"), "text/plain"),
    ("Größe und Übung, naïve café".encode("cp1252"), "text/plain; charset=windows-1252"),
    (b"\xef\xbb\xbf" + "Größe und Übung, naïve café".encode(), "text/plain"),
])
def test_plain_text_charsets(make, monkeypatch, body, ctype):
    svc = make()

    async def get(url, **kw):
        return Response(url, url, 200, "text/plain", body, {"content-type": ctype})

    monkeypatch.setattr(svc.fetcher, "get", get)
    assert read(svc)["content"] == "Größe und Übung, naïve café"


def make_pdf(text: str, *, scanned: bool = False) -> bytes:
    """One page of text, or a page whose only content is a picture of it."""
    src = pdfium.PdfDocument.new()
    page = src.new_page(612, 792)
    raw = pdfium.raw
    font = raw.FPDFText_LoadStandardFont(src, b"Helvetica")
    obj = raw.FPDFPageObj_CreateTextObj(src, font, 28)
    encoded = (text + "\0").encode("utf-16-le")
    raw.FPDFText_SetText(obj, (raw.FPDF_WCHAR * (len(encoded) // 2)).from_buffer_copy(encoded))
    raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, 40, 500)
    raw.FPDFPage_InsertObject(page, obj)
    page.gen_content()
    if not scanned:
        buf = io.BytesIO()
        src.save(buf)
        return buf.getvalue()
    bitmap = page.render(scale=3)
    out = pdfium.PdfDocument.new()
    target = out.new_page(612, 792)
    image = pdfium.PdfImage.new(out)
    image.set_bitmap(bitmap)
    image.set_matrix(pdfium.PdfMatrix().scale(612, 792))
    target.insert_obj(image)
    target.gen_content()
    buf = io.BytesIO()
    out.save(buf)
    return buf.getvalue()


def test_scanned_pdf_is_read_by_ocr_and_says_so(make, monkeypatch):
    if not shutil.which("tesseract"):
        pytest.skip("tesseract is not installed")
    svc = make(thin_chars=10)
    serve(svc, monkeypatch, {URL: (200, "application/pdf", make_pdf("The harbor opened in 1923", scanned=True))})
    doc = read(svc)
    assert (doc["outcome"], doc["backend"]) == ("ok", "pdfium")
    assert "harbor opened in 1923" in doc["content"] and "OCR" in doc["warning"]


def test_scanned_pdf_without_tesseract_stays_incomplete(make, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    svc = make()
    serve(svc, monkeypatch, {URL: (200, "application/pdf", make_pdf("The harbor opened in 1923", scanned=True))})
    doc = read(svc)
    assert doc["outcome"] == "incomplete" and "OCR is not available" in doc["warning"]


def test_a_document_that_needs_too_much_memory_or_time_fails_alone(make, monkeypatch):
    svc = make()
    # 45 MB of tiny elements fits the unzip budget but not the child's memory limit.
    heavy = zipped({"word/document.xml": f"<w:document {W}><w:body>".encode() + b"<w:p/>" * 7_800_000 + b"</w:body></w:document>"})
    serve(svc, monkeypatch, {URL: (200, "application/zip", heavy), "https://example.com/ok": DOCX})
    results = asyncio.run(svc.read([URL, "https://example.com/ok"]))["results"]
    assert results[0]["error"]["kind"] in ("malformed_content", "too_large") and results[1]["outcome"] == "ok"


def many_pages(slow_after: int, total: int = 6) -> bytes:
    """Pages of plain text, then pages whose content stream keeps the parser busy for minutes."""
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"", b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    loops = b"BT /F 9 Tf " + b"(slow slow slow slow) Tj " * 200_000 + b"ET"
    objs.append(b"<</Length %d>>stream\n" % len(loops) + loops + b"\nendstream")
    kids = []
    for i in range(total):
        contents = 4
        if i < slow_after:
            stream = b"BT /F 12 Tf 72 700 Td (Page text number %d) Tj ET" % (i + 1)
            objs.append(b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream")
            contents = len(objs)
        objs.append(b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F 3 0 R>>>>/Contents %d 0 R>>" % contents)
        kids.append(b"%d 0 R" % len(objs))
    objs[1] = b"<</Type/Pages/Count %d/Kids[%s]>>" % (total, b" ".join(kids))
    out, offsets = b"%PDF-1.4\n", []
    for n, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj" % n + o + b"endobj\n"
    return out + b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets) + (
        b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, len(out)))


def test_slow_pdf_is_stopped_and_keeps_the_pages_already_read(make, monkeypatch):
    svc = make()
    monkeypatch.setattr(service_read.ReadMixin._pdf, "__defaults__", (0.5,))
    monkeypatch.setattr(documents, "MEMORY", 2**40)  # time is what's tested here
    serve(svc, monkeypatch, {URL: (200, "application/pdf", many_pages(2, 40))})
    doc = read(svc)
    assert doc["outcome"] == "incomplete" and "[page 2]\nPage text number 2" in doc["content"]
    assert "of 40 pages were read" in doc["warning"] and "stopped after" in doc["content"]
    serve(svc, monkeypatch, {URL: (200, "application/pdf", many_pages(0, 40))})
    monkeypatch.setattr(service_read.ReadMixin._pdf, "__defaults__", (-0.95,))
    assert read(svc, fresh=True)["error"]["kind"] == "timeout"


def test_pdf_over_the_memory_limit_fails_alone(make, monkeypatch):
    svc = make()
    monkeypatch.setattr(documents, "MEMORY", 260 * 1024 * 1024)
    serve(svc, monkeypatch, {URL: (200, "application/pdf", many_pages(1, 2)), "https://example.com/ok": (200, "application/pdf", make_pdf("Fine."))})
    bad, good = asyncio.run(svc.read([URL, "https://example.com/ok"]))["results"]
    assert bad["outcome"] == "incomplete" and "first 1 of 2 pages" in bad["warning"] and "memory" in bad["warning"]
    assert good["outcome"] == "ok" and "Fine." in good["content"]


def test_cancelled_read_kills_its_parser(monkeypatch):
    docs = documents.Documents()
    pids = []
    start = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        child = await start(*args, **kw)
        pids.append(child.pid)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)

    async def go():
        async def one():
            async with docs.lane():
                await docs.parse("pdf", many_pages(0, 60), pages=60)

        task = asyncio.create_task(one())
        while not pids:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not docs.lanes[False].locked()

    asyncio.run(go())
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


def test_large_pdf_gets_its_own_cap_and_the_child(make, monkeypatch):
    svc = make()
    body = make_pdf("Quarterly output rose in every region this year.")
    limits = []

    async def http(url, route, *, max_bytes=None, **kw):
        limits.append(max_bytes)
        if max_bytes is None:
            raise FetchError("too big", kind="too_large", pdf=True)
        return Response(url, url, 200, "application/pdf", body)

    monkeypatch.setattr(svc, "_http", http)
    doc = read(svc)
    assert doc["outcome"] == "ok" and "Quarterly output" in doc["content"] and limits == [None, 64 * 1024 * 1024]


# ---- pages -----------------------------------------------------------------------------------------


def test_literal_script_redirect_is_followed(make, monkeypatch):
    svc = make()
    serve(svc, monkeypatch, {URL: b'<html><script>window.location.href = "/new";</script></html>', "https://example.com/new": ARTICLE.encode()})
    doc = read(svc)
    assert doc["outcome"] == "ok" and doc["final_url"] == "https://example.com/new"


@pytest.mark.parametrize("html", [
    '<script>document.cookie="seen=1"; location.href="/new"</script>',  # a gate
    '<script>location.href="/new?u=" + navigator.userAgent</script>',  # computed
    '<script>if (a) location="/a"; else location="/b"</script>',  # a choice
    '<script>foo.location = "/x"</script>',
    '<p>' + "Real words on a page. " * 10 + '</p><script>location="/x"</script>',
    '<h1>Tip</h1><pre>location.href = "/x";</pre>',  # shown, not run
    '<!-- <script>location="/x"</script> --><p>Old notes</p>',
    '<script>// location = "/x"\nstart()</script>',
])
def test_other_scripts_are_not_redirects(html):
    assert content.js_redirect_target(html, URL) is None


@pytest.mark.parametrize("html", [
    '<script>window.onload=function(){window.location.href="/new"}</script>',
    '<script>\n<!--\nlocation.replace("/new"); // go\n//-->\n</script><p>Redirecting...</p>',
    '<script>setTimeout(() => { top.location = "/new" }, 0)</script>',
])
def test_stub_pages_still_redirect(html):
    assert content.js_redirect_target(html, URL) == "https://example.com/new"


def test_a_refresh_tag_counts_only_as_markup():
    tag = '<meta http-equiv="refresh" content="0; url=/new">'
    assert content.meta_refresh_target(f"<noscript>{tag}</noscript>", URL) == "https://example.com/new"
    for shown in (f"<!-- {tag} --><p>x</p>", f"<textarea>{tag}</textarea>", f"<script>s = '{tag}'</script><p>x</p>"):
        assert content.meta_refresh_target(shown, URL) is None


def test_noscript_copy_with_several_paragraphs_is_used():
    body = "".join(f"<p>Paragraph {i} explains how the river gauge is read and why the figure matters.</p>" for i in range(12))
    page = f'<html><body><noscript><article>{body}</article></noscript><div id="app"></div><script src="a.js"></script></body></html>'
    assert "Paragraph 11" in content.extract_html(page, URL)[0]["content"]


def test_noscript_copy_of_an_app_page_is_used():
    body = "<h1>Topic</h1>" + "<p>A long answer about valves and seals.</p>" * 10
    page = f'<html><body><noscript>{body}</noscript><div id="app"></div><script src="a.js"></script></body></html>'
    assert "valves and seals" in content.extract_html(page, URL)[0]["content"]
    plea = "<p>Please enable JavaScript to use this site, it cannot work without it.</p>" * 5
    page = f'<html><body><noscript>{plea}</noscript><div id="app"></div><script src="a.js"></script></body></html>'
    assert content.looks_js_shell(page, 0, 200)


def test_client_challenge_title_is_a_challenge():
    assert content.looks_blocked("<html><head><title>Client Challenge</title></head><body>" + "<p>A required part of this site couldn't load.</p>" * 9 + "</body></html>")


def test_robots_file_with_a_byte_order_mark():
    assert not RobotsRules("\ufeffUser-agent: *\nDisallow: /").can_fetch("bot", "https://example.com/x")


def test_missing_section_is_incomplete_and_offers_headings(make, monkeypatch):
    svc = make()
    serve(svc, monkeypatch, {URL: ARTICLE.encode()})
    doc = read(svc, section="UnicornHeading987")
    assert (doc["outcome"], doc["selection_miss"], doc["content"]) == ("incomplete", "section", "")
    assert doc["headings"][0]["title"] == "Whales"


# ---- public APIs and stand-ins ---------------------------------------------------------------------

JATS = b"""<pmc-articleset><article xmlns:xlink="x"><front><journal-meta><journal-title-group><journal-title>J</journal-title></journal-title-group></journal-meta>
<article-meta><article-id pub-id-type="doi">10.1/x</article-id><title-group><article-title>On <italic>E. coli</italic></article-title></title-group>
<contrib-group><contrib contrib-type="author"><name><surname>Doe</surname><given-names>Jo</given-names></name></contrib></contrib-group>
<pub-date><day>3</day><month>2</month><year>2020</year></pub-date><abstract><p>Short.</p></abstract></article-meta></front>
<body><sec><title>Methods</title><p>We grew 5<sup>2</sup> plates.</p><table-wrap><label>Table 1</label><table><tr><th>Dose</th></tr><tr><td>7</td></tr></table></table-wrap></sec></body>
<back><ref-list><ref><label>1</label><mixed-citation>Smith 1999.</mixed-citation></ref></ref-list></back></article></pmc-articleset>"""


def test_pmc_article_comes_from_the_ncbi_api(make, monkeypatch):
    svc = make()
    seen = serve(svc, monkeypatch, {"https://eutils.ncbi.nlm.nih.gov/*": (200, "text/xml", JATS)})
    doc = read(svc, "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123/")
    assert doc["backend"] == "ncbi-api" and len(seen) == 1 and doc["published_at"] == "2020-02-03"
    for text in ("# On E. coli", "Jo Doe | J | 2020-02-03 | doi:10.1/x", "## Methods", "| Dose |", "1. Smith 1999."):
        assert text in doc["content"]


def test_pmc_without_shared_full_text_falls_back_to_the_page(make, monkeypatch):
    svc = make()
    url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
    serve(svc, monkeypatch, {"https://eutils.ncbi.nlm.nih.gov/*": (200, "text/xml", b"<x><article><front/></article></x>"), url: ARTICLE.encode()})
    assert "blue whale" in read(svc, url)["content"]


def test_github_directory_and_lists_use_the_api(make, monkeypatch):
    svc = make()
    items = [{"name": "z.py", "type": "file", "size": 9, "html_url": "h"}, {"name": "sub", "type": "dir", "html_url": "d"}]
    serve(svc, monkeypatch, {"https://api.github.com/repos/o/r/contents/a%20b?ref=main": (200, "application/json", json.dumps(items))})
    assert read(svc, "https://github.com/o/r/tree/main/a%20b")["content"].endswith("- [sub/](d)\n- [z.py](h) (9 bytes)")
    assert sources.github_list_target("https://github.com/o/r/issues?q=is:closed") is None
    assert sources.github_list_target("https://github.com/o/r/issues/5") is None


def test_github_raw_link_reads_the_file_host():
    """github.com/robots.txt closes /raw/; the file itself is served openly by raw.githubusercontent.com."""
    assert sources.rewrite_url("https://github.com/o/r/raw/main/a.xlsx")[0] == "https://raw.githubusercontent.com/o/r/main/a.xlsx"


def test_youtube_page_gives_the_description_and_admits_no_transcript(make, monkeypatch):
    svc = make()
    data = {"videoDetails": {"title": "Zoo", "author": "jawed", "lengthSeconds": "19", "viewCount": "1200", "shortDescription": "Elephants."}}
    serve(svc, monkeypatch, {"https://www.youtube.com/*": f"<script>var ytInitialPlayerResponse = {json.dumps(data)};</script>".encode()})
    doc = read(svc, "https://www.youtube.com/watch?v=jNQXAC9IVRw")
    assert doc["content"] == "# Zoo\n\nChannel: jawed | Length: 0:00:19 | Views: 1,200\n\nElephants."
    assert "not its transcript" in doc["warning"]


@pytest.mark.parametrize("page", [(403, "text/html", "no"), (200, "text/html", CHALLENGE)])
def test_refused_doi_gives_the_registry_record_as_incomplete(make, monkeypatch, page):
    svc = make()
    url = "https://pub.example/doi/full/10.1234/abc.5"
    csl = {"title": "Valves", "author": [{"given": "Jo", "family": "Doe"}], "issued": {"date-parts": [[2021, 3]]}, "abstract": "<jats:p>Seals leak.</jats:p>"}
    serve(svc, monkeypatch, {url: page, "https://doi.org/10.1234/abc.5": (200, "application/json", json.dumps(csl))})
    doc = read(svc, url)
    assert (doc["outcome"], doc["backend"], doc["final_url"]) == ("incomplete", "doi-registry", "https://doi.org/10.1234/abc.5")
    assert "Seals leak." in doc["content"] and "not the full text" in doc["warning"]


def test_refused_paper_is_read_from_a_public_copy_that_is_that_paper(make, monkeypatch):
    svc = make()
    url, listed = "https://www.ams.org/journals/tran/1997-349-06/S0002-9947-97-01741-8/", "https://api.unpaywall.org/v2/10.1090/*"
    copies = [{"url_for_pdf": f"https://{h}/p", "version": "acceptedVersion"} for h in ("www.ams.org", "wrong.example", "right.example")]
    paper = f"<article><h1>Discrete tomography of sets</h1>{'<p>Line sums along four directions determine the set, as the next lemma shows in detail.</p>' * 90}</article>"
    pages = {url: (403, "text/html", "no"), listed: (200, "application/json", json.dumps({"title": "Discrete tomography of sets", "oa_locations": copies})),
             "https://wrong.example/p": paper.replace("Discrete tomography", "Gardening tips"), "https://right.example/p": paper.encode()}
    pages["https://wrong.example/p"] = pages["https://wrong.example/p"].encode()
    seen = serve(svc, monkeypatch, pages)
    doc = read(svc, url)
    assert (doc["outcome"], doc["final_url"]) == ("ok", "https://right.example/p") and doc["backend"].startswith("open-copy+")
    assert "accepted manuscript" in doc["warning"] and "HTTP 403" in doc["warning"]
    assert "https://www.ams.org/p" not in seen and "https://wrong.example/p" in seen


def test_unreachable_name_is_tried_with_www_over_https(make, monkeypatch):
    svc = make()
    down = FetchError("could not connect to the site", kind="unreachable")
    seen = serve(svc, monkeypatch, {"http://site.example/a": down, "https://site.example/a": down, "https://www.site.example/a": ARTICLE.encode(),
                                    "https://site.example/a?token=1": down})
    assert read(svc, "http://site.example/a")["final_url"] == "https://www.site.example/a"
    read(svc, "https://site.example/a?token=1")  # a query may hold a secret for this host alone
    assert not any("www." in u and "token" in u for u in seen)


def test_only_paper_addresses_reach_the_doi_registries():
    from retrieval.sources import paper_doi
    assert paper_doi("https://files.example/releases/10.2024/customer-files/ticket") is None
    assert paper_doi("https://link.springer.com/article/10.1007/s00134-020-05991-x") == "10.1007/s00134-020-05991-x"
    assert paper_doi("https://pub.example/doi/full/10.1234/abc.5") == "10.1234/abc.5"


def test_missing_page_that_asks_for_javascript_is_missing(make, monkeypatch):
    svc = make()
    serve(svc, monkeypatch, {URL: (404, "text/html", "<html><body><noscript>Please enable JavaScript to view this page.</noscript></body></html>")})
    assert read(svc)["error"]["kind"] == "not_found"


def archive(url=URL):
    shot = {"archived_snapshots": {"closest": {"timestamp": "20200102030405", "status": "200"}}}
    return {"https://archive.org/wayback/available*": (200, "application/json", json.dumps(shot)),
            f"https://web.archive.org/web/20200102030405id_/{url}": ARTICLE.encode()}


def test_archive_copy_is_opt_in_and_labelled(make, monkeypatch):
    svc = make()
    seen = serve(svc, monkeypatch, archive())
    assert read(svc)["error"]["kind"] == "not_found" and seen == [URL]
    svc = make(archive_fallback=True)
    serve(svc, monkeypatch, archive())
    doc = read(svc, fresh=True)
    assert (doc["outcome"], doc["archived_at"], doc["final_url"]) == ("ok", "2020-01-02", f"https://web.archive.org/web/20200102030405/{URL}")
    assert "Internet Archive" in doc["warning"] and "blue whale" in doc["content"]


def test_archive_is_never_used_for_refusals_or_robots(make, monkeypatch):
    svc = make(archive_fallback=True)
    for page in ((403, "text/html", "no"), (200, "text/html", CHALLENGE), (429, "text/html", "slow down")):
        seen = serve(svc, monkeypatch, {**archive(), URL: page})
        assert read(svc, fresh=True)["outcome"] != "ok" and seen == [URL]
    svc = make(archive_fallback=True, respect_robots=True)

    async def no(url, **kw):
        return False

    monkeypatch.setattr(svc.fetcher, "robots_allows", no)
    seen = serve(svc, monkeypatch, archive())
    assert read(svc, fresh=True)["error"]["kind"] == "robots_disallowed" and seen == []


@pytest.mark.parametrize("url", ["https://example.com/reset?token=abc", "https://example.com/a?id=1"])
def test_archive_is_not_told_about_urls_with_a_query(make, monkeypatch, url):
    svc = make(archive_fallback=True)
    seen = serve(svc, monkeypatch, archive(url))
    assert read(svc, url)["outcome"] == "failed" and seen == [url]


def test_a_repo_with_only_pull_requests_in_view_is_not_said_to_have_no_issues(monkeypatch):
    pages = []

    async def api(fetcher, url, label):
        pages.append(url)
        return [{"number": n, "title": "T", "html_url": "u", "pull_request": {}} for n in range(100 if full else 5)]

    monkeypatch.setattr(sources, "_json_api", api)
    full = True
    doc = asyncio.run(sources.github_list(None, "o", "r", "issues", "", ""))
    assert doc["incomplete"] and "No open issues" not in doc["content"] and len(pages) == 3
    full = False
    doc = asyncio.run(sources.github_list(None, "o", "r", "issues", "", ""))
    assert "No open issues." in doc["content"] and "incomplete" not in doc


# ---- the browser -----------------------------------------------------------------------------------


def browser(svc, html=ARTICLE, status=200):
    calls = []

    async def render(url, admit):
        calls.append(url)
        return {"html": html, "title": "T", "status": status, "final_url": url}

    svc.renderer = SimpleNamespace(render=render)
    return calls


def test_only_javascript_pages_reach_the_browser(make, monkeypatch):
    svc = make()
    calls = browser(svc)
    serve(svc, monkeypatch, {URL: SHELL.encode()})
    doc = read(svc)
    assert doc["outcome"] == "ok" and doc["backend"].startswith("browser+") and calls == [URL]
    calls.clear()
    for page in ((403, "text/html", "no"), (401, "text/html", SHELL), (200, "text/html", CHALLENGE),
                 FetchError("connection reset", kind="network")):
        serve(svc, monkeypatch, {URL: page})
        assert read(svc, fresh=True)["outcome"] != "ok"
        assert asyncio.run(svc.extract(URL, fields={"h": "h1::text"}, fresh=True))["outcome"] == "failed"
    assert calls == []


def test_a_plea_for_javascript_is_not_a_refusal(make, monkeypatch):
    policy = '<meta http-equiv="Content-Security-Policy" content="script-src https://challenges.cloudflare.com">'
    plea = f'<html><head>{policy}</head><body><noscript>Please enable JavaScript to use this app.</noscript><div id="root"></div><script src="/a.js"></script></body></html>'
    svc = make()
    serve(svc, monkeypatch, {URL: plea.encode()})
    doc = read(svc)
    assert doc["outcome"] == "incomplete" and "builds its content with JavaScript" in doc["warning"]
    assert browser(svc) == [] and read(svc, fresh=True)["outcome"] == "ok"
    for wall in ("Enable JavaScript and cookies to continue", "Please enable JavaScript to verify that you're not a robot"):
        calls = browser(svc)
        serve(svc, monkeypatch, {URL: f"<html><body><p>{wall}</p><script src='/a.js'></script></body></html>".encode()})
        assert read(svc, fresh=True)["outcome"] == "incomplete" and calls == []


def test_a_rendered_page_marked_no_store_is_kept_nowhere(make, monkeypatch):
    svc = make()
    calls = []

    async def render(url, admit):
        calls.append(url)
        return {"html": ARTICLE, "title": "T", "status": 200, "final_url": url, "cache_control": "no-store"}

    svc.renderer = SimpleNamespace(render=render)
    serve(svc, monkeypatch, {URL: SHELL.encode()})
    for _ in range(2):
        assert read(svc, render="always")["outcome"] == "ok"
        assert asyncio.run(svc.extract(URL, fields={"h": "h1::text"}, render="always"))["outcome"] == "ok"
    assert len(calls) == 4


def devtools_browser(script, refuse=""):
    """Render URL against a scripted DevTools endpoint. `script(method, params)` gives (events, result)."""
    from websockets.asyncio.server import serve as ws_serve
    from websockets.exceptions import ConnectionClosed

    sent = []
    replies = {"Target.createBrowserContext": {"browserContextId": "C"}, "Target.createTarget": {"targetId": "T"},
               "Target.attachToTarget": {"sessionId": "S"}, "Page.createIsolatedWorld": {"executionContextId": 7}}

    async def devtools(ws):
        async for raw in ws:
            m = json.loads(raw)
            sent.append((m["method"], m["params"]))
            events, result = script(m["method"], m["params"])
            with contextlib.suppress(ConnectionClosed):  # keep reading what was sent before a close
                for method, params in events:
                    await ws.send(json.dumps({"method": method, "params": params, "sessionId": "S"}))
                await ws.send(json.dumps({"id": m["id"], "result": result or replies.get(m["method"], {})}))

    async def allows(url):
        return not refuse or refuse not in url

    async def go():
        async with ws_serve(devtools, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = SimpleNamespace(get=lambda *a, **k: asyncio.sleep(0, SimpleNamespace(json=lambda: {"webSocketDebuggerUrl": f"ws://x:{port}/devtools/browser/1"})))
            chrome = Chrome(Settings(browser_url=f"http://127.0.0.1:{port}"), client, SimpleNamespace(robots_allows=allows))
            try:
                return await chrome.render(URL, lambda size: asyncio.sleep(0))
            except (RenderError, Failure) as e:
                return e

    return asyncio.run(go()), sent


def paused(url, kind="Document"):
    return "Fetch.requestPaused", {"requestId": url, "resourceType": kind, "frameId": "T", "request": {"url": url, "headers": {}}}


def a_page(events, shown="L1"):
    """A tab that sends `events` on navigation and then shows document `shown`."""
    def script(method, params):
        if method == "Page.navigate":
            return events, None
        if method == "Page.getFrameTree":
            return [], {"frameTree": {"frame": {"loaderId": shown}}}
        if method == "Runtime.evaluate":
            assert params["contextId"] == 7  # never the page's own world
            value = {"html": "<p>hi</p>", "title": "T"} if "outerHTML" in params["expression"] else ["complete", 900]
            return [], {"result": {"value": value}}
        return [], None
    return script


def response(url, loader, status=203):
    return "Network.responseReceived", {"type": "Document", "frameId": "T", "loaderId": loader,
                                        "response": {"url": url, "status": status, "headers": {"Cache-Control": "No-Store"}}}


def test_browser_is_driven_over_devtools():
    """Fresh context, images blocked, no downloads, and the document that was read keeps its own address and status."""
    events = [paused(URL), paused("https://example.com/a.png", "Image"), response(URL, "L1"), response("https://example.com/b", "L2", 200)]
    out, calls = devtools_browser(a_page(events))
    assert out == {"final_url": URL, "status": 203, "cache_control": "no-store", "html": "<p>hi</p>", "title": "T"}
    assert ("Fetch.failRequest", {"requestId": "https://example.com/a.png", "errorReason": "BlockedByClient"}) in calls
    methods = [m for m, _ in calls]
    assert "Browser.setDownloadBehavior" in methods
    assert not any(m.startswith("Input.") or m == "Page.addScriptToEvaluateOnNewDocument" for m in methods)
    out, _ = devtools_browser(a_page(events, shown="L3"))  # a document Chrome reported no response for
    assert isinstance(out, RenderError)
    out, _ = devtools_browser(lambda method, params: ([], {"errorText": "net::ERR_TUNNEL_CONNECTION_FAILED"} if method == "Page.navigate" else None))
    assert isinstance(out, RenderError) and "ERR_TUNNEL" in str(out)


def test_browser_asks_before_it_requests_another_document():
    hop = "https://example.com/private"
    out, calls = devtools_browser(a_page([paused(URL), paused(hop), response(URL, "L1")]), refuse="private")
    assert isinstance(out, Failure) and out.kind == "robots_disallowed"
    assert [p["requestId"] for m, p in calls if m == "Fetch.continueRequest"] == [URL]
    assert [p["requestId"] for m, p in calls if m == "Fetch.failRequest"] == [hop]


def test_pdf_outline_points_into_the_text_and_covers_the_whole_file():
    text = "[page 1]\nContents\n1 Intro 1\n\n[page 2]\n1 Intro\nWhales.\n1.1 Scope\nBlue.\n\n[page 3]\n2. End of it\nBye."
    marks = content.pdf_outline(text, [(1, "Intro", 2), (2, "Scope", 2), (1, "End of it", 3), (1, "Unread", 9)])
    assert [text[h["offset"]:].split("\n")[0] for h in marks] == ["1 Intro", "1.1 Scope", "2. End of it"]
    assert content.outline_section(text, marks, "intro").endswith("Blue.")
    assert [h["title"] for h in content.outline_headings(marks, 2)] == ["Intro", "End of it"]


# ---- incomplete certificate chains -----------------------------------------------------------------


def certificates(tmp_path, *, days=30, host="fixture.example", trusted=True, bundled=False):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import AuthorityInformationAccessOID, ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.timezone.utc)
    name = lambda v: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, v)])  # noqa: E731

    def cert(subject, key, issuer, signer, ca, end=30):
        b = (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name(issuer)).public_key(key.public_key())
             .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=60)).not_valid_after(now + datetime.timedelta(days=end))
             .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False)
             .add_extension(x509.KeyUsage(not ca, False, False, False, False, ca, ca, False, False), critical=True))
        if not ca:
            b = (b.add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                 .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                 .add_extension(x509.AuthorityInformationAccess([x509.AccessDescription(
                     AuthorityInformationAccessOID.CA_ISSUERS, x509.UniformResourceIdentifier("http://ca.example/i.der"))]), critical=False))
        return b.sign(signer, hashes.SHA256())

    keys = [ec.generate_private_key(ec.SECP256R1()) for _ in range(4)]
    root = cert("Root", keys[0], "Root", keys[0], True)
    middle = cert("Middle", keys[1], "Root", keys[0], True)
    leaf = cert("Leaf", keys[2], "Middle", keys[1], False, days)
    pem = serialization.Encoding.PEM
    (tmp_path / "roots.pem").write_bytes((root if trusted else cert("Other", keys[3], "Other", keys[3], True)).public_bytes(pem))
    (tmp_path / "leaf.pem").write_bytes(leaf.public_bytes(pem) + keys[2].private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    if bundled:
        return serialization.pkcs7.serialize_certificates([root, middle], serialization.Encoding.DER)
    return middle.public_bytes(serialization.Encoding.DER)


@pytest.mark.parametrize("over,completes", [({}, True), ({"bundled": True}, True), ({"days": -1}, False), ({"host": "other.example"}, False), ({"trusted": False}, False)])
def test_missing_intermediate_is_fetched_and_verified(tmp_path, monkeypatch, over, completes):
    middle = certificates(tmp_path, **over)
    monkeypatch.setattr(tls_chain.certifi, "where", lambda: str(tmp_path / "roots.pem"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "leaf.pem")

    async def proxy(reader, writer):
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"CONNECT fixture.example:443")
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        await writer.drain()
        await writer.start_tls(context)
        await reader.read()
        writer.close()

    async def download(url):
        assert url == "http://ca.example/i.der"
        return middle

    async def go():
        server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        return await tls_chain.complete("https://fixture.example/x", f"http://127.0.0.1:{port}", download, str(tmp_path))

    path = asyncio.run(go())
    assert bool(path) is completes
    if path:
        assert open(path).read().count("BEGIN CERTIFICATE") == 2
        assert asyncio.run(go()) == path  # same issuer, same file, never replaced under a running request


def test_a_javascript_plea_only_counts_when_nothing_was_recovered_or_it_heads_the_page(make, monkeypatch):
    svc = make()
    calls = browser(svc)
    with monkeypatch.context() as m:  # a weak plea on a page whose text we have
        m.setattr("retrieval.content.looks_blocked", lambda html, thin: thin > 0)
        serve(svc, m, {URL: ARTICLE.encode()})
        assert read(svc)["outcome"] == "ok" and calls == []

    stub = f"<html><body><h1>Please enable JavaScript to continue</h1><p>{'Open the settings of your browser and look for scripts. ' * 8}</p></body></html>"
    serve(svc, monkeypatch, {URL: stub.encode()})
    assert read(svc, fresh=True)["backend"].startswith("browser+") and calls == [URL]


def test_extract_never_sends_a_waf_challenge_to_the_browser(make, monkeypatch):
    svc = make()
    calls = browser(svc)
    serve(svc, monkeypatch, {URL: (202, "text/html", "<html><script src=challenge.js></script></html>")})
    out = asyncio.run(svc.extract(URL, fields={"h": "h1::text"}, fresh=True))
    assert out["error"]["kind"] == "needs_browser" and calls == []


def test_a_public_api_never_goes_to_the_browser(make, monkeypatch):
    svc = make()
    calls = browser(svc)
    doc = asyncio.run(svc.read(["https://pypi.org/pypi/requests/json"], render="always"))["results"][0]
    assert doc["error"]["kind"] == "render_failed" and calls == []


def test_json_that_only_mentions_notebook_fields_stays_json(make, monkeypatch):
    svc = make()
    body = b'{"type": "notebook", "content": {"cells": [], "nbformat": 4}}'
    serve(svc, monkeypatch, {URL: (200, "application/json", body)})
    doc = read(svc)
    assert doc["outcome"] == "ok" and doc["backend"] == "native-json" and '"nbformat": 4' in doc["content"]


def test_document_page_counts_stay_internal(make, monkeypatch):
    svc = make()
    body = b'{"cells": [{"cell_type": "markdown", "source": ["Hello notebook"]}], "nbformat": 4, "metadata": {}}'
    serve(svc, monkeypatch, {URL: (200, "application/json", body)})
    doc = read(svc)
    assert "Hello notebook" in doc["content"] and not {"read", "stopped"} & set(doc)
