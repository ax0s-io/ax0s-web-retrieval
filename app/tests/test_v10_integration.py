"""Integration tests for v10 and v13 service.py wiring:
- Search and partial PDF cache isolation, site scoping, and bounded excerpt upgrades
- Local sentence/infobox-line co-location in _wiki_can_early_commit
- Document-specific PDF enrichment on pro/keyword queries vs fast single-hop queries
- Non-blank scholarly row guard
- Concurrent multihop_realtime execution and typed Wiki target wiring
"""

import asyncio
import threading
from unittest.mock import AsyncMock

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
            original = make_rows()
            out_kw = await svc._attach_excerpts(
                '"Project Cobalt" archive report', original, 1600, [], fresh=True,
            )
            assert fetched == [original[0]["url"]]
            assert "Project Cobalt" in out_kw[0]["excerpts"][0]
            assert out_kw[0]["excerpts"][1:] == original[0]["excerpts"]
            assert out_kw[1]["excerpts"] == original[1]["excerpts"]

            # 2) Fast single-hop natural question: must NOT stall to fetch PDF when pre_matched >= 5.
            fetched.clear()
            await svc._attach_excerpts(
                "When was Albert Einstein born?", make_rows(), 1600, [], fresh=True,
            )
            assert fetched == []
        finally:
            await svc.close()

    asyncio.run(run())


def _neural_row(url, text="Project Cobalt production records. " * 12):
    return {
        "url": url, "canonical_url": url, "title": "Records", "backend": "keenable",
        "excerpts": [text], "excerpt_matched": True, "_cov": 0.8,
    }


def test_fast_question_without_excerpts_keeps_full_fetch_budget(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", wikipedia_fast_path=False))
        query = "When did the Eiffel Tower open to the public?"
        assert service.routing.classify_fast_first(query) == "realtime"
        urls = [f"https://source{i}.example/history" for i in range(service.EXCERPT_MAX_PAGES + 1)]
        calls = []

        async def search(query, **kw):
            return [{"url": url, "canonical_url": url, "backend": "searxng"} for url in urls], []

        async def read(url, *args, **kw):
            calls.append((url, kw["http_timeout"]))
            return {"outcome": "ok", "content": "The tower opened in 1889.", "focused": True}

        svc.searxng.search = search
        svc._read_one = read
        try:
            result = await svc.search([query], backend="searxng", excerpts=True, fresh=True)
            assert result["queries"][0]["route"][-1]["attempted"] == service.EXCERPT_MAX_PAGES
            assert sorted(calls) == sorted((url, service.EXCERPT_FETCH_TIMEOUT) for url in urls[:-1])
        finally:
            await svc.close()

    asyncio.run(run())


def test_search_cache_isolates_shaped_results_and_normalizes_inputs(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="test"))
        calls = []

        async def search(query, **kw):
            calls.append(kw)
            rows = [_neural_row(f"https://{host}.example/record") for host in ("a", "b", "c")]
            for row in rows:
                if kw["excerpts"]:
                    row["excerpts"] = [f'{kw["objective"]} ({kw["excerpt_chars"]})']
                else:
                    row.pop("excerpts")
            return rows, []

        async def no_wiki(*args, **kw):
            return []

        async def ask(**kw):
            out = await svc.search(["When did production start?"], **kw)
            return out["queries"][0]

        monkeypatch.setattr(service.wiki, "search_wikipedia", no_wiki)
        svc.keenable.search = search
        try:
            opts = dict(excerpts=True, excerpt_chars=900, objective="Mine opening")
            first = await ask(**opts, exclude_domains=["a.example", "b.example"])
            assert [r["url"] for r in first["results"]] == ["https://c.example/record"]
            repeated = await ask(excerpts=True, objective="Mine  opening", excerpt_chars=900,
                                 exclude_domains=["b.example", "www.a.example"])
            assert repeated["cached"] and repeated["results"] == first["results"]
            recased = await ask(excerpts=True, objective="mine opening", excerpt_chars=900,
                                exclude_domains=["a.example", "b.example"])
            assert not recased["cached"]
            assert recased["results"][0]["excerpts"] == ["mine opening (900)"]
            assert len((await ask(**opts))["results"]) == 3
            changed = await ask(excerpts=True, objective="First export", excerpt_chars=900)
            assert changed["results"][0]["excerpts"] == ["First export (900)"]
            longer = await ask(excerpts=True, objective="First export", excerpt_chars=1800)
            assert longer["results"][0]["excerpts"] == ["First export (1800)"]
            plain = await ask(excerpts=False, objective="First export", excerpt_chars=1800)
            assert "excerpts" not in plain["results"][0]
            assert (await ask(excerpts=False, objective="First export", excerpt_chars=900))["cached"]
            assert len(calls) == 6
        finally:
            await svc.close()

    asyncio.run(run())


def test_partial_pdf_cache_only_satisfies_reads_with_enough_pages(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False))
        url = "https://archive.example/report.pdf"
        limits = []

        async def get(url, **kw):
            return service.Response(url, url, 200, "application/pdf", b"%PDF-test")

        async def parse(kind, body, *, pages, seconds):
            limits.append(pages)
            return {"content": f"Last page: {min(80, pages)}", "pages": 80, "read": min(80, pages), "stopped": None}

        monkeypatch.setattr(svc.fetcher, "get", get)
        monkeypatch.setattr(svc.documents, "parse", parse)
        view = dict(format="auto", objective=None, max_chars=500, offset=0, section=None)
        try:
            partial = await svc._read_one(url, view, "never", False, http_timeout=0.85, pdf_max_pages=40)
            assert partial["partial_pdf"] and partial["parsed_pages"] == 40
            assert (await svc._read_one(url, view, "never", False, pdf_max_pages=40))["cached"]
            larger = await svc._read_one(url, view, "never", False, pdf_max_pages=60)
            assert larger["content"].startswith("Last page: 60") and larger["partial_pdf"]
            complete = (await svc.read([url]))["results"][0]
            assert complete["content"] == "Last page: 80" and not complete.get("partial_pdf")
            assert (await svc.read([url]))["results"][0]["cached"]
            assert limits == [40, 60, 300]
        finally:
            await svc.close()

    asyncio.run(run())


def test_cached_documents_refocus_beyond_live_limit_without_spending_slots(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        rows = [
            _neural_row("https://one.example/a", "Original evidence"),
            _neural_row("https://two.example/b", "Other evidence"),
            _neural_row("https://three.example/bitstreams/123/download", "Short"),
            _neural_row("https://four.example/other.pdf", "Short"),
            _neural_row("https://youtube.com/watch", "Skipped"),
            _neural_row("https://six.example/c", "Original evidence"),
        ]
        for i in (0, 4, 5):
            svc.cache.set("doc", rows[i]["url"], {
                "content": "Unrelated preface. " * 90 + "\n\nCobalt production began in 1952.",
            }, 60)
        calls = []

        async def read(url, view, render, fresh, **kw):
            calls.append((url, view["objective"], kw["http_timeout"]))
            return {"outcome": "ok", "content": "New evidence", "focused": True, "_focus_cov": 1}

        svc._read_one = read
        try:
            query = "site:example.com/reports Cobalt production"
            route = []
            out = await svc._attach_excerpts(query, rows, 500, route, fresh=False)
            assert calls == [(rows[2]["url"], "Cobalt production", 0.65)]
            assert route[-1]["attempted"] == 1
            for i in (0, 5):
                assert "1952" in out[i]["excerpts"][0]
                assert out[i]["excerpts"][1:] == ["Original evidence"]
            assert out[4]["excerpts"] == ["Skipped"]
            calls.clear()
            fresh = await svc._attach_excerpts(query, rows, 500, [], fresh=True)
            assert calls == [(rows[2]["url"], "Cobalt production", 0.65)]
            assert fresh[5]["excerpts"] == ["Original evidence"]
        finally:
            await svc.close()

    asyncio.run(run())


def test_large_cached_documents_focus_off_the_event_loop(tmp_path, monkeypatch):
    from collections import OrderedDict
    from retrieval import service_read

    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        loop_thread = threading.get_ident()
        workers = []
        rows = [_neural_row(f"https://repo.example/{i}.pdf", "Brief") for i in range(2)]
        monkeypatch.setattr(service_read, "_FOCUS_VIEWS", OrderedDict())

        def store(row, year):
            page = "Records. " * 7000 + str(year)
            svc.cache.set("doc", row["url"], {"content": "Records", "variants": {"article": "Records", "page": page}}, 60)

        store(rows[0], 1952)
        store(rows[1], 1953)

        def focus(text, objective, budget, *, include_lead, fill):
            assert not include_lead and not fill
            workers.append(threading.get_ident())
            return f"Production began in {text[-4:]}.", True, 1.0

        monkeypatch.setattr(service.content, "focus_with_coverage", focus)
        try:
            async def years():
                out = await svc._attach_excerpts("Cobalt production", rows, 900, [], fresh=False)
                return [row["excerpts"] for row in out]

            first = await years()
            assert first == [[f"Production began in {year}.", "Brief"] for year in (1952, 1953)]
            assert await years() == first and len(workers) == 2
            store(rows[1], 1960)
            assert await years() == [first[0], ["Production began in 1960.", "Brief"]]
            assert len(workers) == 3 and loop_thread not in workers
        finally:
            await svc.close()

    asyncio.run(run())


def test_unusable_cached_docs_leave_wiki_ready_and_batch_paths_open(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        rows = []
        for title, doc in (
            ("Ready", {"error": {"kind": "timeout"}}),
            ("Retry", {"error": {"kind": "timeout"}}),
            ("Empty", {"content": ""}),
            ("Partial", {"content": "Preview", "incomplete": True}),
        ):
            url = f"https://en.wikipedia.org/wiki/{title}"
            rows.append({"url": url, "canonical_url": url, "backend": "keenable"})
            svc.cache.set("doc", url, doc, 60)
        batches = []

        async def batch(fetcher, titles, *args, include_links):
            assert not include_links
            batches.append(titles)
            return {title.lower(): {"excerpts": [title], "excerpt_matched": True} for title in titles}

        monkeypatch.setattr(service.wiki, "fetch_wikipedia_titles", batch)
        try:
            ready = {rows[0]["url"]: {"excerpts": ["Already fetched"], "excerpt_matched": True}}
            out = await svc._attach_excerpts("Records", rows, 900, [], fresh=False, ready_wiki=ready)
            assert batches == [["Retry", "Empty", "Partial"]]
            assert [r["excerpts"][0] for r in out] == ["Already fetched", "Retry", "Empty", "Partial"]
        finally:
            await svc.close()

    asyncio.run(run())


def test_site_path_filters_overfetch_and_preserves_explicit_objectives(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="test"))
        urls = [
            "https://other.example/reports/2024/a", "https://example.com/reports/2023/a",
            "https://example.com/reports/2024/b", "https://example.com/other",
            "https://www.example.com/reports/2024/c",
            "https://example.com/documents", "https://example.com/doc", "https://example.com/doc/a",
        ]
        calls = []

        async def search(query, **kw):
            calls.append((query, kw["objective"]))
            return [_neural_row(url) for url in urls], []

        svc.keenable.search = search
        svc._read_named = AsyncMock(return_value=None)
        try:
            query = "Cobalt site:example.com/reports/2024 production"
            out = await svc.search([query], max_results=4, excerpts=True)
            assert [r["url"] for r in out["queries"][0]["results"]] == [urls[i] for i in (2, 4)]
            assert calls == [(query, "Cobalt production")]
            await svc.search([query], objective="Reported costs")
            assert calls[-1] == (query, "Reported costs")
            scoped = await svc.search(["site:example.com/doc Cobalt"], max_results=2, excerpts=True)
            assert [r["url"] for r in scoped["queries"][0]["results"]] == urls[-2:]
            for other in (
                "-site:example.com/reports/2024.pdf Cobalt",
                "site:example.com/reports/2024 Cobalt OR storage",
                "site:example.com/reports/2024 site:other.example Cobalt",
            ):
                result = await svc.search([other], max_results=2, excerpts=True)
                assert [r["url"] for r in result["queries"][0]["results"]] == urls[:2]
                assert calls[-1] == (other, None)
        finally:
            await svc.close()

    asyncio.run(run())


def test_lowercase_or_keeps_direct_site_pdf_and_focus_terms(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="test"))
        target = "irs.gov/pub/irs-pdf/p17.pdf"
        terms = "standard deduction for single or married filers"
        reads = []

        async def search(query, **kw):
            assert kw["objective"] == terms
            return [_neural_row(f"https://tax.example/{i}") for i in range(2)], []

        async def read(url, view, *args, **kw):
            reads.append((url, view["objective"]))
            return {"outcome": "ok", "content": "Filing status", "focused": True}

        svc.keenable.search = search
        svc._read_one = read
        monkeypatch.setattr(service.SearXNG, "search", AsyncMock(return_value=([], [])))
        try:
            result = await svc.search([f"site:{target} {terms}"], excerpts=True)
            assert reads == [("https://" + target, terms)]
            assert result["queries"][0]["results"][0]["excerpts"] == ["Filing status"]
        finally:
            await svc.close()

    asyncio.run(run())


def test_bare_wikipedia_site_allows_multihop_after_wiki_miss(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="test"))
        question = "What year was the university that gave Alice Fields an honorary doctorate founded?"
        lookups = []

        async def search(query, **kw):
            return [_neural_row("https://en.wikipedia.org/wiki/University_degree",
                                "Alice Fields received an honorary doctorate from Lakeview University.")], []

        async def no_wiki(*args, **kw):
            return []

        async def batch(fetcher, titles, *args, **kw):
            lookups.extend(titles)
            return {}

        svc.keenable.search = search
        svc._read_named = AsyncMock(return_value=None)
        monkeypatch.setattr(service.SearXNG, "search", AsyncMock(return_value=([], [])))
        monkeypatch.setattr(service.wiki, "search_wikipedia", no_wiki)
        monkeypatch.setattr(service.wiki, "fetch_wikipedia_titles", batch)
        try:
            await svc.search([f"site:en.wikipedia.org {question}"], excerpts=True, fresh=True)
            assert "Lakeview University" in lookups
            lookups.clear()
            await svc.search([f"site:en.wikipedia.org/wiki/Alice_Fields {question}"], excerpts=True, fresh=True)
            assert not lookups
        finally:
            await svc.close()

    asyncio.run(run())


def test_streaming_wiki_append_requires_grounding_but_preserves_qa_and_in_place_upgrades(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="test"))
        existing = "https://en.wikipedia.org/wiki/Existing"
        new = "https://en.wikipedia.org/wiki/Silver_Mine"
        candidate = {
            **_neural_row(new, "A regional mining history."),
            "title": "Silver Mine - Wikipedia", "wiki_title": "Silver Mine",
            "backend": "wikipedia", "wiki_coverage": 0.55, "wiki_pred_coverage": 0.2,
        }

        async def search(query, **kw):
            rows = [_neural_row(f"https://records.example/{i}") for i in range(10)]
            rows[1] = _neural_row(existing)
            return rows, []

        async def wiki(*args, **kw):
            return [{
                **candidate, "url": existing, "canonical_url": existing, "wiki_title": "Existing",
                "excerpts": ["Existing article infobox."],
            }, candidate]

        async def last(query):
            res = await svc.search([query], max_results=10, excerpts=True, fresh=True)
            rows = res["queries"][0]["results"]
            assert rows[1]["url"] == existing and rows[1]["excerpts"][0] == "Existing article infobox."
            return rows[-1]["url"]

        svc.keenable.search = search
        monkeypatch.setattr(service.wiki, "search_wikipedia", wiki)
        try:
            tail = "https://records.example/9"
            quoted = 'Who started "Project Cobalt"?'
            assert await last(quoted) == tail
            assert await last("Project Cobalt records") == tail
            assert await last("Who started Project Cobalt?") == new
            assert await last("Silver Mine records") == new
            candidate["excerpts"] = ["PROJECT\n   COBALT opened in 1952."]
            assert await last(quoted) == new
            candidate.update(wiki_coverage=0.72, wiki_pred_coverage=0.64)
            assert await last("Project Cobalt records") == tail
            candidate["wiki_pred_coverage"] = 0.65
            assert await last("Project Cobalt records") == new
        finally:
            await svc.close()

    asyncio.run(run())


def test_pro_structured_upgrades_and_fast_pdf_budget(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        calls = []

        async def read(url, view, render, fresh, **kw):
            calls.append((url, kw["http_timeout"]))
            return {"outcome": "ok", "content": "Cobalt data", "focused": True, "_focus_cov": 1}

        svc._read_one = read
        try:
            rows = [
                _neural_row("https://index.example/a", "Short"),
                {**_neural_row("https://index.example/b"), "excerpt_matched": False},
            ]
            await svc._attach_excerpts('"Cobalt data"', rows, 900, [], fresh=True)
            assert not calls
            for url in (
                "https://repo.example/report.pdf",
                "https://repo.example/series.csv",
                "https://repo.example/series.json",
                "https://repo.example/series.tsv",
                "https://repo.example/bitstreams/123/download",
                "https://repo.example/cgi/viewcontent.cgi?article=3",
                "https://repo.example/download/o:123",
                "https://repo.example/data/2024",
                "https://repo.example/table?page=1&format=tsv",
                "https://repo.example/table?output=json",
                "https://repo.example/export?format=csv",
                "https://www.gutenberg.org/ebooks/42.txt",
            ):
                calls.clear()
                doc = _neural_row(url)
                result = await svc._attach_excerpts("Cobalt data", [*rows, doc], 900, [], fresh=True)
                assert calls == [(url, 0.65)]
                assert result[2]["excerpts"] == ["Cobalt data", *doc["excerpts"]]
            # Without a short passage or weak coverage, even a data URL needs no upgrade.
            calls.clear()
            strong = _neural_row("https://repo.example/full.csv", "Cobalt production. " * 45)
            await svc._attach_excerpts("Cobalt data", [*rows, strong], 900, [], fresh=True)
            assert not calls
            strong["_cov"] = 0.34
            await svc._attach_excerpts("Cobalt data", [*rows, strong], 900, [], fresh=True)
            assert calls == [(strong["url"], 0.65)]

            pdfs = [_neural_row(f"https://repo.example/{i}.pdf", "Brief") for i in range(2)]
            for query in ("Cobalt data", "When did production start?"):
                calls.clear()
                await svc._attach_excerpts(query, pdfs, 900, [], fresh=True)
                assert calls == [(pdfs[0]["url"], 0.65)]
        finally:
            await svc.close()

    asyncio.run(run())


def test_live_merge_deduplicates_and_respects_the_combined_budget(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        text = "New evidence"

        async def read(*args, **kw):
            return {"outcome": "ok", "content": text, "focused": True, "_focus_cov": 0.9}

        svc._read_one = read
        try:
            original = "x" * (2400 - len(text))
            doc = {**_neural_row("https://one.example/report.pdf"), "_cov": 0.2, "excerpts": [text, original]}
            rows = [doc, _neural_row("https://two.example/page")]
            out = await svc._attach_excerpts("archive records", rows, 900, [], fresh=True)
            assert out[0]["excerpts"] == [text, original]
            doc["excerpts"] = [original + "!"]
            out = await svc._attach_excerpts("archive records", rows, 900, [], fresh=True)
            assert out[0]["excerpts"] == [text]
            doc.update(_cov=0.95, excerpts=["Better evidence"])
            out = await svc._attach_excerpts("archive records", rows, 900, [], fresh=True)
            assert out[0]["excerpts"] == ["Better evidence"]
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
