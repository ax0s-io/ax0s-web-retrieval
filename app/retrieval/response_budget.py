"""Optional hard cap on a tool's compact JSON value (not JSON-RPC framing)."""

import json


_JSON = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _fits(data, budget):
    # Stop early: a table or a batch of pages may be much larger than the cap.
    for chunk in _JSON.iterencode(data):
        budget -= len(chunk)
        if budget < 0:
            return False
    return True


def _search(data, limit, chars):
    def trim(row):
        row = dict(row)
        for field in ("snippet", "excerpts"):
            if field not in row:
                continue
            value = row[field]
            if isinstance(value, list):
                row[field] = [s[:chars] for s in value]
            elif value:
                row[field] = value[:chars]
        return row

    return [dict(q, results=[trim(r) for r in q["results"][:limit]]) for q in data["queries"]]


def _page(doc, chars):
    doc = dict(doc)
    doc.pop("headings", None)
    if len(doc.get("content") or "") > chars:
        doc.update(content=doc["content"][:chars], truncated=True)
        # A focused passage is not a contiguous document window.
        if not doc.get("focused"):
            doc["next_offset"] = doc.get("offset", 0) + chars
    return doc


def bounded(data, budget):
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
        lo = 0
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
    if best is not None:
        return best
    # The metadata alone is too big. Don't turn an omitted item into an empty search/read.
    return {"notice": data["notice"], "budget_truncated": True, "outcome": "failed",
            "error": {"kind": "budget_too_small", "message": "increase max_total_chars or request fewer items"}}
