"""Cross-query fusion and shared web/Wikipedia/scholarly result policy."""

import asyncio
import re
import time

from . import scholar, wiki
from .search import CODE_QUERY, SITE_OP, SiteScope, clean_rows, merge_rrf, result as search_result, scoped, site_query
from .service_common import SECRET, _can_append_wiki, _domain_excluded, _excluded_source, _is_direct_file_site_target, log, ms
from .service_excerpts import Speculation
from .urls import host_of, search_key


_MIRROR = re.compile(r"(?:^|\.)(wikiwand\.com|alchetron\.com|everything\.explained\.today|"
                     r"kids\.kiddle\.co|en-academic\.com|wikiless\.[a-z]+)$")


def wiki_hygiene(rows, query):
    """Fold mobile views after scope and exclusion checks. Never rewrite a fetch URL."""
    if len(rows) < 2 or not any(".wikipedia.org" in (r.get("canonical_url") or r.get("url") or "") for r in rows):
        return rows
    kept = {}
    for row in rows:
        key = search_key(row.get("canonical_url") or row["url"])
        if key not in kept:
            kept[key] = row
            continue
        old = kept[key]
        merged = {**old, "engines": list(dict.fromkeys((old.get("engines") or []) + (row.get("engines") or [])))}
        if row.get("excerpts") and (not old.get("excerpts") or (row.get("excerpt_matched") and not old.get("excerpt_matched"))):
            merged.update(excerpts=row["excerpts"], excerpt_matched=bool(row.get("excerpt_matched")))
        kept[key] = merged
    if not any(host_of(key) == "en.wikipedia.org" for key in kept):
        return list(kept.values())
    normal, mirrors = [], []
    for key, row in kept.items():
        mirror = _MIRROR.search(host_of(key))
        if mirror and mirror[1].split(".")[0] not in query.lower():
            mirrors.append(row)
        else:
            normal.append(row)
    return normal + mirrors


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
                return not _excluded_source(row, excluded)
            web, articles, papers = ([r for r in group if allowed(r)] for group in (web, articles, papers))
        web = clean_rows(web, query) or web
        articles = [r for r in articles if not r.get("wiki_generic") and (r.get("wiki_coverage") or 0) >= .35]
        if not fused:
            cap = 3 if len(query.split()) >= 10 or wiki.is_indirect_multihop(query) else 2
            articles = articles[:cap]
        if not any(r.get("backend") == "keenable" for r in web):
            if fused or articles or papers:
                extra = [self._clean_wiki_row(r) for r in articles[:4]]
                web = merge_rrf([*web, *extra, *(papers[:3] if fused else papers)], query=query, objective=focus)
            return wiki_hygiene(web, query)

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
                            excerpts, excerpt_chars, policy, objective):
        excluded = policy.domains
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
                                         policy, settings=self.s, max_results=max_results, fused=True)

            def on_batch(rows):
                reads.offer(policy.dated_rows(scoped(rows, scopes[i]), recover=True), i if reserve else 0)

            try:
                return await self._cached_search(key, news, fresh, lambda: self._web_search(
                    q, news, 16, time_range, region, backend, objective=focus, on_batch=on_batch if excerpts else None,
                    excerpts=excerpts, excerpt_chars=excerpt_chars, visible_results=max_results, policy=policy,
                    fresh=fresh,
                ))
            finally:
                if reserve:
                    reads.finish(i)

        web = [asyncio.create_task(branch(i, q)) for i, q in enumerate(queries)]
        articles, papers = [], []
        ready = {}

        def publish(rows):
            wiki.index_articles(ready, [r for r in rows if r.get("excerpts") and not _excluded_source(r, excluded)])

        if (excerpts and not news and backend != "ddgs" and self.s.wikipedia_fast_path
                and not policy.dated and not policy.allow
                and "_search_uncached" not in self.__dict__
                and not _domain_excluded("https://en.wikipedia.org/wiki/Main_Page", excluded)):
            for q, scope in zip(queries, scopes):
                if scope:
                    continue
                if not (SITE_OP.search(q) and not wiki.strip_wiki_site(q)[1]) and not CODE_QUERY.search(q):
                    articles.append(asyncio.create_task(wiki.search_wikipedia(
                        self.fetcher, q, focus, excerpt_chars, timeout=1.35, on_ready=publish,
                    )))
                if scholar.is_scholarly_query(q):
                    papers.append(asyncio.create_task(scholar.search_scholarly(self.fetcher, q, focus, timeout=.85)))
        try:
            results = await asyncio.gather(*web, return_exceptions=True)
            rows, route = [], []
            outcomes, failed, searched = set(), [], []
            for i, result in enumerate(results):
                if not isinstance(result, dict):
                    log.error("search branch failed", exc_info=result)
                    outcomes.add("failed")
                    failed.append({"query": queries[i], "error": {
                        "kind": "internal_error", "message": f"{type(result).__name__}: {str(result)[:160]}"}})
                    continue
                searched.append(result["searched_at"])
                outcomes.add(result.get("outcome") or "failed")
                if (result.get("outcome") or "failed") == "failed":
                    failed.append({"query": queries[i], "error": result.get("error") or {
                        "kind": "search_failed", "message": "the search failed; see route"}})
                route.extend(result.get("route") or [])
                hits = scoped(result.get("results") or [], scopes[i])
                site, _ = site_query(queries[i])
                if (excerpts and site and _is_direct_file_site_target(site, len(hits))
                        and (direct := search_result("https://" + site, site, "", "direct", ["direct"], None))):
                    hits = [*hits, direct]
                for r in hits:
                    # Distinct query/engine pairs may vote independently for one URL.
                    engines = r.get("engines") or [r.get("backend") or "web"]
                    rows.append({**r, "engines": [f"q{i}:{e}" for e in engines]})
            if articles or papers:
                neural = any(r.get("backend") == "keenable" for r in rows)
                _, pending = await asyncio.wait([*articles, *papers], timeout=.05 if neural else .20)
                await cancel_tasks(pending)
            wiki_rows, scholar_rows = _finished(articles), _finished(papers)
            publish(wiki_rows)
            for source, extra in (("wikipedia", wiki_rows), ("scholar", scholar_rows)):
                if extra:
                    route.insert(0, {"backend": source, "ms": ms(t0), "results": len(extra)})
            rows = self._combine(combined, focus, rows, wiki_rows, scholar_rows,
                                 max_results, excerpt_chars, excluded, fused=True)
            rows = policy.dated_rows(rows, recover=excerpts)[:max_results]
            for i, r in enumerate(rows, 1):
                r["engines"] = list(dict.fromkeys(e.split(":", 1)[-1] for e in r.get("engines") or []))
                r["rank"] = i
            if excerpts and rows:
                rows = await self._attach_excerpts(combined, rows, excerpt_chars, route, fresh, objective=focus,
                                                   prefetched_tasks=reads.tasks, first_batch_at=reads.first_batch_at,
                                                   ready_wiki=ready, excluded=excluded, request_start=t0)
            route.append({"step": "fuse", "queries": len(queries), "results": len(rows), "ms": ms(t0)})
            if rows:
                outcome = "degraded" if outcomes & {"degraded", "failed"} else "ok"
            else:
                outcome = "failed" if failed else "empty"
            out = {"query": combined, "queries": queries, "outcome": outcome, "results": rows, "route": route, "cached": False}
            if searched:
                out["searched_at"] = min(searched)
            if failed:
                out["failed_queries"] = failed
                if not rows:
                    out["error"] = {**failed[0]["error"], "query": failed[0]["query"]}
            return out
        finally:
            await cancel_tasks([*web, *articles, *papers, *reads.tasks.values()])
