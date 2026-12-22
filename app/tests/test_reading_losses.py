"""Facts that reached the reader's page but not the extracted text or excerpt."""

import pytest

from retrieval import content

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
