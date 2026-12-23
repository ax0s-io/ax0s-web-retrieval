"""Streaming search with parallel Wikipedia, scholarly and follow-up evidence."""

import asyncio
import time

from . import multihop, routing, scholar, wiki
from .search import SITE_URL_RE, SiteScope, is_query_echo_spam, scoped
from .search_focus import SearchFocus
from .service_common import _domain_excluded, _excluded_source, ms
from .service_excerpts import Speculation
from .service_fusion import cancel_tasks


def _unique(rows):
    return list({r.get("canonical_url") or r.get("url") or id(r): r for r in rows}.values())


async def _optional(task, timeout):
    if task is None:
        return []
    try:
        return await asyncio.wait_for(task, timeout) or []
    except Exception:
        return []


class StreamingMixin:
    async def _search_one_streaming(self, query, focus_obj, max_results, time_range, region, backend,
                                    fresh, excerpt_chars, policy, *, is_site_wiki=False):
        t0 = time.monotonic()
        excluded = policy.domains

        def allowed(articles):
            return [r for r in articles if not _excluded_source(r, excluded)]

        evidence = None
        defer_focus = query == focus_obj and self._can_keenable(False, backend)
        if query == focus_obj and not defer_focus:
            evidence = SearchFocus.for_query(query)

        async def wiki_only(articles, path):
            rows = [{**self._clean_wiki_row(r), "rank": i} for i, r in enumerate(articles[:max_results], 1)]
            if evidence:
                sources = {}
                wiki.index_articles(sources, articles)
                await asyncio.to_thread(evidence.wiki, rows, sources, excerpt_chars)
            step = {"backend": "wikipedia", "ms": ms(t0), "results": len(rows), "fast_path": path}
            return {"query": query, "outcome": "ok", "results": rows, "route": [step], "cached": False}

        if is_site_wiki:
            articles = allowed(await wiki.search_wikipedia(self.fetcher, query, focus_obj, excerpt_chars, timeout=2.0))
            if articles:
                return await wiki_only(articles, "site_wikipedia")

        reads = Speculation(self, query, evidence or focus_obj, excerpt_chars, fresh, excluded, max_results)
        ready = {}

        def local_focus():
            # A configured provider may time out or return nothing. Restore the same
            # evidence selection as a local search before the first speculative read.
            nonlocal evidence, defer_focus
            if defer_focus:
                evidence = SearchFocus.for_query(query)
                reads.focus = evidence or focus_obj
                defer_focus = False

        def on_local_batch(rows):
            local_focus()
            reads.offer(rows)

        def publish(articles):
            wiki.index_articles(ready, [r for r in allowed(articles) if r.get("excerpts")])

        def early_accept(articles):
            return self._wiki_can_early_commit(query, focus_obj, allowed(articles))

        follow = (max_results >= 6 and not time_range and self._can_keenable(False, backend)
                  and not any("/" in m[1].rstrip("/") for m in SITE_URL_RE.finditer(query))
                  and multihop.is_multihop_query(query))
        graph = follow and "_read_one" not in self.__dict__ and routing.is_forced_multihop_pro(query)
        wiki_task = None if is_site_wiki else asyncio.create_task(wiki.search_wikipedia(
            self.fetcher, query, focus_obj, excerpt_chars, early_accept=early_accept, on_ready=publish, include_links=graph,
        ))
        scholar_task = None
        if not is_site_wiki and scholar.is_scholarly_query(query):
            scholar_task = asyncio.create_task(scholar.search_scholarly(self.fetcher, query, focus_obj, timeout=.85))
        search_task = asyncio.create_task(self._web_search(
            query, False, 20, time_range, region, backend, objective=focus_obj, on_batch=on_local_batch if defer_focus else reads.offer,
            excerpts=True, excerpt_chars=excerpt_chars, policy=policy, visible_results=max_results, fresh=fresh,
        ))
        try:
            done = set()
            if wiki_task:
                done, _ = await asyncio.wait({wiki_task, search_task}, return_when=asyncio.FIRST_COMPLETED)
            if wiki_task in done:
                articles = allowed(await _optional(wiki_task, 0))
                if articles and self._wiki_can_early_commit(query, focus_obj, articles):
                    return await wiki_only(articles, "early_commit")
            res = await search_task
            neural = any(r.get("backend") == "keenable" for r in res["results"])
            if not neural:
                local_focus()
            if wiki_task not in done:
                # Don't wait for slower Wiki lanes after a neural answer. Retain finished pages.
                articles = allowed(await _optional(wiki_task, 0 if neural else .14)) or _unique(ready.values())
            publish(articles)  # Include the optional second hop, even if it missed the pool cut.
            route = list(res.get("route") or [])
            if articles:
                route.insert(0, {"backend": "wikipedia", "ms": ms(t0), "results": len(articles)})
            papers = await _optional(scholar_task, .15)
            if papers:
                route.insert(0, {"backend": "scholar", "ms": ms(t0), "results": len(papers)})
            pool = self._combine(query, focus_obj, res["results"], articles, papers, max_results, excerpt_chars, excluded)
            if neural and follow:
                planner = _Followup(self, query, focus_obj, max_results, excerpt_chars, excluded, route, graph, fresh)
                pool = await planner.run(pool, _unique([*ready.values(), *articles]))
            rows = [{**r, "rank": i} for i, r in enumerate(pool[:max_results], 1)]
            if rows:
                rows = await self._attach_excerpts(
                    query, rows, excerpt_chars, route, fresh, objective=focus_obj, ready_wiki=ready,
                    prefetched_tasks=reads.tasks, first_batch_at=reads.first_batch_at, excluded=excluded,
                    evidence=evidence, request_start=t0,
                )
                rows = [self._clean_wiki_row(r) for r in rows]
            res = {**res, "query": query, "results": rows, "route": route, "cached": False}
            if not rows and res["outcome"] == "ok":
                res["outcome"] = "empty"
            elif rows and res.get("outcome") in ("empty", "failed"):
                res["outcome"] = "degraded" if res.pop("error", None) else "ok"
            return res
        finally:
            await cancel_tasks([wiki_task, search_task, scholar_task, *reads.tasks.values()])


class _Followup:
    """Bounded one-search state. Only rows retained in the visible window can close a gap."""

    def __init__(self, service, query, focus, limit, chars, excluded, route, graph, fresh=False):
        self.service, self.query, self.focus = service, query, focus
        self.limit, self.chars, self.route = limit, chars, route
        self.excluded = lambda url: _domain_excluded(url, excluded)
        self.wiki_enabled = service.s.wikipedia_fast_path and "_read_one" not in service.__dict__
        self.graph, self.fresh = graph, fresh

    def _plan(self):
        # Keep first-hop witnesses available for binding even if a promotion failed.
        return multihop.plan_followup(
            self.query, self.rows + self.tail, ready_wiki=self.ready, max_results=self.limit, excluded_fn=self.excluded,
        )

    def _merge(self, candidates, *, trusted, needs=None, residual=None):
        if not candidates:
            return
        plan = self.plan
        bridge, predicate = residual or (plan.bridge_entity, plan.target_predicate or self.focus)
        self.rows = multihop.merge_followup_evidence(
            self.rows, candidates, max_results=self.limit, query=self.query, target_predicate=predicate,
            bridge_entity=bridge, max_injected=1 if residual else 2, trusted_followup=trusted,
            extra_needs=needs if needs is not None else plan.wiki_titles,
        )

    def _expose(self):
        if not self.plan.hidden_wiki_hits or not self.ready:
            return
        n = len(self.rows)
        exposed = multihop.expose_hidden_wiki_passages(self.rows, self.ready, self.query, self.plan, excerpt_chars=self.chars)
        self.rows = exposed[:n]
        self._merge([self.service._clean_wiki_row(r) for r in exposed[n:]], trusted=self.plan.trusted_followup)
        self.plan = self._plan()

    def _seen_titles(self, *, include_stubs=False):
        names = [wiki.wikipedia_title_from_url(r.get("url") or "") for r in self.rows if r.get("excerpts")]
        names.extend(r.get("wiki_title") for r in self.ready if include_stubs or r.get("excerpts"))
        return {name.replace("_", " ").casefold() for name in names if name}

    def _targets(self):
        targets = self.plan.wiki_titles[:4]
        if len(targets) < 4:
            seen = self._seen_titles() | {t.casefold() for t, _ in targets}
            for extract in (multihop.extract_typed_wiki_targets, multihop.extract_comparison_wiki_targets):
                for title, objective in extract(self.query, limit=4):
                    if title.casefold() not in seen and len(targets) < 4:
                        seen.add(title.casefold())
                        targets.append((title, objective))
        return targets

    async def _wiki(self, step, targets, objective, *, trusted, residual=False):
        """One bounded batch; graph targets are untrusted, residual bridges get one slot."""
        start = time.monotonic()
        batch = targets[:1 if residual else 4]
        titles = [t for t, _ in batch]
        detail = {"step": step, **({"title": titles[0]} if residual else {"titles": len(titles)})}
        try:
            hits = await wiki.fetch_wikipedia_titles(
                self.service.fetcher, titles, objective, min(self.chars, 1400), timeout=.35,
                objectives=None if residual else dict(batch), include_links=self.graph and step == "multihop_wiki",
            )
        except Exception as exc:
            hits = {}
            detail["error"] = type(exc).__name__
        found = {}
        for row in (hits or {}).values():
            if isinstance(row, dict) and row.get("excerpts"):
                url = row.get("canonical_url") or row.get("url")
                if url and not self.excluded(url) and not self.excluded(row.get("url") or url):
                    found.setdefault(url, row)
        self.route.append({**detail, "fetched": len(found), "ms": ms(start)})
        self._merge([self.service._clean_wiki_row(r) for r in found.values()], trusted=trusted,
                    needs=targets, residual=batch[0] if residual else None)
        if not residual:
            self.ready = _unique([*self.ready, *found.values()])
        # Even an empty first batch can leave two independent operands unresolved.
        if found or step == "multihop_wiki":
            self.plan = self._plan()
            if not residual:
                self._expose()
        return list(found.values())

    async def _residual(self, evidence):
        if not self.wiki_enabled:
            return False
        targets = multihop.plan_residual_wiki_bridge(self.query, self.rows, evidence, self.first_plan)
        if not targets:
            return False
        await self._wiki("multihop_residual_wiki", targets, targets[0][1], trusted=True, residual=True)
        return True

    async def run(self, pool, ready):
        self.rows, self.tail, self.ready = pool[:self.limit], pool[self.limit:], ready
        self.plan = self.first_plan = self._plan()
        self._expose()
        promotions = [pool[i] for i in self.plan.tail_promotions if self.limit <= i < len(pool)]
        if promotions:
            self._merge(promotions, trusted=False)
            self.plan = self._plan()

        evidence = []
        if self.wiki_enabled and (targets := self._targets()):
            trusted = self.plan.trusted_followup or len(targets) > len(self.plan.wiki_titles)
            evidence = await self._wiki("multihop_wiki", targets, self.plan.target_predicate or self.focus, trusted=trusted)
        if self.graph and self.plan.coverage < .67 and self.ready:
            links = wiki.rank_clue_links(self.ready, self.query, seen_titles=self._seen_titles(include_stubs=True), limit=4)
            if links:
                evidence.extend(await self._wiki("multihop_wikigraph", links, self.focus, trusted=False))
        used_residual = await self._residual(evidence)
        queries = self.plan.realtime_queries or ([self.plan.realtime_query] if self.plan.realtime_query else [])
        if queries and self.service.keenable.spare:  # Respect a cooldown or a low pool after the initial search.
            hits = await self._realtime(queries[:2])
            self._merge(hits, trusted=self.plan.trusted_followup)
            if hits and not used_residual:
                await self._residual(hits)
        return self.rows

    async def _realtime(self, queries):
        start = time.monotonic()

        async def search(q):
            try:
                return await self.service.keenable.search(
                    q, mode="realtime", objective=self.plan.target_predicate or self.focus, max_results=6,
                    visible_results=6, excerpts=True, excerpt_chars=min(self.chars, 1600), timeout=.65, allow_rescue=False, followup=True, fresh=self.fresh,
                )
            except Exception as exc:
                return [], [type(exc).__name__]

        results = await asyncio.gather(*(search(q) for q in queries))
        found, errors = {}, []
        scope = SiteScope.parse(self.query)
        for q, (rows, errs) in zip(queries, results):
            if errs:
                errors.append("; ".join(errs))
            for row in scoped(rows, scope):
                canon = row.get("canonical_url") or row.get("url")
                url = row.get("url") or canon
                if not canon or canon in found or self.excluded(url):
                    continue
                if not any(is_query_echo_spam(url, row.get("title") or "", term) for term in (self.query, q)):
                    found[canon] = row
        step = {"step": "multihop_realtime", "query": queries[0], "queries": len(queries),
                "bridge": self.plan.bridge_entity, "results": len(found), "ms": ms(start)}
        if errors:
            step["error"] = ",".join(errors)
        self.route.append(step)
        return list(found.values())
