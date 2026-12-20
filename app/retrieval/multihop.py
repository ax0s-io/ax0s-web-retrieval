"""Bounded, local evidence planning. No I/O, generated evidence or recursion.

A structural cue only opens inspection. A second search needs an executable
operand or a witnessed relation, *and* a gap in the local predicate coverage.
Indices always refer to the caller's unsliced primary list, not a filtered copy.

This module is the public facade and runs the main planning pass
(``plan_followup``). The rest lives in flat sibling modules, layered without
import cycles (each imports only modules above it):

- ``multihop_types``: plan and need records, query lexicon, entity extraction
- ``multihop_docs``: result rows as documents, first-hop binding, coverage
- ``multihop_plan``: the multi-hop gate and typed lookup steps
- ``multihop_resolve``: fact resolution for typed steps
- ``multihop_followup``: uncovered clauses and the residual Wikipedia bridge
- ``multihop_evidence``: hidden-passage exposure and follow-up merging

``routing``, ``service`` and ``plan_followup`` look up ``is_multihop_query`` on
this module, so patching ``multihop.is_multihop_query`` reaches them. Helpers
inside the sibling modules call their own module's functions.
"""

from __future__ import annotations

from .multihop_docs import _bind, _coverage, _documents, _Exclude, _Mirror
from .multihop_evidence import expose_hidden_wiki_passages, merge_followup_evidence
from .multihop_followup import _proper_title, _uncovered_clause, plan_residual_wiki_bridge
from .multihop_plan import (
    _legacy_independent,
    _safe_need,
    _steps,
    extract_comparison_wiki_targets,
    extract_parallel_wiki_targets,
    extract_typed_wiki_targets,
    has_typed_steps,
    is_multihop_query,
)
from .multihop_resolve import _resolve
from .multihop_types import FollowupPlan, _valid_title

__all__ = [
    "FollowupPlan",
    "expose_hidden_wiki_passages",
    "extract_comparison_wiki_targets",
    "extract_parallel_wiki_targets",
    "extract_typed_wiki_targets",
    "has_typed_steps",
    "is_multihop_query",
    "merge_followup_evidence",
    "plan_followup",
    "plan_residual_wiki_bridge",
]


def plan_followup(query: str, rows: list[dict], *, ready_wiki: list[dict] | None = None, max_results: int | None = None,
                  excluded_fn: _Exclude | None = None, mirror_fn: _Mirror | None = None) -> FollowupPlan:
    """Inspect first-pass evidence before truncation. Call again after the one Wiki batch.

    Callbacks are excluded_fn(url) and mirror_fn(canonical_url, title, query).
    For an independent operand the quoted anchor travels in target_predicate,
    not bridge_entity, so a question span never masquerades as a discovered fact.
    """
    if not is_multihop_query(query):
        return FollowupPlan()
    plan = FollowupPlan(eligible=True, reason="no clean evidence")
    limit = max(15, max_results or 0)  # Inspect the usual discovery pool, or a larger requested window.
    discovery_docs = list(_documents(query, rows, ready_wiki, excluded_fn, mirror_fn, full_wiki=True, limit=limit))
    if not discovery_docs:
        return plan
    # The tail can suggest a bridge or promotion, never close a gap by itself.
    window = len(rows) if max_results is None else max_results
    tail_start = 8 if max_results is None else window
    primary = list(_documents(query, rows, None, excluded_fn, mirror_fn, limit=limit))
    visible_docs = [d for d in primary if d.rank < window]
    q = " ".join(query.split())
    steps = _steps(q)
    needs = _resolve(steps, discovery_docs)
    typed = bool(needs)
    if not needs and (not steps or steps[0].seed.kind == "event"):
        # A conflicting or incomplete date must not be rebound by the loose
        # year-only matcher. The independent clause still needs its witness.
        needs = _bind(q, discovery_docs, allow_time=not steps)
    if not needs and not steps:
        needs = _legacy_independent(q)
    if not needs and (clause := _uncovered_clause(q, visible_docs) or _uncovered_clause(q, discovery_docs)):
        needs = [clause]
    needs = [n for n in needs if _safe_need(n)]
    if not needs:
        plan.reason = "no grounded relation or strict operand"
        return plan
    promotions: set[int] = set()
    best = None
    missing = []
    for need in needs:
        if need.source is not None and need.source >= tail_start:
            promotions.add(need.source)
        strict = typed or need.kind in {"clause", "coordinated"}
        scores = [(_coverage(need, doc, verify=strict), doc.rank) for doc in primary]
        coverage = max((score for score, rank in scores if rank < window), default=0.0)
        best_score, rank = max(scores, key=lambda hit: hit[0], default=(0.0, -1))
        if best_score >= .67 and rank >= tail_start:
            promotions.add(rank)
        if coverage < .67:
            # A local article is a candidate until its passage reaches the reader.
            best_score, key = coverage, ""
            for doc in discovery_docs:
                if not doc.wiki_key:
                    continue
                score = _coverage(need, doc, verify=strict)
                page = doc.title.lower().removesuffix(" - wikipedia") == need.anchor.lower()
                if score > best_score and (page or score >= .67):
                    best_score, key = score, doc.wiki_key
            if key:
                plan.hidden_wiki_hits.append((key, f"{need.anchor} {need.predicate}"))
        wiki_operand = need.kind == "pair" or (need.kind == "clause" and _proper_title(need.anchor))
        if (need.source is not None or wiki_operand) and need.kind != "date" and _valid_title(need.anchor) and coverage < .67:
            plan.wiki_titles.append((need.anchor, f"{need.anchor} {need.predicate}"))
        if coverage < .67 and len(need.search.split()) <= 16 and len(need.search) <= 160:
            missing.append(need.search)
        if best is None or coverage < best[0]:
            best = coverage, need
    assert best is not None
    plan.coverage, need = best
    plan.tail_promotions = sorted(promotions)[:2]
    if need.source is not None:
        plan.bridge_kind = need.kind
        if need.kind != "roster" and len(needs) == 1:
            plan.bridge_entity = need.anchor
        plan.target_predicate = need.predicate
    else:
        plan.target_predicate = need.search
    if need.kind == "roster":
        plan.reason = "threshold roster: batch only"
    elif plan.coverage >= .67:
        plan.reason = "predicate covered"
    elif need.search in missing:
        plan.reason = f"{need.kind}: local evidence gap"
        plan.realtime_query = need.search
        plan.realtime_queries = (need.search,)
        if (ready_wiki is not None and typed and len(steps) == len(needs) == len(set(missing)) == 2
                and needs[0].anchor.casefold() != needs[1].anchor.casefold()):
            plan.realtime_queries = (need.search, next(x for x in missing if x != need.search))
    if plan.wiki_titles or plan.realtime_query:
        plan.trusted_followup = typed or need.source is not None
    return plan
