"""Streaming search with parallel Wikipedia, scholarly and follow-up evidence."""

import asyncio
import time

from . import multihop, routing, scholar, wiki
from .search import SITE_URL_RE, SiteScope, is_query_echo_spam, merge_rrf, scoped
from .urls import host_of
from .service_common import (
    EXCERPT_FETCH_TIMEOUT, EXCERPT_MAX_BYTES, EXCERPT_MAX_PAGES, EXCERPT_PDF_MAX_PAGES, _can_append_wiki,
    _can_excerpt, _domain_excluded, ms,
)


class StreamingMixin:
    async def _search_one_streaming(
        self,
        query: str,
        focus_obj: str,
        max_results: int,
        time_range: str | None,
        region: str,
        backend: str,
        fresh: bool,
        excerpt_chars: int,
        excluded: tuple[str, ...],
        cache_key: str,
        *,
        is_site_wiki: bool = False,
    ) -> dict:
        """Parallel Wikipedia MediaWiki API + unbundled per-engine SearXNG + overlapping excerpt fetch."""
        t0 = time.monotonic()
        country, _, language = (region or "").partition("-")
        country = "GB" if country == "uk" else country.upper()
        lang = "all" if region == "wt-wt" else (f"{language}-{country}" if language else None)

        # Explicit `site:en.wikipedia.org` fast-path: hit MediaWiki CirrusSearch directly (~120ms)
        # instead of waiting on general web search engines.
        if is_site_wiki:
            wiki_rows = await wiki.search_wikipedia(self.fetcher, query, focus_obj, excerpt_chars, timeout=2.0)
            if wiki_rows:
                clean = [self._clean_wiki_row(r) for r in wiki_rows[:max_results]]
                for i, r in enumerate(clean, 1):
                    r["rank"] = i
                out = {
                    "query": query,
                    "outcome": "ok",
                    "results": clean,
                    "route": [{"backend": "wikipedia", "ms": ms(t0), "results": len(clean), "fast_path": "site_wikipedia"}],
                    "cached": False,
                }
                self.cache.set("search", cache_key, out, self.s.search_ttl)
                return out

        spec_tasks: dict[str, asyncio.Task] = {}
        spec_hosts: dict[str, int] = {}
        first_batch_at: float | None = None
        spec_view = {"objective": focus_obj, "max_chars": excerpt_chars, "offset": 0, "section": None, "format": "auto", "_track_cov": True}

        def on_batch(batch_rows: list[dict]) -> None:
            nonlocal first_batch_at
            if first_batch_at is None:
                first_batch_at = time.monotonic()
            # Start fetching top diverse non-Wikipedia URLs immediately on the first engine response.
            for r in batch_rows:
                if len(spec_tasks) >= EXCERPT_MAX_PAGES:
                    break
                url = r.get("url") or ""
                canon = r.get("canonical_url") or url
                if not url or canon in spec_tasks or (excluded and _domain_excluded(url, excluded)):
                    continue
                if wiki.wikipedia_title_from_url(url) or not _can_excerpt(url):
                    continue
                if is_query_echo_spam(url, r.get("title") or "", query):
                    continue
                host = host_of(url).removeprefix("www.")
                if spec_hosts.get(host, 0) >= 2:
                    continue
                spec_hosts[host] = spec_hosts.get(host, 0) + 1
                spec_tasks[canon] = asyncio.create_task(
                    self._read_one(
                        url, spec_view, "never", fresh,
                        http_timeout=EXCERPT_FETCH_TIMEOUT, http_retries=0,
                        http_max_bytes=EXCERPT_MAX_BYTES, pdf_max_pages=EXCERPT_PDF_MAX_PAGES,
                    )
                )

        ready_wiki_by_key: dict[str, dict] = {}

        def _early_wiki_ok(wrows: list[dict]) -> bool:
            for wr in wrows:
                if wr.get("excerpts"):
                    if c := wr.get("canonical_url"):
                        ready_wiki_by_key[c] = wr
                    if wt := wr.get("wiki_title"):
                        ready_wiki_by_key[wt.lower().replace(" ", "_")] = wr
            return self._wiki_can_early_commit(query, focus_obj, wrows)

        wiki_task = asyncio.create_task(
            wiki.search_wikipedia(self.fetcher, query, focus_obj, excerpt_chars, early_accept=_early_wiki_ok)
        )
        scholar_task = (
            asyncio.create_task(scholar.search_scholarly(self.fetcher, query, focus_obj, timeout=0.85))
            if not is_site_wiki and scholar.is_scholarly_query(query)
            else None
        )
        # Keep _search_uncached compatible with tests that monkeypatch it with positional args only.
        uncached_is_default = self._uses_default_search()
        if uncached_is_default:
            search_task = asyncio.create_task(
                self._search_uncached(
                    query, False, 20, time_range, region, lang, backend,
                    objective=focus_obj, on_batch=on_batch,
                    excerpts=True, excerpt_chars=excerpt_chars, excluded=excluded,
                    visible_results=max_results,
                )
            )
        else:
            search_task = asyncio.create_task(
                self._search_uncached(query, False, 20, time_range, region, lang, backend)
            )

        wiki_rows: list[dict] = []
        search_res: dict | None = None
        try:
            done, _ = await asyncio.wait({wiki_task, search_task}, return_when=asyncio.FIRST_COMPLETED)
            if wiki_task in done:
                try:
                    wiki_rows = wiki_task.result() or []
                except Exception:
                    wiki_rows = []
                # Early-commit (~150ms) when Wikipedia unambiguously grounds a non-time-sensitive,
                # single-hop entity query with full predicate coverage.
                if wiki_rows and self._wiki_can_early_commit(query, focus_obj, wiki_rows):
                    clean = [self._clean_wiki_row(r) for r in wiki_rows[:max_results]]
                    for i, r in enumerate(clean, 1):
                        r["rank"] = i
                    return {
                        "query": query,
                        "outcome": "ok",
                        "results": clean,
                        "route": [{"backend": "wikipedia", "ms": ms(t0), "results": len(clean), "fast_path": "early_commit"}],
                        "cached": False,
                    }
                search_res = await search_task
            else:
                search_res = await search_task
                is_k_single = any(r.get("backend") == "keenable" for r in (search_res.get("results") or []))
                if not wiki_task.done():
                    if is_k_single:
                        wiki_task.cancel()
                        await asyncio.gather(wiki_task, return_exceptions=True)
                        # Preserve any Wikipedia articles that already finished before cancellation
                        # (0ms extra wait!) so fast realtime hits still get Wikipedia infoboxes.
                        seen_rw: set[str] = set()
                        wiki_rows = []
                        for wr in ready_wiki_by_key.values():
                            wc = wr.get("canonical_url") or wr.get("url") or ""
                            if wc and wc not in seen_rw:
                                seen_rw.add(wc)
                                wiki_rows.append(wr)
                    else:
                        try:
                            wiki_rows = await asyncio.wait_for(wiki_task, timeout=0.14)
                        except Exception:
                            wiki_task.cancel()
                            await asyncio.gather(wiki_task, return_exceptions=True)
                            seen_rw = set()
                            wiki_rows = []
                            for wr in ready_wiki_by_key.values():
                                wc = wr.get("canonical_url") or wr.get("url") or ""
                                if wc and wc not in seen_rw:
                                    seen_rw.add(wc)
                                    wiki_rows.append(wr)
                else:
                    try:
                        wiki_rows = wiki_task.result() or []
                    except Exception:
                        wiki_rows = []

            assert search_res is not None
            res = dict(search_res)
            res["route"] = list(res.get("route") or [])
            if wiki_rows:
                res["route"].insert(0, {"backend": "wikipedia", "ms": ms(t0), "results": len(wiki_rows)})
            if res["outcome"] in ("ok", "empty"):
                self.cache.set("search", cache_key, search_res, self.s.search_ttl)
            elif res["outcome"] == "degraded":
                self.cache.set("search", cache_key, search_res, self.s.degraded_ttl)

            scholar_rows: list[dict] = []
            if scholar_task is not None:
                if not scholar_task.done():
                    try:
                        scholar_rows = await asyncio.wait_for(scholar_task, timeout=0.15)
                    except Exception:
                        scholar_task.cancel()
                        await asyncio.gather(scholar_task, return_exceptions=True)
                        scholar_rows = []
                else:
                    try:
                        scholar_rows = scholar_task.result() or []
                    except Exception:
                        scholar_rows = []
                if scholar_rows:
                    res["route"].insert(0, {"backend": "scholar", "ms": ms(t0), "results": len(scholar_rows)})

            wiki_cap = 3 if (len(query.split()) >= 10 or wiki.is_indirect_multihop(query)) else 2
            good_wiki = [
                r for r in wiki_rows
                if not r.get("wiki_generic") and float(r.get("wiki_coverage") or 0.0) >= 0.35
            ][:wiki_cap]
            clean_wiki = [self._clean_wiki_row(r) for r in good_wiki]
            raw_web = res["results"]
            if excluded:
                raw_web = [r for r in raw_web if not _domain_excluded(r.get("url") or "", excluded)]
            non_spam = [r for r in raw_web if not is_query_echo_spam(r.get("url") or r.get("canonical_url") or "", r.get("title") or "", query)]
            if non_spam:
                raw_web = non_spam
            extra = [*clean_wiki, *scholar_rows]
            if any(r.get("backend") == "keenable" for r in raw_web):
                # Preserve Keenable's neural rank order: upgrade matching Wikipedia/Scholar URLs
                # in-place with richer infobox/table excerpts, and only append non-duplicate
                # high-confidence hits without displacing Keenable's top neural results.
                combined = [dict(r) for r in raw_web]
                by_canon = {r["canonical_url"]: r for r in combined}
                appends: list[dict] = []
                for er in good_wiki:
                    c = er["canonical_url"]
                    if c in by_canon:
                        cur_ex = " ".join(by_canon[c].get("excerpts") or [])
                        cur_cov = float(by_canon[c].get("_cov") or 0.0)
                        w_cov = float(er.get("wiki_coverage") or 0.0)
                        if er.get("excerpts") and (
                            len(cur_ex) < 600
                            or float(er.get("wiki_pred_coverage") or 0.0) >= 0.80
                            or (w_cov >= 0.55 and w_cov > cur_cov + 0.10)
                        ):
                            orig_exs = list(by_canon[c].get("excerpts") or [])
                            new_exs = list(er["excerpts"])
                            if orig_exs and sum(len(x) for x in new_exs) + sum(len(x) for x in orig_exs) <= excerpt_chars + 400:
                                new_exs = list(dict.fromkeys([*new_exs, *orig_exs]))
                            by_canon[c]["excerpts"] = new_exs
                            by_canon[c]["excerpt_matched"] = bool(er.get("excerpt_matched"))
                    elif not appends and _can_append_wiki(query, er):
                        appends.append(self._clean_wiki_row(er))
                for sr in scholar_rows:
                    c = sr["canonical_url"]
                    if c in by_canon:
                        if sr.get("excerpts") and not by_canon[c].get("excerpts"):
                            by_canon[c]["excerpts"] = sr["excerpts"]
                            by_canon[c]["excerpt_matched"] = bool(sr.get("excerpt_matched"))
                    elif len(appends) < 2 and (sr.get("excerpts") or (sr.get("snippet") or "").strip()):
                        appends.append(sr)
                if appends:
                    if len(combined) >= max_results:
                        # Keep Keenable's top (max_results - len(appends)) intact (at least top 8).
                        keep_n = max(min(len(combined), 8), max_results - len(appends))
                        combined = [*combined[:keep_n], *appends[: max(0, max_results - keep_n)]]
                    else:
                        combined.extend(appends)
            else:
                combined = merge_rrf([*raw_web, *extra], query=query, objective=focus_obj) if extra else raw_web
            rows = [{**r, "rank": i} for i, r in enumerate(combined[:max_results], 1)]
            # Bounded zero-LLM multi-hop follow-up: Tier 0 (unsliced tail promotion) ->
            # Tier 1 (batched MediaWiki lookups) -> Tier 2 (up to two targeted realtime Keenable queries).
            if (
                any(r.get("backend") == "keenable" for r in combined)
                and max_results >= 6
                and not time_range
                and not any("/" in m[1].rstrip("/") for m in SITE_URL_RE.finditer(query))
                and multihop.is_multihop_query(query)
            ):
                excl_fn = (lambda u: _domain_excluded(u, excluded)) if excluded else None
                initial_ready_wiki = list({
                    (w.get("canonical_url") or w.get("url") or id(w)): w
                    for w in [*ready_wiki_by_key.values(), *wiki_rows]
                }.values())
                mh_plan = multihop.plan_followup(
                    query, combined,
                    ready_wiki=initial_ready_wiki,
                    excluded_fn=excl_fn,
                    mirror_fn=is_query_echo_spam,
                )
                first_plan = mh_plan
                # Expose any missing fact already present in hidden full_text of ready Wikipedia
                # articles (0ms network wait, 0 extra calls) before issuing follow-up I/O.
                if mh_plan.hidden_wiki_hits and initial_ready_wiki:
                    exposed = multihop.expose_hidden_wiki_passages(
                        rows, initial_ready_wiki, query, mh_plan, excerpt_chars=excerpt_chars,
                    )
                    n_base = len(rows)
                    rows = exposed[:n_base]
                    extra_exposed = [self._clean_wiki_row(x) for x in exposed[n_base:]]
                    if extra_exposed:
                        rows = multihop.merge_followup_evidence(
                            rows, extra_exposed,
                            max_results=max_results,
                            query=query,
                            target_predicate=mh_plan.target_predicate or focus_obj,
                            bridge_entity=mh_plan.bridge_entity,
                            max_injected=2,
                            trusted_followup=mh_plan.trusted_followup,
                            extra_needs=mh_plan.wiki_titles,
                        )
                    mh_plan = multihop.plan_followup(
                        query, rows,
                        ready_wiki=initial_ready_wiki,
                        excluded_fn=excl_fn,
                        mirror_fn=is_query_echo_spam,
                    )
                # Tier 0: promote verified unsliced tail witnesses (indices >= 8) into redundant tail slots.
                if mh_plan.tail_promotions and len(combined) > max_results:
                    cur_canons = {r.get("canonical_url") for r in rows}
                    promo_rows = [
                        combined[idx] for idx in mh_plan.tail_promotions
                        if 0 <= idx < len(combined) and combined[idx].get("canonical_url") not in cur_canons
                    ][:2]
                    if promo_rows:
                        rows = multihop.merge_followup_evidence(
                            rows, promo_rows,
                            max_results=max_results,
                            query=query,
                            target_predicate=mh_plan.target_predicate or focus_obj,
                            bridge_entity=mh_plan.bridge_entity,
                            max_injected=2,
                            trusted_followup=False,
                            extra_needs=mh_plan.wiki_titles,
                        )
                # Tier 1: one batched MediaWiki lookup for bound bridge entities / typed seeds / comparisons.
                w_targets: list[tuple[str, str]] = list(mh_plan.wiki_titles)
                used_typed_targets = False
                if len(w_targets) < 4:
                    seen_wt = {wt.casefold() for wt, _ in w_targets}
                    existing_wiki_titles = {
                        (wiki.wikipedia_title_from_url(r.get("url") or "") or "").replace("_", " ").casefold()
                        for r in rows if r.get("excerpts")
                    }
                    existing_wiki_titles.update(
                        (v.get("wiki_title") or "").replace("_", " ").casefold()
                        for v in initial_ready_wiki if v.get("excerpts")
                    )
                    for wt, wf in [*multihop.extract_typed_wiki_targets(query, limit=4), *multihop.extract_comparison_wiki_targets(query, limit=4)]:
                        wk = wt.casefold()
                        if wk not in seen_wt and wk not in existing_wiki_titles and len(w_targets) < 4:
                            seen_wt.add(wk)
                            w_targets.append((wt, wf))
                            used_typed_targets = True
                w_raw_follow: list[dict] = []
                if (
                    w_targets
                    and self.s.wikipedia_fast_path
                    and "_read_one" not in self.__dict__
                ):
                    t_mh_w = time.monotonic()
                    w_err: str | None = None
                    try:
                        w_batch = w_targets[:4]
                        w_titles = [wt for wt, _ in w_batch]
                        w_obj = mh_plan.target_predicate or focus_obj
                        wmap = await wiki.fetch_wikipedia_titles(
                            self.fetcher, w_titles, w_obj, min(excerpt_chars, 1400),
                            timeout=0.35, objectives=dict(w_batch),
                        )
                    except Exception as e:
                        wmap = {}
                        w_err = type(e).__name__
                    seen_wf: set[str] = set()
                    w_follow: list[dict] = []
                    for v in (wmap or {}).values():
                        if not isinstance(v, dict) or not v.get("excerpts"):
                            continue
                        c = v.get("canonical_url") or v.get("url") or ""
                        if not c or c in seen_wf or (excl_fn and excl_fn(c)):
                            continue
                        seen_wf.add(c)
                        w_raw_follow.append(v)
                        w_follow.append(self._clean_wiki_row(v))
                    mh_w_step = {"step": "multihop_wiki", "titles": len(w_targets[:4]), "fetched": len(w_follow), "ms": ms(t_mh_w)}
                    if w_err:
                        mh_w_step["error"] = w_err
                    res["route"].append(mh_w_step)
                    if w_follow:
                        rows = multihop.merge_followup_evidence(
                            rows, w_follow,
                            max_results=max_results,
                            query=query,
                            target_predicate=mh_plan.target_predicate or focus_obj,
                            bridge_entity=mh_plan.bridge_entity,
                            max_injected=2,
                            trusted_followup=bool(mh_plan.trusted_followup or used_typed_targets),
                            extra_needs=w_targets,
                        )
                    # Always recompute post-Wiki plan with ready_wiki=[...] (even when empty)
                    # so v2 can bind newly fetched Wiki infoboxes or emit 2 independent operand queries.
                    all_ready_wiki = list({
                        (w.get("canonical_url") or w.get("url") or id(w)): w
                        for w in [*initial_ready_wiki, *w_raw_follow]
                    }.values())
                    mh_plan = multihop.plan_followup(
                        query, rows,
                        ready_wiki=all_ready_wiki,
                        excluded_fn=excl_fn,
                        mirror_fn=is_query_echo_spam,
                    )
                    if mh_plan.hidden_wiki_hits and all_ready_wiki:
                        exposed = multihop.expose_hidden_wiki_passages(
                            rows, all_ready_wiki, query, mh_plan, excerpt_chars=excerpt_chars,
                        )
                        n_base = len(rows)
                        rows = exposed[:n_base]
                        extra_exposed = [self._clean_wiki_row(x) for x in exposed[n_base:]]
                        if extra_exposed:
                            rows = multihop.merge_followup_evidence(
                                rows, extra_exposed,
                                max_results=max_results,
                                query=query,
                                target_predicate=mh_plan.target_predicate or focus_obj,
                                bridge_entity=mh_plan.bridge_entity,
                                max_injected=2,
                                trusted_followup=mh_plan.trusted_followup,
                                extra_needs=mh_plan.wiki_titles,
                            )
                        mh_plan = multihop.plan_followup(
                            query, rows,
                            ready_wiki=all_ready_wiki,
                            excluded_fn=excl_fn,
                            mirror_fn=is_query_echo_spam,
                        )
                else:
                    all_ready_wiki = initial_ready_wiki

                # Tier 1b: Clue-guided 1-hop Wikipedia [[WikiLink]] Graph Expansion (0 Keenable calls!).
                # Strictly gated to forced-pro multi-hop queries when coverage is still open so
                # <230ms single-hop fast-paths and AA keyword searches incur zero overhead.
                if (
                    routing.is_forced_multihop_pro(query)
                    and mh_plan.coverage < 0.67
                    and all_ready_wiki
                    and self.s.wikipedia_fast_path
                    and "_read_one" not in self.__dict__
                ):
                    seen_graph = {
                        (wiki.wikipedia_title_from_url(r.get("url") or "") or "").replace("_", " ").casefold()
                        for r in rows if r.get("excerpts")
                    }
                    seen_graph.update(
                        (v.get("wiki_title") or "").replace("_", " ").casefold()
                        for v in all_ready_wiki if v.get("wiki_title")
                    )
                    graph_plan = wiki.rank_clue_links(all_ready_wiki, query, seen_titles=seen_graph, limit=4)
                    if graph_plan:
                        t_g = time.monotonic()
                        g_err: str | None = None
                        try:
                            gmap = await wiki.fetch_wikipedia_titles(
                                self.fetcher,
                                [t for t, _ in graph_plan],
                                focus_obj,
                                min(excerpt_chars, 1400),
                                timeout=0.35,
                                objectives=dict(graph_plan),
                            )
                        except Exception as e:
                            gmap = {}
                            g_err = type(e).__name__
                        seen_gf: set[str] = set()
                        g_follow: list[dict] = []
                        for v in (gmap or {}).values():
                            if not isinstance(v, dict) or not v.get("excerpts"):
                                continue
                            c = v.get("canonical_url") or v.get("url") or ""
                            if not c or c in seen_gf or (excl_fn and excl_fn(c)):
                                continue
                            seen_gf.add(c)
                            w_raw_follow.append(v)
                            g_follow.append(self._clean_wiki_row(v))
                        g_step = {"step": "multihop_wikigraph", "titles": len(graph_plan), "fetched": len(g_follow), "ms": ms(t_g)}
                        if g_err:
                            g_step["error"] = g_err
                        res["route"].append(g_step)
                        if g_follow:
                            rows = multihop.merge_followup_evidence(
                                rows, g_follow,
                                max_results=max_results,
                                query=query,
                                target_predicate=mh_plan.target_predicate or focus_obj,
                                bridge_entity=mh_plan.bridge_entity,
                                max_injected=2,
                                trusted_followup=False,
                                extra_needs=graph_plan,
                            )
                            all_ready_wiki = list({
                                (w.get("canonical_url") or w.get("url") or id(w)): w
                                for w in [*all_ready_wiki, *w_raw_follow]
                            }.values())
                            mh_plan = multihop.plan_followup(
                                query, rows,
                                ready_wiki=all_ready_wiki,
                                excluded_fn=excl_fn,
                                mirror_fn=is_query_echo_spam,
                            )
                            if mh_plan.hidden_wiki_hits and all_ready_wiki:
                                exposed = multihop.expose_hidden_wiki_passages(
                                    rows, all_ready_wiki, query, mh_plan, excerpt_chars=excerpt_chars,
                                )
                                n_base = len(rows)
                                rows = exposed[:n_base]
                                extra_exposed = [self._clean_wiki_row(x) for x in exposed[n_base:]]
                                if extra_exposed:
                                    rows = multihop.merge_followup_evidence(
                                        rows, extra_exposed,
                                        max_results=max_results,
                                        query=query,
                                        target_predicate=mh_plan.target_predicate or focus_obj,
                                        bridge_entity=mh_plan.bridge_entity,
                                        max_injected=2,
                                        trusted_followup=mh_plan.trusted_followup,
                                        extra_needs=mh_plan.wiki_titles,
                                    )
                                mh_plan = multihop.plan_followup(
                                    query, rows,
                                    ready_wiki=all_ready_wiki,
                                    excluded_fn=excl_fn,
                                    mirror_fn=is_query_echo_spam,
                                )
                # Bounded residual Wiki bridge (at most ONCE, 0 extra Keenable calls): e.g. founder -> spouse,
                # abbreviated initial -> full birth name, or scoped table language -> native country.
                residual_ran = False

                async def _run_residual_wiki(evidence_rows: list[dict]) -> bool:
                    nonlocal rows, mh_plan, residual_ran
                    if residual_ran or not self.s.wikipedia_fast_path or "_read_one" in self.__dict__:
                        return False
                    res_targets = multihop.plan_residual_wiki_bridge(query, rows, evidence_rows, first_plan)
                    if not res_targets:
                        return False
                    residual_ran = True
                    t_res = time.monotonic()
                    r_title, r_focus = res_targets[0]
                    r_err: str | None = None
                    try:
                        rmap = await wiki.fetch_wikipedia_titles(
                            self.fetcher, [r_title], r_focus, min(excerpt_chars, 1400), timeout=0.35,
                        )
                    except Exception as e:
                        rmap = {}
                        r_err = type(e).__name__
                    seen_rf: set[str] = set()
                    r_follow: list[dict] = []
                    for v in (rmap or {}).values():
                        if not isinstance(v, dict) or not v.get("excerpts"):
                            continue
                        c = v.get("canonical_url") or v.get("url") or ""
                        if not c or c in seen_rf or (excl_fn and excl_fn(c)):
                            continue
                        seen_rf.add(c)
                        r_follow.append(self._clean_wiki_row(v))
                    mh_r_step = {"step": "multihop_residual_wiki", "title": r_title, "fetched": len(r_follow), "ms": ms(t_res)}
                    if r_err:
                        mh_r_step["error"] = r_err
                    res["route"].append(mh_r_step)
                    if r_follow:
                        rows = multihop.merge_followup_evidence(
                            rows, r_follow,
                            max_results=max_results,
                            query=query,
                            target_predicate=r_focus,
                            bridge_entity=r_title,
                            max_injected=1,
                            trusted_followup=True,
                            extra_needs=res_targets,
                        )
                        mh_plan = multihop.plan_followup(
                            query, rows,
                            ready_wiki=[*ready_wiki_by_key.values(), *w_raw_follow],
                            excluded_fn=excl_fn,
                            mirror_fn=is_query_echo_spam,
                        )
                    return bool(r_follow)

                await _run_residual_wiki(w_raw_follow)
                # Tier 2: one realtime query for a remaining gap, or two in parallel
                # if Wikipedia left both sides of a grounded comparison unresolved.
                rt_queries = (
                    list(mh_plan.realtime_queries[:2])
                    if mh_plan.realtime_queries
                    else ([mh_plan.realtime_query] if mh_plan.realtime_query else [])
                )
                if rt_queries and self._can_keenable(False, backend):
                    t_mh_k = time.monotonic()

                    async def _run_rt(rtq: str) -> tuple[str, list[dict], str | None]:
                        try:
                            k_rows, k_errs = await self.keenable.search(
                                rtq,
                                mode="realtime",
                                objective=mh_plan.target_predicate or focus_obj,
                                max_results=6,
                                visible_results=6,
                                excerpts=True,
                                excerpt_chars=min(excerpt_chars, 1600),
                                timeout=0.65,
                                allow_rescue=False,
                            )
                            return rtq, k_rows, ("; ".join(k_errs) if k_errs else None)
                        except Exception as e:
                            return rtq, [], type(e).__name__

                    rt_results = await asyncio.gather(*(_run_rt(q2) for q2 in rt_queries))
                    clean_k2: list[dict] = []
                    seen_k2: set[str] = set()
                    k2_errs: list[str] = []
                    for rtq, k2_rows, k2_err in rt_results:
                        if k2_err:
                            k2_errs.append(k2_err)
                        for r in scoped(k2_rows, SiteScope.parse(query)):
                            canon = r.get("canonical_url") or r.get("url") or ""
                            if not canon or canon in seen_k2:
                                continue
                            if (excl_fn and excl_fn(r.get("url") or "")):
                                continue
                            raw_u = r.get("url") or canon
                            if is_query_echo_spam(raw_u, r.get("title") or "", query) or is_query_echo_spam(raw_u, r.get("title") or "", rtq):
                                continue
                            seen_k2.add(canon)
                            clean_k2.append(r)
                    if clean_k2:
                        rows = multihop.merge_followup_evidence(
                            rows, clean_k2,
                            max_results=max_results,
                            query=query,
                            target_predicate=mh_plan.target_predicate,
                            bridge_entity=mh_plan.bridge_entity,
                            max_injected=2,
                            trusted_followup=mh_plan.trusted_followup,
                            extra_needs=mh_plan.wiki_titles,
                        )
                    mh_k_step = {
                        "step": "multihop_realtime",
                        "query": rt_queries[0],
                        "queries": len(rt_queries),
                        "bridge": mh_plan.bridge_entity,
                        "results": len(clean_k2),
                        "ms": ms(t_mh_k),
                    }
                    if k2_errs:
                        mh_k_step["error"] = ",".join(k2_errs)
                    res["route"].append(mh_k_step)
                    if clean_k2 and not residual_ran:
                        await _run_residual_wiki(clean_k2)
                rows = [{**self._clean_wiki_row(r), "rank": i} for i, r in enumerate(rows[:max_results], 1)]
            if rows:
                rows = await self._attach_excerpts(
                    query, rows, excerpt_chars, res["route"], fresh,
                    objective=focus_obj, prefetched_tasks=spec_tasks, first_batch_at=first_batch_at,
                    ready_wiki=ready_wiki_by_key,
                )
            res["query"] = query
            res["results"] = rows
            res["cached"] = False
            if rows and res.get("outcome") in ("empty", "failed"):
                res["outcome"] = "degraded" if res.get("error") else "ok"
                res.pop("error", None)
            return res
        finally:
            cleanup = [t for t in (wiki_task, search_task, scholar_task, *spec_tasks.values()) if t is not None]
            for t in cleanup:
                if not t.done():
                    t.cancel()
            pending_all = [t for t in cleanup if not t.done()]
            if pending_all:
                await asyncio.gather(*pending_all, return_exceptions=True)
