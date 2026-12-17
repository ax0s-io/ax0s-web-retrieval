"""Query-side planning: the multi-hop gate and typed lookup steps.

Steps come from the question alone, before any evidence is read: a time link,
an explicit comparison, a ranking or threshold selection, or a relation chain.
The Wikipedia titles worth fetching up front are derived from the same parse.
"""

from __future__ import annotations

import re

from .multihop_types import (
    _ALIAS,
    _ALSO,
    _CHAIN,
    _CLUE,
    _COMPARE,
    _NEGATIVE,
    _NESTED,
    _QUOTE,
    _ROLE,
    _SPAN,
    _TABLE,
    _TARGET,
    _THRESHOLD,
    _TIME,
    _YEAR,
    _keys,
    _metric,
    _names,
    _Need,
    _offset,
    _Selection,
    _stems,
    _Step,
    _valid_title,
)


def is_multihop_query(query: str) -> bool:
    """Cheap structural gate. A title's punctuation and relative words aren't clauses."""
    if len(query) > 500 or len(query.split()) < 5:
        return False
    q = _QUOTE.sub("Title", " ".join(query.split()))
    q = re.sub(r"\b(?:[A-Z]|Dr|Mr|Ms|St|Mrs|Inc|Jr|Sr)\.", lambda m: m[0][:-1], q)
    n = len(q.split())
    if has_typed_steps(query):
        return True
    if len(query.split()) < 10:
        return False
    refs = len(re.findall(r"\b(?:who(?:se|m)?|that|where|which)\b", q[5:], re.I))
    many = bool(re.search(r"[.?!]\s+[A-Z]| -- ", q))
    if (refs >= 2 or _TIME.search(q) or _ALIAS.search(q) or _NESTED.search(q) or _ALSO.search(q)
            or re.search(r"\b(?:that|who)\b.*\b(?:founded|born|died|located|established)\b", q, re.I)
            or many and (n >= 16 or re.search(r"[.?!] (?:What|When|Who|Where|Which|How)\b", q))):
        return True
    if re.search(r"\bwhen\b", q[5:], re.I) and (_CHAIN.search(q) or re.search(r"\bwhen (?:the )?[A-Z]", q)):
        return True
    if re.match(r"when\b.+, (?:what|which|who|how)", q, re.I):
        return True
    if _COMPARE.search(q) and re.search(r"\b(?:between|before|after|than|or|and|vs|of|with|from|versus)\b", q, re.I):
        return True
    clue, target = _CLUE.search(q), _TARGET.search(q)
    if _CHAIN.search(q) and (refs or clue or target or n >= 21 or len(_CHAIN.findall(q)) > 1
                             or re.search(r"\b(?:birthplace|born|died|founded|established|married|also)\b", q, re.I)):
        return True
    return bool(clue and (target or refs or n >= 20 or _TABLE.search(q))
                or refs and n >= 19 and (target or _TABLE.search(q))
                or n >= 31 and _TABLE.search(q))


def extract_parallel_wiki_targets(query: str, *, limit: int = 4) -> list[tuple[str, str]]:
    """Distinct literal title candidates with a separate retrieval objective per side."""
    if limit <= 0 or not is_multihop_query(query):
        return []
    names = _names(query)
    if len(names) < 2:
        return []
    attr = _metric(query)
    common = " ".join(dict.fromkeys(_YEAR.findall(query)))
    out = []
    for title in names[:min(limit, 4)]:
        qualifier = re.search(re.escape(title) + r'["”]?\s*\((\d{4})\)', query)
        date = qualifier[1] if qualifier else common
        focus = " ".join(x for x in (title, attr, date) if x and (x == title or x not in title))
        out.append((title, focus))
    return out


def _question(q: str) -> bool:
    return bool(re.search(r"\b(?:what|who|which|where|when|whose|how)\b", q, re.I)
                and ("?" in q or re.match(r"(?:what|who|which|where|when|whose|how)\b", q, re.I))
                or re.match(r"(?:compare|calculate|find the difference)\b", q, re.I))


def _literal(name: str) -> bool:
    return (_valid_title(name) and not name.isupper() and " & " not in name and not name.endswith(". The")
            and bool(re.match(r"(?:(?:\d{4}|\d{1,3}(?:st|nd|rd|th)) )?[A-ZÀ-ÖØ-Þ]", name))
            and not re.match(r"^(?:As of|Of|In|On|This|That|These|Those|According|Since|After|Before|"
                             r"During|How|Who|Where|There|Which|What|When|Some|Other|He|She|It|They)\b", name))


def _meaningful(text: str) -> bool:
    return bool(_stems(text) - {"day", "month", "time", "same", "exact", "name", "date", "year"})


def _safe_need(need: _Need) -> bool:
    if not _meaningful(need.predicate):
        return False
    if need.anchor.isdigit() or need.kind == "date":
        return True
    if need.source is not None and not _literal(need.anchor):
        return False
    return _valid_title(need.anchor) and not _NEGATIVE.search(need.anchor)


_NUMBERS = "zero one two three four five six seven eight nine ten eleven twelve".split()
_TIME_LINK = re.compile(
    rf"\b(?:(?:on |in |during )?(?:the )?(?:(?P<delta>\d{{1,3}}|{'|'.join(_NUMBERS)}|a|an) )?"
    r"(?P<unit>years?|months?|days?|weeks?|seasons?) (?P<direction>before|after|prior to)|"
    r"(?:on |during |in |at )?(?:the |that |(?=same ))(?:same )?(?P<same>day|year|month|date|season|time) "
    r"(?:(?:that|when|as|in which|of) )?|when |(?:after|before|during) the (?=(?:death|birth|release|founding) of ))",
    re.I)
_EVENTS = {
    "birth": r"born|birth(?: date)?|date of birth",
    "death": r"died|death(?: date)?|date of death|pass(?:ed)? away",
    "signed": r"(?:date )?signed|signing|signature(?: date)?|opened for signature",
    "effective": r"effective(?: date)?|(?:came|entered|went) into (?:force|effect)|entry into force",
    "release": r"release(?: date|d)?|premier(?:e|ed)|first aired|came out",
    "published": r"published|publication(?: date)?",
    "founded": r"founded|founding|established|establishment|formed|formation|incorporat(?:ion|ed)",
    "opened": r"opened|opening(?: date)?|inaugurat(?:ed|ion)",
    "election": r"elected|election(?: date)?",
    "won": r"won|winning|winner",
    "began": r"began|started|start(?: date)?",
    "held": r"held|took place|occurred|event date",
    "ended": r"ended|closed|end(?: date)?",
    "retired": r"retired|retirement",
    "built": r"built|constructed",
    "awarded": r"awarded|received",
    "entered": r"entered|joined",
    "inactivated": r"inactivated|deactivated",
    "appointed": r"appointed|became|took office",
    "launched": r"launch(?:ed| date)?",
    "assassination": r"assassination|assassinated",
    "adopted": r"adoption|adopted|ratifi(?:ed|cation)",
}
_EVENT_ACTION = re.compile(r"\b(?:" + "|".join(f"(?P<{k}>{v})" for k, v in _EVENTS.items()) + r")\b", re.I)
_REL_NAME = rf"{_ROLE}|headquarters|birthplace|capital(?: city)?|hometown|school|parent company|publisher|manufacturer"
_REL_QUERY = re.compile(rf"\b({_REL_NAME}) (?:of|for) (?:the )?"
                        r"(?:(?:book|film|movie|novel|series|company|song|band|team|city|play) )?"
                        r"(?:\(?\d{4}\)? )?['“\"]?", re.I)
_POSSESSIVE = re.compile(rf"^['’]s (?:first |original )?({_REL_NAME})\b", re.I)
_RELATIVE = re.compile(
    r"\b(?:(?P<org>company|firm|organization|brand|studio) (?:that|which) "
    r"(?:manufactures?|manufactured|makes?|made|produces?|produced|develops?|developed|owns?|owned)|"
    r"(?P<work>person|man|woman|writer|author|artist|actor|director|inventor) (?:that|who) "
    r"(?P<verb>directed|wrote|authored|played|portrayed|invented|founded|created|designed)|"
    r"(?P<place>city|country|town|state|village|place|province) (?:where|in which|that|which)) "
    r"(?:the )?(?:(?:book|film|movie|novel|album|song) )?['“\"]?", re.I)
_RANK = re.compile(r"\b(?:(?:the )?(?P<n>first|second|third|fourth|fifth|\d{1,2}(?:st|nd|rd|th))[- ]+)?"
                   r"(?P<order>highest|lowest|tallest|shortest|longest|largest|smallest|most populous|"
                   r"least populous|oldest|youngest|most populated|most watched|first|last|second|third|"
                   r"\d{1,2}(?:st|nd|rd|th))\b", re.I)


def _time_step(q: str) -> _Step | None:
    """Separate the event from what is asked at that time, in either order."""
    for link in _TIME_LINK.finditer(_QUOTE.sub(lambda m: " " * len(m[0]), q)):
        outer, clue = q[:link.start()].strip(" ,"), q[link.end():]
        if not outer:
            parts = re.split(r",\s+(?=(?:what|who|which|where|how|when)\b)", clue, maxsplit=1, flags=re.I)
            if len(parts) != 2:
                continue
            clue, outer = parts
        if re.search(r"\bhow (?:many|much|long)\s*$", outer, re.I):
            continue
        clue = re.split(r"[?!]|(?:,| and) (?:what|who|which|how)\b| than the year\b|"
                        r"\.\s+(?:show|round|give|write|how|what|which|where|who)\b|, rounded\b",
                        clue, maxsplit=1, flags=re.I)[0]
        if not _EVENT_ACTION.search(clue) and re.search(
            r"\b(?:festival|marathon|cup|championship|games|concert|ceremony|tournament|fair)\b$", clue, re.I
        ):
            clue += " was held"
        action = _EVENT_ACTION.search(clue)
        if not action:
            continue
        before, after = clue[:action.start()], clue[action.end():]
        names = _names(before)
        if len(names) == 2 and f"{names[0]} on {names[1]}" in before:
            names = [f"{names[0]} on {names[1]}"]
        if not names and re.match(r" (?:of|by) ", after, re.I):
            names = _names(after)
        if not names or not _literal(names[0]) or _NEGATIVE.search(clue):
            continue
        anchor = names[0]
        if anchor in before and (prefix := re.search(r"\b(\d{1,3}(?:st|nd|rd|th)) $", before[:before.find(anchor)])):
            anchor = prefix[1] + " " + anchor
        anchor = re.sub(r"^(?:U\.S\. |US )?(?:President|Senator|Governor|Prime Minister) ", "", anchor)
        # The date of a spouse, a winner, etc. does not belong to the named page.
        if re.search(rf"\b(?:{_ROLE}) of\b|['’]s (?:first |last )?\w+|s['’] \w+", before, re.I):
            continue
        if len(names) > 1 or re.search(r"\b(?:first|last) .{0,45}\bto be\b", before, re.I):
            continue
        if anchor in before and re.search(r"\b(?:he|she|it|they|his|her|their|who|which|whose)\b", before, re.I):
            continue
        if anchor in before and re.search(r" (?:election|award) results\b", clue, re.I):
            continue
        goal = _keys(outer)
        if not _meaningful(goal):
            continue
        kind = action.lastgroup
        unit = (link["unit"] or link["same"] or "year").lower().rstrip("s")
        delta = (link["delta"] or "one").lower()
        shift = int(delta) if delta.isdigit() else _NUMBERS.index(delta) if delta in _NUMBERS else 1
        shift = (-shift if link["direction"].lower() != "after" else shift) if link["direction"] else 0
        qualifier = _keys(after, 5) if anchor in before else ""
        if qualifier and re.search(r"\bfirst\b", after, re.I):
            qualifier = "first " + qualifier
        predicate = " ".join(x for x in (kind, qualifier, "date") if x)
        return _Step(_Need(anchor, predicate, "event"), goal, event=kind, unit=unit, shift=shift, qualifier=qualifier)
    return None


def _target(text: str) -> str:
    if re.search(r"\b(?:born|birthplace|birth)\b", text, re.I):
        if re.search(r"\b(?:when|year|date|age|how old)\b", text, re.I):
            return "date of birth"
        return "birthplace"
    if re.search(r"\b(?:died|death)\b", text, re.I):
        return "date of death"
    if re.search(r"\b(?:wife|husband|spouse|married)\b", text, re.I):
        return "spouse"
    if m := re.search(r"\b(population|area|elevation|height|length|capacity|budget)\b", text, re.I):
        years = _YEAR.findall(re.sub(r"\bas of [^,]*\d{4}", "", text, flags=re.I))
        return " ".join([m[1].lower(), *years[-1:]])
    if re.search(r"\b(?:founded|established)\b", text, re.I):
        return "founder" if re.search(r"\bwho\b", text, re.I) else "founded year"
    if re.search(r"\b(?:how old|age)\b", text, re.I):
        return "date of birth"
    if m := re.search(rf"\b({_REL_NAME}|river|nationality|surname|occupation|flag|currency|capital|"
                      r"language|county|country|university|team|party|college|color|colour)s?\b", text, re.I):
        return m[1].lower()
    return ""


def _relation(text: str, name: str) -> tuple[str, str] | None:
    """Return the innermost edge touching this literal, and the remaining question."""
    pos = text.find(name)
    if pos < 0:
        return None
    left, right = text[:pos], text[pos + len(name):]
    if m := _POSSESSIVE.match(right):
        return m[1].lower(), left + " " + right[m.end():]
    for match in _REL_QUERY.finditer(left):
        if match.end() == len(left):
            if re.match(r"['’]s | (?:in |from )?\d{4}\b| (?:winning|losing|national|professional) (?:team|club)\b",
                        right, re.I):
                continue
            return match[1].lower().removesuffix(" city"), left[:match.start()] + " " + right
    for rel in _RELATIVE.finditer(left):
        if rel.end() != len(left):
            continue
        if rel["org"]:
            label = "manufacturer" if re.search(r"manufactur|make|made", rel[0], re.I) else (
                "owner" if "own" in rel[0] else "developer" if "develop" in rel[0] else "producer")
        elif rel["work"]:
            label = {"directed": "director", "wrote": "author", "authored": "author", "played": "actor",
                     "portrayed": "actor", "invented": "inventor", "founded": "founder", "created": "creator",
                     "designed": "designer"}[rel["verb"].lower()]
        elif re.match(r" (?:was |is )?(?:born|grew up)\b", right, re.I):
            label = "birthplace"
        elif re.match(r" (?:was |is )?(?:headquartered|based)\b", right, re.I):
            label = "headquarters"
        elif re.match(r" (?:was |is )?(?:located|situated)\b", right, re.I):
            label = rel["place"].lower()
        else:
            continue
        if rel["place"]:
            right = re.sub(r"^ (?:was |is )?\w+", "", right)
        return label, left[:rel.start()] + " " + right
    return None


def _comparison(q: str, names: list[str]) -> list[_Step]:
    # Elapsed time between two explicitly named events is a pair of date
    # lookups, not a fixed offset from either event.
    if len(names) == 2 and all(map(_literal, names)) and re.search(
        r"\b(?:how (?:many (?:days|years|months)|long) (?:before|after|between)|years apart|"
        r"difference in (?:days|years)|how old .* when)\b", q, re.I
    ):
        actions = list(_EVENT_ACTION.finditer(q))
        if re.search(r"\bhow old\b.+\bwhen\b.+\b(?:years? old|turned \d+)\b", q, re.I):
            return [_Step(_Need(n, "date of birth", "pair")) for n in names]
        if len(actions) == 2 and not _REL_QUERY.search(q) and not re.search(r"\b(?:he|she|they|whose|who)\b", q, re.I):
            if all(re.search(rf"(?:{re.escape(n)} (?:was )?{re.escape(a[0])}|{re.escape(a[0])} of {re.escape(n)})\b",
                             q, re.I) for n, a in zip(names, actions)):
                return [_Step(_Need(n, a.lastgroup + " date", "pair")) for n, a in zip(names, actions)]
    if not _COMPARE.search(q) or not re.search(r"\b(?:and|or|than|versus|vs|with|between)\b", q, re.I):
        return []
    q = re.split(r"\?\s+|\. (?:Show|Write|Round|Use|Give)\b", q, maxsplit=1)[0]
    metric = _metric(q)
    if not metric or metric in {"books", "book", "birthplace"}:
        return []
    if metric == "population":
        years = _YEAR.findall(re.sub(r"\bas of [^,]*\d{4}", "", q, flags=re.I))
        if len(set(years)) == 1:
            metric += " " + years[0]
    # A location or person in the preamble is not an extra operand.
    sides = re.split(r"\bbetween\b", q, maxsplit=1, flags=re.I)[-1]
    if " versus " in sides and len(names) > 2:
        sides = sides[sides.find(names[-2]):]
    members = [n for n in names if n in sides and _literal(n)]
    if len(members) < 2 and len(names) >= 2 and all(map(_literal, names)) and any(n not in q for n in names):
        # Coordinated suffixes and surnames are expanded by _names.
        if re.search(r"\b(?:and|or)\b", sides, re.I) and not re.search(r"\b(?:who|when|where|that)\b", sides[5:], re.I):
            return [_Step(_Need(n, metric, "pair")) for n in names[:4]]
    if re.search(r"\b(?:same|common|add|subtract|multiply|year after|years after|years before)\b", sides, re.I):
        return []
    if " than " in sides and len(members) > 2:
        return []
    if len(members) < 2 or not re.search(r"\b(?:or|and|than|versus|vs|with)\b",
                                         sides[sides.find(members[0]):sides.rfind(members[-1])], re.I):
        return []
    if re.search(r"\b(?:who|that|where|whose|when|which)\b", sides[5:sides.rfind(members[-1])], re.I) and not _RELATIVE.search(sides):
        return []
    steps = []
    shared = re.search(rf"\b({_REL_NAME})s of\b", sides, re.I)
    for n in members[:4]:
        if shared:
            steps.append(_Step(_Need(n, shared[1].lower(), "relation"), metric))
        elif edge := _relation(sides, n):
            steps.append(_Step(_Need(n, edge[0], "relation"), metric))
        elif re.match(r"['’]s (?!population|height|area|length|age|elevation)\w+", sides[sides.find(n) + len(n):], re.I):
            return []
        else:
            qualifier = re.search(re.escape(n) + r'["”]?\s*\((\d{4})\)', sides)
            attr = f"{metric} {qualifier[1]}" if qualifier else metric
            steps.append(_Step(_Need(n, attr, "pair")))
    return steps

_THRESHOLD_VALUE = re.compile(
    r"\b(over|above|more than|at least|under|below|less than|at most|greater than|exceeding) "
    r"(\d[\d,]*(?:\.\d+)?)(?:\s*(million|billion|thousand))?\b", re.I)
_GROUP = re.compile(r"\b(cities|city|countries|country|states?|provinces?|islands?|towns?|rivers?|mountains?|"
                    r"peaks?|buildings?|players?|teams?|athletes?|presidents?|ministers?|universities|"
                    r"schools?|films?|movies?|albums?|books?|companies|company|episodes?|seasons?|winners?)\b", re.I)
_MEASURE = re.compile(r"\b(population|area|elevation|height|length|altitude|points|goals|revenue|"
                      r"viewers|attendance|inhabitants|residents)\b", re.I)


def _ranking(q: str, names: list[str]) -> _Step | None:
    rank = _RANK.search(q)
    threshold = _THRESHOLD_VALUE.search(q)
    if not (rank or threshold) or _THRESHOLD.search(q):
        return None
    match = rank or threshold
    group = _GROUP.search(q, match.end()) or next(iter(reversed(list(_GROUP.finditer(q[:match.start()])))), None)
    if not group or abs(group.start() - match.start()) > 90:
        return None
    category = group[0].lower()
    if rank:
        between = q[rank.end():group.start()] if rank.start() < group.start() else q[group.end():rank.start()]
        if not re.fullmatch(r"(?: (?:with|having|the|by|in|of|most|least|[A-Z][\w'-]+)){0,4} ", between):
            return None
    elif not _MEASURE.search(q):
        return None
    measure = _MEASURE.search(q, min(group.start(), match.start()))
    if measure:
        metric = measure[1].lower()
        if metric in {"residents", "inhabitants"}:
            metric = "population"
    elif rank and rank["order"].lower() in {"highest", "lowest", "tallest", "shortest", "longest",
                                           "most populous", "least populous", "most populated"}:
        metric = ("population" if "popul" in rank[0] else "length" if category.startswith("river")
                  else "elevation" if category.startswith(("peak", "mountain")) else "height")
    else:
        metric = "rank"
    # Require an independent outer attribute, and keep the scope separate
    # from the category (e.g. "capital of the third largest country by area").
    outer = q[:min(group.start(), match.start())] + " " + q[max(group.end(), match.end()):]
    if measure:
        outer = re.sub(rf"\b{measure[0]}\b", "", outer, flags=re.I)
    target = _target(outer)
    if not target or target == metric:
        return None
    scopes = [n for n in names if _literal(n) and group.end() <= q.find(n) <= group.end() + 45
              and re.search(r"\b(?:of|in|from|for) (?:the )?$", q[:q.find(n)], re.I)]
    scope = scopes[0] if scopes else ""
    if scope and metric == "rank" and not re.fullmatch(r" (?:of|in|from|for) (?:the )?", q[group.end():q.find(scope)], re.I):
        return None
    if not scope and not (measure or "popul" in match[0] or metric in {"height", "length", "elevation"}):
        return None
    years = " ".join(_YEAR.findall(q[group.end():]))
    focus = " ".join(x for x in (category, metric, years, "ranking" if rank and metric != "rank" else "") if x)
    if rank:
        order = rank["order"].lower()
        n = rank["n"] or order
        ordinal = int(re.match(r"\d+", n)[0]) if n[0].isdigit() else {
            "second": 2, "third": 3, "fourth": 4, "fifth": 5}.get(n.lower(), 1)
        asc = order in {"lowest", "shortest", "smallest", "least populous", "youngest"}
        selection = _Selection(category, metric, ordinal, asc)
    else:
        cutoff = _amount(threshold[0][len(threshold[1]):].strip())
        if cutoff is None:
            return None
        selection = _Selection(category, metric, op=threshold[1].lower(), cutoff=cutoff)
    return _Step(_Need(scope or category, focus, "ranking"), target, selection=selection)


def _steps(q: str) -> list[_Step]:
    if len(q) > 500 or not _question(q):
        return []
    names = _names(q)
    if step := _time_step(q):
        return [step]
    if pair := _comparison(q, names):
        return pair
    if step := _ranking(q, names):
        return [step]
    for name in reversed(names):
        if _literal(name) and (edge := _relation(q, name)):
            label, rest = edge
            # "population of the birthplace of the director of ..." needs
            # both edges. Stop at the first missing relation on this pass.
            seed = _Need(name, label, "relation")
            for extra in _REL_QUERY.finditer(rest):
                if not rest[extra.end():].strip(" ?.,\"”") and (target := _target(rest[:extra.start()])):
                    return [_Step(seed, target, via=extra[1].lower())]
            if (target := _target(rest)) and label != target:
                return [_Step(seed, target)]
    return []


def _independent(q: str) -> list[_Need]:
    """Structural lookups, before looking at any results."""
    if len(q) > 500:
        return []
    steps = _steps(q)
    return [s.seed for s in steps] if steps else _legacy_independent(q)


def has_typed_steps(query: str) -> bool:
    """Does the question have a typed lookup before seeing any evidence?"""
    return bool(_steps(" ".join(query.split())))


def extract_typed_wiki_targets(query: str, *, limit: int = 4) -> list[tuple[str, str]]:
    """Fetch only a literal subject with a typed lookup; never a guessed bridge."""
    if limit <= 0 or len(query) > 500 or len(query.split()) < 5:
        return []
    q = " ".join(query.split())
    out = []
    for step in _steps(q):
        need = step.seed
        if (_literal(need.anchor) and _meaningful(need.predicate)
                and len(need.search) <= 160 and len(need.search.split()) <= 16):
            out.append((need.anchor, f"{need.anchor} {need.predicate}"))
    return list(dict.fromkeys(out))[:min(limit, 4)]


def extract_comparison_wiki_targets(query: str, *, limit: int = 4) -> list[tuple[str, str]]:
    """Focus each literal side of an explicit comparison, including shared attributes."""
    if limit <= 0 or len(query) > 500:
        return []
    q = " ".join(query.split())
    auxiliary = re.match(r"^(?:is|are|was|were|do|does|did|has|have|had|can|would) ", q, re.I)
    if not (_question(_QUOTE.sub("Title", q)) or auxiliary and q.endswith("?")):
        return []
    text = q[auxiliary.end():] if auxiliary else re.sub(r"^calculate ", "", q, flags=re.I)
    quoted = {m[1] for m in _QUOTE.finditer(text)}
    names = [n for n in _names(text) if n in text and (_literal(n) or n in quoted)]
    if not 2 <= len(names) <= 4:
        return []
    # A title like "The Difference Engine" supplies neither a cue nor a metric.
    prompt = _QUOTE.sub("@", text)
    for name in sorted(names, key=len, reverse=True):
        prompt = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "@", prompt)
    if not (_COMPARE.search(prompt) or re.search(r"\bsame\b", prompt, re.I)):
        return []
    if not re.search(r"@[^@]*\b(?:and|or|than|vs|versus|with|to|as|from|before|after)\b[^@]*@", prompt, re.I):
        return []
    # Keep per-side qualifiers and relation lookups when the typed parser knows them.
    steps = _comparison(text, names)
    if len(steps) == len(names):
        return [(s.seed.anchor, f"{s.seed.anchor} {s.seed.predicate}") for s in steps[:limit]]
    metric = _metric(prompt)
    if re.search(r"\bborn in the same (?:city|town|country|place)\b", prompt, re.I):
        metric = "birthplace"
    if not metric and re.search(r"\b(?:larger|smaller|bigger)\b", prompt, re.I):
        metric = "area"
    if not metric:
        metric = _target(prompt) or _keys(re.sub(r"\bsame\b", "", _COMPARE.sub("", prompt), flags=re.I), 5)
    if not metric:
        return []
    return [(name, f"{name} {metric}") for name in names[:limit]]


def _amount(text: str) -> float | None:
    m = re.match(r"^(\d[\d,]*(?:\.\d+)?)\s*(billion|million|thousand)?\b", text, re.I)
    if not m:
        return None
    return float(m[1].replace(",", "")) * {"billion": 1e9, "million": 1e6, "thousand": 1e3}.get(
        (m[2] or "").lower(), 1)


def _legacy_independent(q: str) -> list[_Need]:
    """Only the narrow clause families qualify, not a generic keyword split."""
    s = re.sub(r"(?<=\d),(?=\d)", "", q)
    names = _names(s)
    if m := re.search(r"([^?.,]{2,75})\s+\((\d{5,})\)", s):
        frag = re.split(r"\b(?:did|when|where|is|was|and|the)\b", m[1], flags=re.I)[-1]
        tail = _keys(re.sub(r"\b(?:receive|obtain(?:ed)?|get)\b", "", frag, flags=re.I))
        if len(tail.split()) >= 2:
            return [_Need(m[2], tail + " date", "code")]
    if offset := _offset(s):
        tail = _keys(re.split(r"\b(?:that|who|when|where)\b", offset[1], flags=re.I)[-1])
        if len(tail.split()) >= 2:
            return [_Need(offset[0], tail, "offset")]
    if m := _THRESHOLD.search(s):
        return [_Need(m[4], m[3] + " ranking", "table")] if _valid_title(m[4]) else []
    if len(names) < 2:
        return []
    for m in _QUOTE.finditer(s):
        if m[1] not in names:
            continue
        after = s[m.end():].lstrip(", ")
        if (after.startswith("by ") and (author := _SPAN.match(after[3:]))
                and re.search(r"\b(?:released|published|release date)\b", s, re.I)):
            return [_Need(m[1], author[0] + " release date", "work")]
        if re.search(r"\b(?:played|portrayed|starred)\b", s, re.I):
            return [_Need(m[1], "cast " + next((x for x in names if "played " + x in s), ""), "cast")]
    if _COMPARE.search(s) and not re.search(r"\b(?:who|that|whose|where|when)\b", s[5:], re.I):
        metric = _metric(s)
        if metric in {"budget", "mass", "launch mass", "height", "area", "total deaths"}:
            return [_Need(x, metric, "pair") for x in names[:4]]
    if m := re.search(r"\b(death|birth|assassination|incorporation|election|reign|presidency|release) of (?:the )?", s, re.I):
        if name := next((x for x in names if s[m.end():].startswith(x)), None):
            return [_Need(name, m[1] + " date", "event")]
    if re.search(r"\bhow old\b", s, re.I) and " when " in s and len(names[0].split()) == 2 and 0 <= s.find(names[0]) < 25:
        return [_Need(names[0], "date of birth", "bio")]
    if len(s.split()) >= 16 and (_COMPARE.search(s) or _TIME.search(s) or _CHAIN.search(s)):
        for clause in reversed(re.split(r"\b(?:who|that|whose|where|when|which|than|after|before)\b|[?!]", s, flags=re.I)):
            anchors = [x for x in names if x in clause]
            if len(anchors) != 1 or len(anchors[0].split()) < 2 or not re.search(r"\d", clause):
                continue
            tail = _keys(clause.replace(anchors[0], ""))
            if 2 <= len(tail.split()) <= 5 and not re.search(
                r"\b(?:my|remember|his|her|while|help|based|went|final|played|soon|earlier)\b", tail, re.I
            ):
                return [_Need(anchors[0], tail, "split")]
    return []
