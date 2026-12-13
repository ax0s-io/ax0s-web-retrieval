"""Offline tests for the initial search choice and the single retry decision."""

import pytest

from retrieval import routing
from retrieval.routing import (
    classify_fast_first,
    classify_query_mode,
    is_forced_multihop_pro,
    is_multihop_candidate,
    needs_pro_escalation,
)


@pytest.mark.parametrize("query", [
    "When did Ada Lovelace publish her notes?",
    "What is the capital of Peru?",
    "In which city was Georgia O'Keeffe born?",
    "Who is the author of Middlemarch?",
    "What was the date of the Apollo 11 landing?",
    "What is the current population of Madrid?",
    "When did Canada join the European Union?",  # A false premise is still a direct lookup.
    "How many moons does Venus have?",
    "Who is the current prime minister of Canada?",
    "latest updates on the rail strike in Madrid",
    "Lima population",
])
def test_direct_queries(query):
    assert not is_multihop_candidate(query)
    assert classify_query_mode(query) == "realtime"


def test_key_and_explicit_mode():
    q = "Who is the current mayor of Rome?"
    assert classify_query_mode(q, has_api_key=False, explicit_mode="realtime") == "pro"
    assert classify_query_mode(q, explicit_mode=" PRO ") == "pro"
    assert classify_query_mode(q, explicit_mode="unknown") == "pro"
    assert classify_query_mode(q, explicit_mode="auto") == "realtime"
    assert classify_query_mode(q, explicit_mode="realtime") == "realtime"


@pytest.mark.parametrize("query", [
    'latest "Ontario rail" news',
    "current results for “rural migration”",
    "current results for ‘rural migration’",
    "who wrote 'Birds of Autumn'?",
    "housing SITE:example.org",
    "inurl:help running shoes",
    "intitle:summary music",
    "filetype:pdf rainfall",
    "rainfall OR drought",
    "rainfall AND drought NOT flooding",
    "budget -politics",
    "latest https://example.org/changelog",
    "example.org/help",
    "10.1234/abc.456",
    "arXiv:2404.12345",
    "new research on clinical trials in PubMed",
    "Smith et al. 2025",
    "latest peer-reviewed papers on oxygen transport",
    "Traceback (most recent call last)",
    "std::vector<int>",
    "python list comprehension",
    "TypeError on client.post()",
    "",
    "   ",
    "Write an essay about the founding of Rome",
])
def test_guards_win_over_recency_and_realtime_hint(query):
    assert classify_query_mode(query) == "pro"
    assert classify_query_mode(query, explicit_mode="realtime") == "pro"


@pytest.mark.parametrize("query", [
    "Where was the author of Middlemarch born?",
    "What is the population of the capital of Peru?",
    "Who is the wife of the founder of Acme?",
    "Who is the current mayor of the city where Grace Hopper was born?",
    "Who was prime minister when Australia won the cup?",
    "Which university did the person who founded Acme attend?",
    "Who is taller, Maya or Lara?",
    "What is the sum of the populations of Oslo and Bern?",
    "What is the total population of Oslo and Bern?",
    "Which actor won an Oscar in 1999 and a Tony in 2004?",
    "Who served the longest as secretary of the union between 1900 and 1940?",
    "How many years elapsed between the two eruptions?",
    "What is the ratio of rainfall in Rome to rainfall in Paris?",
    "Which author won a medal and published a novel in 1984?",
    "An author was born in Lisbon in 1870. Which book made her famous?",
    "This poet won an award in 1980; he went to school in Berlin. What was his pen name?",
    "As of 2025, which country has a higher population than France?",
    "Which concert took place the same day the president resigned?",
    "What do these two cities have in common?",
    "What is the difference between 25 and 42?",
])
def test_compositions_are_never_fast_queries(query):
    assert is_multihop_candidate(query)
    assert classify_query_mode(query) == "pro"


def test_sparse_after_empty_results_and_echo_removal():
    q = "What is the capital of Peru?"
    rows = [
        {"snippet": "Lima is the capital of Peru."},
        {"title": "Cities of Peru", "excerpts": ["The capital city is Lima."]},
        {"title": "Capital of Peru", "snippet": "   ", "excerpts": []},
        {"title": q, "snippet": q},
        {"url": "https://example.org/search?q=Peru", "snippet": "Peru capital"},
    ]
    assert needs_pro_escalation(q, [])
    assert needs_pro_escalation(q, rows)
    assert not needs_pro_escalation(q, rows + [{"snippet": "Lima sits on the coast."}])


def test_evidence_can_be_in_titles_excerpts_or_snippets():
    rows = [
        {"title": "A survey of Chile", "excerpts": ["Population trends in the 1990s."]},
        {"snippet": "Figures for 1997 are included."},
        {"excerpts": ["Population tables", "Rural population and median age."]},
    ]
    q = "What was the population of Chile in 1997?"
    assert needs_pro_escalation(q, rows)
    rows[1] = {"title": "Chile in 1997", "snippet": "The population reached 14 million."}
    assert not needs_pro_escalation(q, rows)
    assert not needs_pro_escalation(q, rows, visible_results=2)
    assert needs_pro_escalation(q, rows, visible_results=1)
    assert needs_pro_escalation(q, rows, visible_results=0)


@pytest.mark.parametrize(("query", "text"), [
    ("Who won the 1997 regional cycling race?", "The 1998 regional cycling race was won by Dale."),
    ("Which team won race 7?", "The team won race 70."),
    ("Did the Oregon delegation win a medal?", "The Oregonian delegation did win a medal."),
    ("Which city hosted the Nordic music festival?", "The city hosted a music festival."),
])
def test_missing_anchor_even_with_good_lexical_overlap(query, text):
    rows = [{"snippet": f"{text} Report {n}."} for n in range(3)]
    assert needs_pro_escalation(query, rows)


def test_only_first_five_and_no_hidden_candidates():
    q = "When did Rosa Hart win the prize?"
    rows = [{"snippet": f"Rosa did win the prize in 198{i}."} for i in range(5)]
    hit = {"title": "Rosa Hart", "snippet": "The prize was awarded in 1984."}
    assert needs_pro_escalation(q, rows + [hit])
    assert not needs_pro_escalation(q, rows[:4] + [hit])
    assert needs_pro_escalation(q, rows[:4] + [hit], visible_results=4)


def test_distributed_terms_without_a_focused_passage_are_inadequate():
    q = "What causes coral reef bleaching?"
    rows = [{"snippet": word} for word in ("coral", "reef", "fish")]
    assert needs_pro_escalation(q, rows)  # 1/4 best, 2/4 combined.
    assert needs_pro_escalation(q, rows + [{"snippet": "bleaching"}])  # 3/4 combined.


def test_one_focused_result_can_be_enough():
    q = "What causes coral reef bleaching events?"
    rows = [{"snippet": word} for word in ("coral reef bleaching", "fish", "turtles")]
    assert not needs_pro_escalation(q, rows)  # 3/5 best, 3/5 combined.


def test_dotted_initials_grouped_numbers_and_case_are_normalized():
    rows = [{"snippet": "A UK race attracted 1500 runners."}, {"snippet": "news"}, {"snippet": "results"}]
    assert not needs_pro_escalation("Which U.K. race attracted 1,500 runners?", rows)


@pytest.mark.parametrize(("query", "subject", "detached", "answer"), [
    ("When did Apollo 11 land?", "Apollo 11 landed.", "It landed in 1969.", "Apollo 11 landed in 1969."),
    ("In what year did Orion open?", "Orion is open.", "It opened in 1998.", "Orion opened in 1998."),
    ("How many moons does Mars have?", "Mars has moons.", "There are two moons.", "Mars has two moons."),
    ("How many seats does Hall 7 have?", "Hall 7 has seats.", "It has 300 seats.", "Hall 7 has 300 seats."),
    ("Who wrote Middlemarch?", "Middlemarch was written.", "George Eliot wrote it.",
     "Middlemarch was written by George Eliot."),
    ("Where was Ada Lovelace born?", "Ada Lovelace was born.", "She was born in London.",
     "Ada Lovelace was born in London."),
    ("What is the capital of Peru?", "Peru is in South America.", "The capital is Lima.",
     "Lima is the capital of Peru."),
])
def test_anchor_relation_and_answer_cue_must_be_local(query, subject, detached, answer):
    rows = [{"snippet": s} for s in (subject, detached, "More background.")]
    assert needs_pro_escalation(query, rows)
    assert needs_pro_escalation(query, [{"excerpts": [subject, detached]}, *rows[1:]])
    assert not needs_pro_escalation(query, [*rows, {"snippet": answer}])


@pytest.mark.parametrize(("query", "unrelated"), [
    ("Where was Ada Lovelace born?", "Ada Lovelace worked in London."),
    ("When did Rosa Hart win?", "Rosa Hart was born in 1986."),
    ("How many moons does Mars have?", "Mars has 2 research stations."),
    ("Who founded Richmond?", "Richmond is in Virginia."),
])
def test_incidental_answer_type_alone_does_not_establish_the_relation(query, unrelated):
    rows = [{"snippet": s} for s in (unrelated, "They won, founded and were born.", "The moons are visible.")]
    assert needs_pro_escalation(query, rows)


def test_distinct_snippet_can_supply_the_answer_when_the_excerpt_was_refocused():
    rows = [
        {"snippet": "Orion opened in 1994.", "excerpts": ["The current owner is based in London."]},
        {"snippet": "Other reports."},
        {"snippet": "Archives."},
    ]
    assert not needs_pro_escalation("When did Orion open?", rows)
    rows[0]["snippet"] = "Orion opened.\n\nAn unrelated launch in 1994."
    assert needs_pro_escalation("When did Orion open?", rows)


@pytest.mark.parametrize("query", [
    "Faro atlas 1911 library catalogue",
    "Lima population",
    "latest rail strike updates in Madrid",
    '"Rail Guide" "River Guide" edition?',
    'Who wrote "Rail Guide" and "River Guide"?',
    "What is the population of Lima site:example.org?",
    "Who maintains the Python package for Lima?",
    "Which train runs in Lima OR Cusco?",
    "What did Euler write about in his paper on graph theory?",
    "Which species are both taller and stronger?",
])
def test_fast_first_preserves_pro_guards(query):
    assert classify_fast_first(query) == "pro"
    assert classify_fast_first(query, explicit_mode="realtime") == "pro"


@pytest.mark.parametrize(("query", "mode"), [
    ('Which book uses the line "Then he went back home"?', "realtime"),
    ('Which book uses the line "Then he went right back home"?', "pro"),
    ('Which book uses the line “Then he  went right\nback home”?', "pro"),
    ('Which version added "Mini player now supports a large album artwork layout" to MusicBee?', "pro"),
])
def test_fast_first_keeps_verbatim_quotes_of_six_or_more_words_on_pro(query, mode):
    assert classify_fast_first(query) == mode


def test_broad_inspection_alone_does_not_force_pro(monkeypatch):
    q = "Who wrote Middlemarch?"
    monkeypatch.setattr(routing.multihop, "is_multihop_query", lambda query: query == q)
    assert not is_forced_multihop_pro(q)
    assert classify_fast_first(q) == "realtime"


def test_forced_multihop_requires_broad_gate_even_for_comparisons(monkeypatch):
    monkeypatch.setattr(routing.multihop, "is_multihop_query", lambda query: False)
    assert not is_forced_multihop_pro("Who is taller, Maya or Lara?")
    assert classify_fast_first("Which species are both taller and stronger?") == "pro"


@pytest.mark.parametrize("q", [
    "Who is the author who wrote the novel about the Titanic and won an award?",
    "What was the date of the earthquake that occurred in Japan and caused a tsunami?",
    "Which author wrote the novel “Both or Neither” about the poet who died in Paris?",
])
def test_untyped_identity_date_and_quoted_comparison_can_start_realtime(q):
    assert routing.multihop.is_multihop_query(q)
    assert not is_forced_multihop_pro(q)
    assert classify_fast_first(q) == "realtime"


@pytest.mark.parametrize("q", [
    "When was the author of Middlemarch born?",
    "Who is taller, Maya or Lara?",
    "What is the population of the birthplace of the director of Titanic?",
    "Which city has a higher population than Madrid, Rome or Lima?",
    "Which city hosted the Olympics and was also the capital of Japan?",
    "Which country hosted the Olympics?\nWhich team won the most medals?",
])
def test_typed_steps_and_explicit_multihop_queries_start_pro(q):
    assert is_forced_multihop_pro(q)
    assert classify_fast_first(q) == "pro"


def test_indirect_date_needs_the_subject_identified_before_looking_up_its_birth_date():
    assert classify_fast_first("In what year was the musician who sang the theme for Silver Lake born?") == "pro"
    assert classify_fast_first('In what year was the album "Who Was Born" released?') == "realtime"


def test_three_or_more_anchors_need_at_least_two_and_half_in_one_passage():
    q = "When did Ada Byron Lovelace publish her notes?"
    rows = [{"snippet": "Ada Lovelace published the notes in 1843."}, {"snippet": "Archive"}, {"snippet": "News"}]
    assert not needs_pro_escalation(q, rows)
    rows[0]["snippet"] = "Ada published the notes in 1843."
    rows[1]["snippet"] = "Byron Lovelace archive"
    assert needs_pro_escalation(q, rows)
    q = "When did Ada Byron Lovelace and Charles Babbage publish their notes?"
    rows[0]["snippet"] = "Ada Lovelace published the notes in 1843."
    assert needs_pro_escalation(q, rows)
    rows[0]["snippet"] = "Ada Lovelace and Babbage published the notes in 1843."
    assert not needs_pro_escalation(q, rows)
