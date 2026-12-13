"""Bounded, local evidence planning. No I/O, generated evidence or recursion.

A structural cue only opens inspection. A second search needs an executable
operand or a witnessed relation, *and* a gap in the local predicate coverage.
Indices always refer to the caller's unsliced primary list, not a filtered copy.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from urllib.parse import unquote

from . import content
from .search import is_query_echo_spam
from .urls import URLRejected, normalize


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


@dataclass(slots=True)
class _Doc:
    rank: int
    title: str
    body: str
    low: str
    wiki_key: str = ""

    def clauses(self) -> Iterator[str]:
        return _clauses(self.body)


def _clauses(body: str) -> Iterator[str]:
    for s in re.split(r"\n+|[;.!](?<!\b[A-Z]\.)\s+|(?<=\?)\s+", body):
        if s:
            yield s


_Exclude = Callable[[str], bool]
_Mirror = Callable[[str, str, str], bool]
_MIRROR = ("huggingface.co", "kaggle.com", "artificialanalysis.ai", "benchmark_results", "benchmark dataset",
           "dataset questions", "dataset answers", "/dataset/", "/datasets/", "/benchmark/", "/benchmarks/",
           "/eval/", "/evals/", "wiki____")


def _norm(s: str) -> str:
    return " ".join(content.WORD.findall(s.lower().replace("_", " ")))


def _documents(query: str, rows: list[dict], ready: list[dict] | None = None,
               excluded: _Exclude | None = None, mirror: _Mirror | None = None, *,
               full_wiki: bool = False) -> Iterator[_Doc]:
    echo = _norm(query)
    guards = sorted(set(echo.split()), key=len, reverse=True)[:4]
    for i, row in enumerate(rows[:15] + (ready or [])):
        url = row.get("url") or row.get("canonical_url") or ""
        canon = row.get("canonical_url") or url
        title = row.get("wiki_title") or row.get("title") or ""
        if not url or row.get("wiki_disambig") or "(disambiguation)" in title.lower():
            continue
        if excluded and (excluded(url) or canon != url and excluded(canon)):
            continue
        try:
            if is_query_echo_spam(canon, title, query):
                continue
        except ValueError:  # malformed URL, not a source
            continue
        if mirror and mirror(canon, title, query):
            continue
        rank = i if i < min(15, len(rows)) else -1
        article = (row.get("full_text") or "")[:64000] if full_wiki and (rank == -1 or row.get("wiki_title")) else ""
        fields = (row.get("snippet"), row.get("description") if full_wiki else None, *(row.get("excerpts") or []))
        body = "\n".join(dict.fromkeys(x for x in fields if x and x.strip()))
        if not body and not article:
            continue
        low = (body + "\n" + article).lower() if article else body.lower()
        meta = (unquote(url + " " + canon) + " " + title + " " + (row.get("title") or "")).lower()
        if any(marker in meta or marker in low for marker in _MIRROR):
            continue
        if echo and all(g in low or g in meta for g in guards) and echo in _norm(meta + " " + low):
            continue
        if body:
            yield _Doc(rank, title, body, body.lower() if article else low)
        # Separate the article so a snippet and an unrelated paragraph cannot
        # jointly satisfy a predicate. Both still participate in discovery.
        if article:
            yield _Doc(rank, title, article, article.lower(), _canonical(row) or title)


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


def _season(s: str) -> str:
    return re.sub(r"(\d{4})[–-](?:19|20)(\d\d)", r"\1–\2", s).replace("-", "–").lower()


def _roster(m: re.Match[str], docs: list[_Doc]) -> list[_Need]:
    """Read the named measure column, not the first plausible number in a row."""
    op, n, unit, competition, rest = m.groups()
    cutoff = int(n)
    event = _season(competition)
    tail = _keys(re.split(r",? as of\b", rest, flags=re.I)[0]).removeprefix("went ")
    found: dict[str, _Need] = {}
    for d in docs:
        if unit.lower() not in d.low:
            continue
        person = value = -1
        context = _season(d.title)
        for line in d.body.splitlines():
            if "|" not in line:
                person = value = -1
                if _YEAR.search(line) or line.startswith("#"):
                    context = _season(line)
                continue
            cells = [c.strip(" *") for c in line.strip().strip("|").split("|")]
            headers = [c.lower() for c in cells]
            if unit.lower() in headers:
                value = headers.index(unit.lower())
                labels = {"name", "player", "athlete", "team", "participant"}
                person = next((j for j, h in enumerate(headers) if h in labels), -1)
                continue
            if (event not in context or person < 0 or len(cells) <= max(person, value)
                    or not re.fullmatch(r"\d{1,9}", cells[value])):
                continue
            score, name = int(cells[value]), cells[person]
            qualifies = {"at least": score >= cutoff, "at most": score <= cutoff, "under": score < cutoff,
                         "less than": score < cutoff}.get(op.lower(), score > cutoff)
            if qualifies and _valid_title(name) and tail:
                found.setdefault(name, _Need(name, tail, "roster", d.rank))
    return list(found.values())[:4]


def _temporal(q: str, docs: list[_Doc]) -> _Need | None:
    if boundary := re.search(r" after the (death|birth|release|election|assassination) of (.+?)\?*$", q, re.I):
        event, name = boundary.groups()
        for d in docs:
            if name.lower() not in d.low:
                continue
            for line in d.clauses():
                if _mentions(line, name) and _mentions(line, event) and not _NEGATIVE.search(line):
                    years = _YEAR.findall(line)
                    if len(years) == 1:
                        return _Need(years[0], _keys(q[:boundary.start()]), "boundary", d.rank)
    ask = re.search(r"\b(?:when|(?:in )?the (?:same )?(?:month|year|season|day) (?:that|as)) (.{10,})", q[5:], re.I)
    if not ask:
        return None
    tail, clue = _keys(q[:5 + ask.start()]), ask[1]
    names = [s.lower() for s in _names(clue) if len(s) >= 4]
    terms = _stems(clue)
    actions = terms - _stems(" ".join(names))
    if not names or not actions or len(terms) < 3 or len(tail.split()) < 2:
        return None
    best, score = None, 0.0
    for d in docs:
        if not any(x in d.low or x in d.title.lower() for x in names):
            continue
        for line in d.clauses():
            for year in _YEAR.finditer(line):
                local = line[max(0, year.start() - 100):year.end() + 100]
                if year[0] in q or not any(
                    _mentions(local, x) or x == d.title.lower() and re.match(r"(?:He|She|They|It)\b", line) for x in names
                ) or _NEGATIVE.search(local):
                    continue
                matches = terms & _stems(local)
                fraction = len(matches) / len(terms)
                if actions & matches and fraction >= .62 and fraction > score:
                    best, score = _Need(year[0], tail, "year", d.rank), fraction
    return best


_INST = re.compile(r"\b(?:University|College|School|Institute)\b")
_PRESS = re.compile(r"\b(?:Times|Press|Journal|Herald|Post|News|Tribune|Magazine|Gazette|Review)\b")
_LOCATION = re.compile(rf"\b(?i:start(?:ed|s)?(?: from| in)?|town of|city of|hosted (?:by|in)|village of|held in|"
                       rf"took place in|began in|based in|located in) ({_CAP}(?: {_CAP}){{0,2}})")
_RELATION = re.compile(rf'\b({_ROLE}) of (?:the )?(?:(?:book|film|novel|movie|show|song|series|team) )?["“]?', re.I)


def _role_need(q: str, names: list[str], docs: list[_Doc]) -> _Need | None:
    for role in _RELATION.finditer(q):
        rest = q[role.end():]
        subject = next((a for a in names if rest.lower().startswith(a)), None)
        if not subject:
            continue
        before, after = q[:role.start()], rest[len(subject):].lstrip('"” ')
        date = re.match(r"(?:in |from )?(\d{4})\b", after)
        if date:
            after = after[date.end():]
        tail = _keys(after) or _keys(before)
        if re.search(r"\b(?:born|birthplace)\b", q, re.I):
            tail = "date of birth" if re.search(r"\b(?:year|when)\b", q, re.I) else "birthplace"
        if not tail:
            continue
        field = re.compile(rf"\b(?i:{role[1]})\s*[:=–-]\s*({_NAME})")
        for d in docs:
            if role[1].lower() not in d.low or subject not in d.low and subject not in d.title.lower():
                continue
            for m in field.finditer(d.body):
                lines = d.body[:m.start()].split("\n")
                prefix = re.split(r"[.!?;] +", lines[-1])[-1].lower()
                if subject not in d.title.lower() and subject not in prefix:
                    continue
                if date:
                    # The nearest year/heading wins over a year elsewhere in the page.
                    years = _YEAR.findall(prefix) or _YEAR.findall(" ".join(lines[-2:-1])) or _YEAR.findall(d.title)
                    if not years or years[-1] != date[1]:
                        continue
                name = m[1].rstrip(".")
                if _valid_title(name) and name.lower() not in q.lower() and not _NEGATIVE.search(prefix):
                    return _Need(name, tail, "role", d.rank)
    return None


def _bind(q: str, docs: list[_Doc], *, allow_time: bool = True) -> list[_Need]:
    """Each branch needs a subject with the field, clause, row or exact page title."""
    if m := _THRESHOLD.search(q):
        return _roster(m, docs)
    if allow_time and (need := _temporal(q, docs)):
        return [need]
    original_names = _names(q)
    names = [n.lower() for n in original_names if len(n) >= 4]
    if need := _role_need(q, names, docs):
        return [need]
    dates = _YEAR.findall(q)
    founded = re.search(r"\b(?:founded|established|founding)\b", q, re.I)
    institution = founded and re.search(r"\b(?:university|college|school|institute|institution)\b", q, re.I)
    quote = founded and re.search(r"\b(?:publication|paper|newspaper|journal)\b", q, re.I) and _QUOTE.search(q)
    kin = re.search(r"\b(?:his|her|their) (uncle|aunt|sister|brother|son|father|wife|husband|daughter|mother)\b", q, re.I)
    offset = _offset(q)
    mark = re.search(r"\bwhose (\w+)(?: was)? (?:adopted|set|recorded|established|founded) "
                     r"([A-Za-z]+ \d{1,2}, \d{4}), (.+)", q, re.I)
    record = re.search(r"\bwhere the most (\w+ \w+).{0,45} (?:in|at) a single ([\w ]+)", q, re.I)
    alias = re.search(r"\b(?:name (?:with|as)|also called|named after) (.+)", q, re.I)
    place = re.search(r"\b(?:city|town|place|village|country|capital|state|county|location)\b", q, re.I)
    if not any((mark, record, offset, quote, institution, kin, place, alias)):
        return []
    for d in docs:
        title = d.title.split(" - ")[0]
        if mark and mark[1].lower() in d.title.lower() and mark[2] in d.body:
            for line in d.body.splitlines():
                if line.strip().startswith("|") and mark[2] in line:
                    name = line.strip(" |*").split("|")[0].strip()
                    if _valid_title(name):
                        return [_Need(name, _keys(mark[3], 7), "row", d.rank)]
        if record and "most " + record[1].lower() in d.low:
            event = _stems(record[2]) - {"game", "event", "season"}
            for line in d.clauses():
                if ("most " + record[1].lower() in line.lower() and "single" in line.lower()
                        and event <= _stems(line) and len(years := _YEAR.findall(line)) == 1):
                    return [_Need(years[0], _keys(q[:record.start()].split(",")[-1]), "record", d.rank)]
        if offset and offset[0] in d.body and re.search(r"\bnominations?\b", q, re.I):
            category = re.search(r"\bfor (best [\w ]+)$", offset[1].strip(), re.I)
            for line in d.body.splitlines():
                if (re.search(rf"\b{offset[0]}\b.{{0,45}}\b(?:winner|won)\b", line, re.I)
                        and (not category or category[1].lower() in line.lower()) and not _NEGATIVE.search(line)
                        and _SPAN.fullmatch(title) and 2 <= len(title.split()) <= 4):
                    attr = re.search(r"(?:total |many (?:total )?)(.{2,45}?nominations?)\b", q, re.I)
                    return [_Need(title, attr[1] if attr else "nominations", "award", d.rank)]
        if quote and len(quote[1]) >= 16 and quote[1].lower().rstrip(".") in d.low:
            for line in d.clauses():
                if quote[1].lower().rstrip(".") in line.lower():
                    for x in _names(line):
                        if _PRESS.search(x) and x.lower() not in q.lower():
                            return [_Need(x, "founded first publication", "publication", d.rank)]
        anchors = [a for a in names if a in d.low or a in d.title.lower()]
        if not anchors:
            continue
        if institution and _INST.search(d.body):
            for line in d.clauses():
                if (_INST.search(line) and not _NEGATIVE.search(line) and any(a in line.lower() for a in anchors)
                        and re.search(r"\b(?:gave|award\w*|honor\w*|doctorate|degree|attend\w*|graduat\w*|studied|"
                                      r"teach\w*|taught)\b", line, re.I)):
                    for x in _names(line):
                        if _INST.search(x) and len(x.split()) >= 2 and x.lower() not in q.lower():
                            return [_Need(x, "founded established year", "institution", d.rank)]
        if kin and f"({kin[1].lower()})" in d.low and re.search(r"\b(?:served|tenure)\b", q, re.I):
            # A kinship field belongs to its subject's profile, not arbitrary nearby dates.
            if _SPAN.fullmatch(title) and title.split()[-1].lower() in d.low and (not dates or any(y in d.body for y in dates)):
                if m := re.search(rf"(?:Relatives|Family): [^\n]*?({_CAP} {_CAP}) \({kin[1]}\)", d.body):
                    subject = next(a for a in original_names if a.lower() in anchors)
                    return [_Need(m[1], subject + " years served", "relative", d.rank)]
        if place and ("population" in q.lower() or "coordinates" in q.lower() or _CHAIN.search(q)):
            tail = ("population " + " ".join(dates)).strip() if "population" in q.lower() else _keys(
                re.split(r"\b(?:that|which|where)\b", q, maxsplit=1, flags=re.I)[0])
            for line in d.clauses():
                if (m := _LOCATION.search(line)) and tail and not _NEGATIVE.search(line):
                    local = line[max(0, m.start() - 140):m.end() + 140].lower()
                    implicit = re.match(r"(?:It|Currently,|The \w+ is)\b", line)
                    if (any(a in local or a == title.lower() and implicit for a in anchors)
                            and m[1].lower() not in q.lower()):
                        return [_Need(m[1].rstrip("."), tail, "place", d.rank)]
        if alias and (m := re.fullmatch(r"(.+?) \(([^()]+)\)", title)):
            if any(a in m[2].lower() for a in anchors) and _valid_title(m[1]) and _keys(alias[1]):
                return [_Need(m[1], _keys(alias[1]), "homonym", d.rank)]
    return []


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


# A field is scoped either by an exact article title or by a keyed table row.
# Links supply surface text, never free-standing evidence of a relationship.
_LINK = re.compile(r"\[\[([^\[\]|]+)(?:\|([^\[\]]+))?\]\]|\[([^\]\n]+)\]\([^)]+\)")


def _plain(s: str) -> str:
    return _LINK.sub(lambda m: m[2] or m[1] or m[3], s).replace("**", "").strip(" *|\t")


def _table_rows(doc: _Doc) -> Iterator[tuple[str, dict[str, str]]]:
    headers = []
    context = doc.title
    for line in doc.body.splitlines():
        if "|" not in line:
            headers = []
            if line.startswith("#"):
                context = doc.title + " " + line.strip("# ")
            continue
        cells = [_plain(x) for x in _plain(line).split("|")]
        if all(re.fullmatch(r"[: -]*", c) for c in cells):
            continue
        if not headers:
            headers = [x.lower().replace("_", " ") for x in cells]
        elif len(cells) == len(headers):
            yield context, dict(zip(headers, cells))


def _facts(seed: _Need, doc: _Doc, field: str) -> Iterator[tuple[bool, str]]:
    """Yield scoped field values or single clauses, without cross-row joins."""
    subject = seed.anchor.lower()
    page = doc.title.lower().removesuffix(" - wikipedia") == subject
    if not page and subject not in doc.low:
        return
    if "|" in doc.body:
        for _, row in _table_rows(doc):
            keys = {"name", "title", "film", "work", "book", "novel", "song", "event", "treaty", "product", "company",
                    "organization", "team", "club", "person", "artist", "player", "country", "state", "city"}
            if any(k in keys and v.casefold() == seed.anchor.casefold() for k, v in row.items()):
                for header, value in row.items():
                    if re.fullmatch(field, header, re.I) and not _NEGATIVE.search(value):
                        yield True, value
    # Most of a long article cannot be a field or mention this subject.
    # Split sentences only on lines that may actually yield a witness.
    lines = (s for s in doc.body.splitlines() if subject in s.lower()
             or page and re.search(r"[:=|–-]", s[:56]))
    for raw in _clauses("\n".join(lines)):
        if subject not in raw.lower() and not (page and re.search(r"[:=|–-]", raw[:56])):
            continue
        line = _plain(raw).replace("_", " ")
        if not line or _NEGATIVE.search(line) or line.endswith("?"):
            continue
        if page and (m := re.match(rf"^(?:{field})\s*[:=|–-]+\s*(.+)", line, re.I)):
            yield True, m[1]
        elif "|" not in line and subject in line.lower() and _mentions(line, seed.anchor):
            yield False, line


# Field names / verbs are deliberately asymmetric. "Acme owns Harbor" does
# not imply that Acme is a product of Harbor.
_RELATIONS = {
    "founder": ("founders?|founder\\(s\\)|founded by", "founded|established"),
    "author": ("authors?|written by|writer", "wrote|written|authored"),
    "writer": ("writer|written by|author", "wrote|written|authored"),
    "director": ("directors?|directed by", "directed"),
    "inventor": ("inventors?|invented by", "invented"),
    "creator": ("creators?|created by", "created"),
    "designer": ("designers?|designed by", "designed"),
    "developer": ("developers?|developed by", "developed"),
    "manufacturer": ("manufacturer|manufactured by|maker", "manufactures?|manufactured|made|makes"),
    "producer": ("producer|produced by", "produced|produces"),
    "owner": ("owner|owned by|parent company", "owned|owns"),
    "publisher": ("publisher|published by", "published"),
    "actor": ("actor|portrayed by|played by", "portrayed|played"),
    "headquarters": ("headquarters|head office|headquarters location|hq location city|location city", ""),
    "birthplace": ("birthplace|birth place|place of birth", ""),
    "wife": ("wife|spouse", ""),
    "husband": ("husband|spouse", ""),
    "spouse": ("wife|husband|spouse", ""),
}


def _relation_value(seed: _Need, docs: list[_Doc]) -> tuple[str, int] | None:
    role = seed.predicate
    field, verb = _RELATIONS.get(role, (re.escape(role), ""))
    subject = re.escape(seed.anchor)
    patterns = [rf"(?:{field}) of (?:the )?{subject} (?:was|is)",
                rf"{subject}['’]s (?:{field}) (?:was|is|are|were)",
                rf"{subject}\s*[:,–-]\s*(?:{field})\s*[:=–-]"]
    if verb:
        patterns.append(rf"{subject} (?:was |is )?(?:{verb})(?: (?:in|on) [\w ,]{{1,30}}?)? by")
    if role == "headquarters":
        patterns += [rf"{subject} (?:is |was )?(?:based|headquartered) in",
                     rf"(?:{field}) of {subject} (?:are|is|was|were) (?:located )?in",
                     rf"{subject} (?:has|had) its headquarters in"]
    if role == "birthplace":
        patterns.append(rf"{subject} (?:was )?born in")
    if role in {"city", "country", "town", "state", "village", "province", "place"}:
        patterns.append(rf"{subject} (?:is |was )?(?:located|situated) in")
    direct = re.compile(rf"\b(?i:{'|'.join(patterns)}) (.+)")
    inverse = re.compile(rf"({_NAME}) (?i:(?:{verb}) (?:the )?{subject}|"
                         rf"(?:is|was) the (?:{field}) of (?:the )?{subject})\b")
    found = {}
    for doc in docs:
        for scoped, line in _facts(seed, doc, field):
            if not scoped:
                if m := direct.search(line):
                    line = m[1]
                elif m := inverse.search(line):
                    if re.search(r"(?:\band|\bor|&)\s*$", line[:m.start()], re.I):
                        continue
                    line = m[1]
                else:
                    continue
            if re.search(r"\s(?:and|or|&)\s|[;/]", line):
                continue
            if role in {"author", "writer", "founder", "director", "inventor"} and re.search(r",\s+[A-Z]", line):
                continue
            if match := _SPAN.match(line.strip(" '\"")):
                value = match[0].rstrip(".")
                if _literal(value) and value.lower() != seed.anchor.lower():
                    found.setdefault(value, doc.rank)
    return next(iter(found.items())) if len(found) == 1 else None


_MONTHS = "January February March April May June July August September October November December".split()
_FULL_DATE = re.compile(r"\b(?:(\d{4})-(\d\d)-(\d\d)|(?:(\d{1,2}) )?([A-Z][a-z]+)\.? "
                        r"(?:(\d{1,2})(?:st|nd|rd|th)?,? )?(\d{4}))\b")


def _calendar_value(line: str, step: _Step) -> str | None:
    years = set(_YEAR.findall(line))
    if len(years) != 1:
        return None
    year = int(years.pop())
    if step.unit in {"year", "season", "time"}:
        return str(year + step.shift)
    m = _FULL_DATE.search(line)
    if not m:
        return None
    if m[1]:
        month, day = int(m[2]), int(m[3])
    else:
        month = next((i for i, name in enumerate(_MONTHS, 1) if name.startswith(m[5]) and len(m[5]) >= 3), 0)
        day = int(m[4] or m[6] or 0)
    if not 1 <= month <= 12:
        return None
    if step.unit == "month":
        y, idx = divmod(month - 1 + step.shift, 12)
        return f"{_MONTHS[idx]} {year + y}"
    try:
        value = date(year, month, day) + timedelta(days=step.shift * (7 if step.unit == "week" else 1))
    except ValueError:
        return None
    return f"{_MONTHS[value.month - 1]} {value.day}, {value.year}"


def _event_value(step: _Step, docs: list[_Doc]) -> tuple[str, int] | None:
    seed = step.seed
    field = _EVENTS[step.event]
    subject = re.escape(seed.anchor)
    event = re.compile(rf"\b(?:{subject}(?:['’]s)?(?: (?:was|were|is|had|has|first|officially|originally)){{0,3}} "
                       rf"(?:{field})|(?:{field}) (?:of|by) (?:the )?{subject})\b", re.I)
    found = {}
    for doc in docs:
        for scoped, line in _facts(seed, doc, field):
            if not scoped:
                if not (match := event.search(line)):
                    continue
                # Do not borrow the only year from a different coordinated
                # clause. A trailing effective date can coexist with signing.
                before = line[max(0, match.start() - 32):match.start()]
                after = re.split(r",? (?:and|but|while|whereas|although|then|before|after)\b",
                                 line[match.end():match.end() + 110], maxsplit=1, flags=re.I)[0]
                line = before + match[0] + after
                line = re.sub(subject, "", line, flags=re.I)
            if not _stems(step.qualifier) <= _stems(line) or (
                step.qualifier.startswith("first ") and not _mentions(line, "first")
            ):
                continue
            if value := _calendar_value(line, step):
                found.setdefault(value, doc.rank)
    return next(iter(found.items())) if len(found) == 1 else None


def _amount(text: str) -> float | None:
    m = re.match(r"^(\d[\d,]*(?:\.\d+)?)\s*(billion|million|thousand)?\b", text, re.I)
    if not m:
        return None
    return float(m[1].replace(",", "")) * {"billion": 1e9, "million": 1e6, "thousand": 1e3}.get(
        (m[2] or "").lower(), 1)


def _ranked(step: _Step, docs: list[_Doc]) -> list[_Need]:
    selection = step.selection
    assert selection is not None
    category, metric = selection.category, selection.metric
    label = {"cities": "city", "countries": "country", "companies": "company",
             "universities": "university"}.get(category, category.removesuffix("s"))
    op, cutoff, ordinal = selection.op, selection.cutoff, selection.ordinal
    years = set(_YEAR.findall(step.seed.predicate))
    scope = step.seed.anchor
    for doc in docs:
        ranked = {}
        qualified = []
        for context, row in _table_rows(doc):
            if scope != category and not _mentions(context, scope):
                continue
            if label not in row and not _mentions(context, category):
                continue
            name = row.get(label) or row.get("name") or ""
            if not _literal(name):
                continue
            column = next((key for key in row if _mentions(key, metric)
                           and (not years or years <= set(_YEAR.findall(key) or _YEAR.findall(context)))), None)
            value = _amount(row[column]) if column else None
            if op:
                if value is None:
                    continue
                if {"under": value < cutoff, "below": value < cutoff, "less than": value < cutoff,
                    "at most": value <= cutoff, "at least": value >= cutoff}.get(op, value > cutoff):
                    qualified.append(name)
            elif metric == "rank" or value is None and _mentions(context, metric):
                if years and not years <= set(_YEAR.findall(context)):
                    continue
                pos = row.get("rank") or row.get("position") or row.get("#") or row.get("no.") or ""
                if re.fullmatch(rf"{ordinal}(?:st|nd|rd|th)?", pos, re.I):
                    qualified.append(name)
            elif value is not None:
                ranked[name] = value
        if ranked and 1 <= ordinal <= len(ranked) and len(ranked) > 1:
            selected = sorted(ranked.values(), reverse=not selection.ascending)[ordinal - 1]
            qualified = [k for k, v in ranked.items() if v == selected]
        if qualified:
            kind = "roster" if op or len(qualified) > 1 else "rank"
            return [_Need(name, step.target, kind, doc.rank) for name in dict.fromkeys(qualified)][:4]
    return []


def _resolve(steps: list[_Step], docs: list[_Doc]) -> list[_Need]:
    """A hidden operand is never silently replaced by its named subject."""
    needs = []
    for step in steps:
        seed = step.seed
        if seed.kind == "ranking":
            return _ranked(step, docs)
        if seed.kind == "pair":
            needs.append(seed)
            continue
        if seed.kind == "event":
            fact = _event_value(step, docs)
            kind = "year" if step.unit in {"year", "season", "time"} else "date"
        else:
            fact = _relation_value(seed, docs)
            kind = "relation"
        if not fact:
            return []
        name, source = fact
        if step.via:
            interim = _Need(name, step.via, kind, source)
            if not (next_fact := _relation_value(interim, docs)):
                return [interim]
            name, source = next_fact
        needs.append(_Need(name, step.target, kind, source))
    return needs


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


_DATE = re.compile(r"\b(?:founded|established|born|died|served|tenure|released|inception|date|year)\b", re.I)
_NUMBER = re.compile(r"\b(?:population|count|number|nominations|percent|coordinates|age|length|height|mass|budget|area|"
                     r"elevation|altitude|width|depth|capacity|speed|duration|runtime|running time)\b", re.I)


def _coverage(need: _Need, doc: _Doc, *, verify: bool = False) -> float:
    """Max over local windows; never union words across rows or remote hits."""
    anchor, tail = need.anchor.lower(), need.predicate
    page = doc.title.lower().removesuffix(" - wikipedia") == anchor
    if not page and anchor not in doc.low:
        return 0.0
    predicate = _stems(tail)
    if "found" in predicate:
        predicate.discard("publication")  # alternative wording, not another requested fact
    if not predicate:
        return 0.0
    numbers = set(re.findall(r"\b\d+\b", tail))
    best = 0.0
    units = doc.clauses() if verify else (doc.body,)
    for unit in units:
        for start in range(0, len(unit), 190):
            end = start + 390
            window = unit[start:end].lower().replace("_", " ")  # Wiki infobox keys
            # A cut token is not a match for a shorter word (e.g. president/ial).
            if end < len(unit) and unit[end].isalnum() and window[-1].isalnum():
                window = window.rstrip("0123456789abcdefghijklmnopqrstuvwxyz")
            if start and unit[start - 1].isalnum():
                window = re.sub(r"^\w+", "", window)
            if not page and (anchor not in window or not re.search(rf"(?<!\w){re.escape(anchor)}(?!\w)", window)):
                continue
            if verify and (_NEGATIVE.search(window) or window.rstrip().endswith("?")):
                continue
            if verify and anchor not in window and not re.match(
                r"(?:[-*|# ]*(?:founded|established|born|died|population|coordinates|author|launch mass|height|"
                r"area|budget|mass|total deaths|spouse|birth name|native to|birth date|date of birth|birthplace|"
                r"elevation|length|capacity|nationality|occupation|capital|river|mayor|founder|director|headquarters)\b|"
                r"(?:it|he|she|they|the (?:university|institution|city|town|village|team|club))\b)", window
            ):
                continue
            if numbers and not numbers <= set(re.findall(r"\b\d+\b", window)):
                continue
            if _DATE.search(tail) and not _YEAR.search(window):
                continue
            if _NUMBER.search(tail) and not set(re.findall(r"\b\d+\b", window.replace(anchor, ""))) - numbers:
                continue
            if need.kind == "relative" and not _YEAR.search(window.partition(anchor)[2]):
                continue
            if (need.kind == "record" or re.search(r"\b(?:nations|countries|teams) competed\b", tail, re.I)) and not re.search(
                r"\b(?:\d+ (?:countries|nations|teams)|(?:nations|countries|teams)\D{1,15}\d+)\b", window.replace(anchor, "")
            ):
                continue
            if "teams" in tail and "play" in predicate and not re.search(r"\b(?:teams?|clubs?)\b", window):
                continue
            words = _stems(window)
            if "birthplace" in predicate and "born in " in window:
                words.add("birthplace")
            if "publication" in tail and "first published" in window:
                words.add("found")
            if verify and not (predicate & {"play", "found", "born", "died", "release", "served"}) <= words:
                continue
            if need.kind == "work" and not _stems(tail.removesuffix(" release date")) <= words:
                continue
            if need.kind == "table" and "rank" in window and tail.split()[0].lower() in window:
                return 1.0
            best = max(best, len(predicate & words) / len(predicate))
            if best == 1:
                return best
    return best


def _mentions(text: str, name: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I))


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


def plan_followup(query: str, rows: list[dict], *, ready_wiki: list[dict] | None = None,
                  excluded_fn: _Exclude | None = None, mirror_fn: _Mirror | None = None) -> FollowupPlan:
    """Inspect first-pass evidence before truncation. Call again after the one Wiki batch.

    Callbacks are excluded_fn(url) and mirror_fn(canonical_url, title, query).
    For an independent operand the quoted anchor travels in target_predicate,
    not bridge_entity, so a question span never masquerades as a discovered fact.
    """
    if not is_multihop_query(query):
        return FollowupPlan()
    plan = FollowupPlan(eligible=True, reason="no clean evidence")
    discovery_docs = list(_documents(query, rows, ready_wiki, excluded_fn, mirror_fn, full_wiki=True))
    if not discovery_docs:
        return plan
    visible_docs = list(_documents(query, rows, ready_wiki, excluded_fn, mirror_fn, full_wiki=False))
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
        if need.source is not None and need.source >= 8:
            promotions.add(need.source)
        strict = typed or need.kind in {"clause", "coordinated"}
        coverage, rank = max(((_coverage(need, d, verify=strict), d.rank) for d in visible_docs if d.rank >= 0),
                             key=lambda hit: hit[0], default=(0.0, -1))
        if coverage >= .67 and rank >= 8:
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


def _canonical(row: dict) -> str:
    url = row.get("canonical_url") or row.get("url") or ""
    try:
        return normalize(url)
    except URLRejected:
        return ""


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
