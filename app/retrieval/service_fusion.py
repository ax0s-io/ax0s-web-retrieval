"""Cross-query fusion and shared web/Wikipedia/scholarly result policy."""

import asyncio
import time

from . import scholar, wiki
from .search import CODE_QUERY, SITE_OP, SiteScope, is_query_echo_spam, merge_rrf, scoped, site_query
from .urls import URLRejected, host_of, normalize
from .service_common import SECRET, _can_append_wiki, _domain_excluded, _is_direct_file_site_target, ms
from .service_excerpts import Speculation


async def cancel_tasks(tasks):
    tasks = [t for t in tasks if t is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _finished(tasks):
    return [r for t in tasks if t.done() and not t.cancelled() and not t.exception() for r in t.result() or []]


def _wiki_upgrade(row, article, chars, fused):
    new = article.get("excerpts")
    if not new:
        return
    # Cross-query fusion prefers Wikipedia. A single neural query keeps a rich
    # passage unless the article has strong predicate or better term coverage.
    if not fused:
        old = row.get("excerpts") or []
        coverage = article.get("wiki_coverage") or 0
        if not (len(" ".join(old)) < 600 or (article.get("wiki_pred_coverage") or 0) >= .80
                or (coverage >= .55 and coverage > (row.get("_cov") or 0) + .10)):
            return
        if old and sum(map(len, new + old)) <= chars + 400:
            new = list(dict.fromkeys(new + old))
    row.update(excerpts=new, excerpt_matched=bool(article.get("excerpt_matched")))


class FusionMixin:
    def _combine(self, query, focus, web, articles, papers, limit, chars, excluded, *, fused=False):
        """Keep neural order; use lexical RRF only for non-neural results."""
        if excluded:
            def allowed(row):
                return not _domain_excluded(row.get("url") or row.get("canonical_url") or "", excluded)
            web, articles, papers = ([r for r in group if allowed(r)] for group in (web, articles, papers))
        web = [r for r in web if not is_query_echo_spam(
            r.get("url") or r.get("canonical_url") or "", r.get("title") or "", query,
        )] or web
        articles = [r for r in articles if not r.get("wiki_generic") and (r.get("wiki_coverage") or 0) >= .35]
        if not fused:
            cap = 3 if len(query.split()) >= 10 or wiki.is_indirect_multihop(query) else 2
            articles = articles[:cap]
        if not any(r.get("backend") == "keenable" for r in web):
            if not fused and not articles and not papers:
                return web
            extra = [self._clean_wiki_row(r) for r in articles[:4]]
            return merge_rrf([*web, *extra, *(papers[:3] if fused else papers)], query=query, objective=focus)

        rows = merge_rrf(web) if fused else [dict(r) for r in web]
        by_url = {r["canonical_url"]: r for r in rows}
        added = []
        for article in articles:
            url = article["canonical_url"]
            if url in by_url:
                _wiki_upgrade(by_url[url], article, chars, fused)
            elif not added and _can_append_wiki(query, article):
                added.append(self._clean_wiki_row(article))
        for paper in papers:
            url = paper["canonical_url"]
            if url in by_url:
                row = by_url[url]
                if paper.get("excerpts") and not row.get("excerpts"):
                    row.update(excerpts=paper["excerpts"], excerpt_matched=bool(paper.get("excerpt_matched")))
            elif len(added) < 2 and (fused or paper.get("excerpts") or (paper.get("snippet") or "").strip()):
                added.append(paper)
                by_url[url] = paper
        # Protect the top eight and retain displaced witnesses for multihop discovery.
        at = min(len(rows), max(8, limit - len(added)))
        rows[at:at] = added[:max(0, limit - at)]
        return rows

    async def _search_fused(self, queries, mode, max_results, time_range, region, backend, fresh,
                            excerpts, excerpt_chars, excluded, objective):
        t0 = time.monotonic()
        combined = " | ".join(queries)
        if any(SECRET.search(q) for q in queries):
            return {"query": combined, "queries": queries, "outcome": "failed", "results": [], "route": [], "cached": False,
                    "error": {"kind": "sensitive_query", "message": "the query looks like it contains a credential; "
                              "queries go to public search engines, so remove it and search again"}}
        news = mode == "news"
        scopes = [SiteScope.parse(q) for q in queries]
        focus = objective or " ".join(site_query(q)[1] for q in queries)
        reserve = excerpts and self.s.fused_branch_reserve
        reads = Speculation(self, combined, focus, excerpt_chars, fresh, excluded, max_results, len(queries) if reserve else 1)

        async def branch(i, q):
            key = self._search_cache_key(q, mode, time_range, region, backend, excerpts, excerpt_chars, focus,
                                         excluded, settings=self.s, max_results=max_results, fused=True)

            def on_batch(rows):
                reads.offer(scoped(rows, scopes[i]), i if reserve else 0)

            try:
                return await self._cached_search(key, news, fresh, lambda: self._web_search(
                    q, news, 16, time_range, region, backend, objective=focus, on_batch=on_batch if excerpts else None,
                    excerpts=excerpts, excerpt_chars=excerpt_chars, excluded=excluded, visible_results=max_results,
                ))
            finally:
                if reserve:
                    reads.finish(i)

        web = [asyncio.create_task(branch(i, q)) for i, q in enumerate(queries)]
        articles, papers = [], []
        if (excerpts and not news and backend != "ddgs" and self.s.wikipedia_fast_path
                and "_search_uncached" not in self.__dict__
                and not _domain_excluded("https://en.wikipedia.org/wiki/Main_Page", excluded)):
            for q, scope in zip(queries, scopes):
                if scope:
                    continue
                if not (SITE_OP.search(q) and not wiki.strip_wiki_site(q)[1]) and not CODE_QUERY.search(q):
                    articles.append(asyncio.create_task(wiki.search_wikipedia(self.fetcher, q, focus, excerpt_chars, timeout=1.35)))
                if scholar.is_scholarly_query(q):
                    papers.append(asyncio.create_task(scholar.search_scholarly(self.fetcher, q, focus, timeout=.85)))
        try:
            results = await asyncio.gather(*web, return_exceptions=True)
            rows, route = [], []
            outcomes, errors = set(), []
            for i, result in enumerate(results):
                if not isinstance(result, dict):
                    continue
                outcomes.add(result.get("outcome") or "failed")
                if result.get("error"):
                    errors.append(result["error"])
                route.extend(result.get("route") or [])
                hits = scoped(result.get("results") or [], scopes[i])
                site, _ = site_query(queries[i])
                if excerpts and site and _is_direct_file_site_target(site, len(hits)):
                    direct = "https://" + site
                    try:
                        canon = normalize(direct)
                        hits = [*hits, {"url": direct, "canonical_url": canon, "title": site, "snippet": "",
                                        "source": host_of(canon).removeprefix("www."), "published_at": None, "backend": "direct"}]
                    except URLRejected:
                        pass
                for r in hits:
                    # Distinct query/engine pairs may vote independently for one URL.
                    engines = r.get("engines") or [r.get("backend") or "web"]
                    rows.append({**r, "engines": [f"q{i}:{e}" for e in engines]})
            if articles or papers:
                neural = any(r.get("backend") == "keenable" for r in rows)
                _, pending = await asyncio.wait([*articles, *papers], timeout=.05 if neural else .20)
                await cancel_tasks(pending)
            wiki_rows, scholar_rows = _finished(articles), _finished(papers)
            for source, extra in (("wikipedia", wiki_rows), ("scholar", scholar_rows)):
                if extra:
                    route.insert(0, {"backend": source, "ms": ms(t0), "results": len(extra)})
            rows = self._combine(combined, focus, rows, wiki_rows, scholar_rows,
                                 max_results, excerpt_chars, excluded, fused=True)[:max_results]
            for i, r in enumerate(rows, 1):
                r["engines"] = list(dict.fromkeys(e.split(":", 1)[-1] for e in r.get("engines") or []))
                r["rank"] = i
            if excerpts and rows:
                rows = await self._attach_excerpts(combined, rows, excerpt_chars, route, fresh, objective=focus,
                                                   prefetched_tasks=reads.tasks, first_batch_at=reads.first_batch_at)
            route.append({"step": "fuse", "queries": len(queries), "results": len(rows), "ms": ms(t0)})
            if rows:
                outcome = "degraded" if "degraded" in outcomes or ("failed" in outcomes and "ok" not in outcomes) else "ok"
            else:
                outcome = "failed" if "failed" in outcomes and not outcomes.intersection(("ok", "empty")) else "empty"
            out = {"query": combined, "queries": queries, "outcome": outcome, "results": rows, "route": route, "cached": False}
            if not rows and errors:
                out["error"] = errors[0]
            return out
        finally:
            await cancel_tasks([*web, *articles, *papers, *reads.tasks.values()])
