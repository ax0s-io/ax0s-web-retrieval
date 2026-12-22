"""Offline public-page recovery and evidence-preserving focus windows."""

import asyncio
import json
from datetime import date, timedelta
from time import thread_time
from types import SimpleNamespace

import pytest

from retrieval import content, scholar, sources


URL = "https://example.org/help/"


@pytest.mark.parametrize("mime", ["text/csv; charset=windows-1252", "application/csv"])
@pytest.mark.parametrize("export", ["name,city\nJosé,Málaga", "name;city\nA;B", "name\nAlice\nBob"])
def test_csv_does_not_require_utf8_or_a_specific_delimiter(mime, export):
    body = export.encode("cp1252")
    assert content.kind_of(mime, body, URL) == "text"
    assert content.text_doc(body)["content"] == export


@pytest.mark.parametrize("mime", ["text/csv", "text/tab-separated-values", "text/plain"])
def test_explicit_text_types_skip_binary_checks(mime):
    assert content.kind_of(mime, b"Jos\xe9\tM\xe1laga\0", URL) == "text"


def test_application_csv_checks_for_nuls_in_the_first_8192_bytes():
    assert content.kind_of("application/csv", b"a" * 8191 + b"\0", URL) == "binary"
    assert content.kind_of("application/csv", b"a" * 8192 + b"\0", URL) == "text"


@pytest.mark.parametrize("delimiter", [",", "\t"])
def test_excel_mime_accepts_only_valid_delimited_text(delimiter):
    mime = "application/vnd.ms-excel"
    body = f"city{delimiter}count\r\nMalmö{delimiter}3\r\n".encode()
    assert content.kind_of(mime, body, URL) == "text"
    assert content.kind_of(mime, body + b"\0", URL) == "binary"
    assert content.kind_of(mime, body + b"\xff", URL) == "binary"


def test_excel_mime_does_not_promote_workbooks_or_arbitrary_text():
    assert content.kind_of("application/vnd.ms-excel", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", URL) == "binary"
    assert content.kind_of("application/vnd.ms-excel", b"Sorry, not an export.\nPlease try again.", URL) == "binary"


@pytest.mark.parametrize("mime", ["application/csv", "text/csv", "text/tab-separated-values", "application/vnd.ms-excel"])
def test_pdf_and_html_signatures_override_export_mime(mime):
    assert content.kind_of(mime, b"%PDF-1.7", URL) == "pdf"
    assert content.kind_of(mime, b"<html>Not a download</html>", URL) == "html"


@pytest.mark.parametrize("start,end", [("<main>", "</main>"), ('<div role="main">', "</div>")])
@pytest.mark.parametrize("banner", ["", ' role="banner"'])
def test_malformed_site_header_does_not_swallow_help_index(start, end, banner):
    # An unclosed wrapper makes lxml nest the main region inside the site header.
    questions = [
        "How can I update my contact information?",
        "What happens when I change my billing address?",
        "Where can I download my monthly invoices?",
        "How do I report an error on a recent invoice?",
        "When will I receive a refund for a returned item?",
        "Can I add another person to my account?",
    ]
    links = "".join(f'<li><a href="q{i}">{q}</a></li>' for i, q in enumerate(questions))
    html = f"""<html><body>
        <a href="#content">Skip to content</a>
        <header{banner}>Site menu<div><nav>Login</nav></header>
        {start}
          <header><h1>Billing</h1></header>
          <nav>Unrelated links</nav>
          <ul>{links}</ul>
        {end}
        <footer>Terms</footer><div id="app"></div>
    </body></html>"""

    doc, _ = content.extract_html(html, URL)
    md = doc["content"]
    assert md.startswith("# Billing")
    for i, q in enumerate(questions):
        assert f"[{q}]({URL}q{i})" in md
    assert not any(s in md for s in ("Skip to content", "Site menu", "Login", "Unrelated links", "Terms"))
    assert not content.looks_js_shell(html, content.text_len(md))


@pytest.mark.parametrize("wrapper,expected", [
    ("<header hidden><main>Hidden text</main></header>", "Outside"),
    ('<header aria-hidden="true"><main>Hidden text</main></header>', "Outside"),
    ("<header>Menu<main hidden>Hidden text</main></header>", "Outside"),
    ("<header>Menu<main>Decoy</main></header><main>Visible</main>", "Visible"),
    ("<main><header>Menu</header><p>Visible</p></main>", "Visible"),
    ('<main><header aria-hidden="true"><h1>Decoy</h1></header>Visible</main>', "Visible"),
])
def test_hidden_or_ordinary_headers_are_still_stripped(wrapper, expected):
    html = f"<html><body>{wrapper}<p>Outside</p></body></html>"
    assert content.page_markdown(html, URL) == expected


def link_bar(labels=("Home", "News", "About", "Store", "Contact"), target="/item"):
    return " ".join(f'<a href="{target}{i}">{label}</a>' for i, label in enumerate(labels))


PARAGRAPH = "The regional office records passenger counts and publishes monthly statistics. " * 9
ARTICLE = f"<p>{PARAGRAPH}</p><p>{PARAGRAPH}</p>"


def test_isolated_leading_links_after_copyright_removed_without_changing_body():
    copyright_line = "Copyright © 2025. All rights reserved. " + "Licensed for educational use. " * 3
    html = f"<body><p>{copyright_line}</p>{link_bar()}<h1>Guide</h1>{link_bar(target='/inside')}{ARTICLE}</body>"
    md = content.page_markdown(html, URL)
    assert "Copyright" in md and "/item0" not in md
    assert "# Guide" in md and "[Home](https://example.org/inside0)" in md
    assert md.count("monthly statistics") == 18


@pytest.mark.parametrize("bar,body", [
    (link_bar(), "<p>A directory.</p>"),
    (link_bar(), f"<p>{PARAGRAPH * 2}</p>"),
    (f"<p>Copyright © {'All rights reserved. ' * 6}</p>" + link_bar(), f"<p>{PARAGRAPH * 2}</p>"),
    (link_bar(target="#"), ARTICLE),
    (link_bar(["A", "B", "C", "D"]), ARTICLE),
    (link_bar(["Read the monthly passenger reports", "B", "C", "D", "E"]), ARTICLE),
    (link_bar(["Reports and correspondence"] * 5), ARTICLE),
    ("See also: " + link_bar(), ARTICLE),
    (link_bar() + "<br>See also", ARTICLE),
])
def test_directory_or_ambiguous_leading_links_survive(bar, body):
    md = content.page_markdown(f"<body>{bar}<h1>Reports</h1>{body}</body>", URL)
    assert md.count("](") >= 4


@pytest.mark.parametrize("prefix", [
    "<h2>Section</h2>", "<pre>example()</pre>", "<ol><li>Step</li></ol>",
    "<blockquote>Quoted.</blockquote>", "<table><tr><td>Rates</td></tr></table>",
    f"<p>{PARAGRAPH}</p>",
])
def test_leading_link_cleanup_stops_at_first_content_block(prefix):
    md = content.page_markdown(f"<body>{prefix}{link_bar()}{ARTICLE}</body>", URL)
    assert "[Contact](https://example.org/item4)" in md


SCRIPTS = "".join(f'<script src="/analytics-{i}.js"></script>' for i in range(4))


@pytest.mark.parametrize("scripts", ["", SCRIPTS])
def test_short_complete_profile_ignores_analytics_count(scripts):
    bio = "Jon Sobel is an artist and photographer based in Portland, Maine."
    html = f"<html><head>{scripts}</head><body><main><p>{bio}</p></main></body></html>"
    doc, _ = content.extract_html(html, URL)
    assert doc["content"] == bio
    assert not content.looks_js_shell(html.encode(), content.text_len(doc["content"]))


@pytest.mark.parametrize("body", [
    '<div id = "root"></div>',
    '<div id="app"><!-- loading --></div><script src="/bundle.js"></script>',
    '<div id="app">Loading your account, please wait while we fetch your records.</div>',
    "<noscript>Please enable JavaScript to continue.</noscript>",
    "<nav>Home About Account Pricing Careers Locations Contact Support</nav>" + SCRIPTS,
    "<p>Log in to view all records and make changes to your profile.</p>" + SCRIPTS,
    "<p>You must be signed in to access all records in your account.</p>" + SCRIPTS,
    '<form><input type="password"></form><p>Welcome back! Enter your details to see your account.</p>' + SCRIPTS,
    "<h1>Verify you are human</h1><p>Complete the security check before proceeding.</p>" + SCRIPTS,
    "<p>Home</p><script>" + "boot();" * 300 + "</script>",
])
def test_thin_shells_and_access_walls_are_not_complete(body):
    html = f"<html><body>{body}</body></html>"
    doc, _ = content.extract_html(html, URL)
    assert content.looks_js_shell(html, content.text_len(doc["content"]))


@pytest.mark.parametrize("pattern,opener", [
    (content.MOUNT, b'<div id="root" '),
    (content.EMBEDDED_WALL, b'<meta content="false" '),
    (content.EMBEDDED_WALL, b'<meta itemprop="isAccessibleForFree" '),
])
def test_unclosed_tags_do_not_rescan_following_openers(pattern, opener):
    size = 1 << 20
    raw = (opener * (size // len(opener) + 1))[:size]
    start = thread_time()
    assert not pattern.search(raw)
    assert thread_time() - start < 0.5


def test_unclosed_tag_cannot_borrow_attributes_from_the_next_tag():
    assert not content.MOUNT.search(b'<div class="other" <aside id="root"></div>')
    assert not content.EMBEDDED_WALL.search(b'<meta content="false" <meta itemprop="isAccessibleForFree">')


ANSWER1 = ("To replace a damaged card, bring the original receipt to the transit office. "
           "The clerk will ask for proof of residence and a photo ID.")
ANSWER2 = ("The first replacement each year is free. The office charges a small fee for "
           "each subsequent replacement during the same year.")
BODY = f"{ANSWER1} {ANSWER2}"


def shell(schema, extra="", wall=""):
    return (
        f'<html><head><script type="application/ld+json">{json.dumps(schema)}</script></head>'
        f'<body><a href="#content">Skip to content</a>{wall}<div id="root"></div>{extra}</body></html>'
    )


@pytest.mark.parametrize("schema", [
    {"@type": "Article", "articleBody": BODY},
    {"@graph": [{"@type": "WebPage", "mainEntity": {"@type": "Article", "articleBody": BODY}}]},
])
def test_skip_link_does_not_preempt_article(schema):
    doc, _ = content.extract_html(shell(schema), URL)
    assert BODY in doc["content"] and "Skip to content" not in doc["content"]


def test_faq_preserves_question_answer_pairs_in_source_order():
    faq = {"@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": "How do I apply?", "acceptedAnswer": {"text": ANSWER1}},
        {"@type": "Question", "name": "What is the fee?", "acceptedAnswer": [{"text": ANSWER2}]},
    ]}
    doc, _ = content.extract_html(shell(faq), URL)
    md = doc["content"]
    assert md.index("How do I apply?") < md.index(ANSWER1) < md.index("What is the fee?") < md.index(ANSWER2)


@pytest.mark.parametrize("script", [
    '<script type="application/json">{"articleBody":' + json.dumps(BODY) + '}</script>',
    "<script>window.__INITIAL_STATE__ = " + json.dumps({"article": {"title": "Card rules", "body": BODY}}) + ";</script>",
    "<script>window.__NUXT__=" + json.dumps({"data": [{"post": {"content": f"<p>{BODY}</p>"}}]}) + "</script>",
])
def test_public_static_state_recovers_only_named_article_content(script):
    doc, _ = content.extract_html(shell({}, script), URL)
    assert BODY in doc["content"]
    assert "<p>" not in doc["content"]
    restricted, _ = content.extract_html(shell({}, script, "<h1>Subscribe to read</h1>"), URL)
    assert BODY not in restricted["content"]


@pytest.mark.parametrize("data", [
    {"config": {"articleBody": BODY}},
    {"user": {"post": {"body": BODY}}},
    {"navigation": {"description": BODY}},
    {"props": {"title": "Configuration data", "value": BODY}},
])
def test_unrelated_application_data_is_not_article_copy(data):
    html = shell({}, f'<script type="application/json">{json.dumps(data)}</script>')
    doc, _ = content.extract_html(html, URL)
    assert BODY not in doc["content"]


def test_hydration_ignores_executable_script_and_unrelated_state():
    script = "<script>window.__NUXT__=" + json.dumps({"post": {"body": BODY}}) + ";run()</script>"
    doc, _ = content.extract_html(shell({}, script), URL)
    assert BODY not in doc["content"]


def next_data(props):
    data = {"props": {"pageProps": props}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


@pytest.mark.parametrize("field", ["articleBody", "paragraphs", "body", "content"])
@pytest.mark.parametrize("source", ["ld", "next", "state"])
def test_public_article_paragraphs_keep_order_and_strip_markup(source, field):
    article = {field: [f"<p>{ANSWER1}<script>privateWidget()</script></p>", ANSWER2]}
    if source == "ld":
        html = shell({"@graph": [{"mainEntity": {"@type": ["NewsArticle", "Article"], **article}}]})
    elif source == "next":
        html = shell({}, next_data({"article": article, "config": {"body": [PARAGRAPH]}}))
    else:
        data = {"data": [{"post": article}]}
        html = shell({}, f"<script>window.__INITIAL_STATE__ = {json.dumps(data)};</script>")
    # A literal </script> would terminate the surrounding JSON script in the HTML parser.
    html = html.replace("privateWidget()</script>", r"privateWidget()<\/script>")
    doc, step = content.extract_html(html, URL)
    assert step["picked"] == "embedded-json"
    assert doc["content"] == ANSWER1 + "\n\n" + ANSWER2


@pytest.mark.parametrize("wall", [
    '<input type="password">', '<p>Sign in to continue</p>', '<p>Subscribers-only</p>',
    '<meta content="false" itemprop="isAccessibleForFree">', '<h1>Verify you are human</h1>',
    '<script type="application/ld+json">{"isAccessibleForFree":false}</script>',
])
def test_article_arrays_behind_access_walls_never_reach_any_variant(wall):
    article = {"paragraphs": [ANSWER1, ANSWER2]}
    html = shell({"@type": "Article", **article}, next_data({"article": article}), wall)
    doc, _ = content.extract_html(html, URL)
    assert doc["backend"] != "embedded-json"
    assert all(ANSWER1 not in (md or "") for md in (doc["content"], *doc["variants"].values()))


@pytest.mark.parametrize("props", [
    {"content": [ANSWER1, ANSWER2]},
    {"config": {"article": {"body": [ANSWER1, ANSWER2]}}},
    {"user": {"post": {"content": [ANSWER1, ANSWER2]}}},
    {"related": [{"@type": "Article", "articleBody": [ANSWER1, ANSWER2]}]},
    {"post": {"content": [BODY, {"text": PARAGRAPH}]}},
    {"article": {"body": [BODY, "https://example.org/admin"]}},
    {"article": {"paragraphs": [ANSWER1] * 81}},
    {"article": {"body": [PARAGRAPH * 200]}},
])
def test_non_article_mixed_and_oversized_arrays_do_not_feed_generic_next_extractor(props):
    doc, _ = content.extract_html(shell({}, next_data(props)), URL)
    assert doc["backend"] != "embedded-json"
    assert ANSWER1 not in doc["content"] and PARAGRAPH not in doc["content"]


def test_short_paragraph_arrays_cannot_borrow_headline_to_meet_custom_threshold():
    schema = {"@type": "Article", "headline": "Replacement policy for transit cards", "body": [ANSWER1, ANSWER2]}
    doc, _ = content.extract_html(shell(schema), URL, thin_chars=len(BODY) + 1)
    assert doc["backend"] != "embedded-json" and ANSWER1 not in doc["content"]


def test_one_article_body_even_when_both_schema_and_hydration_expose_it():
    article = {"headline": "Replacement policy", "paragraphs": [ANSWER1, ANSWER2]}
    html = shell({"@type": "Article", **article}, next_data({"article": article}))
    doc, _ = content.extract_html(html, URL)
    assert doc["content"] == f"## Replacement policy\n\n{ANSWER1}\n\n{ANSWER2}"


def test_deeply_nested_json_before_a_valid_article_is_ignored():
    malformed = '<script type="application/ld+json">' + "[" * 10_000 + "]" * 10_000 + "</script>"
    html = shell({}, malformed + next_data({"article": {"paragraphs": [ANSWER1, ANSWER2]}}))
    doc, _ = content.extract_html(html, URL)
    assert doc["content"] == ANSWER1 + "\n\n" + ANSWER2


def test_article_arrays_only_on_public_literal_json_shells():
    article = {"paragraphs": [ANSWER1, ANSWER2]}
    script = "<script>window.__NUXT__=" + json.dumps({"post": article}) + ";run()</script>"
    for html in (
        shell({}, script),
        shell({"@type": "Product", **article}),
        shell({"@type": "Article", **article}, extra=f"<main>{ARTICLE}</main>"),
    ):
        doc, _ = content.extract_html(html, URL)
        assert ANSWER1 not in doc["content"]
    forced, _ = content.extract_html(shell({}, next_data({"article": article})), URL, force_article=True)
    assert ANSWER1 not in forced["content"]


def test_noscript_article_is_readable_without_a_browser():
    html = f'<html><body><div id="app"></div><noscript><article><p>{BODY}</p></article></noscript></body></html>'
    doc, _ = content.extract_html(html, URL)
    assert BODY in doc["content"]


def test_product_schema_preserves_name_and_offer_with_description():
    data = {"@type": "Product", "name": "City transit pass", "description": BODY,
            "offers": [{"@type": "Offer", "price": 25, "priceCurrency": "USD",
                        "availability": "https://schema.org/InStock"}]}
    doc, _ = content.extract_html(shell(data), URL)
    assert all(token in doc["content"] for token in ("City transit pass", "25 USD", "InStock", BODY))


def test_small_json_ld_headline_does_not_suppress_flight_content():
    title = "Transit card replacement rules"
    flight = json.dumps(["$", "p", None, {"children": BODY}])
    script = f"<script>self.__next_f.push([1, {json.dumps(flight)}])</script>"
    doc, _ = content.extract_html(shell({"headline": title}, script), URL)
    assert title in doc["content"] and BODY in doc["content"]


@pytest.mark.parametrize("wall,flags", [
    ("<h1>Sign in to continue</h1>", {}),
    ("<h1>Verify you are human</h1>", {}),
    ("", {"isAccessibleForFree": False}),
])
def test_thin_gated_page_does_not_promote_script_text(wall, flags):
    html = shell({"articleBody": BODY, **flags}, wall=wall)
    doc, _ = content.extract_html(html, URL)
    assert ANSWER1 not in doc["content"]
    assert ANSWER1 not in (doc["variants"]["article"] or "")
    assert content.looks_js_shell(html, content.text_len(doc["content"]))


@pytest.mark.parametrize("count", [4, 12])
def test_link_hub_cannot_replace_a_substantial_body_with_fewer_readable_chars(count):
    links = "".join(f'<a href="/{"x" * 80}/{i}">Office hours for zone {i}</a> ' for i in range(count))
    html = f"<html><body><main>{links}</main><div>{PARAGRAPH}</div></body></html>"
    doc, step = content.extract_html(html, URL)
    assert len(doc["variants"]["page"]) > 400
    assert step["picked"] == "article" and "monthly statistics" in doc["content"]


def test_image_captions_do_not_form_a_link_hub():
    assert content.link_share("![Cover](https://example.org/image.jpg)") == 0


def test_thin_article_keeps_a_fuller_rendered_body_even_without_main():
    links = link_bar(["Request a new card", "Contact the office", "Report a stolen card", "Find pickup locations"])
    html = f"<html><body><h1>Transit passes</h1>{links}<p>{ANSWER1}</p></body></html>"
    doc, _ = content.extract_html(html, URL)
    assert ANSWER1 in doc["content"] and "Find pickup locations" in doc["content"]
    article, _ = content.extract_html(html, URL, force_article=True)
    assert article["content"] == ANSWER1


def test_login_form_does_not_turn_a_thin_extraction_into_a_complete_read():
    links = link_bar(["Forgot your username?", "Forgot your password?", "Recover my account", "Request access"])
    html = (f'<html><body><form><input type="password"><h1>Account settings</h1>{links}'
            f'<p>{ANSWER1}</p></form></body></html>')
    doc, _ = content.extract_html(html, URL)
    assert content.text_len(doc["variants"]["page"]) >= 200
    assert content.looks_js_shell(html, content.text_len(doc["content"]))


def test_discussion_auto_keeps_opening_post_but_page_keeps_replies():
    replies = '<div class="comment">Reader response with more details about a different subject.</div>' * 25
    html = f'<html><body class="discussion-thread"><main><article><p>{BODY}</p></article>{replies}</main></body></html>'
    doc, _ = content.extract_html(html, URL)
    assert doc["content"] == BODY
    assert "Reader response" in doc["variants"]["page"]
    regular, _ = content.extract_html(html.replace("discussion-thread", "guide"), URL)
    assert "Reader response" in regular["content"]


def test_inline_hover_card_keeps_the_reference_but_not_its_related_links():
    hover = ('<span><a href="/profile">Sam Rivera</a><span>'
             '<a href="/profile">Sam Rivera</a><a href="/stories">Other headlines</a>'
             '<a href="/profile">Read more</a></span></span>')
    html = f"<html><body><article><p>Author {hover} wrote this. {ANSWER1}</p><p>{ANSWER2}</p></article></body></html>"
    doc, _ = content.extract_html(html, URL)
    assert doc["content"].count("Sam Rivera") == 1
    assert "Other headlines" not in doc["content"] and "wrote this." in doc["content"]


def test_hidden_microdata_copy_not_appended_to_visible_article():
    html = (f'<article>{ARTICLE}</article>'
            f'<div itemscope style="color:red; DISPLAY: none !important">'
            f'<div itemprop="articleBody">Duplicate metadata. {PARAGRAPH}</div></div>')
    doc, _ = content.extract_html(html, URL)
    assert "monthly statistics" in doc["content"] and "Duplicate metadata" not in doc["content"]
    assert "Duplicate metadata" not in content.page_markdown(html, URL)


LARGE_SCRIPT = '<script type="application/json">' + json.dumps({"config": "x" * 4000}) + "</script>"


@pytest.mark.parametrize("scripts", [SCRIPTS, LARGE_SCRIPT])
def test_short_rendered_contact_card_counts_link_labels_not_just_non_link_copy(scripts):
    links = link_bar(["Portfolio", "Studio", "Writing", "Projects"])
    html = f"<html><head>{scripts}</head><body><div><span>Sam Rivera</span><br>Photographer<br>{links}</div></body></html>"
    doc, _ = content.extract_html(html, URL)
    assert "Sam Rivera" in doc["content"]
    assert not content.looks_js_shell(html, content.text_len(doc["content"]))


def test_inline_script_size_does_not_overrule_rendered_body_or_directory():
    for body in (f"<p>{ANSWER1}</p>", link_bar(["Garden furniture", "Landscaping tools", "Seasonal plants"])):
        html = f"<html><head>{LARGE_SCRIPT}</head><body><main>{body}</main></body></html>"
        doc, _ = content.extract_html(html, URL)
        assert not content.looks_js_shell(html, content.text_len(doc["content"]))


@pytest.mark.parametrize("stub", [
    "<div>All rights reserved. We use essential cookies on this site to improve your experience.</div>",
    "<main><h4>You are being redirected</h4><p>If this does not happen in a few seconds, follow this link.</p></main>",
    "<main><nav>" + link_bar() + "</nav></main>",
    '<main><div class="cookie-banner"><p>We use cookies to remember your browsing preferences.</p></div></main>',
    '<main><p style="display:none">' + ANSWER1 + "</p></main>",
    "<main><div aria-hidden='true'>" + ANSWER1 + "</div></main>",
    "<main><p>Loading the rest of the page, this may take a moment.</p></main>",
    "<main><div id='app'></div><p>" + ANSWER1 + "</p></main>",
])
def test_heavily_scripted_page_needs_real_content(stub):
    html = f"<html><head>{LARGE_SCRIPT}{SCRIPTS}</head><body>{stub}</body></html>"
    assert content.looks_js_shell(html, 100)


def test_short_directory_without_embedded_body_keeps_absolute_links():
    html = '<html><body><a href="apply">Apply now</a> <a href="faq">Frequently asked questions</a></body></html>'
    doc, _ = content.extract_html(html, URL)
    assert f"[Apply now]({URL}apply)" in doc["content"]
    assert f"[Frequently asked questions]({URL}faq)" in doc["content"]


def test_large_public_link_index_still_beats_embedded_description():
    page = shell({"description": BODY}, extra="<main>" + "".join(
        f'<a href="item-{i}">Monthly report number {i}</a>' for i in range(20)
    ) + "</main>")
    doc, _ = content.extract_html(page, URL)
    assert "Monthly report number 19" in doc["content"] and ANSWER1 not in doc["content"]


@pytest.mark.parametrize("caption,outer", [("Study results\n", True), ("", False), ("Study results\n", False)])
def test_oversized_table_keeps_rare_match_and_column_names(caption, outer):
    def row(cells):
        return f"| {cells} |" if outer else cells

    header = row("Site | Renewal date | State") + "\n" + row(":--- | ---: | ---")
    rows = [row(f"Office {i} | 2020-07-01 | Pending") for i in range(64)]
    rows[58] = row("Silver Lake | 2024-12-31 | Renewed")
    doc = caption + header + "\n" + "\n".join(rows)
    md, matched, cov = content.focus_with_coverage(doc, '"Silver Lake" Renewed', 135)
    assert matched and cov == 1 and len(md) <= 135
    assert header in md and rows[58] in md.splitlines()


@pytest.mark.parametrize("delimiter", [",", "\t", "  "])
def test_dated_series_keeps_column_units_and_adjacent_dates_across_splits(delimiter):
    header = f"observation_date{delimiter}TEDRATE (%)"
    rows = [f"{date(2007, 1, 1) + timedelta(days=i)}{delimiter}0.25" for i in range(180)]
    doc = "\n".join([header, *rows])
    chunks = content.chunks(doc)
    assert len(chunks) > 2 and all(part.splitlines()[0] == header for part in chunks)
    # Center on the first observation of the second chunk, which needs the previous chunk too.
    i = rows.index(chunks[1].splitlines()[1])
    expected = "\n".join([header, *rows[i - 1:i + 2]])
    md, matched, cov = content.focus_with_coverage(doc, f"TEDRATE {rows[i][:10]}", len(expected))
    assert matched and cov == 1 and md == expected


def test_headerless_series_does_not_repeat_the_first_observation():
    rows = [f"{date(2021, 1, 1) + timedelta(days=i)} 12.5" for i in range(130)]
    doc = "\n".join(rows)
    assert "\n".join(content.chunks(doc)) == doc
    expected = "\n".join(rows[104:107])
    assert content.focus(doc, rows[105][:10], len(expected)) == (expected, True)


@pytest.mark.parametrize("delimiter", [",", "\t"])
def test_quoted_cells_and_identifiers_stay_on_the_matching_row(delimiter):
    header = delimiter.join(["Office", "Account", "Status"])
    rows = [delimiter.join(['"Portland, ME"', f"12345{i:03}", "Closed. See notes."]) for i in range(160)]
    rows[62] = delimiter.join(['"Cedar Falls"', "12345678", "Open. Call today."])
    # This later chunk has both search terms, but they belong to different accounts.
    rows[144] = delimiter.join(['"Cedar Falls"', "123456789", "Closed. See notes."])
    rows[145] = delimiter.join(['"Yellow Falls"', "12345678", "Closed. See notes."])
    doc = "\n".join([header, *rows])
    expected = header + "\n" + rows[62]
    excerpt, matched, cov = content.focus_with_coverage(doc, '"Cedar Falls" 12345678', len(expected))
    assert matched and cov == 1 and excerpt == expected


def test_bare_year_does_not_outrank_the_subject_of_the_query():
    conference = "The conference was held in Lyon in 2019."
    gdp = "France reported gross domestic product of $2.7 trillion."
    doc = f"{conference}\n\n{gdp}" + " Figures are adjusted to account for inflation." * 16
    excerpt, matched, _ = content.focus_with_coverage(doc, "France gross domestic product 2019", 300)
    assert matched and gdp in excerpt and "Lyon" not in excerpt


def test_wide_record_keeps_the_exact_phrase_and_identifier_in_the_same_window():
    hit = "North River Water District 394812716"
    text = "394812717 " + "other notes " * 80 + hit + " more detail" * 40
    excerpt, matched, cov = content.focus_with_coverage(text, '"North River Water District" 394812716', 44)
    assert matched and cov == 1 and hit in excerpt and len(excerpt) <= 44


def test_short_preamble_does_not_hide_captioned_table_header():
    rows = [f"Town {i} | 2005-05-07" for i in range(15)] + ["Pine Valley | 2022-11-28"]
    table = "Unrelated introduction.\n\nReleases\nTown | Release day\n--- | ---\n" + "\n".join(rows)
    md, matched = content.focus(table, "Pine Valley", 100)
    assert matched and "Town | Release day" in md and rows[-1] in md.splitlines()


def test_oversized_paragraph_prefers_best_sentence_not_first_match():
    intro = "The review board met every month. " * 16
    final = "The review board appointed Marta Lopez on 2011-08-09."
    md, matched = content.focus(intro + final, 'review board "Marta Lopez"', 98)
    assert matched and final in md and len(md) <= 98


def test_single_long_sentence_centers_on_actual_hit():
    text = "ordinary background " * 48 + "archaeological survey in 1824" + " further detail" * 8
    md, matched = content.focus(text, "archaeological survey", 90)
    assert matched and "archaeological survey in 1824" in md and len(md) <= 90


def test_heading_cost_is_reserved_before_packing_last_date():
    heading = "## Appointment history of the regional planning committee"
    previous = f"{heading}\n\n" + "The original committee was formed by volunteers. " * 14
    date = "The incoming chair was Pilar Ramos, appointed on 1987-05-22."
    passage = "The nomination period ran for three weeks. " * 5 + date
    budget = len(passage) + 1
    md, matched = content.focus(previous + "\n\n" + passage, "Pilar Ramos", budget)
    assert matched and md.startswith(heading) and md.endswith(date) and len(md) <= budget


def test_secondary_hit_cannot_push_last_date_out_of_budget():
    heading = "## Annual observation records by ward and census tract"
    background = "The remainder of the schedule did not change. " * 14
    extra = "Historic " + "data " * 28 + "maps"
    hit = "The office was notified yesterday. " * 5 + "Silver Lake renewed on 2022-02-02."
    doc = "\n\n".join([heading, background, extra, background, hit])
    md, matched = content.focus(doc, "Historic Silver Lake renewed", len(extra) + len(hit) + 5)
    assert matched and md.startswith(heading) and md.endswith("Silver Lake renewed on 2022-02-02.")


def test_lead_cannot_crowd_out_match_in_oversized_chunk():
    intro = "An annual public report. " * 30
    later = "filler " * 240 + "municipal data released on 1977-05-11"
    md, matched, _ = content.focus_with_coverage(intro + "\n\n" + later, "municipal data", 1400, include_lead=True)
    assert matched and md.startswith("An annual public report")
    assert "municipal data released on 1977-05-11" in md and len(md) <= 1400


@pytest.mark.parametrize("stamp,expected", [
    ("", None),
    ('<time pubdate datetime="2023-03-18"></time>', "2023-03-18"),
    ('<time itemprop="datePublished" datetime="2023-03-19"></time>', "2023-03-19"),
    ('<header><time datetime="2023-03-20"></time></header>', "2023-03-20"),
    ('<meta property="article:published_time" content="2023-03-21">', "2023-03-21"),
    ('<meta property="article:published_time" content="2025-01-02T00:01:00+03:00">', "2025-01-02T00:01:00+03:00"),  # another day in UTC, so the offset stays
    ('<meta property="article:published_time" content="2025-01-02T00:01:00">', "2025-01-02"),
    ('<header><time itemprop="dateModified" datetime="2023-03-22"></time></header>', None),
])
def test_historical_inline_time_is_not_publication_date(stamp, expected):
    html = f'<article><p>The hall opened on <time datetime="1890-01-01">January 1</time>.</p>{stamp}</article>'
    doc, _ = content.extract_html(html, URL)
    assert doc["published_at"] == expected


def test_only_exact_raw_file_rewrite_qualifies_for_viewer_fallback():
    viewer = "https://github.com/org/repo/blob/dev/docs/guide.md?plain=1#L22"
    target, reason = sources.rewrite_url(viewer)
    assert target == "https://raw.githubusercontent.com/org/repo/dev/docs/guide.md" and reason
    assert sources.is_raw_file_rewrite(viewer, target)
    assert not sources.is_raw_file_rewrite(viewer, target + ".bak")
    assert not sources.is_raw_file_rewrite(target, target)
    export = "https://docs.google.com/document/d/abc/edit"
    assert not sources.is_raw_file_rewrite(export, sources.rewrite_url(export)[0])


@pytest.mark.parametrize("query", [
    "doctoral dissertation on tidal marshes", "MA thesis on dialect change", "eprints archive phonology",
    "Lopez et al. 2020", "Proceedings of the Royal Society", "NeurIPS proceedings 2021",
    "latest court proceedings today",  # Preserve the v12 proceedings route.
])
def test_scholarly_query_cues(query):
    assert scholar.is_scholarly_query(query)


@pytest.mark.parametrize("query", [
    "Chicago weather 2024", "Tesla sales 2024", "best paper shredder",
    "Apple watch prices 2025", "best study desk for kids", "Canis lupus habitat",
    "Who won the Copa america in 2016?", "Mazda miata 1990 review",
])
def test_ordinary_queries_do_not_trigger_scholarly_search(query):
    assert not scholar.is_scholarly_query(query)


def test_scholarly_search_keeps_finished_providers_and_drains_stalled_one():
    async def run():
        stopped = asyncio.Event()

        async def get(url, **kwargs):
            if url.startswith(scholar.PMC_ESEARCH_API):
                try:
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
                    stopped.set()
            elif url.startswith(scholar.OPENALEX_API):
                data = {"results": [{"title": "Tidal marshes", "id": URL, "publication_year": 2014}]}
            else:
                await asyncio.sleep(0)
                data = {"message": {"items": [{"title": ["Tidal marshes"], "DOI": "10.1000/example",
                                               "abstract": "Field study of marsh salinity"}]}}
            return SimpleNamespace(status=200, body=json.dumps(data).encode())

        rows = await asyncio.wait_for(scholar.search_scholarly(
            SimpleNamespace(get=get), "tidal marshes salinity", "", timeout=0.02,
        ), timeout=1)
        assert [r["backend"] for r in rows] == ["crossref", "openalex"]
        assert stopped.is_set()

    asyncio.run(run())


def test_plain_document_keeps_its_headings_and_lists():
    prose = "<p>" + "Readers do not block writers and a writer does not block readers. " * 4 + "</p>"
    html = f"<html><body><div>Menu</div><h1>Overview</h1>{prose}<ol><li>Faster in most cases.</li></ol><h1>How it works</h1>{prose * 3}</body></html>"
    text = content.extract_html(html, "https://example.org/wal.html")[0]["content"]
    assert "# Overview" in text and "# How it works" in text and "Faster in most cases." in text
