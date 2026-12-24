"""Regression cases for scoped article extraction and repeated focused views."""

import time
from collections import OrderedDict

import lxml.html
import pytest

from retrieval import content, service_read

URL = "https://example.org/story/"
PROSE = "The engineering team tested the new equipment in the field and published their measurements. "


def test_article_scope_preserves_metadata_links_and_inline_tails():
    body = "".join(f'<p>{i}. {PROSE}<script>ignore()</script>After script: <a href="/details">results</a>.</p>'
                   for i in range(6))
    html = (f'<html><head><title>Field report</title><meta name="author" content="A. Reader"></head>'
            f'<body><nav>Menu</nav><article><div class="article-body">{body}</div></article>'
            'Outside tail<footer>Footer</footer></body></html>')
    doc, step = content.extract_html(html, URL)
    assert step["picked"] == "article"
    assert (doc["title"], doc["author"]) == ("Field report", "A. Reader")
    assert doc["content"].count("After script: [results](https://example.org/details)") == 6
    assert "Outside tail" not in doc["content"]


def test_low_recall_retries_whole_article_not_mutated_candidate(monkeypatch):
    body = f"<p>{PROSE * 2}</p>" * 3
    html = (f'<html><body><article><div class="article-body">{body}</div>'
            '<p>Additional findings</p></article></body></html>')
    calls = []

    def extract(tree, **kwargs):
        assert content.LXML_LOCK.locked()
        calls.append((kwargs["fast"], kwargs["favor_precision"]))
        text = tree.text_content()
        if len(calls) == 1:
            assert "Additional findings" not in text
            tree.clear()
            return "Too short"
        return text

    monkeypatch.setattr(content.trafilatura, "extract", extract)
    doc, _ = content.extract_html(html, URL)
    assert calls == [(True, True), (False, False)]
    assert PROSE in doc["content"] and "Additional findings" in doc["content"]


def test_unscoped_article_retries_precision_before_admitting_sidebars(monkeypatch):
    html = ('<html><head><meta property="og:type" content="article"></head><body>'
            + f"<p>{PROSE * 2}</p>" * 3 + "</body></html>")

    def extract(tree, url, *, favor_precision=False, fast=False):
        if fast:
            return "Short sidebar"
        return PROSE * 5 if favor_precision else PROSE * 5 + "Other headlines"

    monkeypatch.setattr(content, "_trafilatura_text", extract)
    doc, _ = content.extract_html(html, URL)
    assert doc["content"] == PROSE * 5


@pytest.mark.parametrize("wrapper", ["nav", "aside"])
def test_unclosed_chrome_does_not_swallow_main(wrapper):
    html = (f"<html><body><{wrapper}>menu<main><article><h1>Equipment</h1>"
            f"<p>{PROSE * 3}</p><p>{PROSE * 3}</p></article></main></body></html>")
    doc, _ = content.extract_html(html, URL)
    assert PROSE in doc["content"]


def test_product_recommendations_are_not_a_price_list():
    cards = "".join(f'<li><a href="/{i}"><img src="/pic{i}">Recommended item {i} $25</a></li>'
                    for i in range(50))
    html = (f'<html><body><main><h1>Equipment</h1><p>{PROSE * 3}</p><p>{PROSE * 3}</p>'
            f'<section class="related-products"><ul>{cards}</ul></section></main></body></html>')
    doc, _ = content.extract_html(html, URL)
    assert PROSE in doc["content"] and "Recommended item" not in doc["content"]


def test_page_omits_nested_comment_articles_not_forum_posts():
    post = '<article><p>Reply text.</p></article>'
    comments = f'<div id="comments"><ol class="comment-list"><li>{post}</li></ol></div>'
    assert "Reply text" not in content.page_markdown(f'<main><article>{PROSE}</article>{comments}</main>', URL)
    assert "Reply text" in content.page_markdown(f'<main><div id="comments">{post}</div></main>', URL)


def test_article_table_has_one_delimiter_and_separate_caption():
    table = ('<table><caption>Mass by run</caption><thead><tr><td>Run</td><td>kg</td></tr></thead>'
             '<tbody><tr><td rowspan="2">A</td><td>12</td></tr><tr><td>13</td></tr>'
             '<tr><td colspan="2">End</td></tr></tbody></table>')
    html = f'<article><p>{PROSE * 3}</p>{table}<p>{PROSE * 3}</p></article>'
    doc, _ = content.extract_html(html, URL)
    md = doc["variants"]["article"]
    assert "Mass by run\n\n| Run | kg |" in md and md.count("|---|---|") == 1
    assert "| A | 12 |" in md and "|  | 13 |" in md and "| End |  |" in md


def test_tiny_table_is_not_an_empty_page():
    doc, _ = content.extract_html("<table><tr><td>A</td><td>B</td></tr><tr><td>1</td><td>2</td></tr></table>", URL)
    assert "| 1 | 2 |" in doc["content"]


def test_math_source_replaces_katex_and_mathjax_preview_in_both_views():
    html = (r'<html><body><p>Before <span class="katex"><span class="katex-mathml"><math>'
            r'<semantics><mi>glyph</mi><annotation encoding="application/x-tex">\sqrt{x_i}</annotation>'
            r'</semantics></math></span><span class="katex-html">glyph</span></span> after.</p>'
            r'<span class="MathJax_Preview">preview</span><script type="math/tex; mode=display">a_1=42</script>'
            r'<script>ignore()</script></body></html>')
    doc, _ = content.extract_html(html, URL)
    for md in doc["variants"].values():
        assert md.count(r"$\sqrt{x_i}$") == 1 and "after." in md
        assert md.count("$$") == 2 and "a_1=42" in md
        assert not any(s in md for s in ("glyph", "preview", "ignore()"))


def test_non_strict_low_recall_retries_intact_tree():
    paragraph = PROSE + "Engineers reviewed the flight logs after each launch to check the data for missing values."
    body = f"<p>{paragraph}</p>" * 3
    html = ('<html><head><meta property="og:type" content="website"></head>'
            f'<body><div class="sidebar-wrapper">{body}</div></body></html>')
    tree = content.parse_tree(html)
    before = lxml.html.tostring(tree)
    assert content._trafilatura_text(tree, URL, fast=True) == paragraph
    assert lxml.html.tostring(tree) == before

    doc, _ = content.extract_html(html, URL, force_article=True)
    assert doc["content"] == "\n\n".join([paragraph] * 3)


def test_code_shortcut_requires_visible_examples_and_respects_explicit_article():
    code = "".join(f"<pre>print('test {i}')</pre>" for i in range(24))
    html = f'<html><body><main>{code}<p>{PROSE * 3}</p><p>{PROSE * 3}</p></main></body></html>'
    doc, step = content.extract_html(html, URL)
    assert step["picked"] == "page" and doc["variants"]["article"] is None
    assert "print('test 23')" in doc["content"]
    forced, _ = content.extract_html(html, URL, force_article=True)
    hidden, _ = content.extract_html(html.replace(code, f'<div hidden>{code}</div>'), URL)
    assert PROSE in forced["variants"]["article"] and PROSE in hidden["variants"]["article"]


def test_price_evidence_does_not_skip_an_explicit_news_article():
    offers = "".join(f"<div>Monthly subscription plan {i}: ${i + 1}</div>" for i in range(60))
    story = f"<p>{PROSE * 3}</p><p>{PROSE * 3}</p>{offers}"
    catalog, _ = content.extract_html(f"<html><body><main>{story}</main></body></html>", URL)
    news, _ = content.extract_html(f"<html><body><main><article>{story}</article></main></body></html>", URL)
    assert catalog["variants"]["article"] is None and "$60" in catalog["content"]
    assert PROSE in news["variants"]["article"]


@pytest.mark.parametrize("number", range(1, 10))
def test_focus_single_digit_belongs_to_its_name(number):
    pages = [f"Pioneer {i} carried instrument Z{i} on this flight. {PROSE * 2}" for i in range(1, 12)]
    pages.append(f"Pioneer 12 carried instrument Q and {number} batteries. {PROSE * 2}")
    piece, matched = content.focus("\n\n".join(pages), f"Pioneer {number} instrument", 100)
    assert matched and f"instrument Z{number} " in piece


def test_focus_cache_separates_inputs_and_rebuilds_response(monkeypatch):
    monkeypatch.setattr(service_read, "_FOCUS_VIEWS", OrderedDict())
    calls = []

    def focus(text, objective, budget, *, include_lead, fill):
        calls.append((text, objective, budget, include_lead))
        return text[:budget], True, 0.75

    monkeypatch.setattr(content, "focus_with_coverage", focus)

    def shape(text="# One\nabc\n# Two\ndef", **kwargs):
        # A direct read returns a text that fits whole; a search excerpt always ranks.
        view = {"objective": "abc", "max_chars": 500, "format": "auto", "section": None, "_track_cov": True}
        view.update(kwargs)
        return service_read.ReadMixin._shape(None, {"content": text}, view, time.monotonic())

    first = shape()
    first["headings"].clear()
    again = shape(include_lead=False)
    assert again["headings"] and again["_focus_cov"] == 0.75 and len(calls) == 1
    shape(objective="def")
    shape(max_chars=501)
    shape(include_lead=True)
    assert shape(section="Two")["content"] == "# Two\ndef"
    assert shape("updated")["content"] == "updated"
    assert len(calls) == 6
    shape("界" * 140_000, max_chars=140_000)
    shape("界" * 140_000, max_chars=140_000)
    assert len(calls) == 8  # Oversized Unicode excerpts are never retained.
    for i in range(260):
        shape(objective=f"instrument {i}")
    shape(objective="instrument 259")
    assert len(calls) == 268
    shape(objective="instrument 0")
    assert len(calls) == 269  # The oldest entry was evicted.
    for i in range(44):
        shape("界" * 100_000, objective=str(i), max_chars=100_000)
    shape("界" * 100_000, objective="43", max_chars=100_000)
    assert len(calls) == 313  # Large results fit individually.
    shape("界" * 100_000, objective="0", max_chars=100_000)
    assert len(calls) == 314  # The byte limit evicts before the count limit.


def test_page_markdown_unwraps_unclosed_chrome_around_main():
    html = (
        "<html><body><nav><a href='/'>Home</a>"
        "<main><h1>Recovered Story</h1><p>Body text trapped inside an unclosed nav wrapper.</p></main>"
        "</body></html>"
    )
    page = content.page_markdown(html, "https://example.com/story")
    assert "Recovered Story" in page
    assert "trapped inside an unclosed nav wrapper" in page


def test_restore_math_clears_hidden_attrs_and_whitespace_annotations():
    html = (
        "<html><body><main>"
        "<p>Inline <script type='math/tex' style='display:none'>E=mc^2</script> "
        "and <math aria-hidden='true'><semantics>"
        "<annotation encoding='application/x-tex'>a^2+b^2=c^2</annotation>"
        "</semantics></math> "
        "plus <math alttext='x+1'><semantics>"
        "<annotation encoding='application/x-tex'>   </annotation>"
        "</semantics></math> end.</p>"
        "</main></body></html>"
    )
    page = content.page_markdown(html, "https://example.com/math")
    assert "$E=mc^2$" in page
    assert "$a^2+b^2=c^2$" in page
    assert "$x+1$" in page
