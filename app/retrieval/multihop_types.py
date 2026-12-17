"""Shared multi-hop vocabulary: plan and need records, the query lexicon and entity extraction.

Everything here is pure and query-side: regexes that describe question
structure, surface-name extraction and stemming. The other ``multihop_*``
modules build on this one; it imports none of them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

from . import content


@dataclass(slots=True)
class FollowupPlan:
    eligible: bool = False
    wiki_titles: list[tuple[str, str]] = field(default_factory=list)
    realtime_query: str | None = None
    tail_promotions: list[int] = field(default_factory=list)
    bridge_entity: str | None = None
    bridge_kind: str | None = None
    target_predicate: str = ""
    coverage: float = 0.0
    reason: str = "single hop"
    # The scalar stays the first choice for older callers. A second choice
    # is possible only on the post-Wiki pass (ready_wiki explicitly supplied).
    realtime_queries: tuple[str, ...] = ()
    trusted_followup: bool = False
    hidden_wiki_hits: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Need:
    anchor: str
    predicate: str
    kind: str
    source: int | None = None  # None: independent operand, -1: ready article

    @property
    def search(self) -> str:
        return f'"{self.anchor}" {self.predicate}'


_QUOTE = re.compile(r'["“]([^"“”]+)["”]')
_ROLE = (r"author|manager|coach|founder|owner|leader|spouse|artist|writer|director|wife|husband|player|"
         r"captain|son|daughter|parent|composer|creator|mother|father|designer|sister|brother|winner|actor|"
         r"actress|producer|singer|vocalist|architect|inventor|developer|governor|mayor|president|minister")
_CHAIN = re.compile(rf"\b(?:{_ROLE}|headquarters|birthplace|capital|hometown|school) (?:of|who|that|from|for)\b", re.I)
_COMPARE = re.compile(
    r"\b(?:difference\w*|compar\w+|vs|versus|ratio|sum|average|combin\w+|total of|in common|divide|"
    r"multiply|subtract\w*|add|both|shared?|taller|older|more \w+ than|bigger|shorter|fewer|further|"
    r"total (?:population|area|height|length|mass|weight|capacity)|more populous|"
    r"younger|longer|higher|larger|smaller|lower|earlier|closer|greater|less|halfway|each other|"
    r"same \w+ (?:as|with)|how (?:many \w+|long) (?:before|after)|years apart|longest|youngest|shortest|oldest)\b", re.I)
_TIME = re.compile(
    r"\b(?:(?:same|following|previous|next) (?:year|decade|day|month|season|time|date)|"
    r"(?:years?|days?|months?|weeks?|seasons?|time|hours?) (?:after|before|later|earlier|prior|in which|when|that)|"
    r"(?:after|before|during) the (?:death|birth|release|founding|presidency|election|reign|start|end)|"
    r"on the (?:day|date)|at the time)\b", re.I)
_ALSO = re.compile(r"\b(?:is|was|who|that) also\b\s*", re.I)
_ALIAS = re.compile(r"\b(?:same name|name[ds]? (?:as|after)|shares? (?:its |the |a )?name|alias|namesake|"
                    r"other name|letters of|anagram|code of|also called)\b", re.I)
_NESTED = re.compile(r"\b(?:of|for|by|in|from|at) (?:the |an? )?(?:[\w-]+ ){1,4}"
                     r"(?:that|who|whose|where|which|attended by|named after|played by)\b", re.I)
_CLUE = re.compile(r"\b(?:the same|of the (?:person|company|country|city|state|team|band|man|woman|first|second|"
                   r"last|only|winner|university|town|club|school)|(?:was|is) also|how old|how (?:many|much) "
                   r"(?:more|fewer|less|larger|higher)|would|rounded|chronological|(?:was|were) both|"
                   r"the (?:\w+ )?(?:that|who|where) (?:won|played|served|made)|shares?|shared|went on to)\b", re.I)
_TARGET = re.compile(r"\b(?:how (?:old|much|long|many)|by how|number of|what percentage|would|what [\w -]+ "
                     r"(?:has|had|was|is) the|which \w+ (?:that|who))\b", re.I)
_TABLE = re.compile(r"\b(?:how many|top \d|every|which (?:of|two)|total|list|oldest|largest|youngest|best|"
                    r"most|least|longest|highest|fastest|rank|lowest|smallest|second|percentage|average|combined)\b", re.I)


_CAP = r"[A-ZÀ-ÖØ-Þ][\w'’.-]*"
_NAME = rf"{_CAP}(?:(?<!['’]s)(?<![a-z]\.) (?:of the |of |for |de la |de |van |von |& )?(?:{_CAP}|\d{{1,3}}\b)){{0,7}}"
_SPAN = re.compile(rf"(?<![\w'’])(?:\d{{4}}(?:[–-]\d{{2,4}})? )?{_NAME}")
_LEAD = re.compile(r"^(?:(?:What|How|Who|Whose|Which|Why|From|Where|To|When|A|The|As|Based|On|Give|Please|"
                   r"An|In|Of|By|This|If|For|According|Concerning|After|Consider|Before|Name|Can|Is|I|During|At|"
                   r"With|Was|Find|There|My|Born|His|Her|Then|Did|It|He|She|They|Their|And|Or|Using|List|"
                   r"Compare|Between|Former|President|Sir|Dr\.?|Use|Round|Both)(?: |$))+")
_GENERIC = re.compile(rf"(?:{_ROLE}|[\d\W_]+|bc|ce|ad|kg|km|lb|mph|miles?|kilograms?|met(?:er|re)s?|"
                      r"university|college|school|state|academy|awards?|city|country|kingdom|silver|gold|bronze|"
                      r"team|club|film|book|company|first|last|second|population|height|mass|age|year|years|"
                      r"smartphones?|history|phones?|computers?|technology|music|television|sports?|science|"
                      r"geography|culture|business|industry|organization|organisation|corporation|brand|products?|"
                      r"date|time|birthplace|capital|headquarters|location|town|village|world|people|person|"
                      r"man|woman|unknown|none|null|anonymous|various|wikipedia|archive|overview|list|"
                      r"movie|novel|series|television series|video game|song|album|software|hardware|internet|"
                      r"head office|group|government|businessman|market|society|information|news|media|"
                      r"event|place|continent|language|region|county|province|director general|film director|"
                      r"official website|not available|unknown person|not known|n/a|tbd|name|nationality|"
                      r"u\.?s\.? president|prime minister|(?:the )?united states(?: of america)?)", re.I)
_MONTH = re.compile(r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
                    r"Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)(?: \d+)?$")
_METRIC = re.compile(r"\b(?:budget|population|height|launch mass|mass|weight|area|length|birthplace|capacity|net worth|"
                     r"distance|duration|running time|runtime|coronation|pages|salary|total deaths|races?|medals?|"
                     r"points|games|chapters|books?|goals?|release date|birth date|speed|elevation|altitude|"
                     r"populations|heights|lengths|elevations|areas|width|depth|attendance|fertility rate)\b", re.I)
_YEAR = re.compile(r"\b(?:1\d{3}|20\d\d)\b")
_FILLER = content.STOP | set("name called title give answer tell exact date old person first last each total number "
                            "received difference nearest rounded amount former every after before between based "
                            "according consider please known times second full another during he she his her".split())


def _keys(s: str, limit: int = 8) -> str:
    words = (w for w in re.findall(r"\w+(?:[.’'–-]\w+)*", s) if w.lower() not in _FILLER and len(w) > 1)
    return " ".join(list(dict.fromkeys(words))[:limit])


def _valid_title(s: str) -> bool:
    return (2 <= len(s) <= 80 and not re.search(r'[\x00-\x1f\x7f|:<>#{}\[\]"]', s)
            and not _GENERIC.fullmatch(s.removeprefix("The ")) and not _MONTH.match(s) and any(c.isalpha() for c in s))


def _names(q: str) -> list[str]:
    """Keep surface forms and order, including initials and coordinated numbers."""
    result: dict[str, str] = {}
    for m in re.finditer(rf'{_QUOTE.pattern}|{_SPAN.pattern}|(?<= )\d{{1,3}}\b', q):
        name = m[1] or _LEAD.sub("", m[0])
        name = re.sub(r"['’]s?$", "", name.strip(" ,.;?!"))
        if name.isdigit() and result and re.search(r"(?:,|\band|\bor)\s*$", q[:m.start()]):
            last = result[next(reversed(result))]
            if re.search(r" \d{1,3}$", last):
                name = last.rsplit(" ", 1)[0] + " " + name
        if _valid_title(name):
            result.setdefault(name.lower(), name)
    names = list(result.values())
    if len(names) >= 2 and re.search(r"\b(?:brothers|sisters|siblings|twins|born|ages?|older|younger|birth|parents)\b", q, re.I):
        # Restrict surname expansion to person comparisons.
        for i, (a, b) in enumerate(zip(names, names[1:])):
            if " " not in a and len(b.split()) == 2 and f"{a} and {b}" in q:
                names[i] = a + " " + b.split()[-1]
    return names


def _metric(q: str) -> str:
    if m := _METRIC.search(_QUOTE.sub("", q)):
        value = m[0].lower()
        return value[:-1] if value in {"populations", "heights", "lengths", "elevations", "areas"} else value
    if re.search(r"\b(?:how old|older|younger|oldest|youngest|born|birth|ages?)\b", q, re.I):
        return "date of birth"
    if re.search(r"\b(?:died|death|passed away)\b", q, re.I):
        return "date of death"
    if re.search(r"\b(?:taller|shorter|tallest)\b", q, re.I):
        return "height"
    if re.search(r"\b(?:higher|highest)\b", q, re.I):
        return "elevation"
    if re.search(r"\b(?:longer|longest)\b", q, re.I):
        return "length"
    if re.search(r"\b(?:more populous|more people|more inhabitants)\b", q, re.I):
        return "population"
    return ""


_OFFSET = re.compile(r"\b(one|two|three|four|five|six|seven|eight|nine|ten|\d{1,2}) years? (before|after) (\d{4})\b", re.I)
_THRESHOLD = re.compile(r"\b(over|more than|at least|under|less than|at most) (\d{1,9}) (\w+) in (?:the )?"
                        r"(.+?) (?:season|year) (.+)", re.I)
_NEGATIVE = re.compile(r"\b(?:not|never|neither|incorrect|rumored|unknown|unconfirmed)\b", re.I)


def _offset(q: str) -> tuple[str, str] | None:
    if m := _OFFSET.search(q):
        numbers = "zero one two three four five six seven eight nine ten".split()
        delta = int(m[1]) if m[1].isdigit() else numbers.index(m[1].lower())
        return str(int(m[3]) + (-delta if m[2].lower() == "before" else delta)), q[:m.start()]
    return None


@dataclass(frozen=True, slots=True)
class _Selection:
    category: str
    metric: str
    ordinal: int = 1
    ascending: bool = False
    op: str = ""
    cutoff: float = 0.0


@dataclass(frozen=True, slots=True)
class _Step:
    """A literal first lookup and the question to ask of its witnessed value."""

    seed: _Need
    target: str = ""
    event: str = ""
    unit: str = "year"
    shift: int = 0
    qualifier: str = ""
    selection: _Selection | None = None
    via: str = ""


@lru_cache(maxsize=4096)
def _stem(w: str) -> str:
    # Keep role nouns distinct from adjectives (e.g. president vs presidential).
    if w in {"founded", "founding", "established", "establishment"}:
        return "found"
    if w in {"birth", "born"}:
        return "born"
    if w in {"death", "died"}:
        return "died"
    if w in {"win", "won", "winner", "winning"}:
        return "win"
    if w in {"release", "released"}:
        return "release"
    if w in {"play", "played", "playing"}:
        return "play"
    return w.removesuffix("s") if len(w) > 4 and not w.endswith("ss") else w


def _stems(s: str) -> set[str]:
    return {_stem(w) for w in content.tokens(s) if w not in {"date", "year", "years", "first"}}


def _mentions(text: str, name: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I))
