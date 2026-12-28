"""What a direct read has to get right: no silent bot checks, no facts lost between the page and the caller."""

import time
import asyncio
from unittest.mock import AsyncMock

import pytest

from retrieval import content, content_page, sources
from retrieval.config import Settings
from retrieval.net import Response
from retrieval.service import Service
from retrieval.service_read import _weigh_article

URL = "https://example.org/festival"
PROSE = "".join(f"<p>The festival returned to the harbour for its {n} edition with a wide programme of music.</p>" for n in
                ("first", "second", "third", "fourth", "fifth", "sixth"))
CARDS = "".join(f"<div class='card'><span>Stage {n}</span><span>{name} plays the harbour stage on Friday evening at {n} o'clock</span></div>"
                for n, name in enumerate(("Shekhinah", "Vusi Nova", "Soweto Choir", "Mi Casa", "Zoe Modiga"), 5))


@pytest.fixture
def svc(tmp_path):
    gateway = Service(Settings(data_dir=str(tmp_path), respect_robots=False, wikipedia_fast_path=False))
    gateway.fetcher.robots_allows = AsyncMock(return_value=True)
    yield gateway
    asyncio.run(gateway.close())
    gateway.cache.db.close()


def serve(svc, pages):
    async def get(url, **kwargs):
        kind, body = pages[url]
        return Response(url, url, 200, kind, body.encode())
    svc.fetcher.get = AsyncMock(side_effect=get)


def read(svc, url=URL, **kwargs):
    return asyncio.run(svc.read([url], render="never", **kwargs))["results"][0]


@pytest.mark.parametrize("title", ["Just a moment&hellip;", "Making sure you&#39;re not a bot!", "Verifying your browser | OpenReview",
                                   "Verifying you&#39;re a human, hang on.."])
def test_a_bot_check_sent_with_status_200_is_not_a_page(svc, title):
    note = "This is a measure against automated requests. The administrator of this website has set it up to protect the server. " * 3
    serve(svc, {URL: ("text/html", f"<html><head><title>{title}</title></head><body><h1>{title}</h1><p>{note}</p></body></html>")})
    doc = read(svc)
    assert doc["outcome"] == "incomplete" and "anti-bot" in doc["warning"]


def test_articles_about_bot_checks_are_pages():
    page = "<html><head><title>{}</title></head><body><p>" + "How these checks work, in detail. " * 40 + "</p></body></html>"
    for title in ("Verifying your browser version in Firefox", "Just a moment of your time", "Making sure you're not a bottleneck"):
        assert not content.looks_blocked(page.format(title))


def test_a_notice_asking_for_javascript_is_not_the_page(svc):
    body = ("<p>We've detected that JavaScript is disabled in this browser. Please enable JavaScript or switch to a supported browser "
            "to continue.</p><p>You can see a list of supported browsers in our Help Center, with our terms and our privacy policy.</p>")
    serve(svc, {URL: ("text/html", f"<html><body>{body}</body></html>")})
    assert read(svc)["outcome"] == "incomplete"


def test_an_objective_reaches_what_the_article_left_out(svc):
    serve(svc, {URL: ("text/html", f"<html><body><article>{PROSE}</article>{CARDS}</body></html>")})
    assert "Shekhinah" not in read(svc, format="article")["content"]
    assert "Shekhinah" in read(svc, objective="when does Shekhinah play")["content"]


def test_scattered_losses_get_a_note(svc):
    text = ["The first long quotation keeps its place because it runs on for a while, " * 6] + [
        f"Short quotation number {i} says something else entirely about topic {i * 7}." for i in range(9)]
    article, page = text[0], "\n\n".join(text)
    doc = {"content": article, "backend": "trafilatura", "variants": {"article": article, "page": page}}
    _weigh_article(doc)
    assert doc["content"] == article and "left out" in doc["_left_out"]


def test_a_difference_in_footnote_marks_or_pictures_is_not_a_loss():
    article = "The committee met on Tuesday to review the harbour budget and voted to delay the final decision until next spring."
    page = article.replace("budget and", "budget[[4]](https://example.org/#n4) and") + "\n\n![A photograph of the harbour committee sitting around a long table](https://example.org/a.jpg)"
    assert content.left_out(article, page)[0] == 0


def test_a_picture_written_into_the_page_is_not_text():
    data = "data:image/png;base64," + "A" * 5000
    page = content.page_markdown(f"<html><body><main><h1>Chart</h1><p>Rent rose. <img src='{data}' alt='Rent by year'></p><a href='{data}'>Save</a>{PROSE}</main></body></html>", URL)
    assert "base64" not in page and "Rent by year" in page and "Save" in page


def test_a_short_list_answer_leaves_room_for_the_rest():
    heads = "\n\n".join(f"**{h} Art**" for h in ("Symbolic", "Classical", "Romantic"))
    body = "\n\n".join(f"Section {i}. The Romantic arts occupied Hegel's lectures, and this part covers point {i} in detail." for i in range(200))
    text, matched, _ = content.focus_with_coverage(f"{heads}\n\n{body}\n\n- Romantic arts: painting, music and poetry", "What are the three Romantic arts?", 4000, fill=True)
    assert matched and 2000 < len(text) <= 4000


def test_a_page_that_fits_is_not_cut_to_its_matching_passages(svc):
    rows = "\n\n".join(f"Paragraph {i} lists berth {i} and its tide." for i in range(20))
    serve(svc, {URL: ("text/markdown", f"# Ledger\n\nThe quartz invoice total is due.\n\n{rows}")})
    doc = read(svc, objective="quartz invoice total")
    assert "berth 19" in doc["content"] and not doc["truncated"] and "focused" not in doc


def test_arxiv_abstract_page_facts_come_with_the_paper(svc):
    abstract, paper = "https://arxiv.org/abs/2502.18222", "https://arxiv.org/html/2502.18222"
    record = ("<html><head><meta name='citation_date' content='2025/02/25'></head><body><div class='dateline'>[Submitted on 25 Feb 2025 (v1), "
              "last revised 8 Jan 2026 (this version, v2)]</div><div class='authors'><a>Lisa Nicklasson</a>, <a>Manolis Tsakiris</a></div>"
              "<div class='metatable'><table><tr><td>Comments:</td><td>19 pages</td></tr></table></div><div class='submission-history'>"
              "<strong>[v1]</strong> Tue, 25 Feb 2025 14:07:36 UTC (32 KB)<br/></div></body></html>")
    serve(svc, {abstract: ("text/html", record), paper: ("text/html", f"<html><body><article><h1>Matroids</h1>{PROSE}</article></body></html>")})
    doc = read(svc, abstract)
    assert doc["author"] == "Lisa Nicklasson, Manolis Tsakiris" and doc["published_at"] == "2025-02-25"
    for fact in ("last revised 8 Jan 2026", "Comments: 19 pages", "[v1] Tue, 25 Feb 2025", "sixth edition"):
        assert fact in doc["content"]
    assert sources.arxiv_record("<html><body>Not an abstract page</body></html>") == {}


def test_a_footnote_mark_does_not_join_the_figure_before_it(svc):
    serve(svc, {URL: ("text/html", f"<html><body><article><h1>Prices</h1>{PROSE}<p>The full plan costs $20<a href='#footnote-1'>1</a> per month for "
                                   f"everybody, as <a href='#terms'>the terms</a> say.</p></article></body></html>")})
    text = read(svc, format="article")["content"]
    assert "$20[1] per month" in text and "as the terms say" in text


def test_same_page_links_go_even_with_parentheses_and_brackets_stay_cheap():
    url = "https://example.org/wiki/Python_(language)"
    page = f"<html><body><article><h1>Python</h1>{PROSE}<p>Read the <a href='#History_(old)'>history</a> and {'[' * 60_000} # end.</p></article></body></html>"
    started = time.perf_counter()
    text = content._trafilatura_text(page, url)
    assert "Read the history and" in text and time.perf_counter() - started < 5


def test_images_without_an_address_leave_their_description_and_code_alone():
    code = "if (![x](){ return x.valid(); }()) return;"
    assert code in sources._md(f"<pre><code>{code}</code></pre>")
    page = content.page_markdown(f"<html><body><main><p>By <img alt='the [old] logo' title='Logo'>us, see <a href='/lang#C#'>C</a> or "
                                 f"<a href='#'>top</a>.</p><pre><code>{code}</code></pre></main></body></html>", "https://example.org/a")
    assert "By the [old] logous, see [C](https://example.org/lang#C#) or [top](https://example.org/a)." in page and code in page


def test_lazy_images_keep_their_address_and_many_images_stay_cheap():
    def page(images):
        return content.page_markdown(f"<html><body><main><p>See {images} here</p></main></body></html>", "https://example.org/a")

    for address in ("data-src='x.png'", "src='' data-src='x.png'", "srcset='w.png 1x,x.png 2x'", "src='DATA:image/gif;base64,AA' data-original='x.png'",
                    "srcset='x.png 1x, data:image/png;base64,AAAA 2x'", "srcset='data:image/png;base64,AAAA 1x, x.png 2x'", "srcset='placeholder.gif 1x' data-srcset='x.png 2x'"):
        assert "![chart](https://cdn.example.org/i/x.png)" in page(f"<base href='https://cdn.example.org/i/'><img {address} alt='chart'>")
    assert "![chart](https://example.org/x.png)" in page("<img src='&#x01;' data-src='&#xffff;x&#x0b;.png' alt='chart'>")
    assert "See chart here" in page("<img srcset='' data-original-width='200' alt='chart'>")
    assert "See abcdef here" in page("<img src='' alt='abc&#x0b;def&#xffff;'>")
    started = time.perf_counter()
    page("<img alt='some picture'>" * 60_000)
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize("bad", ["&#x01;", "&#1", "&#0000011;", "&#xD800;", "&#xffff;", "\uffff", "&#" + "9" * 5000 + ";"])
def test_a_character_xml_forbids_does_not_fail_the_page(bad):
    page = f"<html><body><main><p>See <a href='/x{bad}'>one</a>, <a href='/y{bad}#'>two</a> &#8212; &#x41;&#10;ok.</p></main></body></html>"
    text = content.page_markdown(page, "https://example.org/a").replace("%EF%BF%BD", "")  # what the parser makes of some
    assert "[one](https://example.org/x)" in text and "[two](https://example.org/y)" in text and "\u2014 A\nok." in text


def test_dropping_forbidden_characters_changes_nothing_around_them():
    page = """<html><body><main><p>See <img alt="a&&#1;#11;b" src="x.png"> and <img alt=&#1; src=y.png></p></main>
              <script>location = "/search?q=foo&#2&view=compact"</script></body></html>"""
    text = content.page_markdown(page, "https://example.org/")
    assert "](https://example.org/x.png)" in text and "](https://example.org/y.png)" in text
    assert "foo&#2&view" in content.parse_tree(page).find(".//script").text


def test_strange_attributes_neither_stall_nor_fail_the_page():
    tree = content.parse_tree("<div><p>one</p></div>")
    for i in range(30_000):
        tree.attrib[f"a{i}"] = "x"
    started = time.perf_counter()
    content_page._drop_forbidden(tree)
    assert time.perf_counter() - started < 0.5
    assert "two" in content.page_markdown("<html><body><main><div {foo}='&#1;'>two</div></main></body></html>", "https://example.org/")


@pytest.mark.parametrize("pixel", ["", "<img src='/pixel.gif' width='1' height='1'>", "<img src='data:image/gif;base64,AA' alt=''>"])
@pytest.mark.parametrize("heading", ["", "<h1>Reports</h1>"])
def test_a_short_directory_keeps_its_links(heading, pixel):
    links = "".join(f"<li><a href='/r{i}'>Report number {i}</a></li>" for i in range(5))
    for body in (f"{heading}<ul>{links}</ul>{pixel}", f"{pixel}{heading}<ul>{links}</ul>"):
        assert content.page_markdown(f"<html><body>{body}</body></html>", "https://example.org/").count("example.org/r") == 5


def test_a_menu_in_main_does_not_replace_an_article_outside_it():
    story = "The council approved the new budget on Tuesday after a long debate about roads and schools. " * 4
    links = "".join(f"<li><a href='/c{i}'>Category number {i}</a></li>" for i in range(12))
    page = f"<html><body><main><h1>News</h1><ul>{links}</ul></main><div>{story}</div></body></html>"
    text = content.extract_html(page.encode(), "https://example.org/")[0]["content"]
    assert "The council approved" in text and "example.org/c1" not in text


def test_an_app_shell_still_reads_as_thin():
    links = "".join(f"<li><a href='/r{i}'>Report number {i}</a></li>" for i in range(5))
    page = f"<html><body><ul>{links}</ul><h1>News</h1><div id='app'></div><script src='/app.js'></script></body></html>"
    assert content.page_markdown(page, "https://example.org/") == "# News"


def test_a_list_of_linked_logos_keeps_its_names():
    logos = "".join(f"<li><a href='/{name}'><img src='data:image/png;base64,AAAA' alt='{name}'></a></li>" for name in ("Acme", "Globex", "Initech"))
    text = content.page_markdown(f"<html><body><main><h1>Our partners</h1><ul>{logos}</ul></main></body></html>", "https://example.org/a")
    assert all(f"[{name}](https://example.org/{name})" in text for name in ("Acme", "Globex", "Initech"))


def test_offset_never_hides_text_from_an_objective(svc):
    serve(svc, {URL: ("text/html", f"<html><body><article><h1>Festival</h1>{PROSE}</article></body></html>")})
    page = read(svc, objective="Which edition of the festival came sixth?", offset=8000, max_chars=8000)
    assert "sixth edition" in page["content"] and "offset does not apply" in page["warning"]


@pytest.mark.parametrize("text, asks", [("Kiosk mode requires JavaScript and version 4.2 or later.", False), ("This site requires JavaScript.", True),
                                        ("Please enable JavaScript to continue.", True), ("Our viewer requires JavaScript to run.", True)])
def test_only_a_plea_for_javascript_is_one(text, asks):
    assert content.only_asks_for_js(text) is asks


@pytest.mark.parametrize("paragraphs", [3, 60, 400])  # fits an excerpt, fits a document's share, and too long
def test_a_named_document_comes_back_only_when_it_matches(svc, paragraphs):
    filler = "".join(f"<p>Paragraph {i} covers shipping schedules and warehouse staffing in the northern region.</p>" for i in range(paragraphs))
    serve(svc, {URL: ("text/html", f"<html><body><article>{filler}<p>The blue widget tariff was 17 percent.</p></article></body></html>")})
    found, missed = (asyncio.run(svc._read_named(URL, focus, 1600, True)) for focus in ("blue widget tariff", "zebra migration"))
    assert found["document"] and "17 percent" in found["excerpts"][0]
    assert missed is None


@pytest.mark.parametrize(("final", "kept"), [("https://example.org/", False), ("https://example.org/user/login?next=/festival", False),
                                             ("https://example.org/en/festival", True), ("https://example.org/festival/", True),
                                             ("https://festival.example.org/", True), ("https://example.org/docs/auth/festival", True)])
def test_a_named_document_is_not_the_page_a_dead_address_leads_to(svc, final, kept):
    svc.fetcher.get = AsyncMock(return_value=Response(URL, final, 200, "text/html", f"<html><body><article>{PROSE}</article></body></html>".encode()))
    assert bool(asyncio.run(svc._read_named(URL, "harbour festival", 1600, True))) is kept


def test_a_search_excerpt_can_come_from_outside_the_article(svc):
    serve(svc, {URL: ("text/html", f"<html><body><main><article><h1>Festival</h1>{PROSE * 3}</article>{CARDS}</main></body></html>")})
    doc = asyncio.run(svc._read_excerpt(URL, "when does Zoe Modiga play", 800, True, 1.0))
    assert "Zoe Modiga" in doc["content"]


def test_a_search_excerpt_does_not_cost_a_later_read_the_papers_dates(svc):
    abstract, paper = "https://arxiv.org/abs/2502.18222", "https://arxiv.org/html/2502.18222"
    serve(svc, {abstract: ("text/html", "<html><head><meta name='citation_date' content='2025/02/25'></head><body><div class='dateline'>"
                                        "[Submitted on 25 Feb 2025]</div></body></html>"),
                paper: ("text/html", f"<html><body><article><h1>Festival</h1>{PROSE}</article></body></html>")})
    asyncio.run(svc._read_excerpt(abstract, "harbour festival", 800, False, 1.0))
    assert "Submitted on 25 Feb 2025" in read(svc, abstract)["content"]


def test_a_site_search_for_one_short_page_returns_it_first(svc):
    """Through search itself, with a page that fits whole and a question that asks for a list."""
    serve(svc, {URL: ("text/html", f"<html><body><article><h1>Festival</h1>{PROSE}</article></body></html>")})
    svc.searxng.search = AsyncMock(return_value=([], []))
    first = asyncio.run(svc.search(["site:example.org/festival list all editions"], excerpts=True))["queries"][0]["results"][0]
    assert first["document"] and "sixth edition" in first["excerpts"][0]


def test_a_whole_page_never_loses_its_article(svc):
    story = PROSE.replace("festival", "museum") * 2
    serve(svc, {URL: ("text/html", f"<html><body><main><div class='entry-content' id='sidebar-main'>{story}</div><h2>Related</h2>{CARDS * 4}</main></body></html>")})
    page = read(svc, format="page")["content"]
    assert "museum returned to the harbour for its sixth" in page and "Shekhinah" in page
    assert "sixth edition" in read(svc, objective="which edition of the museum came sixth")["content"]


@pytest.mark.parametrize("fmt", ["auto", "page"])
def test_headings_point_into_the_text_an_offset_continues(svc, fmt):
    parts = "".join(f"<h2>Part {n}</h2>{PROSE}" for n in range(12))
    serve(svc, {URL: ("text/html", f"<html><body><main>{CARDS * 3}<article><h1>Festival</h1>{parts}</article></main></body></html>")})
    whole, cut = read(svc, format=fmt, max_chars=100_000)["content"], read(svc, format=fmt, max_chars=1000)
    assert cut["truncated"] and len(cut["headings"]) >= 12
    assert all(whole[h["offset"]:].lstrip("# ").startswith(h["title"]) for h in cut["headings"])


def test_excerpts_from_a_cached_page_use_all_of_it(svc):
    serve(svc, {URL: ("text/html", f"<html><body><main><article><h1>Festival</h1>{PROSE * 3}</article>{CARDS}</main></body></html>")})
    read(svc)
    rows = [{"url": URL, "canonical_url": URL, "title": "Festival", "snippet": ""}]
    out = asyncio.run(svc._attach_excerpts("Zoe Modiga harbour stage", rows, 800, [], False, objective="when does Zoe Modiga play"))
    assert "Zoe Modiga" in out[0]["excerpts"][0] and out[0]["excerpt_source"] == "cached"


def test_a_paper_is_cached_even_when_its_dates_cannot_be_read(svc):
    abstract, paper = "https://arxiv.org/abs/2502.18222", "https://arxiv.org/html/2502.18222"
    serve(svc, {abstract: ("text/html", "<html><body>Rate exceeded.</body></html>"),
                paper: ("text/html", f"<html><body><article><h1>Festival</h1>{PROSE}</article></body></html>")})
    read(svc, abstract)
    before = svc.fetcher.get.await_count
    assert read(svc, abstract)["cached"] and svc.fetcher.get.await_count == before


@pytest.mark.parametrize("objective", ["Lifetime failure rates table, all rows", "Table 7"])
def test_a_table_named_by_the_objective_comes_with_its_rows(svc, objective):
    def table(name):
        return f"| Model | {name} |\n| --- | --- |\n" + "\n".join(f"| Drive {name} {i} | {i / 10} |" for i in range(40))
    prose = "\n\n".join(f"Failure rates for drives rose in lifetime year {i}, as the table of failure rates shows for every drive." for i in range(300))
    serve(svc, {URL: ("text/markdown", f"# Drives\n\n{prose}\n\n## Quarterly shipments\n\n{table('q')}\n\n## Lifetime failure rates\n\nTable 7: AFR to date\n\n"
                                       f"{table('life')}\n\n## Notes\n\n{prose}")})
    doc = read(svc, objective=objective, max_chars=8000)
    assert all(f"| Drive life {i} |" in doc["content"] for i in range(40)) and "Lifetime failure rates" in doc["content"]
    assert len(doc["content"]) <= 8000 and "Drive q 1 " not in doc["content"]


def test_a_named_table_too_long_to_show_says_so(svc):
    rows = "\n".join(f"| Drive {i} | {i / 10} |" for i in range(2000))
    serve(svc, {URL: ("text/markdown", f"# Drives\n\n## Lifetime failure rates\n\n| Model | AFR |\n| --- | --- |\n{rows}")})
    doc = read(svc, objective="lifetime failure rates", max_chars=4000)
    assert "more rows of this table are not shown]" in doc["content"] and len(doc["content"]) <= 4000


def test_a_data_api_says_what_was_wrong(svc):
    body = b'{"code": "query.soql.no-such-column", "error": true, "message": "Query coordinator error: No such column: foo"}'
    svc.fetcher.get = AsyncMock(return_value=Response(URL, URL, 400, "application/json", body))
    assert "No such column: foo" in read(svc)["error"]["message"]


def test_a_row_picked_from_a_long_table_keeps_its_group(svc):
    rows = "\n".join(f"| {f'Group {i // 20}' if i % 20 == 0 else ''} | Arm {i} | {i / 10} |" for i in range(2000))
    serve(svc, {URL: ("text/markdown", f"# Runs\n\n## Confirmatory runs\n\n| Group | Arm | Score |\n| --- | --- | --- |\n{rows}")})
    text = read(svc, objective="confirmatory runs, Arm 1357", max_chars=2500)["content"]
    before = text[:text.index("| Arm 1357 |")]
    assert before.rindex("| Group 67 |") > before.rindex("| Group", 0, before.rindex("| Group 67 |")) and "\n…\n" in before and len(text) <= 2500


def test_an_api_error_with_half_an_emoji_does_not_fail_the_call(svc):
    svc.fetcher.get = AsyncMock(return_value=Response(URL, URL, 400, "application/json", b'{"message":"bad \\ud83d column"}'))
    read(svc)["error"]["message"].encode()
