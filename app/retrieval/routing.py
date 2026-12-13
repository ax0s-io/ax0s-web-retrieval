"""Choose a first search mode and check whether its visible evidence warrants a retry."""

import re

from . import content, multihop, scholar, search, wiki

# Apostrophes inside names and possessives are not phrase delimiters.
_SYNTAX = re.compile(
    r"""["“”«»\x60|*<>=~\[\]{}]|&&|\+\+|--\w|\d\.\.\d|(?<!\w)['‘].+?['’](?!\w)|(?<!\S)[+-]\w|"""
    r"\b(?:OR|AND|NOT|AROUND|XOR|NEAR)\b"
)
_SPECIAL = re.compile(
    r"\b(?:allin\w+|intext|related|source|after|before|ext|cache|link|author|define|lang|domain):|"
    r"://|\bwww\.|\b\w+\.[a-z]{2,}\b|\b10\.\d{4,9}/|\b\d{4}\.\d{4,5}(?:v\d+)?\b|"
    r"\b(?:pmid|crossref|biorxiv|papers?|preprints?|scholar|journal|citations?|systematic review|meta-analysis|"
    r"stackoverflow|github|npm|pip install|python|javascript|typescript|sql|exception|\w+error)\b|"
    r"\b\w+\(\w*\)|\b\w+_\w+\b|\b(?:def|class|import) \w+[.(]"
)
_QUESTION = re.compile(r"^(?:in |on |at |by |from |for )?(?:who|where|when|what|which|how|name|specify)\b")
_QUOTED_TITLE = re.compile(r'["“]([^"“”]+)["”]')

# A bridge can be short ("Who is taller, A or B?"). Length alone is not a hop.
_COMPARISON = frozenset(
    "sum ratio average combined subtract subtracted divide divided multiply multiplied minus plus "
    "difference compare compared comparison versus vs chronological rounded calculate both same either "
    "or than fewer less greater higher lower older younger taller smaller larger longer shorter faster "
    "closer bigger earlier later would if whose".split()
)
_PUNCT = str.maketrans({c: " " for c in ",;:?!.()"})
_CLAUSES = re.compile(
    r"(?:[a-z]{3}|\d)[.!]\s+\w|[?;]\s+\w|['’]s (?:\w+ )?\w+['’]s\b|\d\s*[+*/÷×]\s*\d|\d\s+-\s*\d|"
    r"\bthe (?:year|month|day|date|season|(?:first |last )?time) (?:[A-Z]|that\b|when\b)"
)
_JOIN = re.compile(
    r"\b(?:also (?!known\b)\w+|shares? (?:a|its|the)|shared|namesake|"
    r"in common|how (?:many|much) more|how many (?:years|days|months|weeks) (?:is it )?from|"
    r"(?:total|altogether)\b.*\band\b|(?:longest|shortest|oldest|youngest) (?:as|between|of|among)|"
    r"how (?:long|many \w+) (?:\w+ ){0,3}(?:between|after|before)|"
    r"and (?:then|who|when|where|which|was|is|won|became|had|has|died|born|wrote|[a-z]{3,}ed)|"
    r"(?:years?|months?|days?|weeks?|seasons?) (?:before|after|apart)|"
    r"(?:after|before|during) the (?:death|birth|reign|presidency|founding|release)|at the time|while|"
    r"(?:of|among) (?:all|the (?:first|last|top|\d+))\b.*\b(?:who|which)|product of|distance between)\b"
)
_WHEN = re.compile(r"(?<!year )(?<!date )(?<!month )\bwhen (?!he |she |they |it )")
_FRONTED_EVENT = re.compile(r"^(?:when|since|after|before) .+, (?:what|who|how|when|where|which)\b")
_ROLE = re.compile(
    r"\b(?:founder|owner|author|composer|creator|inventor|designer|director|producer|winner|"
    r"president|prime minister|leader|king|queen|mayor|governor|ceo|captain|coach|wife|husband|mother|father|"
    r"brother|sister|daughter|son|spouse|capital|birthplace|hometown|headquarters|speaker) of\b"
)
_ATTRIBUTE = re.compile(
    r"\b(?:born|died|buried|age|where|when|how|married|death|birth|live[ds]?)\b|"
    r"\b(?:of|for|by) the \w+ of\b"
)
_IDENTITY = re.compile(
    r"^who (?:is|was|are|were) |^what (?:is|was|are|were) the "
    r"(?:(?:full|first and last|first|last|official|original) )?(?:name|names|surname|title) of "
)
_RELATIVE = re.compile(r"\b(?:who|whom|which|where|that|when)\b")
_ORDINAL = re.compile(r"\bthe (?:first|last|only|second|third|\d+(?:st|nd|rd|th))\b")
_NESTED = re.compile(
    r"\b(?:of|for|from|by|in|at|\w+ed|wrote|won) the (?:[\w-]+ ){1,3}"
    r"(?:\([^)]*\) )?(?:that|who|whose|where|which)\b|"
    r"\b(?:that|who)\b.*\b(?:founded|born|died|established|located)\b"
)


def is_multihop_candidate(query: str) -> bool:
    """Flag comparison, relation and event joins. Not by itself a reason to buy another search."""
    q = " ".join(query.split())
    low = q.lower()
    words = low.translate(_PUNCT).split()
    if not _COMPARISON.isdisjoint(words) or _CLAUSES.search(q) or _JOIN.search(low):
        return True
    if _WHEN.search(low, 1) or _FRONTED_EVENT.search(low):
        return True

    # Do not count the opening interrogative, e.g. "In which year ...".
    rest = _QUESTION.sub("", low, count=1)
    relatives = _RELATIVE.findall(rest)
    if len(relatives) > 1:
        return True
    if low.startswith(("of ", "among ")) and ("," in q or " and " in low):
        return True
    if " and " in low and len(re.findall(r"\bin \d{4}\b", low)) > 1:
        return True
    role = _ROLE.search(low)
    if identity := _IDENTITY.match(low):
        # Asking for a role holder's name is direct. Asking for a relation of that person is not.
        target = low[identity.end():]
        if role and (relatives or _ROLE.search(low, role.end())):
            return True
        return bool(relatives and (_NESTED.search(target) or _ORDINAL.search(target)))
    if role and (_ATTRIBUTE.search(low) or low.startswith(("is ", "was ", "did ", "has ", "does "))):
        return True
    return bool((relatives and _NESTED.search(rest)) or wiki.is_indirect_multihop(q))


def classify_query_mode(
    query: str, *, explicit_mode: str | None = None, has_api_key: bool = True,
) -> str:
    """Pick the initial keyed search. Neither freshness nor a realtime hint bypasses safety gates."""
    if not has_api_key or (explicit_mode or "").strip().lower() not in ("", "auto", "realtime"):
        return "pro"
    if len(query) > 500:
        return "pro"
    words = query.split()
    if not words or len(words) > 40 or not any(c.isalnum() for c in query):
        return "pro"
    q = " ".join(words)
    low = q.lower()
    if (
        _SYNTAX.search(q) or is_multihop_candidate(q) or search.SITE_OP.search(q)
        or search.CODE_QUERY.search(q) or _SPECIAL.search(low) or scholar.is_scholarly_query(q)
    ):
        return "pro"
    if q.endswith("?") or len(words) <= 5 or _QUESTION.match(low) or search.RECENCY_QUERY.search(q):
        return "realtime"
    return "pro"


def _has_anchor(query: str) -> bool:
    for word in _terms(query):
        if word[0].isdigit() or (len(word) >= 2 and word[0].isupper() and word.casefold() not in _FILLER):
            return True
    return False


def is_forced_multihop_pro(query: str) -> bool:
    """Reserve an initial pro search for typed steps and explicit joins or comparisons."""
    q = " ".join(query.split())
    if not multihop.is_multihop_query(q):
        return False
    if multihop.has_typed_steps(q):
        return True
    masked = _QUOTED_TITLE.sub("Title", q)
    low = masked.lower()
    if _IDENTITY.match(low) or _DATE_QUESTION.match(low):
        return False
    words = low.translate(_PUNCT).split()
    return bool(_CLAUSES.search(masked) or _JOIN.search(low) or not _COMPARISON.isdisjoint(words))


def classify_fast_first(
    query: str, *, explicit_mode: str | None = None, has_api_key: bool = True,
) -> str:
    """Try realtime on direct questions that can be checked against the returned evidence."""
    if not has_api_key or (explicit_mode or "").strip().lower() not in ("", "auto", "realtime"):
        return "pro"
    if len(query) > 500:
        return "pro"
    words = query.split()
    if not words or len(words) > 45 or not any(c.isalnum() for c in query):
        return "pro"
    q = " ".join(words)
    low = q.lower()
    # Require a natural-language question so agent keyword searches (9,443/9,443 AA train) stay on pro.
    if not (q.endswith("?") or _QUESTION.match(low)):
        return "pro"
    if is_forced_multihop_pro(q):
        return "pro"
    # Anchorless comparison questions (e.g. "Which species from the genus mulona are both...")
    # cannot be caught by anchor-based escalation; keep them directly on pro.
    low_words = low.translate(_PUNCT).split()
    if not _COMPARISON.isdisjoint(low_words) and not _has_anchor(q):
        return "pro"
    # Mask at most one short title. Longer verbatim phrases and any remaining quotes need pro.
    syntax_query = q
    if q.endswith("?") and (title := _QUOTED_TITLE.search(q)):
        if not 2 <= len(title[1]) <= 80 or len(title[1].split()) >= 6:
            return "pro"
        syntax_query = q[:title.start()] + "Title" + q[title.end():]
    # A trailing predicate can refer back to an unnamed subject ("the university that ... founded?").
    if _DATE_QUESTION.match(low) and _NESTED.search(syntax_query.lower()) and re.search(r" (?:born|\w+ed)\??$", low):
        return "pro"
    if (
        _SYNTAX.search(syntax_query) or search.SITE_OP.search(q)
        or search.CODE_QUERY.search(q) or _SPECIAL.search(low) or scholar.is_scholarly_query(q)
    ):
        return "pro"
    return "realtime"


# Do not require the search results to repeat the wording of the question.
_FILLER = content.STOP | search.QUESTION_FILLER | {
    "concerning", "regarding", "current", "currently", "today", "latest", "recent", "now", "still",
    "year", "month", "day", "date", "specific", "time", "exact", "his", "her", "he", "she",
}
# Match dotted initialisms and grouped numbers as units (e.g. U.K., 13,500).
_TERM = re.compile(r"(?:[A-Z]\.){2,}|\d+(?:,\d{3})*(?:\.\d+)?\b|[^\W_]+")


def _terms(text: str):
    for word in _TERM.findall(text):
        yield word.replace(",", "") if word[0].isdigit() else word.replace(".", "")


_DATE_QUESTION = re.compile(
    r"^(?:(?:in|on|by|at) )?(?:when|(?:what|which) (?:(?:is|was) (?:the )?)?(?:year|date|month|day))\b"
)
_DATE_CUE = re.compile(
    r"\b(?:\d{3,4}s?|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|(?-i:May)|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|today|yesterday|tomorrow|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b", re.I,
)
_COUNT_WORDS = frozenset(
    "none no zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred "
    "thousand million billion".split()
)
_PREDICATES = {
    word: group[0]
    for group in (
        ("born", "birth", "birthplace"), ("died", "death"), ("won", "win", "winner"),
        ("wrote", "write", "written", "author", "authored"), ("founded", "founder", "established"),
    )
    for word in group
}


def _predicate(word: str) -> str:
    # Permit common paraphrases and inflections without changing exact name/number matching.
    stem = _PREDICATES.get(word, word)
    return stem.removesuffix("s").removesuffix("ed").removesuffix("e") if len(stem) >= 4 else stem


def evidence_passages(row: dict) -> list[str]:
    """Keep independent excerpts and any distinct snippet or appended description separate."""
    passages = [p for field in row.get("excerpts") or [] for p in field.split("\n\n") if p.strip()]
    for part in (row.get("snippet") or "").split("\n\n"):
        if part.strip() and not any(part in passage for passage in passages):
            passages.append(part)
    return passages


def needs_pro_escalation(query: str, rows: list[dict], *, visible_results: int = 10) -> bool:
    """Check ranked, domain-filtered realtime rows before at most one pro retry."""
    terms, anchors = set(), set()
    for word in _terms(query):
        token = word.casefold()
        number = word[0].isdigit()
        if not number and (len(word) < 2 or (token in _FILLER and not word.isupper())):
            continue
        terms.add(token)
        if number or word[0].isupper():
            anchors.add(token)

    if visible_results <= 0 or not terms:
        return True

    predicates = {_predicate(t) for t in terms - anchors}
    question = " ".join(query.casefold().split())
    wants_date = bool(_DATE_QUESTION.match(question))
    wants_number = question.startswith("how many ")
    wants_entity = question.startswith(("who ", "where "))

    def adequate(text: str) -> bool:
        words = list(_terms(text))
        tokens = {word.casefold() for word in words}
        if anchors:
            if len(anchors) <= 2:
                if not anchors <= tokens:
                    return False
            else:
                # For multi-word titles/author lists (3+ capitalized/numeric anchors), require
                # at least 2 (and >= half) locally so verbose honorifics/co-authors don't cause
                # false pro escalations while preserving passage locality.
                hit_anchors = anchors & tokens
                if len(hit_anchors) < max(2, (len(anchors) + 1) // 2):
                    return False
        else:
            matches = predicates.intersection(_predicate(t) for t in tokens)
            if len(matches) < 0.55 * len(predicates):
                return False
        if predicates and predicates.isdisjoint(_predicate(t) for t in tokens - anchors):
            return False
        if wants_date:
            return any(m[0].casefold() not in terms for m in _DATE_CUE.finditer(text))
        if wants_number:
            return any(t[0].isdigit() or t in _COUNT_WORDS for t in tokens - terms)
        if wants_entity:
            return any(
                w[0].isupper() and len(w) > 1 and w.casefold() not in terms and w.casefold() not in _FILLER
                and _predicate(w.casefold()) not in predicates
                for w in words
            )
        return True

    found = False
    seen_anchors: set[str] = set()
    count = rank = 0
    limit = min(5, visible_results)
    echo = query.strip().casefold()
    for row in rows:
        title = row.get("title") or ""
        url = row.get("canonical_url") or row.get("url") or ""
        if search.is_query_echo_spam(url, title, query):
            continue
        # Check breadth even for a one-result request, but never credit hidden hits for coverage.
        rank += 1
        passages = [p for p in evidence_passages(row) if p.strip().casefold() != echo]
        if passages:
            count += 1
            if rank <= limit:
                row_toks = {w.casefold() for w in _terms(f"{title} " + " ".join(passages))}
                seen_anchors.update(anchors & row_toks)
                if not found:
                    found = any(adequate(f"{title} {passage}") for passage in passages)
        if rank >= max(3, visible_results) or (count >= 3 and rank >= limit):
            break

    # Require top-5 pool to cover at least 50% of multi-anchor lists (and all anchors when <=2).
    anchors_ok = (anchors <= seen_anchors) if len(anchors) <= 2 else (len(seen_anchors) >= 0.5 * len(anchors))
    return count < 3 or not found or not anchors_ok
