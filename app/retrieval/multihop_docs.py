"""First-pass evidence as documents: filtering, first-hop binding and predicate coverage.

``_documents`` turns result rows into ``_Doc`` units, keeping a snippet and its
full article apart. ``_bind`` finds a bridge entity witnessed in those
documents, and ``_coverage`` scores how well one local window answers a need.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import unquote

from . import content
from .multihop_types import (
    _CAP,
    _CHAIN,
    _NAME,
    _NEGATIVE,
    _QUOTE,
    _ROLE,
    _SPAN,
    _THRESHOLD,
    _YEAR,
    _keys,
    _mentions,
    _names,
    _Need,
    _offset,
    _stems,
    _valid_title,
)
from .search import is_query_echo_spam
from .urls import URLRejected, normalize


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
               full_wiki: bool = False, limit: int = 15) -> Iterator[_Doc]:
    echo = _norm(query)
    guards = sorted(set(echo.split()), key=len, reverse=True)[:4]
    primary = rows[:limit]
    for i, row in enumerate(primary + (ready or [])):
        url = row.get("url") or row.get("canonical_url") or ""
        canon = row.get("canonical_url") or url
        title = row.get("wiki_title") or row.get("title") or ""
        if not url or row.get("wiki_disambig") or "(disambiguation)" in title.lower():
            continue
        if excluded and (excluded(url) or canon != url and excluded(canon)):
            continue
        try:
            if is_query_echo_spam(url, title, query):
                continue
        except ValueError:  # malformed URL, not a source
            continue
        if mirror and mirror(url, title, query):
            continue
        rank = i if i < len(primary) else -1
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


def _publication(q: str, doc: _Doc, quote: str) -> _Need | None:
    phrase = quote.lower().rstrip(".")
    for line in doc.clauses():
        if phrase in line.lower():
            for name in _names(line):
                if _PRESS.search(name) and name.lower() not in q.lower():
                    return _Need(name, "founded first publication", "publication", doc.rank)
    return None


def _institution(q: str, d: _Doc, anchors: list[str]) -> _Need | None:
    """The school and its connection to the subject must share a clause."""
    for line in d.clauses():
        if (_INST.search(line) and not _NEGATIVE.search(line) and any(a in line.lower() for a in anchors)
                and re.search(r"\b(?:gave|award\w*|honor\w*|doctorate|degree|attend\w*|graduat\w*|studied|"
                              r"teach\w*|taught)\b", line, re.I)):
            for x in _names(line):
                if _INST.search(x) and len(x.split()) >= 2 and x.lower() not in q.lower():
                    return _Need(x, "founded established year", "institution", d.rank)
    return None


def _award_nomination(q: str, d: _Doc, title: str, offset: tuple[str, str]) -> _Need | None:
    if offset[0] not in d.body or not re.search(r"\bnominations?\b", q, re.I):
        return None
    category = re.search(r"\bfor (best [\w ]+)$", offset[1].strip(), re.I)
    for line in d.body.splitlines():
        if (re.search(rf"\b{offset[0]}\b.{{0,45}}\b(?:winner|won)\b", line, re.I)
                and (not category or category[1].lower() in line.lower()) and not _NEGATIVE.search(line)
                and _SPAN.fullmatch(title) and 2 <= len(title.split()) <= 4):
            attr = re.search(r"(?:total |many (?:total )?)(.{2,45}?nominations?)\b", q, re.I)
            return _Need(title, attr[1] if attr else "nominations", "award", d.rank)
    return None


def _location(q: str, d: _Doc, title: str, anchors: list[str], dates: list[str]) -> _Need | None:
    if not ("population" in q.lower() or "coordinates" in q.lower() or _CHAIN.search(q)):
        return None
    tail = ("population " + " ".join(dates)).strip() if "population" in q.lower() else _keys(
        re.split(r"\b(?:that|which|where)\b", q, maxsplit=1, flags=re.I)[0])
    for line in d.clauses():
        if (m := _LOCATION.search(line)) and tail and not _NEGATIVE.search(line):
            local = line[max(0, m.start() - 140):m.end() + 140].lower()
            implicit = re.match(r"(?:It|Currently,|The \w+ is)\b", line)
            if (any(a in local or a == title.lower() and implicit for a in anchors)
                    and m[1].lower() not in q.lower()):
                return _Need(m[1].rstrip("."), tail, "place", d.rank)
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
        if offset and (need := _award_nomination(q, d, title, offset)):
            return [need]
        if (quote and len(quote[1]) >= 16 and quote[1].lower().rstrip(".") in d.low
                and (need := _publication(q, d, quote[1]))):
            return [need]
        anchors = [a for a in names if a in d.low or a in d.title.lower()]
        if not anchors:
            continue
        if institution and _INST.search(d.body) and (need := _institution(q, d, anchors)):
            return [need]
        if kin and f"({kin[1].lower()})" in d.low and re.search(r"\b(?:served|tenure)\b", q, re.I):
            # A kinship field belongs to its subject's profile, not arbitrary nearby dates.
            if _SPAN.fullmatch(title) and title.split()[-1].lower() in d.low and (not dates or any(y in d.body for y in dates)):
                if m := re.search(rf"(?:Relatives|Family): [^\n]*?({_CAP} {_CAP}) \({kin[1]}\)", d.body):
                    subject = next(a for a in original_names if a.lower() in anchors)
                    return [_Need(m[1], subject + " years served", "relative", d.rank)]
        if place and (need := _location(q, d, title, anchors, dates)):
            return [need]
        if alias and (m := re.fullmatch(r"(.+?) \(([^()]+)\)", title)):
            if any(a in m[2].lower() for a in anchors) and _valid_title(m[1]) and _keys(alias[1]):
                return [_Need(m[1], _keys(alias[1]), "homonym", d.rank)]
    return []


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


def _canonical(row: dict) -> str:
    url = row.get("canonical_url") or row.get("url") or ""
    try:
        return normalize(url)
    except URLRejected:
        return ""
