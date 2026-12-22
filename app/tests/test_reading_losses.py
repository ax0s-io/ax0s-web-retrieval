"""Facts that reached the reader's page but not the extracted text or excerpt."""

import pytest

from retrieval import content
from retrieval.content_tables import set_intent

URL = "https://example.org/x"
PROSE = "<p>" + "The survey office publishes a yearly review of coastal stations and their crews. " * 4 + "</p>"


def article(table: str) -> str:
    return content.extract_html(f"<html><body><main><article><h1>Stations</h1>{PROSE}{table}{PROSE}</article></main></body></html>", URL)[0]["content"]


@pytest.mark.parametrize(
    "cell",
    [
        "<ul><li>Radium</li><li>Polonium</li></ul>",
        "<div><a href='/r'>Radium</a> and <a href='/p'>Polonium</a></div>",
        "<section>Radium and Polonium</section>",
        "<time datetime='2024-05-12'>Radium Polonium</time>",
    ],
)
def test_table_cell_wrappers_keep_their_text(cell):
    md = article(f"<table><tr><th>Field</th><th>Value</th></tr><tr><td>Known for</td><td>{cell}</td></tr><tr><td>Born</td><td>Warsaw in 1867</td></tr></table>")
    row = next(line for line in md.splitlines() if "Known for" in line)
    assert "Radium" in row and "Polonium" in row


def test_navigation_table_is_not_rescued():
    links = "".join(f"<li><a href='/n{i}'>Station archive number {i}</a></li>" for i in range(12))
    assert "archive number 7" not in article(f"<table><tr><th>Browse</th></tr><tr><td><ul>{links}</ul></td></tr></table>")


def test_escaped_citations_are_stripped():
    md = "Carved from 1927 to 1941.<sup>[\\[11\\]](https://example.org/x#cite_note-11)</sup> It shows four faces."
    assert content._strip_targets(md) == "Carved from 1927 to 1941.[11] It shows four faces."


def test_escaped_identifier_matches_its_plain_spelling():
    assert content.tokens("call wait\\_for now") == content.tokens("call wait_for now")
    rows = "\n\n".join(f"asyncio.other\\_{i}: unrelated helper number {i} for running tasks." for i in range(80))
    doc = rows + "\n\nasyncio.wait\\_for: raises TimeoutError.\n\n" + rows
    assert "TimeoutError" in content.focus(doc, "wait_for meaning", 300)[0]


@pytest.mark.parametrize("tag,role", [("nav", "navigation"), ("footer", "contentinfo")])
def test_unclosed_landmark_with_a_role_keeps_the_page(tag, role):
    page = f"<html><body><{tag} role='{role}'><a href='/'>Home</a><main><h1>Stations</h1>{PROSE}</main></body></html>"
    assert "coastal stations" in content.page_markdown(page, URL)


LINKED = "\n\n".join(
    f"The [harbour](https://example.org/wiki/Harbour_{i}) at [Station {i}](https://example.org/wiki/Station_{i}_(coastal)) "
    f"opened to [mail](https://example.org/wiki/Royal_Mail_Steam_{i}) boats and employed {i + 20} [keepers](https://example.org/wiki/Keepers_{i})."
    for i in range(60)
)


def test_excerpt_budget_goes_to_text_not_link_targets():
    out = content.focus(LINKED, "how many keepers at Station 41", 400)[0]
    assert "employed 61" in out
    assert "/Station_41_(coastal)" in out  # a link the question names can still be followed
    assert "Royal_Mail" not in out and len(out) <= 400


def test_url_requests_and_short_pages_keep_every_link():
    assert "Royal_Mail_Steam_41" in content.focus(LINKED, "link to the mail boats at Station 41", 400)[0]
    short = LINKED.split("\n\n")[0]
    assert content.focus(short, "keepers at Station 0", 1000)[0] == short


@pytest.mark.parametrize(
    "query,wanted",
    [
        ("What are the G7 countries?", True),
        ("Which countries joined the union in 2004?", True),
        ("list of coastal stations", True),
        ("Django supported versions list", True),
        ("What career was shared by the two sailors?", False),
        ("Which soldier was honoured in 1952?", False),
        ("What is the capital of the Baltic states?", False),
        ("Is she on the list of delegates?", False),
        ("What are the links on this page?", False),
    ],
)
def test_ordinary_list_questions_are_set_requests(query, wanted):
    assert content.set_intent(query) is wanted


@pytest.mark.parametrize("query", [
    "What gets installed with Python?", "What causes red eyes?", "Which HBO series premiered in 2011?",
    "Are they on the delegates list?", "What is a sanctions list?", "How to sort a numbers list?",
])
def test_questions_that_only_look_like_list_requests(query):
    assert not set_intent(query)


@pytest.mark.parametrize("query", ["wait_for timeout", '"wait_for"'])
def test_escaped_identifier_late_in_an_oversized_line_is_kept(query):
    line = "filler words " * 300 + "wait\\_for raises TimeoutError " + "other words " * 300
    assert "wait_for raises" in content.focus(line, query, 600)[0]
