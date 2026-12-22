"""Search-only complements to the ordinary coherent passage. Never cache the augmented view."""

import re

from . import content, wiki
from .content_chunks import SENT_SPLIT, _table_header_end, tokens
from .content_focus import compact
from .content_tables import SEP, URL_REQUEST, VINTAGE, _strip_targets, set_intent

# Normalize for scoring only. Display original field names, units and values.
_FORMS = (
    'born birth', 'died die dying death', 'buried burial resting', 'marry married marriage spouse',
    'succeed succeeded successor', 'preceded predecessor', 'founded founder established foundation',
    'sell sold sale', 'children child', 'advisor adviser', 'discontinued ended',
    'win won winner', 'played play', 'released release', 'score scored',
    'tall height', 'long length duration', 'heavy weight mass', 'wide width', 'old age',
)
_ALIAS = {word: forms.split()[0] for forms in _FORMS for word in forms.split()}
_FIELD = re.compile(r'^[-* ]*([a-zA-Z][\w -]{0,48}):\s*\S')
_CAMEL = re.compile(r'(?<=[a-z])(?=[A-Z])')
_SCOPE = re.compile(r'^#{1,6}\s|^\[page \d+\]$', re.IGNORECASE)
_LIST = re.compile(r'^(?:[-*+] |\d+[.)] )')
_BOUNDARY = re.compile(
    r"\b(?:no|not|never|none|neither|without|extinct|extinction|nonexistent|discontinued|ceased|"
    r"final|last remaining|merged into|superseded|replaced by|broken by|only \w+|died|death|"
    r"student|advis[eo]r|supervisor|mentor|predecessor|successor|formerly|until|since|as of|"
    r"ended|resigned|retired|absent|absence|lacks?|correction|incorrect(?:ly)?|mistaken(?:ly)?|"
    r"(?:before|after) \d{4})\b|n['’]t\b|\b0 [a-z]"
)


def _terms(line):
    return {_ALIAS.get(w, w) for w in tokens(line.replace('_', ' '))}


def _structure(lines, i, heading):
    """One table/list, including its local section, optional caption and column labels."""
    width = _table_header_end(lines[i:i+3]) if '|' in lines[i] else 0
    if width or lines[i].startswith('|'):
        start = end = i + width
        while end < len(lines) and '|' in lines[end]:
            end += 1
    elif _LIST.match(lines[i]):
        start = end = i
        while end < len(lines) and _LIST.match(lines[end]):
            end += 1
    else:
        return i, i, heading
    caption = next((s for s in reversed(lines[max(i-3, 0):i]) if s), '')
    if caption == heading or len(caption) > 100 or '|' in caption:
        caption = ''
    return start, end, '\n'.join(filter(None, (heading, caption, *lines[i:start])))


class SearchFocus:
    @classmethod
    def for_query(cls, query):
        if (not query or len(query) > 400 or set_intent(query) or VINTAGE.search(query)
                or URL_REQUEST.search(query) or not tokens(query)):
            return None
        return cls(query)

    def __init__(self, query):
        self.query = query
        self.terms = _terms(query)
        self.names = _terms(' '.join(re.findall(r'\b[A-Z]\w+', query)))
        self.ids = {w for w in self.terms if any(map(str.isdigit, w)) and not w.isdigit()}
        self.needles = self.terms | {k for k, v in _ALIAS.items() if v in self.terms}
        self.labels = [re.compile(rf'\b{re.escape(label)}\b', re.IGNORECASE)
                       for label in re.findall(r'\b\w{2,} [A-Z0-9]\b', query)]

    def _hits(self, text, original):
        lines = [line.strip() for line in text.splitlines()]
        heading = prefix = ''
        start = end = 0
        for i, line in enumerate(lines):
            if not line or i < start:
                continue
            if line[0] in '#[' and _SCOPE.match(line):
                heading = line
                continue
            if i >= end and ('|' in line or _LIST.match(line)):
                start, end, prefix = _structure(lines, i, heading)
                context = _terms(prefix) & self.terms
                label = any(p.search(prefix) for p in self.labels)
                if i < start:
                    continue
            if ':' in line and (field := _FIELD.match(line)):
                key = _terms(_CAMEL.sub(' ', field[1].rstrip('0123456789'))) & self.terms
                if key and line not in original:
                    yield 10 + len(key), line
                # A prefix such as "Correction:" can introduce relevant prose, and
                # the asked-for name or identifier may be the value, not the label.
                if key or not (i < end or self.ids & _terms(line) or _BOUNDARY.search(line.lower())):
                    continue
            low = line.lower()
            if not any(w in low for w in self.needles) and not (i == start < end and label):
                continue
            if i < end:
                direct = _terms(line) & self.terms
                if direct or (i == start and label):
                    a, b = max(i - 1, start), min(i + 2, end)
                    block = '\n'.join(filter(None, (prefix, *lines[a:b])))
                    score = 3 * len(direct) + len(context) + 8 * label + 10 * bool(direct & self.ids)
                    yield score, block
                continue
            if self.ids and any(w in low for w in self.ids) and self.ids & _terms(line):
                # PDFium may wrap a contents entry just after the identifier.
                following = lines[i + 1] if i + 1 < len(lines) else ''
                wrapped = following and not _SCOPE.match(following) and len(line) < 60 and '...' not in line
                entry = line + ('\n' + following if wrapped else '')
                if entry not in original or (heading.startswith('[page ') and heading not in original):
                    yield 14 + 3 * ('...' in entry), '\n'.join(filter(None, (heading, entry)))
            if _BOUNDARY.search(low):
                for sentence in SENT_SPLIT.split(line):
                    if sentence in original or not _BOUNDARY.search(sentence.lower()):
                        continue
                    direct = _terms(sentence) & self.terms
                    if direct & self.names or (not self.names and len(direct) >= 2):
                        yield 6 + len(direct), sentence

    def _trim_filler(self, chunk, protected, need):
        """Trim only trailing noise, never a linking paragraph or a qualifying note."""
        if '|' in chunk:
            lines = chunk.splitlines()
            if len(lines) > 2 and lines[-1].startswith('#') and not lines[-2].strip():
                lines = lines[:-2]  # dangling heading after the table
            end = len(lines)
            while need > 0 and end > 2 and lines[end-1].startswith('|') and lines[end-2].startswith('|'):
                if ('---' in lines[end-2] or _BOUNDARY.search(lines[end-1].lower())
                        or self.terms & _terms(lines[end-1] + ' ' + lines[end-2])):
                    break
                need -= len(lines[end-1]) + 1
                end -= 1
            if end < len(lines):
                return '\n'.join(lines[:end])
        if not any(chunk.endswith(part) for part in protected):
            # Repeated boilerplate at the tail of a secondary passage.
            sentences = SENT_SPLIT.split(chunk)
            while need > 0 and len(sentences) > 1 and sentences[-1] == sentences[-2]:
                need -= len(sentences[-1]) + 1
                chunk = chunk[:-len(sentences.pop())].rstrip()
        return chunk

    def _append(self, text, original, budget, rank=None):
        if not original or text == original:
            return original
        # An exact row alone is insufficient when the surrounding scope was lost.
        hits = {}
        for score, block in self._hits(text, original):
            if block not in original and len(block) <= budget and block.replace('\n', '\n\n', 1) not in original:
                hits.setdefault(block, score)
                if len(hits) >= 128:
                    break
        if not hits:
            return original
        stock = original.split(SEP)
        extra = []
        for block in sorted(hits, key=hits.get, reverse=True):
            if len(extra) == 3:
                break
            if any(block in prior for prior in extra):
                continue
            available = budget - sum(len(s) + len(SEP) for s in extra) - len(SEP)
            if len(block) + len(SEP.join(stock)) > available:
                block = _strip_targets(block)
            room = available - len(block)
            if room < 0:
                continue
            # Stock renders in document order, so its highest-ranked paragraph
            # may be LAST. Pin both neighbours, not just the beginning.
            candidate = stock.copy()
            if len(SEP.join(candidate)) > room:
                rank = rank or content._rank(text, self.query)
                if not rank:
                    continue
                best = rank.ranked[0]
                protected = rank.parts[max(0, best-1):best+2]
                for i in reversed(range(len(candidate))):
                    candidate[i] = self._trim_filler(candidate[i], protected, len(SEP.join(candidate)) - room)
                    if len(SEP.join(candidate)) <= room:
                        break
            if len(SEP.join(candidate)) <= room:
                stock = candidate
                marker, _, entry = block.partition('\n')
                if marker.startswith('[page ') and entry and entry in SEP.join(stock):
                    i = next(i for i, s in enumerate(stock) if entry in s)
                    stock[i] = stock[i].replace(entry, block, 1)
                else:
                    extra.append(block)
        return SEP.join([*stock, *extra])

    def page(self, text, budget, *, include_lead=False):
        if '\n\n' not in text and content._series_header_end(text.split('\n', 4)) is not None:
            return content.focus_with_coverage(text, self.query, budget, include_lead=include_lead)
        if len(text) > budget:
            raw, text = text, compact(text, self.query)
            rank = content._rank(text, self.query)
            if not rank and text != raw:  # a link target can hold the only match
                text, rank = raw, content._rank(raw, self.query)
            if not rank:
                return raw[:budget], False, 0.0
        if len(text) <= budget:
            stock, matched, cov = content.focus_with_coverage(text, self.query, budget, include_lead=include_lead)
            return self._append(text, stock, budget), matched, cov
        stock, matched, cov = content._stock_focus(text, rank, budget, include_lead)
        return self._append(text, stock, budget, rank), matched, cov

    def wiki(self, rows, sources, budget):
        """Augment only the exact witness accepted by the API lane, after grounding."""
        for row in rows:
            url = row.get('url') or ''
            if not (title := wiki.wikipedia_title_from_url(url)) or not row.get('excerpts'):
                continue
            hit = sources.get(wiki.article_key(wiki.wiki_project(url), title)) or sources.get(row.get('canonical_url'))
            if not hit or not hit.get('full_text') or hit.get('excerpts') != row['excerpts'] or len(row['excerpts']) != 1:
                continue
            row['excerpts'] = [self._append(hit['full_text'], row['excerpts'][0], budget)]
