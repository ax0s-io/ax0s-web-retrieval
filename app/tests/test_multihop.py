"""Offline examples with invented subjects, sources and values."""

from copy import deepcopy

import pytest

from retrieval.multihop import (
    FollowupPlan,
    expose_hidden_wiki_passages,
    extract_comparison_wiki_targets,
    extract_parallel_wiki_targets,
    extract_typed_wiki_targets,
    has_typed_steps,
    is_multihop_query,
    merge_followup_evidence,
    plan_followup,
    plan_residual_wiki_bridge,
)


def row(text, title="Archive", i=0):
    return {"url": f"https://news.example/{i}", "title": title, "snippet": text}


def filler(n):
    return [row("An unrelated result.", i=i) for i in range(n)]


SCHOOL = "What year was the university that gave Alice Fields an honorary doctorate founded?"
DEGREE = "Alice Fields received an honorary doctorate from Lakeview University."
FOUNDED = "Lakeview University was established in 1884."
ROLE = "The manager of the Reef Jays in 1987 also played for which professional teams?"
PLACE = "What is the population in 2014 of the village that hosts the Autumn Harvest Fair?"
AWARD = "How many total Laurel Award nominations has the singer who won for best singer two years before 2013 received?"
RECORD = "How many teams competed in the River Games where the most relay races were won at a single River Games?"
PAIR = "What was the average launch mass of Nimbus 2, 3, and 4 in kilograms?"


@pytest.mark.parametrize("q", [
    SCHOOL, ROLE, AWARD, PLACE, RECORD, PAIR,
    "Who was the mother of the founder of the Blue Harbor Club?",
    "Who led North Coast when the Old Shipyard closed for repairs?",
    "A painter called a mountain home for twenty years. Where was she born?",
    "Which old film shares its name with a popular winter dessert?",
    "Which instrument was used on the same day as the opening ceremony?",
])
def test_gate_opens_for_structure(q):
    assert is_multihop_query(q)


@pytest.mark.parametrize("q", [
    "", "When was the author born?", "When was West Valley University founded?",
    "In which year was the celebrated Lakeview University of Fine Arts founded?",
    'Who wrote the short novel "The Boy Who Was Born During the War"?',
    'What is the ISBN of the book "A Day After the Death of Something"?',
    "What is the current population of the central district of West Bay?",
])
def test_gate_rejects_single_facts_and_quoted_structure(q):
    assert not is_multihop_query(q)
    assert not plan_followup(q, [row(DEGREE)]).eligible


def test_parallel_sides_and_numeric_suffixes():
    assert extract_parallel_wiki_targets(PAIR) == [(f"Nimbus {n}", f"Nimbus {n} launch mass") for n in (2, 3, 4)]
    assert len(extract_parallel_wiki_targets(PAIR, limit=1)) == 1
    assert not extract_parallel_wiki_targets(PAIR, limit=0)
    q = "What was the average height of City, President, Manager and KG in March 2004?"
    assert not extract_parallel_wiki_targets(q)


def test_titles_keep_articles_dates_possessives_and_initials():
    q = 'Compare the running time of "The White Bird" (1973) and “A Black Cat” (2021).'
    assert extract_parallel_wiki_targets(q) == [
        ("The White Bird", "The White Bird running time 1973"), ("A Black Cat", "A Black Cat running time 2021")]
    q = "What is the difference in height between R. T. O'Neil's and Dina Reed’s sons?"
    assert [a for a, _ in extract_parallel_wiki_targets(q)] == ["R. T. O'Neil", "Dina Reed"]
    q = "What is the difference in age between Jane and Mira Cole?"
    assert [a for a, _ in extract_parallel_wiki_targets(q)] == ["Jane Cole", "Mira Cole"]


def test_bridge_before_slice_and_recompute_with_wiki():
    raw = filler(12) + [row(DEGREE, i=12)]
    plan = plan_followup(SCHOOL, raw)
    assert (plan.bridge_kind, plan.bridge_entity) == ("institution", "Lakeview University")
    assert plan.wiki_titles == [("Lakeview University", "Lakeview University founded established year")]
    assert plan.tail_promotions == [12]
    assert plan.realtime_query == '"Lakeview University" founded established year'
    wiki = dict(row("Founded: 1884", "Lakeview University", 15), wiki_title="Lakeview University", full_text="Lakeview University was founded in 1884.")
    # Ready-only Wikipedia article not in visible rows must NOT hide the gap (Opus R4 B1).
    hidden_only = plan_followup(SCHOOL, raw, ready_wiki=[wiki])
    assert hidden_only.coverage < 0.67 and hidden_only.realtime_query and hidden_only.hidden_wiki_hits
    # Once the Wikipedia article is merged into visible rows, coverage is satisfied.
    covered = plan_followup(SCHOOL, [*raw[:12], raw[12], wiki], ready_wiki=[wiki])
    assert covered.coverage == 1 and not covered.realtime_query and not covered.wiki_titles
    assert covered.tail_promotions == [12, 13] or 12 in covered.tail_promotions
    assert not plan_followup(SCHOOL, filler(15) + [row(DEGREE)]).bridge_entity


def test_source_filters_apply_before_binding_even_if_all_rejected():
    raw = [row(DEGREE, i=1), row(DEGREE, i=2), row(SCHOOL.upper() + " " + DEGREE, i=3),
           dict(row(DEGREE), url="https://mirror.example/datasets/training"),
           dict(row(DEGREE), wiki_disambig=True), dict(row(DEGREE), excerpts=[SCHOOL])]
    p = plan_followup(SCHOOL, raw, excluded_fn=lambda url: url.endswith("1"),
                      mirror_fn=lambda url, title, q: url.endswith("2"))
    assert not p.bridge_entity and not p.wiki_titles and not p.realtime_query


def test_role_subject_and_heading_date_are_local():
    source = row("**1987**\nManager : Perry Field ... player list", "Reef Jays")
    p = plan_followup(ROLE, [source])
    assert (p.bridge_kind, p.bridge_entity) == ("role", "Perry Field")
    assert p.realtime_query == '"Perry Field" played professional teams'
    assert not plan_followup(ROLE, [row("1987\n1988\nManager: Perry Field", "Reef Jays")]).bridge_entity
    assert not plan_followup(ROLE, [row("Reef Jays in 1987. Other team Manager: Perry Field")]).bridge_entity
    q = 'Where was the author of the book "Ghost River" born?'
    p = plan_followup(q, [row("Author: Fran Swift", "Ghost River")])
    assert p.bridge_entity == "Fran Swift" and "birthplace" in p.target_predicate


def test_quote_requires_local_publication():
    quote = "the evening falls over a silent winter lake"
    q = f'The critic wrote "{quote}." In what year was the newspaper that printed this founded?'
    p = plan_followup(q, [row(f'The Lakeview Gazette wrote "{quote}."')])
    assert (p.bridge_kind, p.bridge_entity) == ("publication", "Lakeview Gazette")
    assert not plan_followup(q, [row(f'Lakeview Gazette is a newspaper. The passage is "{quote}."')]).bridge_entity


def test_place_qualified_year_and_local_window():
    raw = [row("The Autumn Harvest Fair was held in Altburg, a small village.")]
    for weak in ["Altburg had a population of 2300 in 2015.", "Altburg. " + "x " * 220 + "Population: 2300 in 2014.",
                 "Altburg population in 2014 is unavailable."]:
        p = plan_followup(PLACE, raw + [row(weak, i=1)])
        assert p.bridge_entity == "Altburg" and p.coverage < .67
        assert p.realtime_query == '"Altburg" population 2014'
    p = plan_followup(PLACE, raw + [row("Altburg had a population of 2300 in 2014.", i=1)])
    assert p.coverage == 1 and not p.realtime_query


def test_temporal_event_is_bound_to_subject_and_local_predicate():
    q = "Who was the governor of West Bay when the Sun Harbor Museum opened its new gallery?"
    p = plan_followup(q, [row("The Sun Harbor Museum opened its new gallery in 1992.")])
    assert (p.bridge_kind, p.bridge_entity) == ("year", "1992")
    assert p.realtime_query == '"1992" governor West Bay'
    assert not p.wiki_titles
    assert not plan_followup(q, [row("The Sun Harbor Museum is famous. Another building opened its new gallery in 1992.")]).bridge_entity


def test_offset_winner_and_complementary_count_both_survive():
    raw = filler(13)
    raw[10] = row("Daria Bloom received 10 Laurel Award nominations.", i=10)
    raw[12] = row("| 2011 | Winner | Best Singer |", "Daria Bloom - Artist", 12)
    p = plan_followup(AWARD, raw)
    assert (p.bridge_kind, p.bridge_entity) == ("award", "Daria Bloom")
    assert p.tail_promotions == [10, 12] and not p.realtime_query
    for line in ["| 2012 | Winner | Best Singer |", "| 2011 | Nominee | Best Singer |", "| 2011 | Winner | Best Writer |"]:
        assert not plan_followup(AWARD, [row(line, "Daria Bloom")]).bridge_entity


def test_record_year_is_not_article_or_unqualified_participation_count():
    raw = filler(10) + [row("The most relay races at a single River Games were won in 2004.", i=10)]
    p = plan_followup(RECORD, raw + [row("In 2012, 72 teams competed in the River Games.", i=11)])
    assert (p.bridge_kind, p.bridge_entity, p.tail_promotions) == ("record", "2004", [10])
    assert p.realtime_query == '"2004" teams competed River Games' and not p.wiki_titles


def test_homonym_uses_disambiguating_title_not_any_name_in_body():
    q = "A 1984 song by Clare Reed shares its name with a plant. What color is the plant?"
    p = plan_followup(q, [row("A song by Clare Reed.", "Snowdrop (Clare Reed song)")])
    assert (p.bridge_kind, p.bridge_entity) == ("homonym", "Snowdrop")
    assert "plant" in p.target_predicate
    assert not plan_followup(q, [row("A song by Clare Reed.", "Snowdrop (unrelated film)")]).bridge_entity


@pytest.mark.parametrize("op, expected", [("more than", ["Mira Lake", "Ivy Reed"]),
                                          ("at least", ["Mira Lake", "Ivy Reed", "Eve Clay"])])
def test_threshold_roster_keeps_ties_and_never_buys_a_guess(op, expected):
    q = f"Which player that scored {op} 16 points in the 2011-2012 Winter Cup season went on to play for Indigo Club?"
    table = ("| Player | Points | Matches |\n|---|---|---|\n| Mira Lake | 20 | 1 |\n"
             "| Ivy Reed | 20 | 2 |\n| Eve Clay | 16 | 23 |\n| Ina Blue | 3 | 50 |")
    p = plan_followup(q, [row(table, "2011–12 Winter Cup")])
    assert p.bridge_kind == "roster" and not p.bridge_entity and not p.realtime_query
    assert [a for a, _ in p.wiki_titles] == expected
    assert all("Indigo Club" in focus for _, focus in p.wiki_titles)
    assert not plan_followup(q, [row(table, "2009–10 Winter Cup")]).wiki_titles


def test_two_of_three_is_still_below_cutoff():
    q = "Who was the wife of the founder of the city where the Autumn Harvest Fair started?"
    raw = [row("The Autumn Harvest Fair started in Altburg.")]
    p = plan_followup(q, raw + [row("The founder of the city of Altburg was a craftsman.", i=1)])
    assert p.coverage == pytest.approx(2 / 3) and p.realtime_query
    p = plan_followup(q, raw + [row("The wife of the founder of the city of Altburg was a poet.", i=1)])
    assert p.coverage == 1 and not p.realtime_query


def test_no_bridge_from_rotated_or_unrelated_passages():
    examples = [(SCHOOL, row(DEGREE)), (ROLE, row("1987\nManager: Perry Field", "Reef Jays")),
                (PLACE, row("The Autumn Harvest Fair is held in Altburg.")),
                (AWARD, row("| 2011 | Winner | Best Singer |", "Daria Bloom"))]
    for i, (q, _) in enumerate(examples):
        assert not plan_followup(q, [r for j, (_, r) in enumerate(examples) if j != i]).bridge_entity
    unrelated = [row("Alice Fields is a painter. Lakeview University gave a degree to Dan Reed."),
                 row("Lakeview University did not award Alice Fields an honorary degree.")]
    assert not plan_followup(SCHOOL, unrelated).bridge_entity


def test_independent_operand_is_not_a_typed_bridge():
    raw = [row("Nimbus 2 launch mass: 340 kg."), row("Nimbus 4 launch mass: 590 kg.", i=1)]
    p = plan_followup(PAIR, raw)
    assert not p.bridge_entity and p.realtime_query == '"Nimbus 3" launch mass'
    assert not plan_followup(PAIR, []).realtime_query
    merged = merge_followup_evidence(raw, [row("Nimbus 3 launch mass: 431 kg.", i=2)], max_results=10,
                                     query=PAIR, target_predicate=p.target_predicate, bridge_entity=None)
    assert len(merged) == 3


def merge(raw, extra, **kwargs):
    return merge_followup_evidence(raw, extra, query=SCHOOL, bridge_entity="Lakeview University",
                                   target_predicate="founded established year", max_results=len(raw), **kwargs)


def test_merge_does_not_replace_the_only_other_witness_or_reorder_top_eight():
    raw = filler(10)
    raw[9] = row(DEGREE, i=9)
    before = deepcopy(raw)
    extra = row(FOUNDED, i=20)
    out = merge(raw, [extra])
    assert out[:8] == before[:8] and out[8:] == [extra, before[9]]
    assert raw == before and merge(raw[:8], [extra]) == raw[:8]
    assert merge(raw, [extra], max_injected=0) == raw
    assert merge(out, [row(FOUNDED, i=21)]) == out


@pytest.mark.parametrize("size,trusted", [(10, False), (10, True), (8, True)])
def test_no_room_when_both_tail_slots_are_irreplaceable(size, trusted):
    raw = filler(size)
    raw[0] = row("Alice Fields attended the ceremony.")
    raw[-2] = row("Alice Fields was born in 1932.", i=size - 2)
    raw[-1] = row(DEGREE, i=size - 1)
    assert merge(raw, [row(FOUNDED, i=20)], trusted_followup=trusted) == raw


def test_trusted_merge_can_replace_only_the_empty_tail_stub():
    raw = filler(8)
    raw[6] = row("", "Alice Fields honorary doctorate", 6)
    raw[7] = dict(row("", i=7), excerpts=[DEGREE])
    extra = row(FOUNDED, i=20)
    assert merge(raw, [extra], trusted_followup=True) == [*raw[:6], extra, raw[7]]


def test_qualified_followup_must_include_action_not_just_the_sport():
    raw = filler(10)
    raw[0] = row("1987\nManager: Perry Field", "Reef Jays")
    p = plan_followup(ROLE, raw)
    bad = row("Perry Field reported on professional teams.", i=20)
    good = row("Perry Field played on two professional teams.", i=21)
    out = merge_followup_evidence(raw, [bad, good], max_results=10, query=ROLE,
                                  target_predicate=p.target_predicate, bridge_entity=p.bridge_entity)
    assert good in out and bad not in out


def test_roster_merge_caps_injections_even_with_a_large_caller_limit():
    q = "Which player that scored over 3 points in the 2014 Spring Cup season went on to play for Glen Club?"
    table = "| Player | Points |\n| Fern Hill | 9 |\n| Joy Lake | 7 |\n| May Day | 5 |\n| Sara Ray | 4 |"
    raw = filler(10)
    raw[0] = row(table, "2014 Spring Cup")
    p = plan_followup(q, raw)
    extra = [row(f"{name} played for Glen Club.", i=20 + i) for i, (name, _) in enumerate(p.wiki_titles)]
    assert len(extra) > 2
    out = merge_followup_evidence(raw, extra, max_results=10, query=q, max_injected=5,
                                  target_predicate=p.target_predicate, bridge_entity=None)
    assert out[:8] == raw[:8] and all(r in out for r in extra[:2]) and not any(r in out for r in extra[2:])


def test_same_canonical_url_upgrades_in_place_without_losing_first_excerpt():
    raw = filler(10)
    raw[2] = dict(row(DEGREE, i=2), excerpts=[DEGREE])
    extra = dict(row(FOUNDED, i=88), canonical_url=raw[2]["url"] + "?utm_source=test")
    out = merge(raw, [extra])
    assert out[2]["excerpts"] == [DEGREE, FOUNDED] and raw[2]["excerpts"] == [DEGREE]
    assert [r["url"] for r in out] == [r["url"] for r in raw]


@pytest.mark.parametrize("extra", [
    row("", "Lakeview University established in 1884", 20), row("Lakeview University has a library.", i=20),
    row("West Shore College was founded in 1884.", i=20),
    row("West Shore College was founded in 1884.", "Lakeview University", 20),
    row(FOUNDED, '"Lakeview University" founded established year', 20),
    row("Lakeview University has a library. West Shore College was founded in 1884.", i=20),
    row("Lakeview University was not established in 1884.", i=20), row(SCHOOL + " " + FOUNDED, i=20),
    dict(row(FOUNDED), url="https://example.org/search?q=school"),
    dict(row(FOUNDED), url="https://mirror.example/datasets/answers"),
    dict(row(FOUNDED), wiki_disambig=True), row('"Lakeview University" founded established year', i=20),
])
def test_merge_rejects_weak_or_unsafe_evidence(extra):
    raw = filler(10)
    assert merge(raw, [extra]) == raw


@pytest.mark.parametrize("explicit_batch", [True, False])
def test_missing_launch_masses_upgrade_one_url_and_add_two_even_if_upgrade_arrives_last(explicit_batch):
    q = "What was the average launch mass of Nimbus 11, 12, 13, and 14 in kilograms?"
    raw = filler(10)
    raw[0] = row("Nimbus 11 had a launch mass of 100 kg.")
    raw[4] = dict(row("An early prototype.", "Nimbus 12", 4), excerpts=["An early prototype."])
    before = deepcopy(raw)
    plan = plan_followup(q, raw)
    assert plan.wiki_titles == [(f"Nimbus {n}", f"Nimbus {n} launch mass") for n in (12, 13, 14)]
    assert not plan.bridge_entity and plan.realtime_query == '"Nimbus 12" launch mass'
    extra = [row(f"launch_mass: {n * 10} kg", f"Nimbus {n} - Wikipedia", i)
             for n, i in [(13, 20), (14, 21), (12, 4)]]
    out = merge_followup_evidence(raw, extra, query=q, target_predicate=plan.target_predicate,
                                  extra_needs=plan.wiki_titles if explicit_batch else None,
                                  bridge_entity=None, max_results=10)
    assert raw == before and [r["url"] for r in out[:8]] == [r["url"] for r in raw[:8]]
    assert out[4]["excerpts"] == ["An early prototype.", "launch_mass: 120 kg"]
    assert all(article in out[8:] for article in extra[:2])
    covered = plan_followup(q, out)
    assert covered.coverage == 1 and not covered.realtime_query and not covered.wiki_titles


def test_comparison_batch_cap_and_no_matching_a_different_numbered_page():
    q = "What was the average launch mass of Nimbus 2, 3, 4, 5, and 6 in kilograms?"
    raw = filler(10)
    p = plan_followup(q, raw)
    assert [a for a, _ in p.wiki_titles] == [f"Nimbus {i}" for i in (2, 3, 4, 5)]
    wrong = row("Nimbus 22, built in 1990. " + "More background. " * 6, "Nimbus 22", 20)
    assert merge_followup_evidence(raw, [wrong], max_results=10, query=q, bridge_entity=None,
                                   target_predicate=p.target_predicate, trusted_followup=True,
                                   extra_needs=p.wiki_titles) == raw


def test_roster_batch_preserves_an_upgrade_without_charging_a_replacement():
    q = "Which player that scored over 3 points in the 2014 Spring Cup season went on to play for Glen Club?"
    raw = filler(10)
    raw[0] = row("| Player | Points |\n| Fern Hill | 9 |\n| Joy Lake | 7 |\n| Sara Ray | 4 |", "2014 Spring Cup")
    raw[8] = row("Sara Ray started out in local leagues.", "Sara Ray", 8)
    p = plan_followup(q, raw)
    extra = [row(f"{name} played for Glen Club.", name, i)
             for (name, _), i in zip(p.wiki_titles, (20, 21, 8))]
    assert len(extra) == 3 and not p.realtime_query
    out = merge_followup_evidence(raw, extra, max_results=10, query=q, target_predicate=p.target_predicate,
                                  bridge_entity=None, extra_needs=p.wiki_titles, trusted_followup=True)
    assert out[:8] == raw[:8] and out[8]["excerpts"] == [extra[2]["snippet"]]
    assert out[9] == extra[0]  # the second URL has no slot left


def test_missing_temporal_subject_or_missing_date_and_replan_after_wiki():
    q = "Who was the mayor of Lake City in the same year that Alice White opened the River Gallery?"
    evidence = row("Lake City had a new mayor in 1980.")
    for docs in [[evidence], [evidence, row("Alice White opened the River Gallery.", i=1)]]:
        p = plan_followup(q, docs)
        assert p.wiki_titles == [("Alice White", "Alice White opened River Gallery date")]
        assert p.realtime_query == '"Alice White" opened River Gallery date'
        assert not p.bridge_entity
        wiki = row("Alice White opened the River Gallery in 1980.", "Alice White", 2)
        covered = plan_followup(q, docs, ready_wiki=[wiki])
        assert not covered.wiki_titles and not covered.realtime_query


def test_fronted_date_clause_and_coordinated_subjects_are_not_confused():
    q = "On the same day that the Starliner ZX40 arrived at dealerships, a star of North Wind was wed."
    p = plan_followup(q, [row("The North Wind star wed in spring.")])
    assert p.wiki_titles == [("Starliner ZX40", "Starliner ZX40 arrived dealerships date")]
    q = "Who won the Lake City Open the year after Lin & Sara Ray played each other for the 8th time?"
    raw = [row("Dora West won the Lake City Open."), row("Sara Ray played Lin in 2001.", i=1)]
    p = plan_followup(q, raw)
    assert not p.wiki_titles and p.realtime_query == '"Sara Ray" Lin played each other 8th time date'
    assert not plan_followup(q, raw + [row("Sara Ray played Lin for the 8th time in 2004.", i=2)]).realtime_query


def test_uncovered_acronym_is_not_covered_inside_service_and_never_becomes_a_wiki_title():
    q = "Which jetliner first flown on April 18th, 1996 is also used by an airline using the ICE system?"
    evidence = "First flight: April 18, 1996. The airline used the service system."
    p = plan_followup(q, [row(evidence)])
    assert p.realtime_query == '"ICE" used airline using system' and not p.wiki_titles
    assert not plan_followup(q, [row(evidence.replace("service", "ICE"))]).realtime_query
    assert not plan_followup(q, [row(evidence.replace("18,", "19,"))]).realtime_query


@pytest.mark.parametrize("link", ["who also", "that also"])
def test_secondary_clause_requires_a_witness_and_an_action(link):
    q = f"Which singer joined Hill Band {link} released the album Lunar Winds?"
    raw = [row("Joy Lake joined Hill Band.")]
    p = plan_followup(q, raw)
    assert p.wiki_titles == [("Lunar Winds", "Lunar Winds released album")]
    assert not plan_followup(q, raw + [row("The band released the album Lunar Winds.", i=1)]).realtime_query
    assert not plan_followup(q.replace("released", "with"), raw).realtime_query
    assert not plan_followup(q, [row("Hill Band is famous. Joy joined a choir.")]).realtime_query
    assert not plan_followup(q, [row(DEGREE)]).wiki_titles
    assert not plan_followup(q, raw, excluded_fn=lambda _: True).realtime_query


def test_qualified_event_needs_more_than_the_verb_and_an_unrelated_mention():
    q = "Which player won the junior doubles tournament at Green Park the year after Clara Blue retired?"
    assert not plan_followup(q, [row("The fencing club won an award at Green Park.")]).realtime_query
    valid = row("The junior doubles tournament at Green Park was won by two students.")
    assert plan_followup(q, [valid]).wiki_titles == [("Clara Blue", "Clara Blue retired date")]


def test_single_facts_and_quoted_links_do_not_trigger_a_clause_search():
    for q in ["Who is the director who also wrote the book Lunar Winds?",
              'Who wrote the book "North Wind was also released in Lake City"?',
              "Which city was also known as Lake City in medieval times?"]:
        p = plan_followup(q, [row("North Wind was released in Lake City by the director.")])
        assert not p.realtime_query and not p.wiki_titles


FOUNDER = "Who was the wife of the founder of the city where the Autumn Harvest Fair started?"
HOST = row("The Autumn Harvest Fair started in Altburg.")


@pytest.mark.parametrize("article", [
    "## Infobox\nfounder: Mina de Silva\nestablished_date: 1882",
    "Altburg was founded in 1882 by Mina de Silva, a merchant.",
    "Mina de Silva founded Altburg.",
    "The founder of Altburg was Mina de Silva.",
])
def test_founder_spouse_bridge_uses_full_text_and_clean_excerpts(article):
    p = plan_followup(FOUNDER, [HOST])
    assert p.bridge_entity == "Altburg"
    for wiki in [dict(row("", i=1), wiki_title="Altburg", full_text=article),
                 dict(row("", "Altburg - Wikipedia", 1), excerpts=[article])]:
        before = deepcopy(wiki)
        assert plan_residual_wiki_bridge(FOUNDER, [HOST], [wiki], p) == [("Mina de Silva", "Mina de Silva spouse")]
        assert wiki == before


@pytest.mark.parametrize("relation", ["born", "died"])
def test_founder_dates_and_seen_title_checks(relation):
    q = f"When was the founder of the city where the Autumn Harvest Fair started {relation}?"
    p = plan_followup(q, [HOST])
    wiki = [row("Founded by: Mira Snow", "Altburg", 1)]
    assert plan_residual_wiki_bridge(q, [HOST], wiki, p) == [("Mira Snow", "Mira Snow " + relation)]
    assert not plan_residual_wiki_bridge(q, [HOST, row("A poet.", "MIRA SNOW - Wikipedia")], wiki, p)
    p.wiki_titles.append(("Mira Snow", "Mira Snow birth date"))
    assert not plan_residual_wiki_bridge(q, [HOST], wiki, p)


@pytest.mark.parametrize("wiki", [
    row("Founder: Mary Hill", "Other Town"), row("Westfield was founded by Joy Lake.", "Altburg"),
    row("Founders: Mary Hill and Joy Lake", "Altburg"), row("Mary Hill and Joy Lake founded Altburg.", "Altburg"),
    row("Founder: Unknown", "Altburg"), row("Founder: ICE", "Altburg"),
    row("Altburg was not founded by Joy Lake.", "Altburg"),
    dict(row("Founder: Joy Lake", "Altburg"), wiki_disambig=True),
    dict(row("Founder: Joy Lake", "Altburg"), url="https://mirror.example/datasets/answers"),
])
def test_no_residual_from_unrelated_ambiguous_or_unsafe_founders(wiki):
    assert not plan_residual_wiki_bridge(FOUNDER, [HOST], [wiki], plan_followup(FOUNDER, [HOST]))


def test_abbreviated_first_name_requires_a_unique_scoped_role_not_a_middle_initial():
    q = "A charity appointed the first director of River House. What is the first name of this director?"
    raw = [row("R. Laurel Stone, the first director of River House, retired in 1982.")]
    p = plan_followup(q, raw)
    assert plan_residual_wiki_bridge(q, raw, [], p) == [("R. Laurel Stone", "R. Laurel Stone birth name born")]
    for name in ["John R. Stone", "Laurel Stone"]:
        assert not plan_residual_wiki_bridge(q, [row(f"{name}, the first director of River House, retired.")], [], p)
    assert not plan_residual_wiki_bridge(q, [row("R. Laurel Stone, the first director of Lake House.")], [], p)
    assert not plan_residual_wiki_bridge(q, raw, [row("K. Roy Hill was director of River House.", i=1)], p)


def test_language_must_match_bound_page_exact_percentage_and_year_column():
    q = ("The state, whose motto was adopted March 26, 1938, has 1.25% of the population in 2024 "
         "speaking a language that is native to which country?")
    raw = [row("| North Ridge | Unity | March 26, 1938 |", "State mottos")]
    p = plan_followup(q, raw)
    assert p.bridge_entity == "North Ridge"
    table = "| Language | 2010 | 2024 |\n| Riverese | 1.18% | 1.25% |\n| Hillish | 1.25% | 0.55% |"
    for text in [table, "Spoken language: Hillish 11.25%, Riverese 1.25%, Coast 0.8%",
                 "| Percentage | Language |\n| 1.25% | Riverese |"]:
        wiki = [row(text, "North Ridge", 1)]
        expected = [("Riverese language", "Riverese language native country spoken")]
        assert plan_residual_wiki_bridge(q, raw, wiki, p) == expected
        assert not plan_residual_wiki_bridge(q, raw, [dict(wiki[0], title="West Ridge")], p)
    for text in ["Language: Riverese 11.25%", "Spoken languages: Riverese 1.25%, Hillish 1.25%",
                 "Population: Riverese 1.25%", "| Language | 2009 |\n| Riverese | 1.25% |"]:
        assert not plan_residual_wiki_bridge(q, raw, [row(text, "North Ridge", 1)], p)


ACCORD = "Who was the governor of North Bay three years after the signing of the Lake Accord?"
DIRECTOR = "What is the birthplace of the director of the film Red Lantern?"
HEIGHTS = "What is the difference in elevation between East Peak and Rain Mountain?"


def test_public_typed_gate_normalizes_whitespace_and_excludes_legacy_questions():
    assert has_typed_steps(" \t " + DIRECTOR.replace(" of ", "  of\n") + " ")
    assert has_typed_steps(HEIGHTS)
    assert is_multihop_query(SCHOOL) and not has_typed_steps(SCHOOL)
    assert not has_typed_steps("When was Southport founded?")


@pytest.mark.parametrize("q,names,metric", [
    (HEIGHTS, ["East Peak", "Rain Mountain"], "elevation"),
    ("Who is older, Ivy Grey or Lucy Hill?", ["Ivy Grey", "Lucy Hill"], "date of birth"),
    ("Is East Tower taller than South Tower?", ["East Tower", "South Tower"], "height"),
    ("Which is longer, North River or South River?", ["North River", "South River"], "length"),
    ("Which is larger, North Lake or Green Lake?", ["North Lake", "Green Lake"], "area"),
    ("Which is more populous, Southport or Northport?", ["Southport", "Northport"], "population"),
    ("What is the ratio of the populations of Southport to Northport?", ["Southport", "Northport"], "population"),
    ("Are Southport and Northport in the same country?", ["Southport", "Northport"], "country"),
    ("Which university did both Ivy Grey and Lucy Hill attend?", ["Ivy Grey", "Lucy Hill"], "university"),
    ('Did "First Light" and “The Last Light” have the same director?', ["First Light", "The Last Light"], "director"),
    ("Calculate the sum of the populations of North Lake, Pine City, Southport and Lark Bay.",
     ["North Lake", "Pine City", "Southport", "Lark Bay"], "population"),
])
def test_comparison_targets_keep_each_literal_title_and_its_own_metric(q, names, metric):
    expected = [(name, f"{name} {metric}") for name in names]
    assert extract_comparison_wiki_targets(q) == expected
    assert extract_comparison_wiki_targets(q, limit=1) == expected[:1]
    assert not extract_comparison_wiki_targets(q, limit=0)


def test_comparison_objectives_preserve_each_quoted_title_qualifier():
    q = 'Compare the running time of "The White Bird" (1973) and "A Black Cat" (2021).'
    assert extract_comparison_wiki_targets(q) == [
        ("The White Bird", "The White Bird running time 1973"), ("A Black Cat", "A Black Cat running time 2021")]


@pytest.mark.parametrize("q", [
    "What is the current population of Southport?",
    "What is the population of Southport in West Bay?",
    "What is the difference in height between East Peak and East Peak?",
    "Which is taller, East Tower or the tower opposite it?",
    "Which city is larger, Southport, Northport, Lake City, West Haven or East Bay?",
    'Who wrote "The Difference Engine" with Bruce Sterling?',
    "Which species from the genus mulona are both found in the same country?",
    "Limoblaze engaged 2021 fiancee spouse",
    "Southport vs Northport population difference",
    "site:example.org Southport and Northport population comparison",
    '"Southport" "Northport" same country?',
    "Which is longer, North River or South River?" + " x" * 250,
])
def test_comparison_targets_reject_single_facts_keyword_queries_and_unbounded_lists(q):
    assert extract_comparison_wiki_targets(q) == []


def test_typed_seed_and_offset_are_separate_and_replanned_from_full_wiki():
    assert extract_typed_wiki_targets(ACCORD) == [("Lake Accord", "Lake Accord signed date")]
    raw = filler(15)
    assert not plan_followup(ACCORD, raw).realtime_queries
    wiki = dict(row("", i=20), wiki_title="Lake Accord",
                full_text="## Infobox\nDate_signed: 1981-04-03\nEffective: 1982-01-01")
    p = plan_followup(ACCORD, raw, ready_wiki=[wiki])
    assert (p.bridge_kind, p.bridge_entity) == ("year", "1984")
    assert p.realtime_queries == ('"1984" governor North Bay',)
    assert p.trusted_followup and not p.wiki_titles and not p.tail_promotions
    raw[14] = row("Ari Jones was governor of North Bay in 1984.", i=14)
    covered = plan_followup(ACCORD, raw, ready_wiki=[wiki])
    assert covered.coverage == 1 and covered.tail_promotions == [14]
    assert not covered.realtime_queries and not covered.trusted_followup


@pytest.mark.parametrize("clause, evidence, expected", [
    ("in the same year that the Lake Accord came into effect", "The Lake Accord came into effect in 1997.", "1997"),
    ("two years before Red Lantern was released", "Red Lantern was released in 2006.", "2004"),
    ("on the same day as the release of Red Lantern", "Red Lantern was released on 5 May 2001.", "May 5, 2001"),
    ("one day after the Lake Accord was signed", "The Lake Accord was signed on February 28, 2004.", "February 29, 2004"),
    ("the same year as the Winter Cup", "The Winter Cup took place in 1980.", "1980"),
    ("when the Lake Accord was signed", "| Treaty | Signed | Effective |\n| Lake Accord | 1991 | 1992 |", "1991"),
])
def test_typed_calendar_join_uses_exact_event_and_calendar_unit(clause, evidence, expected):
    q = f"Who was mayor of Spring Valley {clause}?"
    p = plan_followup(q, filler(14) + [row(evidence, i=14)])
    assert p.realtime_query == f'"{expected}" mayor Spring Valley'
    assert p.tail_promotions == [14] and not p.wiki_titles and p.trusted_followup


def test_fronted_event_uses_later_question_and_requires_the_requested_precision():
    q = "On the same day that Red Lantern was released, who was governor of North Bay?"
    assert not plan_followup(q, [row("Red Lantern was released in 1991.")]).bridge_entity
    p = plan_followup(q, [row("Release date: 1991-03-14", "Red Lantern")])
    assert p.realtime_query == '"March 14, 1991" governor North Bay'


@pytest.mark.parametrize("evidence", [
    [row("Signed: 1981", "River Accord")],
    [row("The Lake Accord was debated. Another treaty was signed in 1981.")],
    [row("The Lake Accord was never signed in 1981.")],
    [row("The Lake Accord was signed in 1981."), row("The Lake Accord was signed in 1982.", i=1)],
    [row("The Lake Accord was drafted in 1980 and signed in 1981.")],
    [row("| Treaty | Signed | Notes |\n| Other Accord | 1981 | Lake Accord |")],
])
def test_date_needs_unambiguous_local_event_witness(evidence):
    p = plan_followup(ACCORD, evidence)
    assert not p.bridge_entity and not p.trusted_followup and not p.realtime_queries


@pytest.mark.parametrize("question, title, text, answer, focus", [
    (DIRECTOR, "Red Lantern", "## Infobox\n**Director:** [[Mara Cole]]", "Mara Cole", "birthplace"),
    ("What is Red Lantern’s director’s birthplace?", "Archive", "Mara Cole directed Red Lantern.", "Mara Cole", "birthplace"),
    ("Where was the person who wrote Blue Lake born?", "Archive", "Blue Lake was written by Ivy Lee.", "Ivy Lee", "birthplace"),
    ("Who founded the company that manufactures Sky Box?", "Sky Box", "Manufacturer: [River Inc](https://example.org/river)", "River Inc", "founder"),
    ("Who is the founder of the company that developed Snow Lamp?", "Archive", "Lake Labs developed Snow Lamp.", "Lake Labs", "founder"),
    ("Which river flows through the city where Lake Labs is headquartered?", "Lake Labs", "Headquarters: Pine City, West Bay", "Pine City", "river"),
    ("Which river flows through the city where the headquarters of Lake Labs is located?", "Archive", "Lake Labs is headquartered in Pine City.", "Pine City", "river"),
    ("What is the population of the capital of Terranova?", "Terranova", "Capital: Ivy Town", "Ivy Town", "population"),
    ("Who was the wife of the founder of Lake Labs?", "Archive", "Lake Labs was founded by Ivy Lee.", "Ivy Lee", "spouse"),
    (DIRECTOR, "Archive", "| Film | Director |\n| Red Lantern | Mara Cole |\n| Other Lamp | Dan Kirk |", "Mara Cole", "birthplace"),
])
def test_relations_bind_only_the_requested_field_or_directed_edge(question, title, text, answer, focus):
    p = plan_followup(question, filler(14) + [row(text, title, 14)])
    assert p.bridge_entity == answer and p.tail_promotions == [14]
    assert p.wiki_titles == [(answer, f"{answer} {focus}")]
    assert p.realtime_queries == (f'"{answer}" {focus}',) and p.trusted_followup


def test_hidden_operands_cannot_be_substituted_for_each_other_or_their_works():
    q = "What was the age difference between the inventor of Blue Lamp and the inventor of Green Lens?"
    assert extract_typed_wiki_targets(q) == [("Blue Lamp", "Blue Lamp inventor"), ("Green Lens", "Green Lens inventor")]
    raw = [row("Pat Hope invented Blue Lamp.")]
    assert not plan_followup(q, raw, ready_wiki=[]).realtime_queries
    page = dict(row("", "Green Lens", 3), full_text="Inventor: Blair Dove")
    p = plan_followup(q, raw, ready_wiki=[page])
    assert p.realtime_queries == ('"Pat Hope" date of birth', '"Blair Dove" date of birth')
    assert p.realtime_query == p.realtime_queries[0] and p.trusted_followup
    assert [name for name, _ in p.wiki_titles] == ["Pat Hope", "Blair Dove"]
    dove = row("Born: June 1, 1967", "Blair Dove", 4)
    assert plan_followup(q, raw + [dove], ready_wiki=[page, dove]).realtime_queries == ('"Pat Hope" date of birth',)


def test_mixed_hidden_and_explicit_operand():
    q = "Who is older, Ivy Grey or the director of Red Lantern?"
    p = plan_followup(q, [row("Ivy Grey was born in 1968.")], ready_wiki=[row("Director: Jane Hill", "Red Lantern")])
    assert p.realtime_queries == ('"Jane Hill" date of birth',)
    assert p.wiki_titles == [("Jane Hill", "Jane Hill date of birth")]


@pytest.mark.parametrize("q, anchors, metric", [
    (HEIGHTS, ["East Peak", "Rain Mountain"], "elevation"),
    ("Who is older, Ivy Grey or Lucy Hill?", ["Ivy Grey", "Lucy Hill"], "date of birth"),
    ("What is the total population of North Lake and Pine City in 2015?", ["North Lake", "Pine City"], "population 2015"),
    ("Which is longer, North River or South River?", ["North River", "South River"], "length"),
    ("How many days after Ivy Grey died did Lucy Hill pass away?", ["Ivy Grey", "Lucy Hill"], "death date"),
])
def test_literal_comparison_can_buy_two_only_on_post_wiki_pass(q, anchors, metric):
    assert extract_typed_wiki_targets(q) == [(name, f"{name} {metric}") for name in anchors]
    assert extract_typed_wiki_targets(q, limit=1) == [(anchors[0], f"{anchors[0]} {metric}")]
    assert extract_typed_wiki_targets(q, limit=0) == []
    raw = filler(10)
    pre = plan_followup(q, raw)
    post = plan_followup(q, raw, ready_wiki=[])
    assert pre.realtime_queries == (pre.realtime_query,)
    assert post.realtime_query == pre.realtime_query
    assert post.realtime_queries == tuple(f'"{n}" {metric}' for n in anchors)
    assert post.trusted_followup and not post.bridge_entity


def test_wiki_eliminates_covered_operands_and_three_way_lookup_has_one_realtime_query():
    raw = filler(12)
    raw.append(row("East Peak has an elevation of 2380 m.", i=12))
    p = plan_followup(HEIGHTS, raw, ready_wiki=[row("A scenic destination.", "Rain Mountain")])
    assert p.tail_promotions == [12] and p.realtime_queries == ('"Rain Mountain" elevation',)
    wiki = [dict(row("", "Rain Mountain", 20), full_text="Elevation: 2150 m")]
    hidden = plan_followup(HEIGHTS, raw, ready_wiki=wiki)
    assert hidden.realtime_queries == ('"Rain Mountain" elevation',)
    assert hidden.hidden_wiki_hits == [(wiki[0]["url"], "Rain Mountain elevation")]
    visible = expose_hidden_wiki_passages(raw, wiki, HEIGHTS, hidden)
    assert visible[:-1] == raw and visible[-1]["excerpts"] == ["Elevation: 2150 m"]
    assert "full_text" not in visible[-1]
    covered = plan_followup(HEIGHTS, visible)
    assert not covered.realtime_query and not covered.realtime_queries and not covered.wiki_titles
    assert len(plan_followup(PAIR, raw, ready_wiki=[]).realtime_queries) == 1


CAPITAL = "What is the population of the capital of Terranova?"
SOUTHPORT = "https://en.wikipedia.org/wiki/Southport"


def test_only_showing_the_hidden_southport_population_closes_the_gap():
    intro = "Southport is a busy port."
    fact = "Southport has a population of 41,732."
    rows = [row("Capital: Southport", "Terranova"), dict(row("", "Southport"), url=SOUTHPORT, excerpts=[intro])]
    wiki = [dict(rows[1], canonical_url=SOUTHPORT + "?utm_source=search", wiki_title="Southport",
                 full_text=intro + "\n\n" + "Early maritime history. " * 80 + "\n\n" + fact)]
    before = deepcopy((rows, wiki))
    plan = plan_followup(CAPITAL, rows, ready_wiki=wiki)
    assert plan.coverage == 0 and plan.realtime_query == '"Southport" population'
    assert plan.hidden_wiki_hits == [(SOUTHPORT, "Southport population")]
    shown = expose_hidden_wiki_passages(rows, wiki, CAPITAL, plan, excerpt_chars=160)
    assert len(shown) == 2 and shown[0] == rows[0] and shown[1]["url"] == SOUTHPORT
    first, passage = shown[1]["excerpts"]
    assert first == intro and fact in passage and len(passage) <= 160
    assert (rows, wiki) == before
    assert expose_hidden_wiki_passages(shown, wiki, CAPITAL, plan, excerpt_chars=160) == shown
    covered = plan_followup(CAPITAL, shown, ready_wiki=wiki)
    assert covered.coverage == 1 and not covered.realtime_query and not covered.hidden_wiki_hits


def test_hidden_infobox_still_discovers_bridge_without_any_visible_documents():
    wiki = [dict(row("", "Terranova", 1), full_text="Capital: Southport"),
            dict(row("", "Southport", 2), description="Population: 4111", full_text="Population: 4111")]
    plan = plan_followup(CAPITAL, [], ready_wiki=wiki)
    assert plan.bridge_entity == "Southport" and plan.coverage == 0
    assert plan.hidden_wiki_hits == [(wiki[1]["url"], "Southport population")]
    assert plan.realtime_query == '"Southport" population'
    assert expose_hidden_wiki_passages([], wiki, CAPITAL, plan)[0]["excerpts"] == ["Population: 4111"]


def test_comparison_replans_only_the_operand_still_missing_after_local_focus():
    q = "What is the difference in population between Northport and Southport?"
    rows = [dict(row("A coastal town."), url=SOUTHPORT, wiki_title="Southport", full_text="Population: 41,732")]
    plan = plan_followup(q, rows, ready_wiki=[])
    assert plan.hidden_wiki_hits == [(SOUTHPORT, "Southport population")]
    assert plan.realtime_queries == ('"Northport" population', '"Southport" population')
    shown = expose_hidden_wiki_passages(rows, [], q, plan)
    assert shown[0]["excerpts"] == ["Population: 41,732"]
    assert plan_followup(q, shown, ready_wiki=[]).realtime_queries == ('"Northport" population',)


def test_matching_wiki_page_can_improve_a_partial_predicate_without_closing_the_gap():
    rows = [row("1987\nManager: Perry Field", "Reef Jays")]
    page = dict(row("A manager.", "Perry Field", 2), full_text="Perry Field played for professional clubs.")
    plan = plan_followup(ROLE, rows, ready_wiki=[page])
    assert plan.hidden_wiki_hits == [(page["url"], "Perry Field played professional teams")]
    shown = expose_hidden_wiki_passages(rows, [page], ROLE, plan)
    partial = plan_followup(ROLE, shown, ready_wiki=[page])
    assert partial.coverage == pytest.approx(2 / 3) and partial.realtime_query and not partial.hidden_wiki_hits


def test_long_article_focus_finds_birth_synonym_and_keeps_the_infobox_scope():
    q = "Who is older, Amy Lee or Joy Green?"
    rows = [row("Joy Green was born in 1990."), row("A former teacher.", i=1)]
    article = "Amy Lee was a successful teacher. " * 400 + "\n\nBorn: 1959\n\n" + "Books. " * 500
    wiki = [dict(rows[1], title="Amy Lee", full_text=article)]
    plan = plan_followup(q, rows, ready_wiki=wiki)
    shown = expose_hidden_wiki_passages(rows, wiki, q, plan)
    passage = shown[1]["excerpts"][0]
    assert "Born: 1959" in passage and len(passage) <= 1200
    assert plan_followup(q, shown).coverage == 1


def test_hidden_wiki_passages_respect_filters_and_visible_evidence():
    rows = [row("Capital: Southport", "Terranova")]
    page = dict(row("", "Southport"), url=SOUTHPORT, full_text="Population: 41,732")
    for kwargs in ({"excluded_fn": lambda url: url == SOUTHPORT},
                   {"mirror_fn": lambda url, title, query: title == "Southport"}):
        plan = plan_followup(CAPITAL, rows, ready_wiki=[page], **kwargs)
        assert plan.realtime_query and not plan.hidden_wiki_hits
        assert expose_hidden_wiki_passages(rows, [page], CAPITAL, plan) == rows
    for article in (dict(page, wiki_disambig=True), dict(page, full_text="Population: unknown"),
                    dict(page, full_text="A neighbor has a population of 300.")):
        assert not plan_followup(CAPITAL, rows, ready_wiki=[article]).hidden_wiki_hits
    covered = plan_followup(CAPITAL, rows + [row("Southport has a population of 41,732.", i=1)], ready_wiki=[page])
    assert covered.coverage == 1 and not covered.hidden_wiki_hits


def test_ordinal_uses_rank_column_and_population_and_area_thresholds_are_distinct():
    q = "What is the birthplace of the third president of Blue Coast?"
    table = "| Rank | President |\n| 1 | Amy June |\n| 3 | Bob Lake |"
    p = plan_followup(q, [row(table, "Presidents of Blue Coast")])
    assert p.realtime_queries == ('"Bob Lake" birthplace',)
    assert not plan_followup(q, [row(table, "Presidents of Red Coast")]).wiki_titles
    cities = ("| City | Area | Population (2010) | Population (2020) |\n"
              "| Bay City | 55 | 9,000,000 | 800,000 |\n| Iris Hill | 60 | 200 | 2,000,000 |\n"
              "| Elm Town | 15 | 500 | 3,000,000 |")
    raw = [row(cities, "Cities in Blue Coast")]
    top = "Who is the mayor of the second most populous city in Blue Coast in 2020?"
    assert plan_followup(top, raw).bridge_entity == "Iris Hill"
    assert not plan_followup(top.replace("2020", "2021"), raw).wiki_titles
    group = "Who are the mayors of the cities in Blue Coast with population at least 2 million in 2020?"
    p = plan_followup(group, raw)
    assert [a for a, _ in p.wiki_titles] == ["Iris Hill", "Elm Town"]
    assert not p.realtime_queries and not p.bridge_entity
    area = "Who are the mayors of the cities in Blue Coast with area over 55 square kilometers?"
    assert plan_followup(area, raw).wiki_titles == [("Iris Hill", "Iris Hill mayor")]


def test_rank_uses_measure_not_first_row_and_preserves_ties():
    table = "| Mountain | Elevation | Prominence |\n| Snow Peak | 1200 | 900 |\n| Rock Hill | 3200 | 100 |"
    q = "In which country is the highest mountain in the Mist Range?"
    assert plan_followup(q, [row(table, "Mist Range")]).bridge_entity == "Rock Hill"
    tied = plan_followup(q, [row(table.replace("1200", "3200"), "Mist Range")])
    assert [name for name, _ in tied.wiki_titles] == ["Snow Peak", "Rock Hill"]
    assert not tied.realtime_query


@pytest.mark.parametrize("name", ["Smartphone", "History", "Company", "Country", "United States", "The Company",
                                  "UNKNOWN", "Unknown", "Person", "Director", "City", "Wikipedia"])
def test_generic_titles_are_never_operands_or_bridges(name):
    q = f"What is the difference in elevation between {name} and Rain Mountain?"
    assert not extract_typed_wiki_targets(q)
    p = plan_followup(DIRECTOR, [row(f"Director: {name}", "Red Lantern")])
    assert not p.bridge_entity and not p.trusted_followup and not p.realtime_query and not p.wiki_titles


@pytest.mark.parametrize("q", [
    "What year was it when the Lake Accord was signed?",
    "What was the date when the film Red Lantern was released?",
    "What is the year of the director of the film Red Lantern?",
    "Who was the author of the novel The Silent Ship?",
    "Which was the first year in which Terry Hale won the Blue Cup?",
    "What is the current population of the central district of West Bay?",
    "White Lake Red Lake height length difference ranking and population comparison",
    "site:example.org movie archive cast Lake City and Red Lantern",
    "Who was the governor when " + "North " * 100 + "Bay was founded?",
])
def test_no_action_for_empty_predicates_keyword_searches_direct_facts_or_oversized_queries(q):
    rows = [row("The Lake Accord was signed in 1985. Red Lantern was released in 1991. Director: Ivy Lee.", "Red Lantern")]
    p = plan_followup(q, rows)
    assert not extract_typed_wiki_targets(q)
    assert not p.realtime_query and not p.realtime_queries and not p.wiki_titles and not p.trusted_followup


def test_rotated_passages_ambiguous_relations_and_unanchored_links_are_rejected():
    cases = [(DIRECTOR, row("Director: Mira West", "Red Lantern")),
             (ACCORD, row("The Lake Accord was signed in 2002.")),
             ("Which river flows through the city where Lake Labs is headquartered?", row("Headquarters: Blue Bay", "Lake Labs"))]
    for i, (q, _) in enumerate(cases):
        p = plan_followup(q, [r for j, (_, r) in enumerate(cases) if j != i])
        assert not p.bridge_entity and not p.wiki_titles and not p.realtime_queries and not p.trusted_followup
    for text in ["Other Film was directed by Jane Lee. Red Lantern won prizes.",
                 "See also: [[Jane Lee]]", "Director: Ivy Lee and Blue Hart", "Director: Ivy Lee\nDirector: Eve Blue",
                 "Ivy Lee and Blue Hart directed Red Lantern.", "Directors: Ivy Lee, Blue Hart",
                 "Red Lantern was not directed by Ivy Lee."]:
        assert not plan_followup(DIRECTOR, [row(text, "Red Lantern")]).realtime_query


def test_legacy_constructor_and_speculative_fallback_are_untrusted():
    p = FollowupPlan(True, [], "example", [], None, None, "example", 0.0, "legacy")
    assert p.realtime_query == "example" and p.realtime_queries == () and not p.trusted_followup
    q = "How old was Henry Lake when the bells rang in the Winter Garden?"
    fallback = plan_followup(q, filler(10))
    assert fallback.realtime_query and not fallback.trusted_followup


def test_nested_edges_advance_one_witness_at_a_time():
    q = "What is the population of the birthplace of the director of Red Lantern?"
    primary = [row("Director: Ivy Lee", "Red Lantern")]
    assert extract_typed_wiki_targets(q) == [("Red Lantern", "Red Lantern director")]
    assert plan_followup(q, primary).wiki_titles == [("Ivy Lee", "Ivy Lee birthplace")]
    page = dict(row("", "Ivy Lee", 1), full_text="Birth_place: Blue City")
    p = plan_followup(q, primary, ready_wiki=[page])
    assert p.wiki_titles == [("Blue City", "Blue City population")]
    assert p.realtime_queries == ('"Blue City" population',) and p.trusted_followup
    city = row("Population: 2500", "Blue City", 2)
    assert not plan_followup(q, primary + [city], ready_wiki=[page, city]).realtime_query


def test_date_does_not_jump_to_the_other_half_of_a_compound_sentence():
    assert not plan_followup(ACCORD, [row("The Lake Accord was signed but another treaty was signed in 1980.")]).bridge_entity
    p = plan_followup(ACCORD, [row("The Lake Accord was signed in 1980 and came into effect in 1981.")])
    assert p.bridge_entity == "1983"


def test_ready_pages_obey_the_same_exclusions_and_primary_limit():
    page = dict(row("", "Red Lantern", 17), full_text="Director: Ivy Lee")
    for result in (plan_followup(DIRECTOR, filler(15) + [dict(page, wiki_title="Red Lantern")]),
                   plan_followup(DIRECTOR, filler(3), ready_wiki=[page], excluded_fn=lambda u: u.endswith("17")),
                   plan_followup(DIRECTOR, filler(3), ready_wiki=[page], mirror_fn=lambda u, t, q: t == "Red Lantern"),
                   plan_followup(DIRECTOR, filler(3), ready_wiki=[dict(page, wiki_disambig=True)])):
        assert not result.bridge_entity and not result.realtime_queries


def test_trust_does_not_admit_a_different_predicate_or_a_generic_page():
    raw = filler(8)
    for anchor, target, text in [
        ("Ivy Lee", "birthplace", "Ivy Lee won in 1991. Someone else was born in South City."),
        ("1991", "governor of North Bay", "In 1991 the mayor of South Bay opened a school."),
        ("History", "birthplace", "History was born in Lake Town."),
        ("Ivy Lee", "year", "Ivy Lee won in 1991."),
    ]:
        extra = row(text + " Additional context." * 8, anchor, 20)
        assert merge_followup_evidence(raw, [extra], query=DIRECTOR, max_results=8, bridge_entity=anchor,
                                       target_predicate=target, trusted_followup=True) == raw


def test_post_wiki_two_queries_merge_against_their_own_anchors():
    raw = filler(8)
    p = plan_followup(HEIGHTS, raw, ready_wiki=[])
    extra = [row("Elevation: 1250 m", "East Peak", 8), row("Elevation: 2600 m", "Rain Mountain", 9)]
    merged = merge_followup_evidence(raw, extra, query=HEIGHTS, max_results=8, bridge_entity=p.bridge_entity,
                                     target_predicate=p.target_predicate, extra_needs=p.wiki_titles,
                                     trusted_followup=p.trusted_followup)
    assert merged[:6] == raw[:6] and all(r in merged[6:] for r in extra)
