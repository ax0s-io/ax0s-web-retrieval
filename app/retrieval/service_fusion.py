"""Cross-query fusion and speculative excerpt scheduling."""

import asyncio
import time

from . import scholar, wiki
from .excerpts import BranchReserve, Start
from .search import CODE_QUERY, SITE_OP, SiteScope, is_query_echo_spam, merge_rrf, scoped, site_query as _site_query
from .urls import URLRejected, host_of, normalize
from .service_common import (
    EXCERPT_FETCH_TIMEOUT, EXCERPT_MAX_BYTES, EXCERPT_MAX_PAGES, EXCERPT_PDF_MAX_PAGES, SECRET,
    _can_append_wiki, _can_excerpt, _domain_excluded, _is_direct_file_site_target, ms,
)


class FusionMixin:
    async def _search_fused(
        self,
        queries: list[str],
        mode: str,
        max_results: int,
        time_range: str | None,
        region: str,
        backend: str,
        fresh: bool,
        excerpts: bool,
        excerpt_chars: int,
        excluded: tuple[str, ...],
        objective: str | None,
    ) -> dict:
        """Run multiple complementary queries in parallel, deduplicate and fuse via RRF,
        and fetch excerpts ONCE across the top unique candidates."""
        t0 = time.monotonic()
        for q in queries:
            if SECRET.search(q):
                return {"query": " | ".join(queries), "queries": queries, "outcome": "failed", "results": [], "route": [], "cached": False,
                        "error": {"kind": "sensitive_query", "message": "the query looks like it contains a credential; "
                                  "queries go to public search engines, so remove it and search again"}}
        news = mode == "news"
        combined_q = " | ".join(queries)
        scopes = [SiteScope.parse(q) for q in queries]
        focus_obj = objective or " ".join(_site_query(q)[1] for q in queries)
        country, _, language = (region or "").partition("-")
        country = "GB" if country == "uk" else country.upper()
        lang = "all" if region == "wt-wt" else (f"{language}-{country}" if language else None)

        spec_tasks: dict[str, asyncio.Task] = {}
        spec_hosts: dict[str, int] = {}
        first_batch_at: float | None = None
        spec_view = {"objective": focus_obj, "max_chars": excerpt_chars, "offset": 0, "section": None, "format": "auto", "_track_cov": True}

        reserve = BranchReserve(len(queries), EXCERPT_MAX_PAGES) if excerpts and self.s.fused_branch_reserve else None

        def start_read(item: Start) -> None:
            spec_tasks[item.canonical] = asyncio.create_task(
                self._read_one(
                    item.url, spec_view, "never", fresh,
                    http_timeout=EXCERPT_FETCH_TIMEOUT, http_retries=0,
                    http_max_bytes=EXCERPT_MAX_BYTES, pdf_max_pages=EXCERPT_PDF_MAX_PAGES,
                )
            )

        def on_batch(index: int, batch_rows: list[dict]) -> None:
            nonlocal first_batch_at
            if not excerpts:
                return
            if first_batch_at is None:
                first_batch_at = time.monotonic()
            candidates = []
            for r in scoped(batch_rows, scopes[index]):
                if len(spec_tasks) >= EXCERPT_MAX_PAGES:
                    break
                url = r.get("url") or ""
                canon = r.get("canonical_url") or url
                if not url or canon in spec_tasks or (excluded and _domain_excluded(url, excluded)):
                    continue
                if wiki.wikipedia_title_from_url(url) or not _can_excerpt(url):
                    continue
                if is_query_echo_spam(url, r.get("title") or "", combined_q):
                    continue
                host = host_of(url).removeprefix("www.")
                item = Start(url, canon, host)
                if reserve:
                    candidates.append(item)
                elif spec_hosts.get(host, 0) < 2:
                    spec_hosts[host] = spec_hosts.get(host, 0) + 1
                    start_read(item)
            if reserve:
                for item in reserve.offer(index, candidates):
                    start_read(item)

        async def fetch_sub(index: int, q: str) -> dict:
            ckey = self._search_cache_key(
                q, mode, time_range, region, backend, excerpts, excerpt_chars, focus_obj, excluded,
                settings=self.s, max_results=max_results, fused=True,
            )
            if not fresh and (hit := self.cache.get("search", ckey)):
                r = dict(hit)
                r["route"] = list(r.get("route") or [])
                return r
            uncached_is_default = self._uses_default_search()
            if uncached_is_default:
                r = await self._search_uncached(
                    q, news, 16, time_range, region, lang, backend,
                    objective=focus_obj, on_batch=lambda rows: on_batch(index, rows),
                    excerpts=excerpts, excerpt_chars=excerpt_chars, excluded=excluded,
                    visible_results=max_results,
                )
            else:
                r = await self._search_uncached(q, news, 16, time_range, region, lang, backend)
            if r["outcome"] in ("ok", "empty"):
                self.cache.set("search", ckey, r, self.s.news_ttl if news else self.s.search_ttl)
            elif r["outcome"] == "degraded":
                self.cache.set("search", ckey, r, self.s.degraded_ttl)
            return r

        async def run_one_sub(index: int, q: str) -> dict:
            try:
                return await fetch_sub(index, q)
            finally:
                # Cache hits, errors and empty searches also release their unused slots.
                # Cancellation is teardown: don't add tasks after the cleanup snapshot.
                if reserve and not asyncio.current_task().cancelling():
                    for item in reserve.finish(index):
                        start_read(item)

        # Launch all web queries + parallel Wikipedia + parallel Scholarly lanes concurrently.
        web_tasks = [asyncio.create_task(run_one_sub(i, q)) for i, q in enumerate(queries)]
        wiki_tasks: list[asyncio.Task] = []
        scholar_tasks: list[asyncio.Task] = []
        if (
            not news
            and backend != "ddgs"
            and self.s.wikipedia_fast_path
            and "_search_uncached" not in self.__dict__
            and not _domain_excluded("https://en.wikipedia.org/wiki/Main_Page", excluded)
        ):
            for q, scope in zip(queries, scopes):
                if scope:
                    continue
                _, is_sw, _ = wiki.strip_wiki_site(q)
                if not (SITE_OP.search(q) and not is_sw) and not CODE_QUERY.search(q):
                    wiki_tasks.append(asyncio.create_task(
                        wiki.search_wikipedia(self.fetcher, q, focus_obj, excerpt_chars, timeout=1.35)
                    ))
                if scholar.is_scholarly_query(q):
                    scholar_tasks.append(asyncio.create_task(
                        scholar.search_scholarly(self.fetcher, q, focus_obj, timeout=0.85)
                    ))

        try:
            web_results = await asyncio.gather(*web_tasks, return_exceptions=True)
            aux_tasks = [*wiki_tasks, *scholar_tasks]
            if aux_tasks:
                is_k_fused = any(
                    isinstance(wr, dict) and any(r.get("backend") == "keenable" for r in (wr.get("results") or []))
                    for wr in web_results
                )
                _, aux_pending = await asyncio.wait(aux_tasks, timeout=0.05 if is_k_fused else 0.20)
                for pt in aux_pending:
                    pt.cancel()
                if aux_pending:
                    await asyncio.gather(*aux_pending, return_exceptions=True)
            wiki_res = [t.result() if (t.done() and not t.cancelled() and not t.exception()) else [] for t in wiki_tasks]
            scholar_res = [t.result() if (t.done() and not t.cancelled() and not t.exception()) else [] for t in scholar_tasks]

            all_rows: list[dict] = []
            route: list[dict] = []
            outcomes: list[str] = []
            errors: list[dict] = []
            for idx_q, wr in enumerate(web_results):
                if not isinstance(wr, dict):
                    continue
                outcomes.append(wr.get("outcome") or "failed")
                if wr.get("error"):
                    errors.append(wr["error"])
                route.extend(wr.get("route") or [])
                q_str = queries[idx_q]
                q_res = scoped(wr.get("results") or [], scopes[idx_q])
                for r in q_res:
                    # Tag engine with subquery index so cross-query URL corroboration boosts RRF naturally.
                    engs = [f"q{idx_q}:{e}" for e in (r.get("engines") or [r.get("backend") or "web"])]
                    all_rows.append({**r, "engines": engs, "_orig_engines": r.get("engines") or []})
                site, _ = _site_query(q_str)
                if excerpts and site and _is_direct_file_site_target(site, len(q_res)):
                    direct_url = "https://" + site
                    if not (excluded and _domain_excluded(direct_url, excluded)):
                        try:
                            dc = normalize(direct_url)
                            all_rows.append({
                                "url": direct_url, "canonical_url": dc, "title": site,
                                "snippet": "", "source": host_of(dc).removeprefix("www."),
                                "published_at": None, "backend": "direct",
                                "engines": [f"q{idx_q}:direct"], "_orig_engines": ["direct"],
                            })
                        except URLRejected:
                            pass

            wiki_raw_extra: list[dict] = []
            for wr in wiki_res:
                if isinstance(wr, list):
                    for r in wr:
                        if not r.get("wiki_generic") and float(r.get("wiki_coverage") or 0.0) >= 0.35:
                            wiki_raw_extra.append(r)
            wiki_extra = [self._clean_wiki_row(r) for r in wiki_raw_extra]
            if wiki_extra:
                route.insert(0, {"backend": "wikipedia", "ms": ms(t0), "results": len(wiki_extra)})

            scholar_extra: list[dict] = []
            for sr in scholar_res:
                if isinstance(sr, list):
                    scholar_extra.extend(sr)
            if scholar_extra:
                route.insert(0, {"backend": "scholar", "ms": ms(t0), "results": len(scholar_extra)})

            if excluded:
                all_rows = [r for r in all_rows if not _domain_excluded(r.get("url") or "", excluded)]
            non_spam = [r for r in all_rows if not is_query_echo_spam(r.get("url") or r.get("canonical_url") or "", r.get("title") or "", combined_q)]
            if non_spam:
                all_rows = non_spam

            if any(r.get("backend") == "keenable" for r in all_rows):
                # Pure cross-query RRF preserves Keenable's neural rank order across subqueries
                # without bag-of-words penalties, while upgrading matching Wikipedia URLs in-place.
                fused = merge_rrf(all_rows)
                by_canon = {r["canonical_url"]: r for r in fused}
                appends: list[dict] = []
                for er in wiki_raw_extra:
                    c = er["canonical_url"]
                    if c in by_canon:
                        if er.get("excerpts"):
                            by_canon[c]["excerpts"] = er["excerpts"]
                            by_canon[c]["excerpt_matched"] = bool(er.get("excerpt_matched"))
                    elif not appends and _can_append_wiki(combined_q, er):
                        appends.append(self._clean_wiki_row(er))
                for sr in scholar_extra:
                    c = sr["canonical_url"]
                    if c in by_canon:
                        if sr.get("excerpts") and not by_canon[c].get("excerpts"):
                            by_canon[c]["excerpts"] = sr["excerpts"]
                            by_canon[c]["excerpt_matched"] = bool(sr.get("excerpt_matched"))
                    elif len(appends) < 2:
                        appends.append(sr)
                if appends:
                    if len(fused) >= max_results:
                        keep_n = max(min(len(fused), 8), max_results - len(appends))
                        fused = [*fused[:keep_n], *appends[: max(0, max_results - keep_n)]]
                    else:
                        fused.extend(appends)
            else:
                fused = merge_rrf([*all_rows, *wiki_extra[:4], *scholar_extra[:3]], query=combined_q, objective=focus_obj)
            # Restore clean engine names after cross-query RRF fusion.
            rows: list[dict] = []
            for i, r in enumerate(fused[:max_results], 1):
                orig = r.pop("_orig_engines", None)
                if orig:
                    r["engines"] = list(dict.fromkeys(orig))
                else:
                    r["engines"] = list(dict.fromkeys(e.split(":", 1)[-1] for e in (r.get("engines") or [])))
                r["rank"] = i
                rows.append(r)

            if excerpts and rows:
                rows = await self._attach_excerpts(
                    combined_q, rows, excerpt_chars, route, fresh,
                    objective=focus_obj, prefetched_tasks=spec_tasks, first_batch_at=first_batch_at,
                )
            route.append({"step": "fuse", "queries": len(queries), "results": len(rows), "ms": ms(t0)})
            if rows:
                outcome = "degraded" if ("degraded" in outcomes or ("failed" in outcomes and "ok" not in outcomes)) else "ok"
            elif "failed" in outcomes and "ok" not in outcomes and "empty" not in outcomes:
                outcome = "failed"
            else:
                outcome = "empty"
            out = {
                "query": " | ".join(queries),
                "queries": queries,
                "outcome": outcome,
                "results": rows,
                "route": route,
                "cached": False,
            }
            if not rows and errors:
                out["error"] = errors[0]
            return out
        finally:
            cleanup = [*web_tasks, *wiki_tasks, *scholar_tasks, *spec_tasks.values()]
            for t in cleanup:
                if not t.done():
                    t.cancel()
            pending_all = [t for t in cleanup if not t.done()]
            if pending_all:
                await asyncio.gather(*pending_all, return_exceptions=True)
