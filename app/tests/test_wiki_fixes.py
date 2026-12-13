import asyncio
import json
from time import process_time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from retrieval import content, wiki


def test_reused_refs_leave_dates_between_citations_intact():
    wt = '''She debuted<ref name="standings"/> on {{start date|1998|2|7}}<ref group="a"
        name="report">{{cite news|title=Finals|date=8 February 1998}}
        p. 2</ref> and retired<REF group='notes' name="Smith's > 10 km" /> in 2005<ref>Obituary</ref>.'''
    assert wiki.clean_wikitext(wt) == "She debuted on 1998-02-07 and retired in 2005."


def test_multiline_ref_with_nested_markup_does_not_swallow_next_sentence():
    wt = '''The race<ref name="{{anchor|race}}"
        group='stats' /> was held on 20 July 2013.<ref name="detailed">
        <span>Report</span> {{cite book|author={{author|L. Smith}}}}
        </ref> The course was dry.'''
    assert wiki.clean_wikitext(wt) == "The race was held on 20 July 2013. The course was dry."


@pytest.mark.parametrize("operator", ["to", "-", "–", "and", "by", "x"])
def test_convert_keeps_both_endpoints_and_input_unit(operator):
    wt = "{{convert|20|" + operator + "|30|km|mi|abbr=on}}"
    assert wiki.clean_wikitext(wt) == f"20 {operator} 30 km"


def test_single_convert_and_range_inside_infobox():
    wt = "{{Infobox trail|length={{convert|20|km|mi}}|elevation={{cvt|5|to|7.5|m|ft}}}}"
    assert wiki.clean_wikitext(wt).splitlines() == ["## Infobox", "length: 20 km", "elevation: 5 to 7.5 m"]


def test_athlete_results_preserve_names_multiline_cells_and_row_headers():
    wt = '''Final standings:
{| class="wikitable sortable"
|+ style="font-weight: bold" | Women's 100 metres
! scope="col" | Athlete !! Nation !! Time (s) !! Notes
|-
| [[Jane Smith (athlete)|Jane Smith]] || Jamaica || 10.91 || Bronze
|- style="background:#eee"
! scope="row" | [[A. Jones]]
| class="nation" | United
States
| data-sort-value="11.02" style="text-align:right" | 11.02
|
|}
The following race was delayed.'''
    assert wiki.clean_wikitext(wt).split("\n\n") == [
        "Final standings:",
        "Women's 100 metres",
        "| Athlete | Nation | Time (s) | Notes |\n"
        "| --- | --- | --- | --- |\n"
        "| Jane Smith | Jamaica | 10.91 | Bronze |\n"
        "| A. Jones | United States | 11.02 | |",
        "The following race was delayed.",
    ]


def test_fiscal_years_and_empty_cells_stay_under_their_columns():
    wt = '''{| class="wikitable"
! Fiscal year
! Revenue !! Profit !! Assets
|-
| 2019 || 367,302 || || 413,066
|-
|style="font-weight:bold"| 2020 || align=right | 381,008 || 1,230 || 501,505
|-
| || 400,000 || 3,000 ||
|}'''
    assert wiki.clean_wikitext(wt).splitlines() == [
        "| Fiscal year | Revenue | Profit | Assets |",
        "| --- | --- | --- | --- |",
        "| 2019 | 367,302 | | 413,066 |",
        "| 2020 | 381,008 | 1,230 | 501,505 |",
        "| | 400,000 | 3,000 | |",
    ]


def test_headerless_table_keeps_ordinary_text_and_literal_pipes():
    wt = '''{|
| Tulsa || 367,302 || 413,066
|-
| A | B || x = 1 || width of river
|}'''
    assert wiki.clean_wikitext(wt).splitlines() == [
        "| | | |",
        "| --- | --- | --- |",
        "| Tulsa | 367,302 | 413,066 |",
        r"| A \| B | x = 1 | width of river |",
    ]


def test_long_wiki_table_repeats_columns_in_late_chunks():
    rows = "".join(f"|-\n| {year} || {year * 100:,} || {year * 200:,}\n" for year in range(1980, 2021))
    wt = "Annual reports\n{| class=wikitable\n! Fiscal year !! Revenue !! Assets\n" + rows + "|}\nNotes"
    chunks = content.chunks(wiki.clean_wikitext(wt), target=350)
    late = next(chunk for chunk in chunks if "| 2020 | 202,000 | 404,000 |" in chunk)
    assert "1980" not in late
    assert late.startswith("| Fiscal year | Revenue | Assets |\n| --- | --- | --- |\n")


@pytest.mark.parametrize("template", ["hlist", "ubl", "flatlist"])
def test_infobox_retains_late_dated_list_entries(template):
    offices = [f"District {i} (19{i:02d}–20{i:02d})" for i in range(1, 26)]
    listing = "{{" + template + "|class=plain|" + "|".join(offices) + "}}"
    wt = "{{Infobox person|offices=" + listing + "|image=portrait.png}}"
    assert wiki.clean_wikitext(wt) == "## Infobox\noffices: " + ", ".join(offices[:24])


def test_inline_lists_keep_explicit_positions_and_ignore_layout_arguments():
    wt = "{{hlist\n|class=plain\n|2=[[Beverly]]\n|1=[[Anderson]]\n|3=Clark}}"
    assert wiki.clean_wikitext(wt) == "Anderson, Beverly, Clark"
    ordered = "{{ordered list|start=19|Iris|style=compact|Olive|Ruth}}"
    assert wiki.clean_wikitext(ordered).splitlines() == ["19. Iris", "20. Olive", "21. Ruth"]


def test_long_infobox_value_is_cleaned_then_clipped_between_tenures():
    terms = [f"{i}th council ({{{{start date|{1900+i}|3|14}}}}–{1901+i})" for i in range(10, 49)]
    wt = "{{Infobox officeholder|terms=" + ";<br>".join(terms) + "|successor=[[Maria Diaz]]}}"
    _, line, successor = wiki.clean_wikitext(wt).splitlines()
    assert "24th council (1924-03-14–1925)" in line
    assert line.endswith(")…") and len(line) <= len("terms: ") + 600
    assert successor == "successor: Maria Diaz"


def test_numbered_list_retains_original_positions_in_a_short_excerpt():
    entries = [f"# [[Member {i}]] served the regional committee." for i in range(1, 45)]
    entries[33] = "# [[Elena Cruz]] took office on {{start date|2013|4|9}}."
    text = wiki.clean_wikitext("== Appointments ==\n" + "\n".join(entries) + "\n\n# New list")
    assert text.endswith("44. Member 44 served the regional committee.\n\n1. New list")
    hit = "34. Elena Cruz took office on 2013-04-09."
    excerpt, matched, _ = content.focus_with_coverage(text, '"Elena Cruz"', len(hit), include_lead=True)
    assert matched and excerpt == hit


def test_ordinal_table_keeps_late_row_and_header_when_focused():
    rows = "".join(f"|-\n! scope=row | {{{{ordinal|{i}}}}}\n| Member {i} || {1980+i}\n" for i in range(1, 70))
    text = wiki.clean_wikitext('{| class="wikitable"\n! Rank !! Delegate !! Year\n' + rows + "|}")
    assert "| 13th | Member 13 | 1993 |" in text
    excerpt, matched, _ = content.focus_with_coverage(text, '"Member 63"', 95, include_lead=True)
    assert matched and "| Rank | Delegate | Year |" in excerpt and "| 63rd | Member 63 | 2043 |" in excerpt


def test_quoted_ref_attributes_do_not_backtrack_exponentially():
    # Every quoted attribute used to add a branch when the self-closing match failed.
    attrs = " ".join(f'attr{i}="quoted value"' for i in range(20))
    wt = f"Founded<ref {attrs}>[[Citation]]</ref> by [[Alex]]."
    start = process_time()
    assert wiki.clean_wikitext(wt) == "Founded by Alex."
    assert [link["dest"] for link in wiki.extract_wikitext_links(wt)] == ["Alex"]
    assert process_time() - start < 0.1


def test_link_extraction_preserves_piped_destinations_and_separate_fields_and_sentences():
    wt = """{{Infobox book|author = [[Ann Smith (novelist)|Ann Smith]]|publisher = {{nowrap|[[Town Press]]}}
| language = [[French language|French]]}}
The work won the [[Pearl Award#Fiction|fiction prize]]. It was adapted by [[Sam_Jones]]."""
    author, publisher, language, award, adapter = wiki.extract_wikitext_links(wt)
    assert author == {
        "dest": "Ann Smith (novelist)", "display": "Ann Smith",
        "context": "author: Ann Smith", "in_infobox": True,
    }
    assert publisher["context"] == "publisher: Town Press"
    assert language["context"] == "language: French"
    assert award == {
        "dest": "Pearl Award", "display": "fiction prize",
        "context": "The work won the fiction prize.", "in_infobox": False,
    }
    assert adapter["dest"] == "Sam Jones" and adapter["context"] == "It was adapted by Sam Jones."
    assert wiki.extract_wikitext_links(wt, max_links=1) == [author]
    assert wiki.extract_wikitext_links(wt, max_links=0) == []


@pytest.mark.parametrize("heading", ["See also", "References", "External links"])
def test_link_extraction_ignores_media_citations_namespaces_and_tail_sections(heading):
    wt = """[[File:Photo.jpg|thumb|[[Photographer]]]] [[Image:Map.png]] [[Category:People]]
<!-- [[Comment]] --> <ref name="x">[[Journal]]</ref> [[#Work|anchor]]
[[Wikipedia:Policy]] [[Help:Contents]] [[Template:Infobox]] [[Special:Pages]] [[:Category:Books]]
[[Real article]]"""
    links = wiki.extract_wikitext_links(wt + f"\n== {heading} ==\n[[Other article]]")
    assert [link["dest"] for link in links] == ["Real article"]
    assert wiki.extract_wikitext_links(f"== {heading} ==\n[[Other article]]") == []


def _linked_row(title, wt, *excerpts, aliases=()):
    return {
        "wiki_title": title, "wiki_aliases": list(aliases), "_wiki_links": wiki.extract_wikitext_links(wt),
        "full_text": wiki.clean_wikitext(wt), "excerpts": list(excerpts),
    }


def test_clue_ranker_prefers_matching_infobox_field_and_focuses_on_missing_predicate():
    row = _linked_row(
        "Glass Sky",
        "{{Infobox book|illustrator=[[Bo Jones]]|author={{nowrap|[[Ann Smith (novelist)|Ann Smith]]}}}}\n"
        "Another author, [[Mia Bell]], wrote the foreword. The birthplace was never confirmed.",
        "Glass Sky was written by author Ann Smith.",
    )
    assert wiki.rank_clue_links([row], "What is the birthplace of the author of Glass Sky?", limit=1) == [
        ("Ann Smith (novelist)", "Ann Smith (novelist) birthplace"),
    ]


def test_table_row_and_sentence_do_not_lend_clues_to_neighbors():
    row = _linked_row("Oak Foundation", """{|
! scope=row | Founder
| [[Alex Green (artist)|Alex Green]]
|-
! Treasurer
| [[Bob Jones]]
|}
The founder resigned. [[City Press]] announced the appointment.""")
    query = "Where was the founder of Oak Foundation born?"
    assert wiki.rank_clue_links([row], query) == [("Alex Green (artist)", "Alex Green (artist) born")]


def test_numbered_field_uses_visible_excerpts_to_choose_between_missing_facts():
    row = _linked_row(
        "Archer Labs", "{{Infobox_company|founder1 = [[Ava Reed (engineer)|Ava Reed]]}}\n"
        "The founder's country and the year she was born appeared in a report.",
        "The founder's country was the place where she was born.",
    )
    query = "In what country and year was the founder of Archer Labs born?"
    assert wiki.rank_clue_links([row], query) == [("Ava Reed (engineer)", "Ava Reed (engineer) year")]
    row["excerpts"] = ["The year the founder was born is known."]
    assert wiki.rank_clue_links([row], query) == [("Ava Reed (engineer)", "Ava Reed (engineer) country")]


def test_clue_ranker_requires_evidence_beyond_source_title_or_generic_query_words():
    row = _linked_row(
        "South Gate", "South Gate is a city in [[Pine Valley]]. [[Paula Jones]] was born there.",
        "South Gate is a city.", aliases=["South Gate Township"],
    )
    assert wiki.rank_clue_links([row], "In which city was the founder of South Gate born?") == []
    assert wiki.rank_clue_links([row], "South Gate") == []
    assert wiki.rank_clue_links([row], "Who was born in South Gate?", limit=0) == []


def test_clue_ranker_blocks_seen_aliases_generic_titles_dates_and_maintenance_links():
    rejected = [
        "Oak_Records", "Oak Records Ltd", "Old Oak", "Other Page", "1970", "950", "19th century",
        "June 3", "4 April 1975", "March 17, 1910", "List of directors", "Oak (disambiguation)",
        "United States", "English language", "History", "World War II", "Human", "Earth", "Internet",
        "Smartphone", "Country", "City", "Music", "Film", "Television", "Book", "Album", "University",
    ]
    row = _linked_row("Oak Records", "The founder was " + ", ".join(f"[[{t}]]" for t in rejected),
                      aliases=["Oak Records Ltd"])
    rows = [row, _linked_row("Other Page", "")]
    query = "What was the birthplace of the founder of Oak Records?"
    assert wiki.rank_clue_links(rows, query, seen_titles={"old_oak"}) == []


def test_generic_article_needs_matching_relational_infobox_field():
    row = _linked_row(
        "Mist", "{{Infobox film|country=[[United States]]|language=[[English language|English]]}}\n"
        "The country is known for [[Music]].",
    )
    assert wiki.rank_clue_links([row], "What is the capital of the country that produced Mist?")[0][0] == "United States"
    assert [t for t, _ in wiki.rank_clue_links([row], "What language was Mist filmed in?")] == ["English language"]
    assert wiki.rank_clue_links([row], "Who directed Mist?") == []


def test_distinct_sources_corroborate_a_destination_and_repeated_mentions_count_once():
    first = _linked_row("Main Hall", "The observatory hired [[Ada Gray]] and [[Jill Snow]].\n"
                        "The observatory hired [[Ada Gray]].")
    second = _linked_row("West Hall", "The observatory hired [[Jill_Snow|Snow]].")
    query = "Which observatory employee received a medal?"
    assert [t for t, _ in wiki.rank_clue_links([first, second], query)] == ["Jill Snow", "Ada Gray"]
    assert wiki.rank_clue_links([first], "Which medal did Jill Snow receive at the observatory?")[0][0] == "Jill Snow"


def test_batch_focus_uses_requested_redirect_and_resolved_titles_with_shared_fallback():
    text = "\n\n".join([
        "The [[Moon (satellite)|Moon]] was observed by the crew during this mission. " * 16,
        "Payload mass information about spacecraft and weight in grams. " * 20,
        "Landing site records from the basalt crater were collected. " * 20,
        "Crew members reported that ignition failed during ascent. " * 20,
        "Telemetry measurements indicated a stable orbit. " * 20,
    ])
    titles = ["Apollo 11", "Apollo 12", "Apollo 13", "Apollo 14"]
    data = {"query": {
        "normalized": [{"from": "flight_one", "to": "Flight one"}],
        "redirects": [
            {"from": "Flight one", "to": "First landing"}, {"from": "First landing", "to": "Apollo 11"},
            {"from": "Flight two", "to": "Apollo 12"}, {"from": "Flight three", "to": "Apollo 13"},
        ],
        "pages": [{"title": t, "revisions": [{"slots": {"main": {"content": text}}}]} for t in titles],
    }}
    calls = []

    async def get(url, **kwargs):
        calls.append(parse_qs(urlsplit(url).query)["titles"])
        return SimpleNamespace(status=200, body=json.dumps(data).encode())

    args = (SimpleNamespace(get=get), ["flight_one", "Flight two", "Flight three", "Apollo 14"], "telemetry", 160)
    rows = asyncio.run(wiki.fetch_wikipedia_titles(*args, objectives={
        "flight_one": "payload mass", "FLIGHT TWO": "landing site", "apollo_13": "ignition",
    }))
    assert calls == [["flight_one|Flight two|Flight three|Apollo 14"]]
    for number, target in enumerate(("payload mass", "landing site", "ignition", "telemetry"), 11):
        row = rows[f"apollo_{number}"]
        assert target in row["excerpts"][0].lower()
        assert row["wiki_pred_count"] == len(target.split()) and row["wiki_pred_coverage"] == 1
        assert row["_wiki_links"][0]["dest"] == "Moon (satellite)"
        assert "Moon (satellite)" not in row["full_text"]
    shared = asyncio.run(wiki.fetch_wikipedia_titles(*args))
    assert all("Telemetry" in row["excerpts"][0] for row in shared.values())
