"""Fact resolution: run typed steps against scoped document fields.

A field is read from the subject's own article or from a keyed table row. A
value counts only when it is unique across documents, so a hidden operand is
never guessed.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, timedelta

from .multihop_docs import _clauses, _Doc
from .multihop_plan import _EVENTS, _amount, _literal
from .multihop_types import _NAME, _NEGATIVE, _SPAN, _YEAR, _mentions, _Need, _stems, _Step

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
