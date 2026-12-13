"""Integration tests for v10 service.py wiring:
- Local sentence/infobox-line co-location in _wiki_can_early_commit
- Document-specific PDF enrichment on pro/keyword queries vs fast single-hop queries
- Non-blank scholarly row guard
- Concurrent multihop_realtime execution and typed Wiki target wiring
"""

import asyncio

from retrieval import service
from retrieval.config import Settings


def test_wiki_early_commit_requires_local_answer_type_colocation():
    # Predicate and date separated across unrelated paragraphs -> reject early commit.
    bad_rows = [{
        "url": "https://en.wikipedia.org/wiki/Acme_Corp",
        "canonical_url": "https://en.wikipedia.org/wiki/Acme_Corp",
        "title": "Acme Corp - Wikipedia",
        "wiki_title": "Acme Corp",
        "wiki_aliases": [],
        "wiki_disambig": False,
        "wiki_generic": False,
        "wiki_coverage": 0.90,
        "wiki_pred_coverage": 1.0,
        "wiki_pred_count": 1,
        "excerpt_matched": True,
        "excerpts": [
            "Acme Corp was founded by Jane Doe.\nThe building was renovated in 1998."
        ],
    }]
    assert not service.Service._wiki_can_early_commit(
        "What year was Acme Corp founded?",
        "What year was Acme Corp founded?",
        bad_rows,
    )

    good_rows = [{
        **bad_rows[0],
        "excerpts": ["Acme Corp was founded in 1984 by Jane Doe."],
    }]
    assert service.Service._wiki_can_early_commit(
        "What year was Acme Corp founded?",
        "What year was Acme Corp founded?",
        good_rows,
    )


def test_attach_excerpts_upgrades_deficient_pdf_on_keyword_query_not_fast_single(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=False))
        fetched: list[str] = []

        async def fake_read_one(url, view, render, fresh, **kw):
            fetched.append(url)
            return {
                "outcome": "ok",
                "content": 'Official report on "Project Cobalt" confirms launch archive details and primary witness data.' * 4,
                "focused": True,
                "_focus_cov": 0.90,
            }

        svc._read_one = fake_read_one
        try:
            def make_rows():
                rows = [
                    {
                        "url": "https://archive.example/report.pdf",
                        "canonical_url": "https://archive.example/report.pdf",
                        "title": "Archive Report PDF",
                        "backend": "keenable",
                        "excerpts": ["Short cover page summary without the quoted clue."],
                        "excerpt_matched": True,
                        "_cov": 0.20,
                    }
                ]
                for i in range(1, 7):
                    rows.append({
                        "url": f"https://site{i}.example/page",
                        "canonical_url": f"https://site{i}.example/page",
                        "title": f"Page {i}",
                        "backend": "keenable",
                        "excerpts": ["Long enough matched excerpt about archive records." * 8],
                        "excerpt_matched": True,
                        "_cov": 0.70,
                    })
                return rows

            # 1) Keyword / quoted AA search: should upgrade top deficient PDF even with pre_matched >= 5.
            out_kw = await svc._attach_excerpts(
                '"Project Cobalt" archive report', make_rows(), 1600, [], fresh=True,
            )
            assert fetched == ["https://archive.example/report.pdf"]
            assert "Project Cobalt" in out_kw[0]["excerpts"][0]

            # 2) Fast single-hop natural question: must NOT stall to fetch PDF when pre_matched >= 5.
            fetched.clear()
            await svc._attach_excerpts(
                "When was Albert Einstein born?", make_rows(), 1600, [], fresh=True,
            )
            assert fetched == []
        finally:
            await svc.close()

    asyncio.run(run())


def test_r3_1_unclosed_ref_with_many_attributes_does_not_backtrack():
    import time
    from retrieval import wiki

    # 40 quoted attributes after an unclosed <ref previously caused exponential backtracking.
    attrs = "\n".join(f'| style="text-align:right; color:#{i:03d}" | row {i}' for i in range(40))
    wt = f'Intro text<ref name="census"\n{{| class="wikitable"\n{attrs}\n|}}'
    t0 = time.monotonic()
    cleaned = wiki.clean_wikitext(wt)
    assert time.monotonic() - t0 < 0.2
    assert "Intro text" in cleaned


def test_r3_2_header_login_box_does_not_truncate_normal_page():
    from retrieval import content

    body = "Public transit schedule notice covering evening bus routes and holiday service updates. " * 7
    html = f"""<html><body>
    <header><form><input type="text" name="u"><input type="password" name="p"><button>Log in</button></form></header>
    <div class="comments"><p>{body}</p></div>
    </body></html>"""
    doc, _ = content.extract_html(html, "https://forum.example/notice")
    assert content.text_len(doc["content"]) >= 450
    assert not content.looks_js_shell(html, content.text_len(doc["content"]))


def test_n9_embedded_wall_blocks_common_spa_paywall_flags():
    from retrieval import content

    body = "Detailed exclusive subscriber report about international policy developments. " * 40
    for flag in ('"isPremium":true', '"paywall":true', '"requiresSubscription":true', '"contentTier":"locked"'):
        html = f"""<html><head>
        <script id="__NEXT_DATA__" type="application/json">{{"props":{{"pageProps":{{"article":{{{flag},"paragraphs":["{body}"]}}}}}}}}</script>
        </head><body><main><p>Preview.</p></main></body></html>"""
        doc, _ = content.extract_html(html, "https://news.example/article")
        assert doc["backend"] != "embedded-json"
        assert len(doc["content"]) < 300


def test_r4_s1_leading_hyphen_and_negative_numbers_preserved_in_wikitext():
    from retrieval import wiki

    wt = "Weather summary:\n-40 degrees was the record low in 1954.\n- dash item preserved"
    cleaned = wiki.clean_wikitext(wt)
    assert "-40 degrees was the record low in 1954." in cleaned
    assert "- dash item preserved" in cleaned


def test_r4_s2_malformed_input_tags_do_not_cause_quadratic_stall():
    import time
    from retrieval import content

    bad = b"<input type " * 8000
    t0 = time.monotonic()
    content.looks_js_shell(bad, 50)
    assert time.monotonic() - t0 < 0.2
