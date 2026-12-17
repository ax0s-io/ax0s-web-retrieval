"""Evidence merging: expose hidden Wikipedia passages and fold follow-up rows into results.

A row is upgraded in place or exchanged for a redundant tail witness. A row is
never synthesized.
"""

from __future__ import annotations

import re

from . import content
from .multihop_docs import _canonical, _coverage, _Doc, _documents, _norm, _roster
from .multihop_plan import _independent, _safe_need
from .multihop_types import _THRESHOLD, FollowupPlan, _names, _Need, _stems, _valid_title


def _wiki_passage(source: dict, objective: str, need: _Need | None, budget: int) -> str:
    text = source["full_text"]
    passage, _ = content.focus(text, objective, budget)
    if not need or len(text) <= budget:
        return passage
    title = source.get("wiki_title") or source.get("title") or ""

    def score(s: str) -> float:
        return _coverage(need, _Doc(-1, title, s, s.lower()), verify=True)

    # Literal focus can miss a synonym, e.g. "Born" for "date of birth".
    current = score(passage)
    if current < .67:
        terms = " ".join(sorted(_stems(need.predicate)))
        retry, _ = content.focus(text, terms, budget)
        if score(retry) > current:
            return retry
    return passage


def expose_hidden_wiki_passages(rows: list[dict], ready_wiki: list[dict], query: str, plan: FollowupPlan,
                                *, excerpt_chars: int = 1600) -> list[dict]:
    """Return upgraded rows in order, then append candidates for any new URLs.

    Use the same filtered articles as the plan. Replan on the rows actually
    retained before deciding whether a realtime lookup is still needed.
    """
    result = rows.copy()
    if not plan.hidden_wiki_hits or excerpt_chars <= 0:
        return result
    positions = {_canonical(r) or r.get("wiki_title") or r.get("title"): i for i, r in enumerate(rows)}
    needs = {focus: _Need(name, focus.removeprefix(name + " "), "pair") for name, focus in plan.wiki_titles}
    sources = {}
    for row in [r for r in rows[:15] if r.get("wiki_title")] + ready_wiki:
        if row.get("full_text") and not row.get("wiki_disambig"):
            key = _canonical(row) or row.get("wiki_title") or row.get("title")
            sources[key] = row
    for key, objective in plan.hidden_wiki_hits:
        source = sources.get(key)
        if not source:
            continue
        passage = _wiki_passage(source, objective, needs.get(objective), min(excerpt_chars, 1200))
        if not passage.strip():
            continue
        idx = positions.get(key, len(result))
        old = result[idx] if idx < len(result) else {k: v for k, v in source.items() if k != "full_text"}
        excerpts = old.get("excerpts") or []
        if passage in excerpts:
            continue
        upgraded = {**old, "excerpts": [*excerpts, passage], "excerpt_matched": True}
        title = source.get("wiki_title") or source.get("title")
        if title and not old.get("wiki_title") and title != old.get("title"):
            upgraded["wiki_title"] = title
        if not next(_documents(query, [upgraded]), None):
            continue
        if idx == len(result):
            positions[key] = idx
            result.append(upgraded)
        else:
            result[idx] = upgraded
    return result


def _slots(row: dict, query: str, anchors: list[str]) -> set[str]:
    title = (row.get("title") or "").lower()
    body = " ".join([row.get("snippet") or "", *(row.get("excerpts") or [])]).lower()
    text = title + " " + body
    slots = _stems(query) & _stems(text)
    for a in anchors:
        if a.lower() in text:
            slots.add(a.lower())
            # Another mention alone cannot replace a dated or measured operand.
            # A number in an unrelated title (e.g. "Doc 7") isn't a measurement.
            evidence = text if a.lower() in title else body
            slots.update(f"{a}:{n}" for n in re.findall(r"\b\d[\d,.]*\b", evidence))
    return slots


def _followup_matches(need: _Need, doc: _Doc, *, trusted: bool = False) -> bool:
    # Trust can relax a partial predicate match on a long article, never
    # the local anchor, requested measure/date, or an explicit negation.
    coverage = _coverage(need, doc, verify=True)
    return coverage >= .67 or (
        trusted and not need.anchor.isdigit() and len(doc.body) >= 100 and coverage >= .25
    )


def merge_followup_evidence(primary_rows: list[dict], followup_rows: list[dict], *, max_results: int,
                            query: str, target_predicate: str, bridge_entity: str | None,
                            max_injected: int = 2, trusted_followup: bool = False,
                            extra_needs: list[tuple[str, str]] | None = None) -> list[dict]:
    """Upgrade a URL or exchange a redundant tail witness. Never synthesize a row.

    Pass plan.wiki_titles as extra_needs for a batch. Only new URLs consume slots.
    """
    result = primary_rows[:max(0, max_results)]
    budget = min(2, max_injected)
    if len(query) > 500 or budget <= 0 or not (target_predicate or extra_needs) or not followup_rows or max_results <= 0:
        return result
    if extra_needs:
        needs = [_Need(title, focus.removeprefix(title + " "), "pair")
                 for title, focus in extra_needs[:4] if _valid_title(title) and focus]
    elif bridge_entity:
        needs = [_Need(bridge_entity, target_predicate, "bridge")]
    elif m := re.fullmatch(r'"([^"]+)" (.+)', target_predicate):
        operands = _independent(query)
        needs = (operands if any(n.kind == "pair" and n.search == target_predicate for n in operands)
                 else [_Need(m[1], m[2], "operand")])
    elif m := _THRESHOLD.search(query):
        needs = _roster(m, list(_documents(query, primary_rows)))
    else:
        needs = [_Need(a, target_predicate, "pair") for a in _names(query)]
    needs = [n for n in needs if _safe_need(n)]
    if not needs:
        return result
    keep = max(max_results - budget, min(8, max(6, max_results - 2))) if trusted_followup else max(max_results - budget, 8)
    anchors = _names(query) + [n.anchor for n in needs]
    seen = {_canonical(r): i for i, r in enumerate(result)}
    original = list(_documents(query, result))
    missing = [n for n in needs if not any(_coverage(n, d, verify=True) >= .67 for d in original)]
    protected: set[int] = set()
    # Process in-place upgrades first so a new article can't evict their old URLs.
    candidates = [(_canonical(followup_rows[d.rank]), d) for d in _documents(query, followup_rows)]
    candidates.sort(key=lambda hit: hit[0] not in seen)
    for canon, doc in candidates:
        if not missing or budget <= 0:
            break
        row = followup_rows[doc.rank]
        if not canon:
            continue
        page = doc.title.lower().removesuffix(" - wikipedia")
        ordered = sorted(missing, key=lambda n: n.anchor.lower() != page)
        need = next((n for n in ordered if _followup_matches(n, doc, trusted=trusted_followup)), None)
        if not need or _norm(need.search) in {_norm(doc.title), _norm(doc.body)} or need.search.lower() in doc.low:
            continue
        if canon in seen:
            idx = seen[canon]
            old = result[idx]
            # Keep the first-hop excerpt even when a second focus on the same page wins.
            excerpts = list(dict.fromkeys((old.get("excerpts") or []) + (row.get("excerpts") or [doc.body])))
            result[idx] = {**old, "excerpts": excerpts, "excerpt_matched": True}
        elif len(result) < max_results:
            idx = len(result)
            result.append(row)
        else:
            slots = [_slots(r, query, anchors) for r in result]
            options = []
            for i in range(keep, len(result)):
                if i in protected:
                    continue
                rest = set().union(*slots[:i], *slots[i + 1:])
                if slots[i] <= rest or (not result[i].get("excerpts") and not (result[i].get("snippet") or "").strip()):
                    options.append((len(slots[i]), -i))
            if not options:
                continue
            idx = -min(options)[-1]
            seen.pop(_canonical(result[idx]), None)
            result[idx] = row
        if canon not in seen:
            budget -= 1
        seen[canon] = idx
        protected.add(idx)
        missing.remove(need)
    return result
