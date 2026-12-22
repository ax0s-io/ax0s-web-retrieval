"""Structured excerpts for lists, tables, notes and dated releases."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field as data_field

from .content_chunks import _table_header_end, tokens

PLURAL = r"\b(?!does\b|this\b)[a-z][a-z-]{2,}(?<![su])s"
# Require an enumeration operator or a plural interrogative. "Which version",
# "how many", "on the list of", and "does ... list all" are not requests for rows.
ENUM = re.compile(
    r"\b(?:list|enumerate|name|identify|show|give|return|find)\s+(?:me\s+)?(?:all|every|each|both)\b"
    r"|(?:^|[.?!,:;]\s*)(?:please\s+)?(?:enumerate|list)\s+(?!(?:one|a|the (?:first|last|only)|of)\b)"
    r"|\b(?:names?|roster|set|list)\s+of\s+(?:all|every)\b"
    r"|\b(?:which|what)\s+(?:[a-z-]+\s+){0,2}?(?:[a-z-]{2,}(?<!s)s|people|children)\s+(?:are|were|have|do|did|can|qualify|meet|include|belong)\b"
    r"|\b(?:which|what)\s+(?:are|were)\s+(?:the\s+)?(?:[\w.'/-]+\s+){0,4}?" + PLURAL + r"\b"
    # Not "What causes red eyes?" (a verb) or "Which HBO series premiered?" (one of them).
    r"|\b(?:which|what)\s+(?!(?:causes|gets|happens|keeps|makes)\b)(?:[\w.-]+\s+){0,2}?(?!series\b)" + PLURAL + r"\s+(?:[a-z]{2,}ed|support|use|contain|exist)\b"
    r"|^(?:(?:a|the|full|complete)\s+)*list\s+of\s+(?:[\w.'/-]+\s+){0,5}?" + PLURAL + r"\b"
    r"|^(?!(?:are|were|what|which|who|how|can|could|should|do|has|have|will)\b)[^?\n]*" + PLURAL + r"\s+list\s*\??$",
    re.IGNORECASE,
)
SINGULAR = re.compile(
    r"^(?:how (?:many|much)|does|did|is|was|when|where|why|list (?:price|index|length|size|definition))\b|"
    r"\b(?:which|what)\s+(?:status|process|class|address|business|series|version|year|date|time|method|value|one)\b",
    re.IGNORECASE,
)
URL_REQUEST = re.compile(
    r"\b(?:urls?|uris?|links?|hyperlinks?|hrefs?|web[- ]?(?:sites?|address(?:es)?|pages?)|"
    r"(?:internet|site|online) address(?:es)?|domains?|home[- ]?pages?|permalinks?|hostnames?)\b|https?://",
    re.IGNORECASE,
)
VINTAGE = re.compile(
    r"\b(?:in force|revision date|effective date|vintage|superseded|restated)\b",
    re.IGNORECASE,
)
YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
RELEASE = re.compile(
    r"\b(?:effective|issued|revised|release|preliminary|superseded|binding|restated|version|edition)\b",
    re.IGNORECASE,
)


def set_intent(query: str) -> bool:
    query = query.strip()
    return bool(
        ENUM.search(query) and not (SINGULAR.search(query) or URL_REQUEST.search(query))
    )


# Bounded labels; support parentheses in Wiki targets and quoted titles.
LINK = re.compile(
    r"(!?)\[(\\?\[[\w.-]+\\?\]|[^\[\]\n]{0,500})\]\((?:https?://|#|/|\.\.?/)(?:[^()\n]++|\((?:[^()\n]++|\([^()\n]*+\))*+\))*+\)"
)
CITE = re.compile(r"<sup>(\[[\w.-]+\])</sup>")
ROW = re.compile(r"^(?:\||[-*+] |\d+[.)] )")
SCOPE = re.compile(
    r"^(?:\[truncated|\[omitted|\[\^?[\w.-]+\]:|[†‡]\s*|(?:\*{0,2})(?:notes?|exceptions?|scope|correction|continuation|next(?: page)?|warning)s?\s*:\s*|(?:page|entries|rows)\s+\d+)"
    r"|\b(?:withdrawn|revoked|rescinded|superseded|ineligible|no longer valid)\b",
    re.IGNORECASE,
)
SEP = "\n\n…\n\n"


def _label(m: re.Match) -> str:
    # Trafilatura escapes the brackets of a citation label.
    s = m[2].replace("\\[", "[").replace("\\]", "]")
    if m[1] and not s:
        return ""
    return "[" + s + "]" if s.isdigit() or len(s) == 1 else s


def _strip_targets(text: str, keep: frozenset[str] = frozenset()) -> str:
    """Drop link targets, except links whose label shares a word with `keep`."""

    def label(m):
        if keep and not m[1] and "\\[" not in m[2] and keep.intersection(tokens(m[2])):
            return m[0]
        return _label(m)

    def strip(s):
        return CITE.sub(r"\1", LINK.sub(label, s))

    if "](" not in text:
        return text
    # Literal examples, unlike navigation, may need the precise Markdown.
    if "~~~" in text or "\x60\x60\x60" in text:
        if len(re.findall(r"(?m)^\s*(?:\x60{3}|~~~)", text)) % 2:
            return text
        return "".join(
            s if i % 2 else strip(s)
            for i, s in enumerate(
                re.split(r"(?ms)(^(?:\x60{3}|~~~).*?^(?:\x60{3}|~~~)[^\n]*$)", text)
            )
        )
    out = strip(text)
    return strip(out) if "[!" in text else out


def _definition(text: str, limit: int, requested: bool, objective: str) -> str:
    """Only use an automatic lead for infobox articles, not code examples."""
    seen_table = False
    for para in re.split(r"\n\s*\n", text, maxsplit=36)[:36]:
        seen_table |= para.startswith("|")
        if not (requested or seen_table) or para.startswith(
            ("#", "|", "- ", "* ", "!", "[", "\x60")
        ):
            continue
        if not re.search(r"\b(is|are|was|were)\b", para[:180]) or (
            "**" not in para[:160] and not requested
        ):
            continue
        sent = re.split(
            r"(?<=[.!?])(?:\[\[?[^\]\n]+\]\]?)*\s+(?=[A-Z])", para, maxsplit=4
        )
        terms = set(tokens(objective))
        for s in sorted(sent, key=lambda s: -len(terms.intersection(tokens(s)))):
            if ":" in s and s.count(",") >= 2 and len(s) <= limit and terms.intersection(tokens(s)):
                return s
        if len(sent[0]) <= limit:
            out = sent[0]
            for s in sent[1:]:
                if len(out) + len(s) + 1 > limit:
                    break
                out += " " + s
            return out
        return ""
    return ""


def _structure(text: str) -> str:
    # Optional outer pipes: promote only explicitly delimited tables, not
    # incidental pipes in prose or code. Internal escaped pipes are retained.
    if (
        "|" in text
        and not re.search(r"(?m)^\|", text)
        and re.search(r"(?m)^[ :|-]+$", text)
        and not re.search(r"(?m)^(?:~~~|\x60{3})", text)
    ):
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if not i or not re.fullmatch(r"[ :|-]+", line):
                continue
            if _table_header_end(lines[i - 1 : i + 2]) != 2:
                continue
            for k in range(i - 1, len(lines)):
                if "|" not in lines[k]:
                    break
                lines[k] = "| " + lines[k].strip(" |") + " |"
        text = "\n".join(lines)
    return _narrow_rows(text)


def _narrow_rows(text: str) -> str:
    """Width padding and alignment dashes need not consume the row budget."""

    def narrow(m):
        s = re.sub(" {2,}", " ", m[0])
        return re.sub("-{4,}", "---", s) if re.fullmatch(r"[-|: ]+", s) else s

    return re.sub(r"(?m)^\|[^\n]*", narrow, text)


def _notes(lines: list[str]) -> list[str]:
    # Explicit note labels and pagination stand on their own. Narrative mentions
    # of a withdrawal matter here only at the boundary of structured data.
    out = []
    prior = ""
    for s in lines:
        if not s.strip():
            continue
        if (
            not ROW.match(s)
            and (m := SCOPE.search(s.strip()))
            and (m.start() == 0 or ROW.match(prior))
        ):
            out.append(s)
        prior = s
    return out


def _pack(
    text: str, primary: str, lead: str, objective: str, budget: int, score: Callable[[str], float],
) -> str | None:
    """Keep the first hit intact. Fill free space with whole ranked records.
    Reserve scope before rows; decline records when scope itself cannot fit.
    No guessed answer column, field removal, projection or positive filter.
    """
    if not re.search(r"(?m)^(?:\||[-*+] |\d+[.)] )", text):
        return None
    notes = _notes(text.splitlines())
    # On list-only pages, attach a trailing qualifying paragraph as a unit.
    # A star inside a list isn't a note unless separated by a blank line.
    has_table = "|" in text
    if not has_table:
        tail = text.rstrip().rsplit("\n\n", 1)
        if len(tail) == 2 and NOTE.match(tail[1].lstrip()):
            notes = [s for s in notes if s not in tail[1].splitlines()] + [tail[1]]
    # Scope is source-wide. Deduplication is unsafe across cohorts.
    blocks = []
    heading = ""
    page = ""
    for block in re.split(r"\n\s*\n", text):
        lines = block.splitlines()
        while lines and lines[0].startswith("#"):
            heading = lines.pop(0)
            page = ""
        if lines and re.match(r"(?i)^page\s+\d+", lines[0]):
            page = lines.pop(0)
        if not lines:
            continue
        end = _table_header_end(lines)
        if end:
            rows = [s for s in lines[end:] if "|" in s]
        elif ROW.match(lines[0]) and not lines[0].startswith("|") and len(lines) > 1:
            if has_table and " — " not in block:
                continue
            rows = [s for s in lines if ROW.match(s)]
        else:
            continue
        if not rows:
            continue
        header = "\n".join([s for s in (heading, page) if s] + lines[:end])
        blocks.append((header, rows))
    if not blocks:
        return None if not notes else ""
    # Constrain a note-heavy article only when its notes can be represented.
    # Long documents often have separate bibliographies. Don't emit orphaned rows.
    prefix = lead + primary
    extra = [s for s in notes if s not in prefix]
    footer = "\n".join(extra)
    if footer and len(footer) + len(prefix) + 1 > budget:
        if not any(ROW.match(s) for s in primary.splitlines()) and not any(
            n.splitlines()[0] in prefix for n in extra
        ):
            return prefix
        return footer if len(footer) <= budget else ""
    size = len(prefix) + (len(footer) + 1 if footer else 0)
    candidates = []
    short = set(re.findall(r"\b(?:[A-Z]|\d+)\b", objective))
    markers = {s.strip()[0] for s in notes if s.strip()[0] in "†‡" and score(s)}
    for j, (header, rows) in enumerate(blocks):
        hs = score(header)
        for i, row in enumerate(rows):
            if row in primary:
                continue
            rs = score(row) + 4 * len(markers.intersection(row))
            if short and short.intersection(re.findall(r"\b(?:[A-Z]|\d+)\b", row)):
                rs += 4
            if rs or hs:
                candidates.append((rs + hs * (0.45 if rs else 0.08), j, i))
    chosen = {}
    for _, j, i in sorted(candidates, key=lambda t: -t[0]):
        header, rows = blocks[j]
        cost = len(rows[i]) + 1
        if j not in chosen:
            cost += len(header) + len(SEP)
        if size + cost > budget:
            continue
        size += cost
        chosen.setdefault(j, []).append(i)
    if not chosen and not extra and primary:
        return None
    rendered = [prefix] if prefix else []
    for j in sorted(chosen):
        header, rows = blocks[j]
        rendered.append(
            "\n".join([header] + [rows[i] for i in sorted(chosen[j])]).strip()
        )
    out = SEP.join(rendered)
    return out + ("\n" + footer if footer else "")


PAGE = re.compile(
    r"^(?:(?:page|entries|rows)\s+\d+\b|(?:continuation|next(?: page)?)\s*:|\[(?:page\s+\d+\]|stopped after|truncated|omitted|gap))",
    re.IGNORECASE,
)
NOTE = re.compile(
    r"^(?:\\?\*(?:\s|(?=\w[^*\n]*$))|[†‡]\s*|\[\^?[\w.-]+\]:|"
    r"(?:\*{0,2})(?:notes?|exceptions?|scope|corrections?|warnings?|errata)\s*:|"
    r"(?:only|unless|except|effective|as of|through|not valid|excluding|subject to|(?:from|until|after|before) \d{4})\b)",
    re.IGNORECASE,
)
REF = re.compile(r"\[\^[\w.-]+\]")
DATE = re.compile(
    r"\b(?:\d{1,2}\s+[a-zA-Z]{3,9}\s+\d{4}|\d{4}-\d\d-\d\d|[a-zA-Z]{3,9}\s+\d{1,2},\s+\d{4})\b"
)
SENSITIVE = re.compile(
    r"\b(?:withdrawn|revoked|rescinded|superseded|ineligible|expiry|expires?|except|only|unless|invalid|cancelled|provisional|excluded|amended|not|pending|as of|effective|expired|lapsed|correction)\b|[†‡]|\[\^",
    re.IGNORECASE,
)


def _scope_blocks(text: str) -> Iterator[str]:
    """Split at structure, not at physical wraps inside a paragraph."""
    for paragraph in re.split(r"\n[ \t]*\n(?![ \t]{2,}\S)", text):
        lines = []
        for line in paragraph.splitlines():
            s = line.strip()
            if lines and (s.startswith(("#", "|")) or NOTE.match(s) or PAGE.match(s)):
                yield "\n".join(lines)
                lines = []
            if s.startswith(("#", "|")):
                yield s
            else:
                lines.append(line)
        if lines:
            yield "\n".join(lines)


def _cells(line: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _columns(lines: list[str], query: str, paginated: bool) -> list[str]:
    """Conservative projections only. A caveat in any omitted field vetoes it."""
    if len(lines) < 3 or not re.fullmatch(r"[ |:-]+", lines[1]):
        return lines
    heads = _cells(lines[0])
    if len(heads) < 3:
        return lines
    dates = {s.casefold() for s in DATE.findall(query)}
    if not (paginated or (dates and len(heads) >= 7)):
        return lines
    cells = [_cells(s) for s in lines]
    if any(len(c) != len(heads) for c in cells):
        return lines
    terms = set(tokens(query))
    keep = set()
    for i, head in enumerate(heads):
        col = [r[i] for r in cells[2:]]
        if (
            (
                i == 0
                or terms.intersection(tokens(head))
                or re.search(
                    r"\b(?:ids?|no|name|status|decision|scope|eligible|validity|condition|qualification|exception|effective|expiry|restriction|date|year|unit|version)\b",
                    head,
                    re.IGNORECASE,
                )
                or any(SENSITIVE.search(v) or re.search(r"(?<!\*)\*$", v) for v in col)
            )
            or paginated
            and not re.search(
                r"\b(?:comments?|remarks?|biography|description|notes?)\b",
                head,
                re.IGNORECASE,
            )
            or any(v.casefold() in dates for v in col)
        ):
            keep.add(i)
    if not paginated and not any(v.casefold() in dates for r in cells[2:] for v in r):
        return lines
    if len(keep) == len(heads) or len(keep) < 2:
        return lines
    return ["| " + " | ".join(row[i] for i in sorted(keep)) + " |" for row in cells]


@dataclass
class _ScopedTable:
    path: tuple[str, ...]
    lines: list[str]
    before: list[str] = data_field(default_factory=list)
    after: list[str] = data_field(default_factory=list)
    gaps: dict[int, str] = data_field(default_factory=dict)


def _tables(text: str) -> Iterator[_ScopedTable]:
    """Local ownership: never deduplicate repeated page/cohort labels."""
    path = []
    before = []
    active = None
    adjacent = False
    for block in _scope_blocks(text):
        s = block.strip()
        if not s:
            continue
        if s.startswith("|"):
            if not adjacent:
                if active:
                    yield active
                active = _ScopedTable(tuple(path), [], before)
                before = []
            active.lines.append(s)
            adjacent = True
            continue
        if adjacent and s.startswith(("[truncated", "[omitted", "[gap")):
            active.gaps[len(active.lines)] = block
            continue
        adjacent = False
        if s.startswith("#"):
            if active:
                yield active
            active = None
            n = len(s) - len(s.lstrip("#"))
            path = [h for h in path if len(h) - len(h.lstrip("#")) < n] + [s]
            before = [v for v in before if PAGE.match(v.strip())]
        elif PAGE.match(s) and re.match(
            r"(?:\[?page|entries|rows)\s", s, re.IGNORECASE
        ):
            if active:
                yield active
            active = None
            before.append(block)
        elif NOTE.match(s) or PAGE.match(s) or (active and SCOPE.search(s)):
            (active.after if active else before).append(block)
    if active:
        yield active


def _scoped(text: str, objective: str, budget: int, score: Callable[[str], float]) -> str | None:
    """Source order skeleton first, then complete rows. Distinguish no route
    (None) from a deliberate abstention ("") on an unsafe excerpt."""
    paginated = bool(
        re.search(
            r"(?im)^(?:page \d+|entries \d+[–-]\d+|continuation:|\[(?:truncated|page \d+\]|stopped after))",
            text,
        )
    )
    dates = {v.casefold() for v in DATE.findall(objective)}
    if not (
        paginated
        or dates
        or "[^" in text
        or re.search(
            r"(?im)^[ \t]*(?:\\?\*(?:\s|(?=\w[^*\n]*$))|(?:only|unless|except|effective|as of|through|not valid|excluding|subject to|(?:from|until|after|before) \d{4})\b|(?:\*{0,2})(?:note|exception|scope|warning|correction):)",
            text,
        )
    ):
        return None
    tables = []
    for t in _tables(text):
        if len(t.lines) < 3:
            continue
        lines = _columns(t.lines, objective, paginated)
        projected = lines != t.lines
        if not (
            paginated
            or t.after
            or any(
                re.match(r"(?i)^(?:only|effective|as of|note:)", v.strip())
                for v in t.before
            )
            or projected
            or any("[^" in line for line in lines)
        ):
            continue
        end = _table_header_end(lines)
        if not end:
            continue
        head = "\n".join([*t.path, *t.before, *lines[:end]])
        after = "\n".join(t.after)
        defs = {m[0] for m in re.finditer(r"(?m)^\[\^[\w.-]+\](?=:)", after)}
        rows = []
        for k, line in enumerate(lines[end:], end):
            if k in t.gaps:
                rows.append(t.gaps[k])
            if set(REF.findall(line)) - defs:
                continue
            if re.search(r"(?<!\*)\*(?=\s*\|)", line) and not re.search(
                r"(?m)^\s*\\?\*", after
            ):
                continue
            rows.append(line)
        if len(lines) in t.gaps:
            rows.append(t.gaps[len(lines)])
        tables.append((head, rows, after, len(lines) - end + len(t.gaps)))
    if not tables:
        return None

    # Never label partially displayed pages complete, including when an
    # unresolved reference made a row ineligible.
    def render():
        blocks = []
        for j, (head, rows, after, _) in enumerate(tables):
            blocks.append(
                "\n".join(
                    x for x in [head, *[rows[i] for i in sorted(chosen[j])], after] if x
                )
            )
        return "\n\n".join(blocks)

    chosen = [[] for _ in tables]
    marker = "\n[excerpt: rows omitted; coverage unknown]"
    size = len(render())
    full = sum(len(row) + 1 for _, rows, _, _ in tables for row in rows)
    count = sum(n for *_, n in tables)
    partial = full + size > budget or count != sum(
        len(rows) for _, rows, _, _ in tables
    )
    if partial:
        size += len(marker)
    if size > budget:
        return ""
    candidates = []
    for j, (head, rows, after, _) in enumerate(tables):
        hs = score(head)
        for i, row in enumerate(rows):
            if PAGE.match(row):
                size += len(row) + 1
                if size > budget:
                    return ""
                chosen[j].append(i)
                continue
            exact = any(d in row.casefold() for d in dates)
            candidates.append((exact, score(row) + hs * 0.15, j, i))
    for _, _, j, i in sorted(candidates, key=lambda v: (-v[0], -v[1])):
        cost = len(tables[j][1][i]) + 1
        if cost + size <= budget:
            chosen[j].append(i)
            size += cost
    return render() + (marker if partial else "")


def _vintage(text: str, objective: str, budget: int, primary: str) -> str | None:
    """Add complete release sections, not isolated values or converted units.
    Preserve the original best BM25 chunk in full. No inference about which
    edition is the correct answer or whether a newer edition supersedes it.
    """
    if not primary or len(primary) > budget:
        return None
    sections = re.split(r"(?m)(?=^#{1,6}\s)", text)
    years = set(YEAR.findall(objective))
    terms = set(tokens(objective))
    path = []
    cards = []
    for section in sections:
        heading, _, body = section.strip().partition("\n")
        if not heading.startswith("#"):
            continue
        level = len(heading) - len(heading.lstrip("#"))
        path = [(n, h) for n, h in path if n < level] + [(level, heading)]
        scope = "\n".join(h for _, h in path)
        if not RELEASE.search(scope) or not YEAR.search(scope):
            continue
        if not re.search(r"\d", body) or not set(tokens(body)) & terms:
            continue
        grade = (
            bool(years.intersection(YEAR.findall(scope))),
            not bool(
                re.search(
                    r"\b(?:example|illustration|hypothetical)\b", scope, re.IGNORECASE
                )
            ),
            len(terms.intersection(tokens(heading))),
            len(terms.intersection(tokens(body))),
        )
        cards.append((grade, path, section.strip()))
    if len(cards) < 2:
        return None
    out = primary
    # A passage can end partway through a release, even just after its
    # heading. Complete that section in place before appending other cards.
    seen = set(primary.splitlines())
    for _, path, card in cards:
        heading = path[-1][1]
        if heading in seen:
            start = primary.rfind(heading)
            if card.startswith(primary[start:]) and start + len(card) <= budget:
                out = primary[:start] + card
                break
    for _, path, card in sorted(cards, key=lambda x: x[0], reverse=True):
        if path[-1][1] in seen:
            continue
        parents = [h for _, h in path[:-1] if h not in seen]
        block = SEP + "\n".join([*parents, card])
        if len(out) + len(block) <= budget:
            out += block
            seen.update(h for _, h in path)
    return None if out == primary else out
