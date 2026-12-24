"""Passage ranking, coverage scoring and objective-focused excerpts."""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from .content_chunks import (
    NUMBERED_ITEM, NUMERIC_ID, PROPER_OR_NUM, _focus_window, _is_table, _salient_coverage,
    _series_context, _series_header_end, _stem, _table_header_end, chunks, tokens,
)
from .content_formats import plain
from .content_tables import (
    SEP, URL_REQUEST, VINTAGE, YEAR, _definition, _narrow_rows, _pack, _scoped, _strip_targets, _structure, _vintage,
    set_intent,
)

@dataclass(slots=True)
class _FocusRank:
    parts: list[str]
    chunk_heading: list[str]
    docs: list[dict[str, int]]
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


def compact(text: str, objective: str) -> str:
    """Spend an excerpt's budget on text: keep only links the objective may want followed."""
    if URL_REQUEST.search(objective):
        return text
    return _narrow_rows(_strip_targets(text, frozenset(tokens(objective))))


TABLE_WORDS = frozenset("table tables row rows column columns all every each list full complete entire whole values data show section".split())
TABLE_NUMBER = re.compile(r"\btable\s+([a-z]?\d+(?:\.\d+)*)\b", re.I)
MIN_TABLE_BUDGET = 1500


def _named_table(text: str, objective: str) -> tuple[str, list[str], int] | None:
    """(label, lines, header length) of the table that the objective names by its number, or by the
    heading or caption around it. Passages alone tend to show that label without the rows."""
    numbers = {n.lower() for n in TABLE_NUMBER.findall(objective)}
    want = {_stem(w) for w in tokens(objective)} - {_stem(w) for w in TABLE_WORDS}
    want -= numbers  # "Table 10" is not the heading "CIFAR-10"
    if not want and not numbers:
        return None
    heading, best, top = "", None, 0.0
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text)]
    captions = [i for i, b in enumerate(blocks) if TABLE_NUMBER.match(plain(b[:80]).lstrip("*_ "))]
    # A caption between two tables belongs to the next one, unless this page puts them below.
    below = sum(i > 0 and "\n|" in "\n" + blocks[i - 1] for i in captions) > sum("\n|" in "\n" + b for i in captions for b in blocks[i + 1:i + 2])
    for i, block in enumerate(blocks):
        first, *rest = block.split("\n")
        if first.startswith("#"):
            heading = first
            block, first = "\n".join(rest).strip(), rest[0] if rest else ""
        lines = block.split("\n")
        start = next((k for k, line in enumerate(lines) if line.startswith("|")), None)
        if start is None or start > 1 or len(lines) - start < 3:
            continue
        beside = blocks[i + 1] if below and i + 1 < len(blocks) else blocks[i - 1] if i and not below else ""
        near = [heading, *lines[:start], *([beside] if beside and len(beside) <= 600 and not beside.startswith(("#", "|")) else [])]
        numbered = [n for n in near if (m := TABLE_NUMBER.match(plain(n).lstrip("*_ "))) and m[1].lower() in numbers]
        score = 2.0 if numbered else 0.0
        for label in near if want and not numbered else ():
            have = {_stem(w) for w in tokens(plain(label))} - {_stem(w) for w in TABLE_WORDS}
            both = len(have & want)
            score = max(score, min(both / len(want), 2 * both / len(have)) if have else 0.0)
        if score > max(top, 0.59):
            label = "\n".join(dict.fromkeys(x for x in (heading, *numbered, *lines[:start]) if x))
            best, top = (label, lines[start:], _table_header_end(lines[start:])), score
    return best


def focus_with_coverage(
    text: str,
    objective: str,
    budget: int,
    *,
    include_lead: bool = False,
    fill: bool = False,
) -> tuple[str, bool, float]:
    """The passages of `text` that answer `objective`. `fill` is for page reads, which have room for a whole
    table when the objective names one, and for the text around a few matches."""
    found = _passages(text, objective, budget, include_lead=include_lead, fill=fill)
    if not fill or not found[0] or budget < MIN_TABLE_BUDGET or len(text) <= budget or not (table := _named_table(text, objective)):
        return found
    label, lines, header = table
    lines = compact("\n".join(lines), objective).split("\n")
    if all(line in found[0] for line in lines[header:]):
        return found
    room = int(0.7 * budget) - len(label) - 60 - sum(len(line) + 1 for line in lines[:header])
    order, rank = range(header, len(lines)), None
    if sum(len(line) + 1 for line in lines[header:]) > room and (rank := _rank(text, objective)):
        order = sorted(order, key=lambda k: -rank.score_unit(lines[k]))  # the rows that match first, then from the top
    keep, group, owner = set(range(header)), header, {}
    for k in range(header, len(lines)):  # a row with an empty first cell belongs to the group named above it
        group = group if re.match(r"\|\s*\|", lines[k]) else k
        owner[k] = group
    for k in order:
        need = {k, owner[k]} - keep
        size = sum(len(lines[j]) + 1 + (4 if j - 1 not in keep else 0) for j in need)
        if size <= room:
            keep |= need
            room -= size
        elif not rank:
            break
    if len(keep) == header:
        return found
    left = len(lines) - len(keep)
    piece = "\n".join([label, "", *(lines[k] if not k or k - 1 in keep else f"…\n{lines[k]}" for k in sorted(keep)), *([f"[{left} more rows of this table are not shown]"] if left else [])])
    rest = _passages(text, objective, budget - len(piece) - len(SEP), include_lead=False, fill=fill)
    known = {line for line in piece.split("\n") if len(line) > 40}
    more = "\n".join(line for line in rest[0].split("\n") if line not in known)
    return piece + SEP + re.sub(r"\n{3,}", "\n\n", more).strip(), True, found[2]


def _passages(
    text: str,
    objective: str,
    budget: int,
    *,
    include_lead: bool,
    fill: bool,
) -> tuple[str, bool, float]:
    """Rank once, then pack ordinary passages, explicit sets or dated sections. `fill` uses the budget that
    is left when few passages match on the text around them."""
    if budget < 0:
        raise ValueError("negative budget")
    raw = text
    enum = set_intent(objective)
    if enum:
        # Compact only the excerpt view, never the export or cached document.
        text = _structure(_strip_targets(text))
    elif len(text) > budget:
        text = compact(text, objective)
    rank = _rank(text, objective)
    if not rank:
        if enum and "|" in text:
            return "", False, 0.0
        if raw != text:
            rank = _rank(raw, objective)
        if not rank:
            return (raw[:budget] if raw.strip() else ""), False, 0.0
        return _stock_focus(raw, rank, budget, include_lead, fill)

    if enum:
        out = _set_excerpt(text, objective, budget, include_lead, rank)
        if fill and 0 < len(out) < 0.5 * budget and len(out) < len(text):  # a few rows, or only a list of headings
            more = _stock_focus(text, rank, budget - len(out) - len(SEP), False, fill)[0].split("\n")
            shown = {line for line in out.split("\n") if len(line) > 40}
            out += SEP + re.sub(r"\n{3,}", "\n\n", "\n".join(line for line in more if line not in shown)).strip()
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
    return _stock_focus(text, rank, budget, include_lead, fill)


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
    q_list = tokens(objective)
    q = set(q_list)
    if not q or not parts:
        return None
    q_stems = {_stem(w) for w in q if len(w) >= 6}
    q_bigrams = {f"{q_list[i]} {q_list[i + 1]}" for i in range(len(q_list) - 1)}
    # A date or identifier must match intact, not just its components in different rows.
    literals = [p.lower().strip() for p in re.findall(r'"([^"]{3,80})"', objective) if p.strip()]
    literals.extend(NUMERIC_ID.findall(objective))
    # The tokenizer drops single characters. Keep a numbered name together
    # so Voyager 1 outranks Voyager 11 or an unrelated row containing 1.
    literals.extend(re.findall(r"\b[^\W\d_]{2,} \d\b", objective.lower()))
    q_phrases = [re.compile(rf"(?<!\w){re.escape(p)}(?!\w)") for p in dict.fromkeys(literals)]
    q_salient = {m.group(0).lower() for m in PROPER_OR_NUM.finditer(objective)} & q
    salient_eval = (q_salient | {w for w in q if len(w) >= 6}) or q

    # Track the nearest preceding Markdown heading for each chunk (for non-contiguous context).
    chunk_heading: list[str] = []
    cur_h = ""
    for p in parts:
        chunk_heading.append(cur_h)
        if "#" not in p:
            continue
        for ln in p.splitlines():
            ls = ln.strip()
            if ls.startswith("#") and len(ls) <= 120:
                cur_h = ls

    # Keep counts only for scoreable terms, but normalize against full passage length.
    terms = q | q_stems

    def counts(passage: str):
        words = tokens(passage)
        exact, stems = {}, {}
        for word in words:
            if word in terms:
                exact[word] = exact.get(word, 0) + 1
            if (prefix := word[:5]) in q_stems and word.isalpha():
                stems[prefix] = stems.get(prefix, 0) + 1
        return exact, stems, len(words)

    stats = [counts(p) for p in parts]
    n = len(stats)
    avg = sum(length for _, _, length in stats) / n or 1
    k1, b = 1.4, 0.75

    def idf(df):
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    weight = {t: (1.6 if t in q_salient else 1.0) * idf(sum(t in d for d, _, _ in stats)) for t in q}
    partial = {t: 0.45 * idf(sum(t in ds for _, ds, _ in stats)) for t in q_stems}

    def score(passage: str, d: dict, stems: dict, length: int) -> float:
        norm = k1 * (1 - b + b * (length or 1) / avg)
        s = 0.0
        for t, w in weight.items():
            if tf := d.get(t):
                s += w * tf * (k1 + 1) / (tf + norm)
        for t, w in partial.items():
            if t not in d and (tf := stems.get(t)):
                s += w * tf * (k1 + 1) / (tf + norm)
        if s > 0 and (q_bigrams or q_phrases):
            low = passage.lower().replace("\\_", "_")
            s += 1.2 * sum(1 for bg in q_bigrams if bg in low)
            if q_phrases:
                exact = [ph for ph in q_phrases if ph.search(low)]
                s += 4.5 * len(exact)
                # A name and ID on different rows are not the same record.
                if len(exact) > 1 and any(all(ph.search(row) for ph in exact) for row in low.splitlines()):
                    s += 4.5
        return s

    def score_unit(unit: str) -> float:
        return score(unit, *counts(unit))

    scores = [(score(p, *stats[i]), i) for i, p in enumerate(parts)]
    ranked = [i for s, i in sorted(scores, reverse=True) if s > 0]
    if not ranked:
        return None
    docs = [d for d, _, _ in stats]
    return _FocusRank(parts, chunk_heading, docs, scores, ranked, q, q_salient, salient_eval, q_phrases, score_unit)


def _stock_focus(text: str, rank: _FocusRank, budget: int, include_lead: bool, fill: bool = False) -> tuple[str, bool, float]:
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
    keep: set[int] = set()
    used = 0

    def try_add(idx: int) -> bool:
        nonlocal used
        if idx in keep or not 0 <= idx < len(parts):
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
        keep.add(idx)
        used += need
        return True

    # Reserve compact lead context (first 260 chars of chunk 0) for encyclopedic articles when
    # requested and chunk 0 isn't already the top hit, keeping entity definitions linked to facts.
    lead_prefix = rank.lead_prefix(budget, include_lead)
    used += len(lead_prefix)

    # Submodular coverage-aware selection over top BM25 candidates: after taking the top hit,
    # reward candidate chunks that cover NEW query/salient terms not yet present in selected chunks
    # so redundant paragraphs never crowd out the passage that holds the asked-for attribute.
    first = ranked[0]
    try_add(first)
    pool = ranked[1:30]
    covered = q & docs[first].keys()
    while pool and used < budget - 80:
        uncov_sal = q_salient - covered
        uncov_q = q - covered
        if uncov_q:
            best_pos = max(
                range(len(pool)),
                key=lambda k: scores[pool[k]][0] * (
                    1.0
                    + 0.9 * len(uncov_sal & docs[pool[k]].keys())
                    + 0.4 * len(uncov_q & docs[pool[k]].keys())
                ),
            )
        else:
            best_pos = 0
        cand = pool.pop(best_pos)
        if try_add(cand):
            covered.update(q & docs[cand].keys())
    for i in ranked[30:]:
        try_add(i)
    # If budget still has room after top matches, pull immediate neighbors of the best hit
    # (often the heading/lead sentence right before or the answer sentence right after).
    if used < int(budget * 0.92):
        best = ranked[0]
        # Preserve contiguous Markdown tables and bulleted/numbered lists so multi-item answers
        # (e.g. cabinet lists, spec tables, species lists) are not cut in half.
        best_txt = parts[best].lstrip()
        is_structured = best_txt.startswith(("- ", "* ")) or NUMBERED_ITEM.match(best_txt) or _is_table(best_txt)
        try_add(best + 1)
        if is_structured:
            try_add(best + 2)
        try_add(best - 1)
    if fill and used < 0.7 * budget:
        near = sorted(keep)
        for i in sorted(range(len(parts)), key=lambda i: min(abs(i - k) for k in near[:50])):
            try_add(i)

    ordered = sorted(keep)
    # If chunk 0 ended up selected anyway, drop redundant lead_prefix.
    if 0 in keep:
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
