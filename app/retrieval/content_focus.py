"""Passage ranking, coverage scoring and objective-focused excerpts."""

import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from .content_chunks import (
    NUMBERED_ITEM, NUMERIC_ID, PROPER_OR_NUM, _focus_window, _is_table, _salient_coverage,
    _series_context, _series_header_end, _stem, chunks, tokens,
)
from .content_tables import (
    SEP, URL_REQUEST, VINTAGE, YEAR, _definition, _pack, _scoped, _strip_targets, _structure, _vintage,
    set_intent,
)

@dataclass(slots=True)
class _FocusRank:
    parts: list[str]
    chunk_heading: list[str]
    docs: list[Counter]
    scores: list[tuple[float, int]]
    ranked: list[int]
    q: set[str]
    q_salient: set[str]
    salient_eval: set[str]
    q_phrases: list[re.Pattern]
    score_unit: Callable[[str], float]

    def lead_prefix(self, budget: int, include_lead: bool) -> str:
        if include_lead and 0 not in self.ranked[:2] and budget >= 1400 and len(self.parts) > 1:
            lead = self.parts[0][:260].strip()
            if lead:
                return lead + SEP
        return ""

    @property
    def primary(self) -> str:
        first = self.ranked[0]
        piece = self.parts[first]
        heading = self.chunk_heading[first]
        return heading + "\n" + piece if heading and not piece.startswith("#") else piece


def focus_with_coverage(
    text: str,
    objective: str,
    budget: int,
    *,
    include_lead: bool = False,
) -> tuple[str, bool, float]:
    """Rank once, then pack ordinary passages, explicit sets or dated sections."""
    if budget < 0:
        raise ValueError("negative budget")
    raw = text
    enum = set_intent(objective)
    if enum:
        # Compact only the excerpt view, never the export or cached document.
        text = _structure(_strip_targets(text))
    rank = _rank(text, objective)
    if not rank:
        if enum and "|" in text:
            return "", False, 0.0
        if raw != text:
            rank = _rank(raw, objective)
        if not rank:
            return (raw[:budget] if raw.strip() else ""), False, 0.0
        return _stock_focus(raw, rank, budget, include_lead)

    if enum:
        out = _set_excerpt(text, objective, budget, include_lead, rank)
        return out, bool(out), _salient_coverage(out, rank.salient_eval)
    if (
        len(text) > budget
        and VINTAGE.search(objective)
        and YEAR.search(objective)
        and not URL_REQUEST.search(objective)
        and re.search(r"(?m)^##+\s", text)
    ):
        out = _vintage(text, objective, budget, rank.lead_prefix(budget, include_lead) + rank.primary)
        if out is not None:
            return out, True, _salient_coverage(out, rank.salient_eval)
    return _stock_focus(text, rank, budget, include_lead)


def _set_excerpt(text: str, objective: str, budget: int, include_lead: bool, rank: _FocusRank) -> str:
    if len(text) <= budget:
        return text
    if "|" in text:
        scoped = _scoped(text, objective, budget, rank.score_unit)
        if scoped is not None:
            return scoped
    primary = rank.primary
    lead = ""
    if budget >= 600:
        definition = _definition(text, min(420, budget - len(primary) - len(SEP)), include_lead, objective)
        if definition and definition not in primary:
            lead = definition + SEP
    out = _pack(text, primary if len(primary) <= budget else "", lead, objective, budget, rank.score_unit)
    if out is not None:
        return out
    rest = _stock_focus(text, rank, budget - len(lead), include_lead=False)[0]
    return rest if lead.removesuffix(SEP) in rest else lead + rest


def _rank(text: str, objective: str) -> _FocusRank | None:
    """Shared BM25 preselection and scoring for passages and individual records."""
    parts = chunks(text)
    if not parts:
        return None
    q_list = tokens(objective)
    q = set(q_list)
    if not q:
        return None
    q_stems = {_stem(w) for w in q if len(w) >= 6}
    q_bigrams = {f"{q_list[i]} {q_list[i + 1]}" for i in range(len(q_list) - 1)}
    # A date or identifier must match intact, not just its components in different rows.
    literals = [p.lower().strip() for p in re.findall(r'"([^"]{3,80})"', objective) if p.strip()]
    literals.extend(NUMERIC_ID.findall(objective))
    q_phrases = [re.compile(rf"(?<!\w){re.escape(p)}(?!\w)") for p in dict.fromkeys(literals)]
    q_salient = {m.group(0).lower() for m in PROPER_OR_NUM.finditer(objective)} & q
    salient_eval = q_salient | {w for w in q if len(w) >= 6}
    if not salient_eval:
        salient_eval = q

    # Track the nearest preceding Markdown heading for each chunk (for non-contiguous context).
    chunk_heading: list[str] = []
    cur_h = ""
    for p in parts:
        chunk_heading.append(cur_h)
        for ln in p.splitlines():
            ls = ln.strip()
            if ls.startswith("#") and len(ls) <= 120:
                cur_h = ls

    docs = [Counter(tokens(p)) for p in parts]
    doc_stems = [Counter(_stem(w) for w in d for _ in range(d[w])) for d in docs] if q_stems else []
    n = len(docs)
    avg = sum(sum(d.values()) for d in docs) / n or 1
    df = Counter(t for d in docs for t in q if t in d)
    df_s = Counter(s for ds in doc_stems for s in q_stems if s in ds) if q_stems else Counter()
    k1, b = 1.4, 0.75

    def score(passage: str, d: Counter, ds: Counter | None) -> float:
        length = sum(d.values()) or 1
        norm = k1 * (1 - b + b * length / avg)
        s = 0.0
        for t in q:
            tf = d.get(t, 0)
            if tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                weight = 1.6 if t in q_salient else 1.0
                s += weight * idf * tf * (k1 + 1) / (tf + norm)
        if ds:
            for st in q_stems:
                if st not in d:  # partial credit only when exact token wasn't already counted
                    tf = ds.get(st, 0)
                    if tf:
                        idf = math.log(1 + (n - df_s[st] + 0.5) / (df_s[st] + 0.5))
                        s += 0.45 * idf * tf * (k1 + 1) / (tf + norm)
        if s > 0 and (q_bigrams or q_phrases):
            low = passage.lower()
            if q_bigrams:
                s += 1.2 * sum(1 for bg in q_bigrams if bg in low)
            if q_phrases:
                exact = [ph for ph in q_phrases if ph.search(low)]
                s += 4.5 * len(exact)
                # A name and ID on different rows are not the same record.
                if len(exact) > 1 and any(all(ph.search(row) for ph in exact) for row in low.splitlines()):
                    s += 4.5
        return s

    def score_unit(unit: str) -> float:
        words = tokens(unit)
        return score(unit, Counter(words), Counter(map(_stem, words)) if q_stems else None)

    scores = [(score(p, docs[i], doc_stems[i] if q_stems else None), i) for i, p in enumerate(parts)]
    ranked = [i for s, i in sorted(scores, reverse=True) if s > 0]
    if not ranked:
        return None
    return _FocusRank(parts, chunk_heading, docs, scores, ranked, q, q_salient, salient_eval, q_phrases, score_unit)


def _stock_focus(text: str, rank: _FocusRank, budget: int, include_lead: bool) -> tuple[str, bool, float]:
    """Original series, lead and coverage-aware passage packing for ordinary queries."""
    parts, chunk_heading, docs = rank.parts, rank.chunk_heading, rank.docs
    scores, ranked, score_unit = rank.scores, rank.ranked, rank.score_unit
    q, q_salient, salient_eval, q_phrases = rank.q, rank.q_salient, rank.salient_eval, rank.q_phrases
    series = _series_header_end(text.split("\n", 4))
    if series is not None and not re.search(r"\n\s*\n", text):
        # A single export needs one continuous run of observations, not scattered excerpts.
        out = _series_context(parts, ranked[0], series, budget)
        if len(out) > budget:
            out = _focus_window(out, budget, score_unit, q, q_phrases)
        return out, True, _salient_coverage(out, salient_eval)
    sep = SEP
    keep: list[int] = []
    keep_set: set[int] = set()
    used = 0

    def try_add(idx: int) -> bool:
        nonlocal used
        if idx in keep_set or idx < 0 or idx >= len(parts):
            return False
        piece = parts[idx]
        # Reserve any heading before packing, even if a later neighboring hit
        # makes it redundant. A final slice could otherwise lop off the best row.
        h = chunk_heading[idx]
        prefix = f"{h}\n" if h and not piece.lstrip().startswith("#") else ""
        need = len(prefix) + len(piece) + (len(sep) if keep else 0)
        if used + need > budget:
            if keep:
                return False
            parts[idx] = _focus_window(prefix + piece, budget - used, score_unit, q, q_phrases)
            chunk_heading[idx] = ""
            need = len(parts[idx])
        keep.append(idx)
        keep_set.add(idx)
        used += need
        return True

    # Reserve compact lead context (first 260 chars of chunk 0) for encyclopedic articles when
    # requested and chunk 0 isn't already the top hit, keeping entity definitions linked to facts.
    lead_prefix = rank.lead_prefix(budget, include_lead)
    used += len(lead_prefix)

    # Submodular coverage-aware selection over top BM25 candidates: after taking the top hit,
    # reward candidate chunks that cover NEW query/salient terms not yet present in selected chunks
    # so redundant paragraphs never crowd out the passage that holds the asked-for attribute.
    score_map = {i: s for s, i in scores}
    pool = list(ranked[:30])
    covered: set[str] = set()
    if pool:
        first = pool.pop(0)
        if try_add(first):
            covered.update(q & set(docs[first]))
    while pool and used < budget - 80:
        uncov_sal = q_salient - covered
        uncov_q = q - covered
        if uncov_q:
            best_pos = max(
                range(len(pool)),
                key=lambda k: score_map[pool[k]] * (
                    1.0
                    + 0.9 * len(uncov_sal & set(docs[pool[k]]))
                    + 0.4 * len(uncov_q & set(docs[pool[k]]))
                ),
            )
        else:
            best_pos = 0
        cand = pool.pop(best_pos)
        if try_add(cand):
            covered.update(q & set(docs[cand]))
    for i in ranked[30:]:
        try_add(i)
    # If budget still has room after top matches, pull immediate neighbors of the best hit
    # (often the heading/lead sentence right before or the answer sentence right after).
    if ranked and used < int(budget * 0.92):
        best = ranked[0]
        # Preserve contiguous Markdown tables and bulleted/numbered lists so multi-item answers
        # (e.g. cabinet lists, spec tables, species lists) are not cut in half.
        best_txt = parts[best].lstrip()
        is_structured = best_txt.startswith(("- ", "* ")) or NUMBERED_ITEM.match(best_txt) or _is_table(best_txt)
        if is_structured:
            try_add(best + 1)
            try_add(best + 2)
            try_add(best - 1)
        else:
            try_add(best + 1)
            try_add(best - 1)

    ordered = sorted(keep)
    # If chunk 0 ended up selected anyway, drop redundant lead_prefix.
    if 0 in keep_set:
        lead_prefix = ""
    rendered: list[str] = []
    prev_idx = -2
    last_heading_emitted = ""
    for idx in ordered:
        piece = parts[idx]
        h = chunk_heading[idx]
        if (
            idx != prev_idx + 1
            and h
            and h != last_heading_emitted
            and not piece.lstrip().startswith("#")
        ):
            piece = f"{h}\n{piece}"
            last_heading_emitted = h
        rendered.append(piece)
        prev_idx = idx
    out = lead_prefix + sep.join(rendered)

    return out, True, _salient_coverage(out, salient_eval)


def focus(text: str, objective: str, budget: int) -> tuple[str, bool]:
    """BM25 + phrase/entity ranker over chunks; returns the best passages in document order within
    `budget` chars, pulling adjacent context chunks when budget allows. Second value says whether
    anything matched."""
    out, matched, _cov = focus_with_coverage(text, objective, budget)
    return out, matched
