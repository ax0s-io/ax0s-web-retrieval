"""Optional hard cap on a tool's compact JSON value (not JSON-RPC framing)."""

import json
import re

from .content import focus
from .search import site_query


# Where a note starts, not where one is referenced: inline `[^1]`, table daggers and `* ` bullets are
# ordinary text. Footnote definitions are left out because they are usually a long reference list.
_NOTE = re.compile(
    r"^[ \t]*(?:[†‡]|\\\*)[ \t]*\w"
    r"|(?:^[ \t]*|(?<=[.!?]\s))\*{0,2}(?:notes?|exceptions?|scope|corrections?|warnings?|errata)\s*:",
    re.IGNORECASE | re.MULTILINE,
)
_JSON = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _fits(data, budget):
    # Stop early: a table or a batch of pages may be much larger than the cap.
    for chunk in _JSON.iterencode(data):
        budget -= len(chunk)
        if budget < 0:
            return False
    return True


def focus_of(q, objective):
    """What a result's passages should be about; a fused result answers several queries."""
    return (objective or "").strip() or " ".join(site_query(sub)[1] for sub in q.get("queries") or [q["query"]])


def cap_passages(row, chars, objective):
    """Limit the joined passages, reserving whole explicit notes ahead of prose."""
    text = "\n".join(row.get("excerpts") or ())
    if len(text) <= chars:
        return
    row["excerpt_truncated"] = True
    # Keep the rest of the paragraph for multi-line qualifications.
    notes = [part[m.start():].strip() for part in re.split(r"\n\s*\n(?=\S)", text) if (m := _NOTE.search(part))]
    piece, matched = focus(text, objective, chars)
    missing = [note for note in notes if note not in piece]
    if missing:
        tail = "\n\n" + "\n\n".join(notes)
        available = chars - len(tail)
        if available >= 80:
            for note in notes:
                text = text.replace(note, "")
            piece, matched = focus(text, objective, available)
            piece = piece.rstrip() + tail if piece else ""
        else:
            piece = ""  # Don't show a claim stripped of its qualifications.
    if not piece or len(piece) > chars:
        row.pop("excerpts", None)
        row.pop("excerpt_matched", None)
        row.pop("excerpt_source", None)
    else:
        row.update(excerpts=[piece], excerpt_matched=matched)


def _search(data, limit, chars, objective=None, *, refocus=False):
    def trim(row, focus_on):
        row = dict(row)
        if row.get("snippet"):
            row["snippet"] = row["snippet"][:chars]
        if refocus:
            cap_passages(row, chars, focus_on)
        elif row.get("excerpts"):
            # Cheap sizing probe. Only refocus once the allocation is known.
            text = "\n".join(row["excerpts"])
            if len(text) > chars:
                row.update(excerpts=[text[:chars]], excerpt_truncated=True)
        return row

    return [dict(q, results=[trim(r, focus_of(q, objective)) for r in q["results"][:limit]]) for q in data["queries"]]


def _page(doc, chars):
    doc = dict(doc)
    doc.pop("headings", None)
    if len(doc.get("content") or "") > chars:
        doc.update(content=doc["content"][:chars], truncated=True)
        # A focused passage is not a contiguous document window.
        if not doc.get("focused"):
            doc["next_offset"] = doc.get("offset", 0) + chars
    return doc


def bounded(data, budget, objective=None):
    """Fit all queries/pages fairly. Never clip URLs, status, errors, extracted values or cells."""
    if budget is None or _fits(data, budget):
        return data
    base = {**data, "budget_truncated": True}
    lo, hi = 1, budget
    if "queries" in data:
        limit = max((len(q["results"]) for q in data["queries"]), default=1)
        while limit > 1 and not _fits(dict(base, queries=_search(data, limit, 160)), budget):
            limit -= 1

        def view(size):
            return dict(base, queries=_search(data, limit, size))
    elif "results" in data:
        def view(size):
            return dict(base, results=[_page(doc, size) for doc in data["results"]])
    else:
        fields, tables = data.get("fields", {}), data.get("tables")
        hi = max([0, *(len(v) for v in fields.values()), *(len(t["rows"]) for t in tables or ())])

        def view(size):
            return dict(base, fields={k: v[:size] for k, v in fields.items()},
                        tables=[dict(t, rows=t["rows"][:size]) for t in tables] if tables else tables)

    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = view(mid)
        if _fits(candidate, budget):
            best, lo = candidate, mid + 1
        else:
            hi = mid - 1
    if best is not None and "queries" in data:
        # Refocused text can have more JSON escapes than the sizing prefix.
        while hi > 0:
            candidate = dict(base, queries=_search(data, limit, hi, objective, refocus=True))
            if _fits(candidate, budget):
                return candidate
            hi //= 2
    elif best is not None:
        return best
    # The metadata alone is too big. Don't turn an omitted item into an empty search/read.
    return {"notice": data["notice"], "budget_truncated": True, "outcome": "failed",
            "error": {"kind": "budget_too_small", "message": "increase max_total_chars or request fewer items"}}
