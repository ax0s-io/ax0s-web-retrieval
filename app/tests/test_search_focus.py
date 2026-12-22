"""Search-specific excerpt contracts, including the live and warm handoff points."""

import asyncio
import json
from collections import OrderedDict

import pytest

from retrieval import content, service_read, wiki
from retrieval.config import Settings
from retrieval.search import result
from retrieval.search_focus import SearchFocus
from retrieval.service import Service

BIRTH = 'When was Arden born?'
CAREER = '\n\n'.join(f'Arden appeared in production {i}. ' * 14 for i in range(12))
BIO = ('{{Infobox person\n|awards=' + 'a' * 560 + '\n|occupation=' + 'b' * 560
       + '\n|birth_date={{birth date|1899|10|3}}\n}}\nArden was an actor.\n\n' + CAREER)


def test_infobox_preserves_late_date_without_replacing_lead():
    page = wiki.clean_wikitext(BIO)
    plan = SearchFocus.for_query(BIRTH)
    out, matched, _ = plan.page(page, 2200, include_lead=True)
    assert 'birth_date: 1899-10-03' in out and 'Arden' in out
    assert len(out) <= 2200 and matched


@pytest.mark.parametrize(('query', 'field'), [
    ('When did Arden die?', 'deathDate: 1954-06-07'),
    ('Where was Arden buried?', 'resting_place: North Pier'),
    ('What was the alma mater of Arden?', 'almaMater: City University'),
    ('Who succeeded Arden?', 'successor: Max Wells'),
    ('Who preceded Arden?', 'predecessor2: Pat Lee'),
    ('What was the cause of death of Arden?', 'death_cause: fever'),
    ('How tall was Arden?', 'height: 170 cm'),
])
def test_attribute_keys_are_matched_not_rewritten(query, field):
    out, matched, _ = SearchFocus.for_query(query).page(CAREER + '\n\n## Infobox\n' + field, 600)
    assert matched and field in out and len(out) <= 600


def test_parallel_tables_keep_each_scope_columns_and_neighbours():
    def table(scope, count):
        rows = [f'| Measure {i} | {i} | 2 |' for i in range(100)]
        rows[55] = f'| Shots on target | {count} | 1 |'
        return f'### {scope}\n\n| Measure | East | West |\n|---|---|---|\n' + '\n'.join(rows)

    scopes = [('First half', 4), ('Second half', 3), ('Overall', 7)]
    text = '\n\n'.join(table(*s) for s in scopes)
    out, _, _ = SearchFocus.for_query('How many shots on target did East have against West?').page(text, 2200)
    assert len(out) <= 2200
    for scope, count in scopes:
        assert (f'### {scope}\n| Measure | East | West |\n|---|---|---|\n| Measure 54 | 54 | 2 |\n'
                f'| Shots on target | {count} | 1 |\n| Measure 56 | 56 | 2 |') in out


def test_group_label_and_ordered_list_do_not_lose_the_previous_or_next_row():
    groups = ['## Group ' + c + '\n\n| Team | Points |\n|---|---|\n'
              + '\n'.join(f'| {c}lub {i} | {30-i} |' for i in range(25)) for c in 'ABCDEFG']
    out = SearchFocus.for_query('Which team came second in Group C?').page('\n\n'.join(groups), 500)[0]
    assert '## Group C\n| Team | Points |\n|---|---|\n| Club 0 | 30 |\n| Club 1 | 29 |' in out
    text = CAREER + '\n\n## Council chairs\n1. Alex North\n2. Dana Mason\n3. Alice Birch'
    out = SearchFocus.for_query('Who succeeded Dana Mason?').page(text, 500)[0]
    assert '## Council chairs\n1. Alex North\n2. Dana Mason\n3. Alice Birch' in out


@pytest.mark.parametrize('fact', [
    'The Merin expedition never reached the summit.',
    'Merin does not have an office in the capital.',
    'The Merin crane was declared extinct in 1972.',
    'Merin won only two events in its final season.',
    'The Merin prize was discontinued in 1992.',
    'Merin was replaced by East County after it merged into another district.',
    'The Merin record was broken by a rival in 2019.',
    'Merin was the student and Park was the adviser.',
    'Merin was absent from the competition.',
    'Merin entered after 1984.',
    'Merin was incorrectly listed as the champion.',
])
def test_negation_boundary_role_and_dates_survive_repeated_entity(fact):
    text = '\n\n'.join(f'Merin participated in the festival of {1900+i}. ' * 7 for i in range(35))
    text += '\n\n' + 'It was a sunny day. ' * 100 + fact + ' The story was widely reported.' * 80
    out = SearchFocus.for_query('When did Merin win the festival?').page(text, 2200)[0]
    assert fact in out and len(out) <= 2200


def test_correction_prefix_is_not_an_unrelated_field():
    correction = 'Correction: Merin placed second in the race.'
    text = 'Merin entered the race. ' * 20 + '\n\n' + 'Sunny weather. ' * 90 + '\n' + correction
    out = SearchFocus.for_query('When did Merin win the race?').page(text, 600)[0]
    assert correction in out and len(out) <= 600


@pytest.mark.parametrize(('query', 'line'), [
    ('Which ship did Dana Mason captain?', '- Northern Star: Dana Mason, 1931'),
    ('What does code 136m cover?', 'Entry 15: 136m, indemnities'),
])
def test_labelled_line_is_checked_as_list_and_identifier_when_label_does_not_match(query, line):
    # Prose that repeats the name and ID outranks the register, so only the witness pass can keep its line.
    prose = '\n\n'.join(f'Dana Mason was a captain; code 136m; which ship did captain Dana Mason praise in story {i}? ' * 8
                        for i in range(12))
    entries = [f'- Vessel {i}: Person {i}, 19{i}' for i in range(10, 50)]
    page = prose + '\n\n## Register\n' + '\n'.join([*entries[:20], line, *entries[20:]])
    out = SearchFocus.for_query(query).page(page, 2200)[0]
    assert line in out and len(out) <= 2200


@pytest.mark.parametrize('wrap', [' ', '\n'])
def test_pdf_section_identifier_beats_title_echo_and_keeps_page_marker(wrap):
    plan = SearchFocus.for_query('What is the section title for 136m in "Federal Insecticide Act.pdf"?')
    body = '[page 1]\nFederal Insecticide Act\n' + '\n'.join(
        f'136{letter} {i}. Topic .................................... {61+i}' for i, letter in enumerate('abcdefghijkl')
    ) + f'\n136m{wrap}15. Indemnities ................................. 77\n136n 16. Appeals ........... 80\n'
    body += '\n'.join(f'[page {i}]\nFederal Insecticide Act section title, references to 136ma. ' * 6 for i in range(2, 24))
    out, matched, _ = plan.page(body, 2200)
    assert matched and '[page 1]' in out and f'136m{wrap}15. Indemnities' in out and len(out) <= 2200


def test_quoted_book_keeps_matched_bridge_and_non_overlapping_answer():
    query = 'When was the author of "The Northern Strait" born?'
    bridge = 'The Northern Strait was written by Eliza Lake. ' + 'The author used a pen name. ' * 22
    answer = 'She arrived in this world on 7 June 1881, in Leeds.'
    page = bridge.strip() + '\n\n' + answer + '\n\n' + ('Unrelated events. ' * 180) + '\n\n## Infobox\nbirth_date: 1881-06-07'
    stock = content.focus_with_coverage(page, query, 1100)[0]
    assert bridge.strip() in stock and answer in stock and 'birth_date:' not in stock
    out, matched, _ = SearchFocus.for_query(query).page(page, 1100)
    assert matched and out.startswith(stock + content.SEP) and out.endswith('birth_date: 1881-06-07')
    assert len(out) <= 1100
    # The field cannot fit under this budget. Do not trade away the answer.
    tight = len(stock) + 10
    assert content.focus_with_coverage(page, query, tight)[0] == stock
    assert SearchFocus.for_query(query).page(page, tight)[0] == stock


def test_identical_witness_not_appended_twice_and_unrelated_negation_ignored():
    paragraph = 'The Arden festival attracted a crowd.\nMerin never appeared there.\nbirth_date: 1899-10-03'
    text = paragraph + '\n\n' + 'Unrelated material. ' * 200 + '\n\nOther towns never held an election.'
    out, _, _ = SearchFocus.for_query(BIRTH).page(text, 600)
    assert out.count('birth_date: 1899-10-03') == 1 and 'Other towns' not in out


def test_stream_refocuses_only_after_wikipedia_acceptance(tmp_path, monkeypatch):
    svc = Service(Settings(data_dir=str(tmp_path), egress_proxy='', keenable_enabled=False))
    payload = {'query': {'pages': [{'title': 'Arden', 'revisions': [{'slots': {'main': {'content': BIO}}}]}]}}
    articles = wiki._parse_pages(json.dumps(payload).encode(), BIRTH, 2200)
    original = articles[0]['excerpts'][0]
    assert '1899' not in original and not svc._wiki_can_early_commit(BIRTH, BIRTH, articles)

    async def lookup(*args, **kwargs):
        return articles

    async def search(*args, **kwargs):
        return [], []

    monkeypatch.setattr(wiki, 'search_wikipedia', lookup)
    svc.searxng.search = search

    async def run():
        try:
            row = (await svc.search([BIRTH], excerpts=True))['queries'][0]['results'][0]
            assert 'birth_date: 1899-10-03' in row['excerpts'][0]
            assert 'full_text' not in row and articles[0]['excerpts'] == [original]
        finally:
            await svc.close()

    asyncio.run(run())


def test_cold_warm_and_no_store_skip_shared_focus_lru(tmp_path, monkeypatch):
    svc = Service(Settings(data_dir=str(tmp_path), egress_proxy='', keenable_enabled=False))
    monkeypatch.setattr(service_read, '_FOCUS_VIEWS', OrderedDict())
    url = 'https://example.org/bio'
    doc = {'content': wiki.clean_wikitext(BIO), 'backend': 'page-markdown', 'final_url': url}
    plan = SearchFocus.for_query(BIRTH)
    calls = []

    async def load(canon, render, **kwargs):
        calls.append(canon)
        return {**doc, '_no_store': True}

    svc._read_uncached = load

    async def run():
        try:
            cold = await svc._read_excerpt(url, plan, 2200, False, 1.0)
            assert 'birth_date: 1899-10-03' in cold['content'] and not svc.cache.get('doc', url)
            svc.cache.set('doc', url, doc, 60)
            row = result(url, 'Arden', '', 'searxng', ['web'], None)
            warm = await svc._attach_excerpts(BIRTH, [row], 2200, [], False, evidence=plan)
            assert warm[0]['excerpts'] == [cold['content']] and calls == [url]
            assert not service_read._FOCUS_VIEWS and svc.cache.get('doc', url) == doc
            read = await svc._read_excerpt(url, BIRTH, 2200, False, 1.0)
            assert read['content'] == content.focus_with_coverage(doc['content'], BIRTH, 2200)[0]
            assert service_read._FOCUS_VIEWS
        finally:
            await svc.close()

    asyncio.run(run())


def test_search_excerpts_spend_their_budget_on_text_instead_of_link_targets():
    def link(i):
        return f"[area {i}](https://example.org/wiki/a_rather_long_target_path_that_says_nothing_{i})"

    text = "\n\n".join(f"Kestrel pairs were counted in {link(i)}, {link(i + 50)} and {link(i + 90)} during survey {i}: {i}00 birds."
                       for i in range(12))
    out = SearchFocus.for_query("How many kestrel pairs were counted in the survey?").page(text, 900)[0]
    assert "target_path" not in out and len(out) <= 900
    assert sum(f"survey {i}:" in out for i in range(12)) >= 6


def test_a_match_that_exists_only_in_a_link_target_is_kept():
    text = "\n\n".join(["Plain filler sentence about nothing much. " * 6] * 12 + ["[Download PDF](https://example.org/zyxcorp-filing.pdf)"])
    out, matched, _ = SearchFocus.for_query("zyxcorp").page(text, 900)
    assert matched and "zyxcorp-filing.pdf" in out


def test_link_targets_are_still_stripped_when_the_query_matches_by_stem():
    text = "\n\n".join(f"A kestrel was seen in [area {i}](https://example.org/wiki/a_long_target_path_{i}) on day {i}." for i in range(40))
    out, matched, _ = SearchFocus.for_query("How many kestrels?").page(text, 900)
    assert matched and "target_path" not in out
