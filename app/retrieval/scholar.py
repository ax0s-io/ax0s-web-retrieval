"""Zero-key scholarly fast-path (OpenAlex, CrossRef and PMC) for academic/scientific queries.

Runs in parallel with SearXNG only when a query carries clear scholarly signals, returning
structured titles, authors, publication years, decoded abstracts, and DOI/open-access URLs
at $0 API cost with zero CAPTCHAs.
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlencode

from . import content
from .net import Fetcher
from .urls import URLRejected, host_of, normalize

SCHOLAR_CUE_RE = re.compile(
    r"\b(?:et\s+al\.?|doi\b|arxiv|pubmed|pmc\d+|journal\s+of|proceedings|volume\s+\d+|"
    r"dissertations?|thesis|theses|eprints?|"
    r"epidemiolog\w*|biochem\w*|clinical\s+(?:study|trial|review)|prevalence|incidence|"
    r"acknowledg\w*|valuable\s+comments|google\s+scholar|most\s+cited|"
    r"academic\s+(?:article|paper)|research\s+(?:paper|article)|peer[- ]reviewed|"
    r"university\s+press|issn|springer|elsevier|wiley|jstor|nature\s+\d{4}|science\s+\d{4})\b",
    re.I,
)
OPENALEX_API = "https://api.openalex.org/works"
CROSSREF_API = "https://api.crossref.org/works"
PMC_ESEARCH_API = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PMC_ESUMMARY_API = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
HEADERS = {
    "User-Agent": "ax0s-web-retrieval/0.2.1 (mailto:open@ax0s.io)",
    "Accept": "application/json",
}


def is_scholarly_query(query: str) -> bool:
    return bool(SCHOLAR_CUE_RE.search(query or ""))


def _decode_inverted_abstract(inv: dict | None, max_chars: int = 1200) -> str:
    if not isinstance(inv, dict) or not inv:
        return ""
    pos_words: list[tuple[int, str]] = []
    for word, positions in inv.items():
        if not isinstance(positions, list):
            continue
        for p in positions:
            if isinstance(p, int):
                pos_words.append((p, word))
    if not pos_words:
        return ""
    pos_words.sort(key=lambda x: x[0])
    return " ".join(w for _, w in pos_words)[:max_chars]


def _clean_query(query: str) -> str:
    q = re.sub(r"\bsite:[^\s]+", " ", query, flags=re.I)
    q = q.replace('"', " ")
    return " ".join(q.split())[:180]


async def _query_openalex(fetcher: Fetcher, clean_q: str, timeout: float) -> list[dict]:
    url = f"{OPENALEX_API}?{urlencode({'search': clean_q, 'per-page': 4})}"
    try:
        r = await fetcher.get(url, timeout=timeout, retries=0, paced=False, headers=HEADERS, exclusive_host=False)
        if r.status != 200:
            return []
        data = json.loads(r.body)
    except Exception:
        return []
    out: list[dict] = []
    for w in data.get("results") or []:
        title = (w.get("display_name") or w.get("title") or "").strip()
        if not title:
            continue
        oa = (w.get("open_access") or {}).get("oa_url")
        prim = ((w.get("primary_location") or {}).get("landing_page_url")) or w.get("doi")
        raw_url = oa or prim or w.get("id") or ""
        if not raw_url.startswith(("http://", "https://")):
            continue
        try:
            canon = normalize(raw_url)
        except URLRejected:
            continue
        authors = [
            ((a.get("author") or {}).get("display_name") or "").strip()
            for a in (w.get("authorships") or [])[:6]
        ]
        authors_s = ", ".join(a for a in authors if a)
        year = w.get("publication_year")
        venue = (((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "").strip()
        cited = w.get("cited_by_count")
        abstract = _decode_inverted_abstract(w.get("abstract_inverted_index")).strip()
        meta = " | ".join(p for p in [authors_s, venue, str(year) if year else "", f"cited {cited}" if cited is not None else ""] if p)
        body = f"{meta}\n{abstract}".strip() if abstract else meta
        if not body:
            continue
        out.append({
            "url": raw_url,
            "canonical_url": canon,
            "title": title,
            "snippet": body[:320],
            "source": host_of(canon).removeprefix("www."),
            "published_at": f"{year}-01-01T00:00:00+00:00" if year else None,
            "backend": "openalex",
            "engines": ["openalex"],
            "excerpts": [body] if abstract else [],
            "excerpt_matched": bool(abstract),
        })
    return out


async def _query_crossref(fetcher: Fetcher, clean_q: str, timeout: float) -> list[dict]:
    url = f"{CROSSREF_API}?{urlencode({'query': clean_q, 'rows': 4})}"
    try:
        r = await fetcher.get(url, timeout=timeout, retries=0, paced=False, headers=HEADERS, exclusive_host=False)
        if r.status != 200:
            return []
        data = json.loads(r.body)
    except Exception:
        return []
    out: list[dict] = []
    for item in ((data.get("message") or {}).get("items") or []):
        titles = item.get("title") or []
        title = (titles[0] if titles else "").strip()
        doi = (item.get("DOI") or "").strip()
        raw_url = (item.get("URL") or (f"https://doi.org/{doi}" if doi else "")).strip()
        if not title or not raw_url.startswith(("http://", "https://")):
            continue
        try:
            canon = normalize(raw_url)
        except URLRejected:
            continue
        authors = []
        for a in (item.get("author") or [])[:6]:
            nm = " ".join(p for p in (a.get("given") or "", a.get("family") or "") if p).strip()
            if nm:
                authors.append(nm)
        venue = ((item.get("container-title") or [""])[0] or "").strip()
        vol = item.get("volume") or ""
        pg = item.get("page") or ""
        parts = (((item.get("published") or {}).get("date-parts") or [[]])[0])
        year = parts[0] if parts else None
        raw_abs = re.sub(r"<[^>]+>", " ", item.get("abstract") or "")
        abstract = " ".join(raw_abs.split())[:1200]
        meta = " | ".join(
            p for p in [
                ", ".join(authors),
                " ".join(filter(None, [venue, f"vol.{vol}" if vol else "", f"pp.{pg}" if pg else ""])),
                str(year) if year else "",
            ] if p
        )
        body = f"{meta}\n{abstract}".strip() if abstract else meta
        if not body:
            continue
        out.append({
            "url": raw_url,
            "canonical_url": canon,
            "title": title,
            "snippet": body[:320],
            "source": host_of(canon).removeprefix("www."),
            "published_at": f"{year}-01-01T00:00:00+00:00" if year else None,
            "backend": "crossref",
            "engines": ["crossref"],
            "excerpts": [body] if abstract else [],
            "excerpt_matched": bool(abstract),
        })
    return out


async def _query_pmc(fetcher: Fetcher, clean_q: str, timeout: float) -> list[dict]:
    """Query NIH NCBI PubMed Central full-text index (10M+ open biomedical articles, zero key)."""
    # Keep top 7 salient words so PMC's implicit AND finds exact papers without over-constraining.
    toks = [w for w in content.tokens(clean_q) if len(w) >= 3 or w.isdigit()][:7]
    if len(toks) < 2:
        return []

    async def request(endpoint, **params):
        url = f"{endpoint}?{urlencode(dict(db='pmc', retmode='json', **params))}"
        r = await fetcher.get(url, timeout=timeout, retries=0, paced=False, headers=HEADERS, exclusive_host=False)
        return json.loads(r.body) if r.status == 200 else {}

    # ESearch IDs alone are not evidence. Batch the summaries under the original time budget.
    try:
        async with asyncio.timeout(timeout):
            data = await request(PMC_ESEARCH_API, term=" ".join(toks), retmax=3)
            hits = (data.get("esearchresult") or {}).get("idlist") or []
            ids = [str(i).strip().upper().removeprefix("PMC") for i in hits[:3]]
            ids = [sid for sid in ids if sid.isdigit()]
            if not ids:
                return []
            summaries = (await request(PMC_ESUMMARY_API, id=",".join(ids))).get("result") or {}
    except Exception:
        return []
    out: list[dict] = []
    for sid in ids:
        item = summaries.get(sid) or {}
        title = (item.get("title") or "").strip()
        authors = ", ".join(
            name for a in (item.get("authors") or [])[:6] if (name := (a.get("name") or "").strip())
        )
        venue = (item.get("fulljournalname") or item.get("source") or "").strip()
        date = (item.get("pubdate") or item.get("epubdate") or "").strip()
        meta = " | ".join(filter(None, (authors, venue, date)))
        abstract = " ".join((item.get("abstract") or item.get("summary") or "").split())[:1200]
        body = f"{meta}\n{abstract}".strip()
        if not title or not body:
            continue
        raw_url = f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{sid}/"
        try:
            canon = normalize(raw_url)
        except URLRejected:
            continue
        out.append({
            "url": raw_url,
            "canonical_url": canon,
            "title": title,
            "snippet": body[:320],
            "source": "pmc.ncbi.nlm.nih.gov",
            "published_at": None,
            "backend": "pmc",
            "engines": ["pmc"],
            "excerpts": [body] if abstract else [],
            "excerpt_matched": bool(abstract),
        })
    return out


async def search_scholarly(fetcher: Fetcher, query: str, objective: str, *, timeout: float = 0.85) -> list[dict]:
    """Query OpenAlex, CrossRef, and NIH PMC in parallel and keep high-relevance hits."""
    clean_q = _clean_query(query)
    if len(clean_q) < 6:
        return []
    q_toks = set(content.tokens(objective or clean_q))
    seen: set[str] = set()
    kept: list[tuple[float, dict]] = []

    def collect(batch: list[dict]) -> None:
        for row in batch:
            snippet = (row.get("snippet") or "").strip()
            if not snippet and not any(p.strip() for p in row.get("excerpts") or []):
                continue
            c = row["canonical_url"]
            if c in seen:
                continue
            hay = f"{row.get('title', '')} {snippet}".lower()
            cov = (len(q_toks & set(content.tokens(hay))) / len(q_toks)) if q_toks else 0.0
            if cov >= 0.30:
                seen.add(c)
                row["_cov"] = round(cov, 4)
                kept.append((cov, row))

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    tasks = [
        asyncio.create_task(provider(fetcher, clean_q, timeout))
        for provider in (_query_openalex, _query_crossref, _query_pmc)
    ]
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, timeout=max(0, deadline - loop.time()), return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
            for task in tasks:
                if task in done and not task.cancelled() and task.exception() is None:
                    collect(task.result())
            if kept and len(pending) == 1:
                # The web search may only wait another 50 ms for this lane. Once two
                # providers have replied, give the last one a short grace period.
                deadline = min(deadline, loop.time() + 0.04)
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    kept.sort(key=lambda x: -x[0])
    return [r for _, r in kept[:3]]
