"""Regression tests covering Opus 5.5 review findings S1, S3, S7, S8, S9 and fast-first routing."""

import asyncio
from types import SimpleNamespace

import pytest

from retrieval import content, multihop, routing, service, wiki
from retrieval.config import Settings
from retrieval.net import Response


def test_s1_multihop_merge_injects_at_default_max_results_8():
    q = "What year was the university that gave Alice Fields an honorary doctorate founded?"
    primary = [
        {"url": f"https://example.org/{i}", "title": f"Doc {i}", "snippet": "Alice Fields received an honorary doctorate from Lakeview University."}
        for i in range(8)
    ]
    followup = [
        {"url": "https://lakeview.example/history", "title": "Lakeview University", "snippet": "Lakeview University was founded in 1884 in the valley."}
    ]
    merged = multihop.merge_followup_evidence(
        primary, followup, max_results=8, query=q,
        target_predicate="founded established year", bridge_entity="Lakeview University",
        trusted_followup=True,
    )
    assert len(merged) == 8
    assert any(r["url"] == "https://lakeview.example/history" for r in merged[6:])
    assert [r["url"] for r in merged[:6]] == [r["url"] for r in primary[:6]]


@pytest.mark.parametrize("paywall_markup", [
    '<meta itemprop="isAccessibleForFree" content="false">',
    '<meta content="false" itemprop="isAccessibleForFree">',
    '<script>window.__DATA__ = {isAccessibleForFree: false};</script>',
    '<p>This full report is for subscribers-only readers.</p>',
    '<div>Members only content below.</div>',
])
def test_s3_paywall_blocks_embedded_json_recovery(paywall_markup):
    body = "Detailed investigative journalism " * 60
    html = f"""<html><head>{paywall_markup}
    <script type="application/json">{{"articleBody": "{body}"}}</script>
    </head><body><main><p>Preview.</p></main></body></html>"""
    doc, _ = content.extract_html(html, "https://news.example/story")
    assert doc["backend"] != "embedded-json"
    assert len(doc["content"]) < 400


def test_s3_members_only_nav_class_does_not_truncate_normal_page():
    body = "Public community discussion note about regional transit schedules. " * 12
    html = f"""<html><body><nav><a class="members-only" href="/members-only/">Members only</a></nav>
    <div class="comments"><p>{body}</p></div></body></html>"""
    doc, _ = content.extract_html(html, "https://forum.example/thread")
    assert len(doc["content"]) >= 500


def test_s7_unquoted_ref_name_with_apostrophe_stripped():
    wt = "Born 1950<ref name=O'Brien>Smith, p. 3</ref>. Moved 1970<ref name=O'Brien /> to Paris."
    cleaned = wiki.clean_wikitext(wt)
    assert "Smith" not in cleaned
    assert "Born 1950" in cleaned and "Moved 1970" in cleaned and "to Paris." in cleaned


def test_s8_multihop_rejects_oversized_query():
    q = "What year was the university that gave " + ("Alice " * 120) + "an honorary doctorate founded?"
    assert len(q) > 500
    assert not multihop.is_multihop_query(q)


def test_s9_classify_fast_first_protects_aa_and_multihop():
    assert routing.classify_fast_first("Limoblaze engaged 2021 fiancee spouse") == "pro"
    assert routing.classify_fast_first("Jack Weatherford books website") == "pro"
    assert routing.classify_fast_first('"first phrase" "second phrase" biography?') == "pro"
    assert routing.classify_fast_first("What year was Albert Einstein born?", has_api_key=False) == "pro"
    assert routing.classify_fast_first("What " + ("word " * 120) + "?") == "pro"
    assert routing.classify_fast_first("Which species from the genus mulona are both found in the same country?") == "pro"
    assert routing.classify_fast_first(
        "What year was the university that gave Taylor Swift an honorary doctorate founded?"
    ) == "pro"
    assert routing.classify_fast_first("What year was Albert Einstein born?") == "realtime"
    assert routing.classify_fast_first('Who wrote the novel "A Game of Thrones"?') == "realtime"


def test_s9_raw_file_404_fallback_rechecks_robots(tmp_path):
    checked: list[str] = []

    class FakeFetcher:
        async def robots_allows(self, url, timeout=None):
            checked.append(url)
            return "raw.githubusercontent.com" in url

        async def get(self, url, **kw):
            return Response(
                url=url, final_url=url, status=404,
                headers={"content-type": "text/plain"}, content_type="text/plain",
                body=b"404: Not Found",
            )

        async def close(self):
            pass

    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=False, respect_robots=True))
        svc.fetcher = FakeFetcher()
        try:
            res = await svc.read(["https://github.com/org/repo/blob/main/dir"], fresh=True)
            row = res["results"][0]
            assert row["outcome"] == "failed"
            assert row["error"]["kind"] == "robots_disallowed"
            assert any("raw.githubusercontent.com" in u for u in checked)
            assert any("github.com/org/repo/blob/main/dir" in u for u in checked)
        finally:
            await svc.close()

    asyncio.run(run())
