"""Scoped excerpts, rank budgets and speculative-read scheduling, all offline."""

import random
import time

import pytest

from retrieval import content, excerpts
from retrieval.service import Service

Q = "List every approved item"
NOTES = (
    "* PX-1 approvals lapse on Friday.",
    r"\* PX-1 applies only to the pilot.",
    "Only the records stamped final may be used.",
    "Note: PX-1 is valid only\nfor domestic transfers.",
    "Note: not valid\n\n  outside the district.",
    "*PX-1 valid on weekdays only.",
    "From 2026-03-01, previous approvals cease.",
    "Effective 2028-08-31\nall interim approvals lapse.",
)


def registry(note, page=True):
    return (
        "## Registry\n\n"
        + ("Page 1 of 2\n\n" if page else "")
        + "| Item | Decision |\n|---|---|\n"
        + "\n".join(f"| PX-{i} | Approved |" for i in range(1, 121))
        + "\n\n"
        + note
    )


@pytest.mark.parametrize("note", NOTES)
@pytest.mark.parametrize("page", [True, False])
def test_tail_atomic_across_budgets(note, page):
    md = registry(note, page)
    for budget in [0, 3, 45, 100, 180, 420, 710, 1100, 1600]:
        s, hit, cov = content.focus_with_coverage(md, Q, budget)
        assert len(s) <= budget and 0 <= cov <= 1
        if budget >= 420:
            assert "| PX-" in s and hit
        if "| PX-" in s:
            assert note in s and "| Item | Decision |" in s
            if page:
                assert "Page 1 of 2" in s
            for row in s.splitlines():
                if row.startswith("|"):
                    assert row in md.splitlines()
        if note[:9] in s:
            assert note in s


@pytest.mark.parametrize(
    "query",
    [
        "Does the manual list all options?",
        "List price for the blue vehicle",
        "How many names are in the list of all volunteers?",
        "Which version introduced all options?",
        "What status does the API return?",
        "What is the capital of the Baltic states?",
        "When did the class method change?",
        "Which method accepts a list of strings?",
        "Which one of these classes has a new overload?",
        "What is the name of the first person on the list?",
    ],
)
def test_singular_unchanged(query):
    md = "[All options](https://example.com/path).\n\n" + registry(NOTES[0])
    assert not content.set_intent(query)
    for include in (True, False):
        actual = content.focus_with_coverage(md, query, 710, include_lead=include)
        rank = content._rank(md, query)
        expected = content._stock_focus(md, rank, 710, include) if rank else (md[:710], False, 0.0)
        assert actual == expected


@pytest.mark.parametrize(
    "object_",
    [
        "web address",
        "web addresses",
        "websites",
        "web sites",
        "domains",
        "hrefs",
        "URLs",
        "hyperlinks",
        "homepage",
        "https://",
        "permalinks",
    ],
)
def test_url_guard(object_):
    md = "[Label](https://example.org/wiki/A_(B))"
    q = f"List all {object_} listed on the page."
    assert not content.set_intent(q)
    assert content.focus(md, q, 100)[0] == md


def test_explicit_sets_and_fences():
    md = "[Label](https://example.org/wiki/A_(B))"
    for query in (
        "List all team members",
        "Show every candidate",
        "Which counties are eligible?",
        "List all versions marked supported",
    ):
        assert content.set_intent(query)
        assert content.focus(md + " " + query, query, 100)[0] == "Label " + query
        assert md in content._strip_targets("~~~\n" + md + "\n~~~")
        assert md in content._strip_targets("~~~\n" + md)


@pytest.mark.parametrize("note", NOTES[:4])
def test_qualified_first_page_has_rows_and_whole_note(note):
    s, matched = content.focus(registry(note), Q, 1100)
    assert matched and "| PX-1 | Approved |" in s and note in s
    assert len(s) <= 1100 and "coverage unknown" in s


def test_methods_escaped_note():
    md = (
        "## HTTP methods\n\n| Method | Cacheable |\n|---|---|\n"
        "| OPTIONS | Conditional* |\n| TRACE | No |\n"
        + "| PATCH | No |\n" * 120
        + "\n" + r"\* Requires explicit freshness and matching Content-Location."
    )
    s, _ = content.focus(md, "List all HTTP methods and their cacheable status", 900)
    assert "Conditional*" in s and "OPTIONS" in s and "TRACE" in s
    assert r"\* Requires explicit freshness and matching Content-Location." in s


def test_default_full_first_chunk_with_additive_snippet():
    first = "Only qualifying evidence: " + "a" * 74
    rows = [row(first)]
    excerpts.cap_service(rows, len(first))
    assert rows[0]["excerpts"] == [first]


def test_default_preserves_multiple_passages_in_top_two():
    passages = ["First observation." * 20, "Only for qualified applicants." * 15]
    rows = [row("Top."), {**row(""), "excerpts": passages.copy()}, row("Short.")]
    excerpts.cap_service(rows, 500)
    assert rows[1]["excerpts"] == passages
    assert rows[2]["excerpts"] == ["Short."]


def test_pdf_boundaries():
    raw = registry(NOTES[0], False).removeprefix("## Registry\n\n")
    md = (
        "[page 11]\n## Deposits\n\n"
        + raw
        + "\n\n[page 12]\n## Payouts\n\n"
        + raw
        + "\n\n[stopped after 12 of 29 pages]"
    )
    ex = content.focus(md, Q, 900)[0]
    assert (
        ex.index("[page 11]")
        < ex.index("[page 12]")
        < ex.index("[stopped after 12 of 29 pages]")
    )
    assert "PX-" in ex and ex.count(NOTES[0]) == 2


@pytest.mark.parametrize("note", NOTES[:4])
def test_qualified_list_tail(note):
    md = (
        "## Register\n\n"
        + "\n".join(f"{i}. PX-{i} approved" for i in range(90))
        + "\n\n"
        + note
    )
    s = content.focus(md, Q, 1100)[0]
    assert "2. PX-2 approved" in s and note in s


def test_unresolved_reference_and_oversize_note():
    md = registry("Not a definition.").replace("PX-1 |", "PX-1[^lost] |")
    s = content.focus(md, Q, 700)[0]
    assert "PX-1[^lost]" not in s and "PX-2 |" in s and "coverage unknown" in s
    assert "| PX-" not in content.focus(registry("Note: " + 1000 * "a"), Q, 310)[0]


def test_qualified_columns_and_cohort_boundaries():
    md = ""
    for i, region in enumerate(("Coast", "Valley")):
        md += f"## {region}\n\nPage 1 of 2\n\n| ID | Decision | File note |\n|---|---|---|\n"
        md += (
            "| A1 | Approved | Only for residents. |\n"
            + "| B2 | Pending | Refer to form. |\n" * 50
        )
        md += f"\nContinuation: /{i}/next\n\n"
    s = content.focus(md, Q, 800)[0]
    assert s.count("Only for residents.") == s.count("Page 1 of 2") == 2
    assert s.index("/0/next") < s.index("Valley") < s.index("/1/next")
    assert "coverage unknown" in s


def test_no_outer_pipes_or_escaped_pipe_loss():
    md = (
        "Item | Decision\n---|---\n"
        + r"PX-1\|West | Approved"
        + "\n"
        + "PX-2 | Pending\n" * 100
        + "\n"
        + NOTES[3]
    )
    s = content.focus(md, Q, 420)[0]
    assert r"PX-1\|West" in s and NOTES[3] in s and "Item | Decision" in s


def test_date_and_unit_stay_with_first():
    md = (
        "# South office\n\n## Edition 2021, effective 2021-01-01\n\n"
        "Minimum exposure in bps: 350. Only for renewals.\n\n"
        + "Background information for new applications. " * 18
        + "\n\n## Edition 2023, effective 2023-01-01\n\nMinimum exposure in percent: 3. Only for new issues.\n\n"
        + "Other text. " * 90
    )
    q = "What was the minimum exposure in force in 2021 and its effective date?"
    first = content._rank(md, q).primary
    s = content.focus(md, q, 1600)[0]
    assert first in s and "Minimum exposure in bps: 350. Only for renewals." in s
    assert "effective 2021-01-01" in s


def row(ex, snip="snippet"):
    return {"excerpts": [ex], "snippet": snip, "excerpt_matched": True, "_cov": 0.7}


@pytest.mark.parametrize("note", [
    NOTES[0], NOTES[1], NOTES[3], NOTES[4], NOTES[5], "Exception: visitors.",
    "Footnote 2: applies to permits.", "† Residents.", "‡ Residents.", "[^approval]",
    "\n[page 7]", "\n- Qualified members only.", "\n1. Approved.",
    "\nItem | Decision\n---|---\nPX1 | Valid",
])
def test_allocator_never_crops_qualified(note):
    content_ = "A qualifying sentence. " * 5 + note
    for cap in (10, 120, 170, 500):
        data = [row(content_)]
        excerpts.cap_service(data, 500, total_budget=cap)
        assert len(excerpts.body(data[0])) <= cap
        assert data[0].get("excerpts") in (None, [content_])


@pytest.mark.parametrize("prose", [NOTES[2], NOTES[6], NOTES[7], "It is not recommended."])
def test_unlabelled_prose_does_not_bypass_rank_limits(prose):
    ex = "A qualifying sentence. " * 60 + prose
    rows = [row("First."), row("Second."), row(ex)]
    excerpts.cap_service(rows, 1600)
    piece = rows[2]["excerpts"][0]
    assert ex.startswith(piece) and piece.endswith(".") and len(piece) <= 1248


def test_rank6_exact_and_neural_order():
    r = [row("Short.") for _ in range(6)]
    witness = "Only residents qualify.\n| Priority | Score |\n|---|---|\n| J | 305 |"
    r[-1] = row(witness)
    excerpts.cap_service(r, 1600)
    assert r[-1]["excerpts"] == [witness]
    r = [row(witness), row("second")]
    excerpts.cap_service(r, 1, is_neural=True)
    assert [i["rank"] for i in r] == [1, 2] and all("_cov" not in i for i in r)
    assert r[0]["excerpts"] == [witness]


def test_sum_budget_prose_and_metadata():
    rng = random.Random(13)
    for _ in range(150):
        rows = [
            row(
                "History and regulation. " * rng.randint(1, 52),
                "s" * rng.randint(0, 80),
            )
            for _ in range(8)
        ]
        cap = rng.randint(700, 2300)
        excerpts.cap_service(rows, 600, total_budget=cap)
        assert sum(len(excerpts.body(h)) for h in rows) <= cap
        assert all(
            not h.get("excerpts") or h["excerpts"][0].rstrip().endswith(".")
            for h in rows
        )
    with pytest.raises(ValueError):
        excerpts.cap_service([row("a")], 200, total_budget=3)


def test_rank_limits_keep_real_focused_passages_before_spending_leftovers():
    md = "\n\n".join(
        f"## Report {i}\n\n" + "Revenue does not reflect sales. Only net revenue is shown. " * 10
        for i in range(8)
    )
    ex, matched, _ = content.focus_with_coverage(md, "What was the revenue?", 2200)
    assert matched and ex.startswith("##") and content.SEP in ex and len(ex) > 1250

    def allocate(n):
        rows = [row(ex) for _ in range(n)]
        excerpts.cap_service(rows, 2200)
        return [r.get("excerpts", [""])[0] for r in rows]

    packed = allocate(7)
    assert packed[:2] == [ex, ex]
    assert packed[:5] == allocate(5)
    assert all(packed[2:6])
    for piece, cap in zip(packed[2:], [1250, 900, 990, 990, 990], strict=True):
        assert len(piece) <= cap and ex.startswith(piece)
        assert not piece or piece.endswith(".")


def test_rank_limits_trim_unicode_cjk_lowercase_and_unbroken_prose():
    # Cyrillic sentences
    ru_md = "\n\n".join(
        f"## Отчет {i}\n\n" + "Выручка компании выросла на десять процентов. Данные проверены аналитиками. " * 14
        for i in range(6)
    )
    ru_ex, ru_matched, _ = content.focus_with_coverage(ru_md, "Выручка компании аналитиками", 2200)
    assert ru_matched and len(ru_ex) > 900
    ru_rows = [row(ru_ex) for _ in range(7)]
    excerpts.cap_service(ru_rows, 2200)
    ru_lens = [len(r.get("excerpts", [""])[0]) for r in ru_rows]
    assert all(n > 0 for n in ru_lens[:5])
    assert ru_lens[2] <= 1250 and ru_lens[3] <= 900 and ru_lens[4] <= 990

    # CJK sentences without spaces
    zh_ex = "## 财务报告\n\n" + "公司年度收入增长了百分之十。审计机构确认了最终数据。" * 45
    zh_rows = [row(zh_ex) for _ in range(6)]
    excerpts.cap_service(zh_rows, 1600)
    for idx, cap in ((2, 1248), (3, 900), (4, 720)):
        piece = zh_rows[idx]["excerpts"][0]
        assert 0 < len(piece) <= cap and piece.endswith("。")

    # Lowercase-start English sentences
    lc_ex = "## H\n\n" + "the value rose. it fell again. " * 40
    lc_trimmed = excerpts._trim_prose(lc_ex, 900)
    assert 0 < len(lc_trimmed) <= 900 and lc_trimmed.endswith(".")

    # Unbroken non-punctuated prose falls back to whitespace / cap instead of ""
    unbroken = "## H\n\n" + "слово " * 200
    ub_trimmed = excerpts._trim_prose(unbroken, 900)
    assert 0 < len(ub_trimmed) <= 900 and unbroken.startswith(ub_trimmed)

    # Ordinary inline phrases are not protected qualifiers (R2-2)
    for phrase in ("Multiply 5 * 3 to scale.", "Please note: results vary.", "See footnote 3 for detail."):
        assert not excerpts._protected(phrase)


def test_lower_rank_preserves_passages_and_cuts_first_paragraph_at_sentence():
    passages = ["First observation.", "Second observation."]
    sentence = "As of Friday, the policy is effective except on holidays. "
    long = "## Coverage\n\n" + sentence * 30
    rows = [row("Top."), row("Second."), {**row(""), "excerpts": passages.copy()}, row(long)]
    excerpts.cap_service(rows, 1600)
    assert rows[2]["excerpts"] == passages
    piece = rows[3]["excerpts"][0]
    assert long.startswith(piece) and piece.endswith("holidays.") and len(piece) <= 900


@pytest.mark.parametrize("budget", [500, 600, 700])
def test_large_primary_and_single_bullet_fall_back_to_passage(budget):
    q = "Which countries are members of NATO?"
    md = ("The countries of NATO are members of the alliance. " * 13)[:647]
    md += "\n\n- A single bullet about the history of this organization and where its offices are located."
    rank = content._rank(md, q)
    assert len(rank.primary) == 647 and content.set_intent(q)
    result = content.focus_with_coverage(md, q, budget)
    assert result[1] and "NATO" in result[0] and len(result[0]) <= budget
    assert result == content._stock_focus(md, rank, budget, False)


def test_oversize_qualification_warns_and_returns_pageable_window():
    q = "List all members"
    md = "## Members\n\n| Name | Status |\n|---|---|\n"
    md += "".join(f"| Member {i} | Active |\n" for i in range(200)) + "\nNote: " + "a" * 2400
    assert content.focus(md, q, 2200) == ("", False)
    view = dict(objective=q, max_chars=2200, offset=0, format="auto", section=None)
    page = Service._shape(None, {"content": md}, view, time.monotonic())
    assert not page["focused"] and "qualifying notes" in page["warning"]
    assert page["content"] == md[:2200] and page["truncated"] and page["next_offset"] == 2200
    view["offset"] = page["next_offset"]
    following = Service._shape(None, {"content": md}, view, time.monotonic())
    assert following["content"] == md[2200:4400] and following["next_offset"] == 4400


def release_history():
    return "Foo is a cloud service. " + "Background and history. " * 22 + "\n\n" + "\n\n".join(
        f"## Version {i} release ({2018+i})\n\nFoo supports {i}0 users.\n\n" + "The release applies here. " * 10
        for i in range(1, 9)
    )


@pytest.mark.parametrize("q", [
    "How many users did Foo support as of 2020?",
    "How many users did Foo support in the revised 2020 report?",
])
def test_ordinary_dates_use_stock_passages(q):
    md = release_history()
    for lead in (True, False):
        actual = content.focus_with_coverage(md, q, 1600, include_lead=lead)
        assert actual == content._stock_focus(md, content._rank(md, q), 1600, lead)


def test_release_cards_preserve_lead_and_do_not_repeat_partial_section():
    md = release_history()
    q = "How many users did Foo support on the effective date in 2020?"
    piece, matched, _ = content.focus_with_coverage(md, q, 1600, include_lead=True)
    assert matched and len(piece) <= 1600 and piece.startswith("Foo is a cloud service.")
    assert piece.count("## Version 2 release (2020)") == piece.count("Foo supports 20 users.") == 1
    assert content._rank(md, q).primary in piece
    partial = "## Version 2 release (2020)\n\nFoo supports 20 users."
    completed = content._vintage(md, q, 1600, partial)
    assert completed.startswith(partial + "\n\nThe release applies here.")
    assert completed.count(partial) == 1


def test_multiple_batches_reclaim_unused_and_dedup(caplog):
    def start(i):
        return excerpts.Start(str(i), str(i), str(i))

    p = excerpts.BranchReserve(3, 6)
    assert len(p.offer(0, [start(i) for i in range(8)])) == 2
    assert not p.offer(0, [start(9)])
    assert not p.finish(0)
    assert len(p.offer(1, [start(0), start(0), start(15)])) == 1
    rest = p.finish(1) + p.finish(2)
    assert len(rest) == 3 and len(p.started) == 6
    assert not p.offer(2, [start(4)]) and not p.finish(2)
    assert not p.offer(3, [start(4)])
    assert caplog.text.count("closed or unknown branch") == 3


def test_host_ceiling():
    p = excerpts.BranchReserve(2)
    first = p.offer(1, [excerpts.Start(str(i), str(i), "host") for i in range(10)])
    assert len(first) == 1
    assert len(p.finish(1) + p.finish(0)) == 1
