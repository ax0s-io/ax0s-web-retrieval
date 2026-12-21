"""Offline wiki search lanes, fallback policy and final pool hygiene."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from retrieval import wiki
from retrieval.service import Service
from retrieval.urls import normalize, search_key


@pytest.mark.parametrize(('question', 'title', 'anchors'), [
    ('What is the name of May Novák’s second book?', 'May Novák', ['May Novák', 'second']),
    ('Could you please tell me in what year was Orion City 2 released by Blue Water, thank you?',
     'Orion City 2', ['Orion City 2', 'Blue Water']),
    ('According to the archive, when did Foton-9 fly on 5 May 1992 for the 3rd time?',
     'Foton-9', ['Foton-9', '5 May 1992', '3rd']),
    ('What is the National Archive of Modern Aviation Research catalog number for satellite Kestrel-8?',
     'Kestrel-8', ['Kestrel-8']),
    ('When was the 2nd edition of “Test Book” issued on May 1?', 'Test Book', ['"Test Book"', '2nd', 'May 1']),
    ('How many flights departed on 7 march 1992?', None, ['7', 'march', '1992']),
    ('Who illustrated “The Sailor’s Voyage”?', 'The Sailor’s Voyage', ['"The Sailor’s Voyage"']),
])
def test_one_anchor_query_parallel_with_at_most_one_exact_batch(monkeypatch, question, title, anchors):
    calls = []
    together = asyncio.Event()

    async def lane(fetcher, params, timeout):
        calls.append(params)
        if len(calls) == 1 + bool(title):
            together.set()
        await asyncio.wait_for(together.wait(), .25)
        body = {'query': {'pages': [{'title': 'Record', 'revisions': [
            {'slots': {'main': {'content': 'Archive records from the expedition. ' * 8}}}]}]}}
        return json.dumps(body).encode()

    monkeypatch.setattr(wiki, '_wiki_query', lane)
    assert asyncio.run(wiki.search_wikipedia(None, question, question, 2200))
    assert len(calls) == 1 + bool(title)
    if title:
        assert title in calls[0]['titles'].split('|')
    assert calls[-1]['generator'] == 'search'
    cq = calls[-1]['gsrsearch']
    assert all(anchor in cq for anchor in anchors)
    assert not {'please', 'what', 'many', 'according', 'year', 'thank', 'name'} & set(cq.lower().split())


@pytest.mark.parametrize('question', ['Orion', 'When did Orion City Tower change its official name?'])
def test_single_fallback_only_after_both_empty_lanes(monkeypatch, question):
    calls = []
    finished = []

    async def lane(fetcher, params, timeout):
        calls.append((params, len(finished)))
        await asyncio.sleep(0)
        finished.append(params)
        return b'{"query":{"pages":[]}}'

    monkeypatch.setattr(wiki, '_wiki_query', lane)
    assert not asyncio.run(wiki.search_wikipedia(None, question, question, 2200))
    assert [n for _, n in calls] == [0, 0, 2]
    assert calls[-1][0] != calls[1][0]


@pytest.mark.parametrize('status', [429, 503])
@pytest.mark.parametrize(('delay', 'seconds'), [(None, 0), ('0', 0), ('30', 30), ('86400', 300)])
def test_retry_after_only_suppresses_refusing_edition(monkeypatch, status, delay, seconds):
    monkeypatch.setattr(wiki, 'time', SimpleNamespace(monotonic=lambda: 1000.0))
    calls = []

    async def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status=status, headers={'retry-after': delay})

    async def exercise():
        fetcher = SimpleNamespace(get=get)
        for edition in ('en', 'en', 'simple'):
            assert await wiki._wiki_query(fetcher, {'titles': 'Orion'}, project=edition) is None

        if seconds:
            assert fetcher.wiki_retry_at['en'] == 1000.0 + seconds

    asyncio.run(exercise())
    assert len(calls) == (2 if seconds else 3)
    assert calls[-1].startswith('https://simple.wikipedia.org/')


def test_mobile_dedup_preserves_fetch_url_and_does_not_merge_editions():
    mobile = 'https://en.m.wikipedia.org/wiki/Orion'
    desktop = 'https://en.wikipedia.org/wiki/Orion'
    simple = 'https://simple.wikipedia.org/wiki/Orion'
    assert normalize(mobile) == mobile and search_key(mobile) == desktop
    assert search_key('https://en.m.wikipedia.org.example/wiki/Orion') != desktop
    rows = [{'url': url, 'canonical_url': url, 'engines': [str(i)]} for i, url in enumerate([mobile, desktop, simple])]
    rows[1].update(excerpts=['Orion is a constellation.'], excerpt_matched=True)
    results = Service._combine(None, 'Orion', 'Orion', rows, [], [], 8, 2200, ())
    assert [row['url'] for row in results] == [mobile, simple]
    assert results[0]['engines'] == ['0', '1'] and results[0]['excerpts'] == rows[1]['excerpts']
    assert 'excerpts' not in rows[0] and rows[0]['canonical_url'] == mobile


def test_mirror_requires_eligible_english_wiki_and_preserves_other_relative_order():
    hosts = ['wikiwand.com', 'nytimes.com', 'answers.example', 'simple.wikipedia.org']
    rows = [{'url': 'https://' + h, 'canonical_url': 'https://' + h} for h in hosts + ['en.wikipedia.org']]
    query = 'Did the expedition ever return?'

    def combined(pool, excluded=()):
        return Service._combine(None, query, query, pool, [], [], 8, 2200, excluded)

    assert combined(rows[:-1]) == rows[:-1]
    assert combined(rows, ('en.wikipedia.org',)) == rows[:-1]
    assert combined(rows) == [*rows[1:], rows[0]]
