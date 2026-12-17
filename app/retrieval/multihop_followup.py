"""Follow-up generation helpers: uncovered clauses and the residual Wikipedia bridge.

``_uncovered_clause`` splits one explicit link in the question and returns the
side that lacks evidence. ``plan_residual_wiki_bridge`` proposes at most one
more Wikipedia title after the first follow-up batch.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .multihop_docs import _Doc, _documents, _norm
from .multihop_types import (
    _ALSO,
    _LEAD,
    _MONTH,
    _NAME,
    _NEGATIVE,
    _QUOTE,
    _ROLE,
    _SPAN,
    _YEAR,
    FollowupPlan,
    _keys,
    _mentions,
    _names,
    _Need,
    _stems,
    _valid_title,
)


def _proper_title(name: str) -> bool:
    return (_valid_title(name) and bool(re.fullmatch(_NAME, name)) and not name.isupper()
            and " & " not in name and not _LEAD.match(name))


_LINK_TIME = re.compile(r"\b(?:(?:on |in )?the same (?:day|year|month) that|(?:on |in )?the year after) ", re.I)
_ACTION = re.compile(r"\b(?:[a-z]{2,}(?:ed|ing)|won|wrote|built|led|made|met|born|ran|held|flew|flown|"
                     r"wed|began|sang|became|lost|took|spoke|sold|gave|went|works|stars|sings|plays|directs|"
                     r"uses|runs|serves|hosts|teaches|leads|writes|owns|represents|coaches|appears|holds)\b", re.I)
_CALENDAR = re.compile(r"\b([A-Z][a-z]+) (\d{1,2})(?:st|nd|rd|th)?,? (\d{4})\b")


def _clause_side(text: str, docs: list[_Doc], *, dated: bool) -> tuple[_Need | None, bool]:
    """An event needs a local subject and action. A dated clue can witness the other side."""
    text = re.sub(r",? as of (?:[\w ]+,? )?\d{4},?", " ", text, flags=re.I)
    names = _names(text)
    name = names[0] if names else ""
    rest = text.replace(name, " ", 1) if name else text
    predicate = _keys(rest)
    actions = _stems(" ".join(_ACTION.findall(rest) or re.findall(rf"\b(?:{_ROLE})\b", rest, re.I)))
    if not actions or not predicate or _NEGATIVE.search(text):
        return None, False
    if actions & {"flown", "flew"}:
        actions.update(("flight", "flew", "flown"))
    date = _CALENDAR.search(text)
    if date and not _MONTH.fullmatch(date[1]):
        date = None
    if not name and not date:
        return None, False
    # Never make up a page title for an anonymous "first flown on <date>" clue.
    other = ""
    if " & " in name:  # Coordinated subjects are not one literal title or quoted phrase.
        other, _, name = name.rpartition(" & ")
        predicate = other + " " + predicate
        if "each other" in rest:
            predicate = predicate.replace(" other ", " each other ")
        kind = "coordinated"
    else:
        kind = "clause"
    need = _Need(name, predicate + (" date" if dated else ""), kind) if name else None
    terms = _stems(predicate)
    ordinals = re.findall(r"\b\d+(?:st|nd|rd|th)\b", predicate) if dated else []
    for doc in docs:
        page = name and doc.title.lower().removesuffix(" - wikipedia") == name.lower()
        for line in doc.clauses():
            if name and not (_mentions(line, name) or page and re.match(r"(?:It|He|She|They)\b", line)):
                continue
            if (other and not _mentions(line, other)) or any(not _mentions(line, x) for x in ordinals):
                continue
            if _NEGATIVE.search(line) or dated and not _YEAR.search(line):
                continue
            if date and not all(_mentions(re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", line), s) for s in date.groups()):
                continue
            words = _stems(line)
            # A generic verb alone doesn't establish a qualified event.
            corroborated = len(terms & words) >= 2
            if (actions & words and (date or len(terms) < 4 or corroborated)
                    or name and not dated and corroborated):
                return need, True
    return need, False


def _uncovered_clause(q: str, docs: list[_Doc]) -> _Need | None:
    """Split one explicit link, never a quoted title, and require evidence on exactly one side."""
    masked = _QUOTE.sub(lambda m: " " * len(m[0]), q)
    link = _LINK_TIME.search(masked) or _ALSO.search(masked)
    if not link:
        return None
    temporal = link.re is _LINK_TIME
    left, right = q[:link.start()].strip(" ,"), q[link.end():]
    if temporal and not left:
        # Fronted time clause: "On the same day that A did X, B did Y."
        right, sep, left = right.partition(", ")
        if not sep:
            return None
    a, seen_a = _clause_side(left, docs, dated=False)
    b, seen_b = _clause_side(right, docs, dated=temporal)
    if seen_a == seen_b or a and b and a.anchor.lower() == b.anchor.lower():
        return None
    return b if seen_a else a


_FOUNDER_FIELD = re.compile(r"^\s*[-*| ]*(?:founders?|founder\(s\)|founded[ _]by)\s*[*:=|–-]+\s*(.+)", re.I)
_ORIGIN = re.compile(r"\b(?:native to (?:which|what) country|(?:which|what) country .{0,75}\bnative to)\b", re.I)
_INITIAL = re.compile(rf"[A-Z]\. {_NAME}")


def _founders(doc: _Doc, anchor: str, page: bool) -> Iterator[str]:
    # A bare key belongs only to its own page. Prose must bind the subject to the verb.
    subject = re.escape(anchor)
    if page:
        subject += r"|it|the (?:city|town|company|organization|club)"
    direct = re.compile(rf"\b(?i:(?:{subject}) (?:was )?(?:founded|established)"
                        rf"(?: (?:in|on) [\w ,]{{1,30}}?)? by|founder of (?:{subject}) was|"
                        rf"{re.escape(anchor)}['’]s founder was) (.+)")
    active = re.compile(rf"({_NAME}(?: (?:and|or) {_NAME})?) (?i:founded|established) "
                        rf"(?:the )?(?i:{re.escape(anchor)})\b")
    for line in doc.clauses():
        if _NEGATIVE.search(line):
            continue
        if page and (field := _FOUNDER_FIELD.match(line)):
            value = field[1].strip(" *|")
        elif m := direct.search(line):
            value = m[1]
        elif m := active.search(line):
            value = m[1]
        else:
            continue
        # Keep alternatives until the final uniqueness check; never take just the first founder.
        for part in re.split(r"\s+(?:and|or|&)\s+|[;,/]\s*", value):
            if match := _SPAN.match(part.strip(" *|")):
                yield match[0].rstrip(".")


def _initial_names(query: str, docs: list[_Doc], anchor: str) -> Iterator[str]:
    roles = re.findall(rf"\b(?:{_ROLE})\b", query, re.I)
    subjects = [anchor] if anchor else _names(query)
    if not subjects or not roles:
        return
    role = roles[-1]
    for doc in docs:
        for line in doc.clauses():
            if not _mentions(line, role) or _NEGATIVE.search(line):
                continue
            for m in _SPAN.finditer(line):
                if not _INITIAL.fullmatch(m[0]):  # A middle initial is not a given-name initial.
                    continue
                before, after = line[max(0, m.start() - 85):m.start()], line[m.end():m.end() + 85]
                if not any(_mentions(before + after, s) or doc.title == s for s in subjects):
                    continue
                if (_mentions(before, role) and re.search(r"\b(?:was|is|named|appointed)\b|:\s*$", before, re.I)
                        or _mentions(after, role) and re.match(r"\s*(?:[,—–-]|was |is |as |served )", after)):
                    yield m[0].rstrip(".")


def _languages(query: str, doc: _Doc) -> Iterator[str]:
    """Read the language adjacent to the requested percentage, not a nearby list item."""
    values = re.findall(r"\b\d+(?:\.\d+)?(?=\s*%)", query)
    if len(values) != 1:
        return
    number = rf"(?<![\d.]){re.escape(values[0])}\s*%"
    inline = re.compile(rf"(?:^|[,|:;•])\s*({_NAME}(?: language)?)\s*(?:[:|–(-]\s*)?{number}")
    years = set(_YEAR.findall(query))
    columns = None
    for line in doc.body.splitlines():
        if "|" not in line:
            columns = None
        if re.search(r"\blanguages?\b", line, re.I) and not re.search(r"\d\s*%", line):
            # A new heading resets scope even when its date or columns don't match.
            columns = None
            dates = set(_YEAR.findall(line))
            if years and dates and not years & dates:
                continue
            header = line.strip(" |").split("|")
            key = next(i for i, cell in enumerate(header) if re.search(r"\blanguages?\b", cell, re.I))
            dated = [i for i, cell in enumerate(header) if years.intersection(_YEAR.findall(cell))]
            if len(dated) == 1 and dated[0] != key:
                columns = key, dated[0]
            elif len(header) <= 2 and len(dates) <= 1:
                columns = key, 1 - key
        elif columns and "%" in line:
            key, value = columns
            cells = line.strip(" |").split("|")
            if len(cells) > max(columns) and re.fullmatch(number, cells[value].strip()):
                yield cells[key].strip(" *")
        elif re.search(r"\blanguages?\b", line, re.I) and "%" in line:
            dates = set(_YEAR.findall(line))
            if not years or not dates or years & dates:
                for m in inline.finditer(line):
                    yield m[1].rstrip(".")


def plan_residual_wiki_bridge(query: str, primary_rows: list[dict], fetched_wiki_rows: list[dict],
                              first_plan: FollowupPlan) -> list[tuple[str, str]]:
    """Call once with the original plan and filtered raw Wiki or realtime results.

    Return at most one (title, title-prefixed focus), never a realtime query. Full
    article text is for local binding only; it does not become a result excerpt.
    """
    if len(query) > 500:
        return []
    anchor = first_plan.bridge_entity or ""
    if not anchor and len(first_plan.wiki_titles) == 1:
        anchor = first_plan.wiki_titles[0][0]
    founder = re.search(r"\b(?:founder|founded)\b", query, re.I)
    family = re.search(r"\b(?:spouse|wife|husband|born|died)\b", query, re.I)
    initial = re.search(r"\bfirst name\b", query, re.I)
    origin = re.search(r"\blanguage\b", query, re.I) and _ORIGIN.search(query)
    if initial and (anchor or first_plan.eligible):
        focus = "birth name born"
    elif anchor and origin:
        focus = "native country spoken"
    elif anchor and founder and family:
        focus = family[0].lower() if family[0].lower() in {"born", "died"} else "spouse"
    else:
        return []
    fetched = [{**r, "excerpts": [r["full_text"][:64000], *(r.get("excerpts") or [])]}
               if r.get("full_text") else r for r in fetched_wiki_rows[:15]]
    docs = list(_documents(query, fetched))
    candidates: set[str] = set()
    if initial:
        # The primary results may already identify the officeholder by an initial.
        docs.extend(_documents(query, primary_rows))
        candidates.update(_initial_names(query, docs, anchor))
    else:
        for doc in docs:
            page = doc.title.lower().removesuffix(" - wikipedia") == anchor.lower()
            if origin and page:
                candidates.update(_languages(query, doc))
            elif not origin:
                candidates.update(_founders(doc, anchor, page))
    if len(candidates) != 1:
        return []
    title = candidates.pop()
    if origin:
        title = title.removesuffix(" language")
    if not _proper_title(title) or not origin and len(title.split()) < 2:
        return []
    seen = {_norm(anchor), *(_norm(t) for t, _ in first_plan.wiki_titles)}
    for row in primary_rows + fetched_wiki_rows:
        for name in (row.get("title"), row.get("wiki_title"), *(row.get("wiki_aliases") or [])):
            if name:
                seen.add(_norm(name).removesuffix(" wikipedia"))
    exact = title + " language" if origin else title
    if _norm(title) in seen or _norm(exact) in seen or not _valid_title(exact):
        return []
    return [(exact, f"{exact} {focus}")]
