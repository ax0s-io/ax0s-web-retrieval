"""Tokenization and passage windows that preserve tables and time series."""

import re

from .content_formats import _delimited_rows

# ---- focus: keep the passages that answer an objective -------------------------------------

STOP = set(
    "a an and are as at be been being but by for from had has have how i if in into is it its "
    "may might more most of on or should that the their there these this those to was were what "
    "when where which who whom whose why will with would you your does do did can could about "
    "than then them they our we us also just only very much many some such".split()
)
WORD = re.compile(r"\w+", re.U)
PROPER_OR_NUM = re.compile(r"\b(?:[A-Z][a-z]{2,}|[A-Z]{2,}|\d{2,})\b")
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
NUMBERED_ITEM = re.compile(r"^\s*\d+[.)]\s+")
DATED_ROW = re.compile(r'^\s*"?\d{4}-\d{2}-\d{2}(?:\b|T)')
NUMERIC_ID = re.compile(r"\b(?:\d+(?:[-./]\d+)+|\d{5,})\b")


def tokens(text: str) -> list[str]:
    # Extracted prose escapes identifiers: wait\_for must match wait_for.
    return [w for w in WORD.findall(text.lower().replace("\\_", "_")) if w not in STOP and len(w) > 1]


def _stem(w: str) -> str:
    return w[:5] if len(w) >= 6 and w.isalpha() else w


def _table_header_end(lines: list[str]) -> int:
    """Index after a pipe header and delimiter, with optional caption and outer pipes."""
    for i in range(min(2, len(lines) - 2)):
        delimiter = lines[i + 1].strip()
        if "|" in lines[i] and "|" in delimiter and all(
            re.fullmatch(r":?-+:?", cell.strip()) for cell in delimiter.strip("|").split("|")
        ):
            return i + 2
    # Some conversions emit rows without a Markdown delimiter.
    if len(lines) >= 3 and all(line.lstrip().startswith("|") for line in lines[:2]):
        return 1
    return 0


def _series_header_end(lines: list[str]) -> int | None:
    """Recognize a plain data block. Zero means dated rows without a header."""
    if len(lines) >= 3 and all(DATED_ROW.match(row) for row in lines[:3]):
        return 0
    if len(lines) < 4 or not any(c.isalpha() for c in lines[0]):
        return None
    if all(DATED_ROW.match(row) for row in lines[1:4]):
        return 1
    return 1 if _delimited_rows(lines[:4]) else None


def _split_long(para: str, target: int) -> list[str]:
    """Split at row or sentence boundaries and repeat column names on every table chunk."""
    if len(para) <= int(target * 1.4):
        return [para]
    lines = para.splitlines()
    series = _series_header_end(lines)
    header_end = _table_header_end(lines) if series is None else series
    table_header = "\n".join(lines[:header_end])
    units = lines[header_end:] if len(lines) > 1 else SENT_SPLIT.split(para)
    out, cur = [], ""
    hdr_prefix = f"{table_header}\n" if table_header else ""
    eff_target = max(250, target - len(hdr_prefix))
    for u in units:
        if series is None:  # Leading and trailing tabs can represent empty cells.
            u = u.strip()
        if not u:
            continue
        sep = "\n" if len(lines) > 1 else " "
        if cur and len(cur) + len(u) + 1 > eff_target:
            out.append(f"{hdr_prefix}{cur}" if hdr_prefix else cur)
            cur = u
        else:
            cur = f"{cur}{sep}{u}" if cur else u
    if cur:
        out.append(f"{hdr_prefix}{cur}" if hdr_prefix else cur)
    return out or [para]


def _is_table(block: str) -> bool:
    if "\n" not in block:
        return block.startswith("|")
    lines = block.split("\n", 4)
    return block.startswith("|") or bool(_table_header_end(lines)) or _series_header_end(lines) is not None


def chunks(text: str, target: int = 700) -> list[str]:
    """Paragraph-ish chunks of about `target` chars; a heading stays with the text below it, and
    oversized tables or walls of text split cleanly on line or sentence boundaries."""
    out, cur = [], ""
    for raw_para in re.split(r"\n\s*\n", text):
        raw_para = raw_para.strip(" \r\n") if "\t" in raw_para else raw_para.strip()
        if not raw_para:
            continue
        for para in _split_long(raw_para, target):
            only_heading = cur.startswith("#") and "\n" not in cur
            if cur and not only_heading and (len(cur) + len(para) > target or _is_table(cur) != _is_table(para)):
                out.append(cur)
                cur = para
            else:
                cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def _series_context(parts: list[str], best: int, header_end: int, budget: int) -> str:
    """Rejoin enough rows on both sides to center a window even at a chunk boundary."""
    prefix = parts[0].partition("\n")[0] + "\n" if header_end else ""

    def edge(step: int) -> int:
        i, available = best, 0
        while available < budget and 0 <= i + step < len(parts):
            i += step
            available += len(parts[i]) - len(prefix)
        return i

    return prefix + "\n".join(p.removeprefix(prefix) for p in parts[edge(-1):edge(1) + 1])


def _focus_window(piece: str, limit: int, score, query: set[str], phrases: list[re.Pattern]) -> str:
    """Keep the best row or sentence whole, then add headers and adjacent context if they fit."""
    lines = piece.splitlines()
    heading = ""
    if len(lines) > 1 and lines[0].startswith("#"):
        heading = lines.pop(0) + "\n"
        if not lines[0]:
            lines.pop(0)
    series = _series_header_end(lines)
    end = _table_header_end(lines) if series is None else series
    header = "\n".join(lines[:end]) + "\n" if end else ""
    # A numbered entry's position is part of the evidence, not a standalone sentence.
    units = lines[end:] if end or series is not None else [
        s for line in lines for s in ([line] if NUMBERED_ITEM.match(line) else SENT_SPLIT.split(line))
    ]
    best, value = max(((i, score(unit)) for i, unit in enumerate(units)), key=lambda pair: pair[1], default=(0, 0))
    if not value and series is None:  # only the heading matched
        return piece[:limit]
    hit = units[best]
    if len(hit) > limit:
        # One very wide cell or run-on sentence: anchor on the actual match.
        hit = hit.replace("\\_", "_")  # as in tokens()
        low = hit.lower()
        spans = [m.span() for p in phrases if (m := p.search(low))]
        if spans:
            left, right = spans[0]
            for a, z in spans[1:]:
                if max(z, right) - min(a, left) <= limit:
                    left, right = min(a, left), max(z, right)
            pos = (left + right) // 2
        else:
            stems = {_stem(w) for w in query if len(w) >= 6}
            pos = next((m.start() for m in WORD.finditer(low) if m[0] in query or _stem(m[0]) in stems), 0)
        start = max(0, min(len(hit) - limit, pos - limit // 2))
        return hit[start:start + limit]

    if end == 3 and len(header) + len(hit) > limit:
        header = header.split("\n", 1)[1]  # sacrifice the caption before column names
    if len(header) + len(hit) > limit:
        header = ""
    if len(heading) + len(header) + len(hit) > limit:
        heading = ""
    remaining = limit - len(heading) - len(header) - len(hit)
    left = right = best
    while True:
        before = left > 0 and len(units[left - 1]) + 1 <= remaining
        after = right + 1 < len(units) and len(units[right + 1]) + 1 <= remaining
        if not before and not after:
            break
        if before and (not after or best - left < right - best):
            left -= 1
            remaining -= len(units[left]) + 1
        else:
            right += 1
            remaining -= len(units[right]) + 1
    joiner = "\n" if len(lines) > 1 else " "
    window = joiner.join(units[left:right + 1])
    return heading + header + (window if series is not None else window.strip())


def _salient_coverage(out: str, salient: set[str]) -> float:
    out_toks = set(tokens(out))
    out_stems = {_stem(w) for w in out_toks if len(w) >= 6}
    hits = sum(1 for t in salient if t in out_toks or (len(t) >= 6 and _stem(t) in out_stems))
    return hits / len(salient)
