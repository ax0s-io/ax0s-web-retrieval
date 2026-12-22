"""Inputs a page host controls that freeze the whole gateway. Each runs in a killed subprocess."""

import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).parents[1]

LIMIT = 6.0  # seconds, including about 1 s of imports; correct code needs milliseconds

HEAD = "import sys; sys.path.insert(0, '.')\nfrom retrieval import content, content_formats as cf, net\n"
SERVICE = """
import tempfile
from retrieval.config import Settings
from retrieval.service import Service
s = Service(Settings(egress_proxy='http://127.0.0.1:1', data_dir=tempfile.mkdtemp()))
P = '<p>Some words in a comment that are real prose.</p>'
"""

def finishes(code):
    try:
        subprocess.run([sys.executable, "-W", "ignore", "-c", HEAD + code], cwd=APP, timeout=LIMIT, check=True, capture_output=True)
        return True
    except subprocess.TimeoutExpired:
        return False


CASES = [
    pytest.param("content.markdown_doc(b'<!-- a -->\\n' * 32 + b'hello')", id="H1-markdown-leading-comments-400-bytes"),
    pytest.param("content.headings('# a' + ' ' * 5000 + 'b')", id="H1-heading-5KB-of-spaces"),
    pytest.param("net.RobotsRules('User-agent: *\\nDisallow: /' + '*a' * 12 + '$').can_fetch('x', 'http://a.b/' + 'a' * 70 + 'b')",
                 id="H1-robots-wildcards-50-bytes"),
    pytest.param(SERVICE + "s._html('<html><body><article>' + P + ('<article>' + P + '</article>') * 12000 + '</article></body></html>', 'http://a.b/x')",
                 id="H2-nested-articles-750KB"),
    pytest.param(SERVICE + "s._html('<html><body><article>' + P * 20 + '<p>' + '[a](' * 30000 + '</p></article></body></html>', 'http://a.b/x')",
                 id="H2-unclosed-links-120KB"),
    pytest.param(SERVICE + "s._html('<html><body><article>' + P * 20 + '<pre>' + ' \\n' * 60000 + 'x</pre></article></body></html>', 'http://a.b/x')",
                 id="H2-blank-lines-in-pre-120KB"),
    pytest.param("cf.decode_html(b'<p>' + b'a' * 400000 + b'-' + b'99b' * 400000, 'text/html; charset=punycode')",
                 id="H2-charset-punycode-1.6MB"),
    pytest.param("content.markdown_doc(b'[a](' * 90000 + b'\\n\\n# Title\\n\\nBody\\n\\nEnd')", id="unclosed-links-before-a-title-360KB"),
    pytest.param("content.markdown_doc(b'[a](<x)' * 60000 + b'\\n\\n# Title\\n\\nBody\\n\\nEnd')", id="unclosed-angle-links-420KB"),
    pytest.param("r = net.RobotsRules('User-agent: x\\nDisallow: /a\\n' * 19000); [r.can_fetch('x', 'http://a.b/') for _ in range(100)]",
                 id="robots-19000-groups-500KB"),
    pytest.param("cf.evidence('1,2,3,' * 60000)", id="numbers-without-a-currency-360KB"),
    pytest.param(SERVICE + "s._html('<html><body>' + P * 20 + '<table><tr><td>x</td></tr>' * 2000 + '</body></html>', 'http://a.b/x')",
                 id="nested-tables-52KB"),
    pytest.param(SERVICE + "s._html('<html><body>' + P * 20 + '<div class=\"' + '<!--' * 60000 + '\">x</div></body></html>', 'http://a.b/x')",
                 id="comment-openers-in-an-attribute-240KB"),
]


@pytest.mark.parametrize("code", CASES)
def test_hostile_text_is_parsed_in_bounded_time(code):
    assert finishes(code)


def test_harness_would_pass_on_ordinary_input():
    assert finishes("content.markdown_doc(b'<!-- a -->\\n# T\\n\\nhello'); content.headings('# a b')")


@pytest.mark.parametrize("n", [5000, 20000])
def test_deeply_nested_html_does_not_crash(n):
    assert finishes(SERVICE + f"s._html('<html><body>' + '<div>' * {n} + P * 20 + '</div>' * {n} + '</body></html>', 'http://a.b/x')")
