"""Allocate excerpt budgets after ranking and speculative reads across fused queries."""

from __future__ import annotations

import logging
import re
from collections import Counter, deque
from dataclasses import dataclass

from .content import PAGE, ROW, SEP, focus

log = logging.getLogger(__name__)
# Keep structural qualifications attached. Ordinary language such as
# "only", "not", "as of", "Multiply 5 * 3", "Please note:" or "See footnote 3"
# does not by itself make a passage indivisible.
_QUALIFIER = re.compile(
    r"[†‡]|\[\^"
    r"|(?:^[ \t]*|(?<=[.!?]\s))(?:"
    r"\*{0,2}(?:notes?|exceptions?|scope|corrections?|warnings?|errata|footnotes?(?:\s+\d+)?)\s*:"
    r"|\\?\*(?:\s+(?=[A-Za-z])|(?=[A-Za-z][^*\n]*$))"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
_UNICODE_SENT_END = re.compile(r"(?:[.!?](?=\s+\S)|[。！？])")
_ABBREV_END = re.compile(r"\b(?:[A-Z]|Mr|Mrs|Dr|Prof|No|St)\.$")


def body(row: dict, additive: bool = True) -> str:
    """Displayed text, with either a distinct snippet prefix or a snippet fallback."""
    snippet = row.get("snippet") or ""
    ex = "\n".join(row.get("excerpts") or [])
    if not ex:
        return snippet
    return snippet + "\n" + ex if additive and snippet and snippet not in ex else ex


def _protected(ex: str) -> bool:
    return bool(
        _QUALIFIER.search(ex)
        or "~~~" in ex or "```" in ex
        or re.search(r"(?m)^[ \t]*:?-+:?[ \t]*\|[ \t]*:?-+", ex)
        or any(PAGE.match(line) or ROW.match(line) for line in map(str.strip, ex.splitlines()))
    )


def _trim_prose(ex: str, cap: int) -> str:
    # Prefer whole passages or paragraphs. Do not leave a trailing separator
    # or a heading without any text underneath it.
    for boundary in (SEP, "\n\n"):
        end = ex.rfind(boundary, 0, cap + len(boundary))
        if end > 0:
            prefix = ex[:end].rstrip()
            if prefix.rsplit("\n", 1)[-1].startswith(("#", "…")):
                prefix = prefix.rpartition("\n")[0].rstrip()
            if prefix:
                return prefix
    pos = 0
    for m in _UNICODE_SENT_END.finditer(ex):
        end = m.end()
        if end > cap:
            break
        if m.group() == "." and _ABBREV_END.search(ex[max(0, end - 12) : end]):
            continue
        pos = end
    if pos > 0:
        return ex[:pos].rstrip()
    # Unprotected prose with no sentence boundary before cap (e.g. long unbroken
    # non-ASCII or run-on text): fall back to last whitespace, then hard cap,
    # while skipping tiny budget slivers.
    if cap < 120:
        return ""
    window = ex[:cap]
    ws = max(window.rfind(" "), window.rfind("\n"), window.rfind("\t"))
    prefix = (window[:ws] if ws >= cap // 3 else window).rstrip()
    if prefix.rsplit("\n", 1)[-1].startswith(("#", "…")):
        trimmed = prefix.rpartition("\n")[0].rstrip()
        if trimmed:
            prefix = trimmed
    return prefix


def _atomic(passages: list[str], cap: int, protected: bool, objective: str | None) -> list[str]:
    """Preserve provider passage boundaries, cutting only unqualified prose."""
    if objective and not protected and cap >= 120:
        text = "\n".join(passages)
        if len(text) > cap:
            # The best sentence may be near the end of a previously focused passage.
            piece, matched = focus(text, objective, cap)
            if matched and piece and len(piece) <= cap:
                return [piece]
    kept = []
    for passage in passages:
        if len(passage) > cap:
            if protected:
                return []
            if cap > 0 and (partial := _trim_prose(passage, cap)):
                kept.append(partial)
            break
        kept.append(passage)
        cap -= len(passage) + 1
    return kept


def cap_service(
    enriched: list[dict],
    excerpt_chars: int,
    *,
    objective: str | None = None,
    total_budget: int | None = None,
    is_neural: bool = False,
    additive: bool = True,
    focused_pages: int = 6,
) -> None:
    """In place. total_budget counts displayed bodies, *not* URL/title wrappers.
    Default protects top two; explicit tight budgets prioritize qualifications.
    """
    if is_neural:
        for rank, row in enumerate(enriched, 1):
            row.pop("_cov", None)
            row["rank"] = rank
        return
    if excerpt_chars < 1:
        raise ValueError("positive cap required")
    limits = [
        excerpt_chars,
        excerpt_chars,
        max(750, min(1250, int(excerpt_chars * 0.78))),
        max(550, min(900, int(excerpt_chars * 0.58))),
        max(450, int(excerpt_chars * 0.45)),
    ]
    # Already-focused passages can contain a distinct witness near the end
    # (especially an infobox following the lead). Share six allowances by default,
    # bounded independently of large per-page requests. Keep the head intact.
    focused = objective and total_budget is None
    if focused:
        limits = [excerpt_chars] * 2 + [min(2200, excerpt_chars)] * (min(9, max(6, focused_pages)) - 2)
    snippets = [r.get("snippet") or "" for r in enriched]
    default = total_budget is None
    if default:
        total_budget = sum(limits[: len(enriched)]) + sum(
            map(len, snippets if additive else snippets[len(limits):])
        )
        # Each nonempty additive snippet may need one newline before its body.
        if additive:
            total_budget += sum(bool(s) for s in snippets[:len(limits)])
        total_budget = max(total_budget, sum(map(len, snippets)))
    free = total_budget - sum(map(len, snippets))
    if free < 0:
        raise ValueError("immutable snippets exceed body budget")
    pending = []
    nth = -1  # place among the rows with passages; a row without any uses up no allowance
    for i, r in enumerate(enriched):
        r.pop("_cov", None)
        r["rank"] = i + 1
        nth += bool(r.get("excerpts"))
        if default and nth < 2:
            # Some providers supply multiple passages. Keep the original list, charging
            # its actual displayed size before sharing the balance with lower ranks.
            free = max(0, free + len(snippets[i]) - len(body(r, additive)))
            continue
        passages = r.pop("excerpts", []) or []
        ex = "\n".join(passages)
        matched = r.pop("excerpt_matched", False)
        if not ex or (nth >= (6 if focused else 4) and not matched) or (focused and nth >= 9 and focused_pages > 6):
            continue
        qualified = _protected(ex)
        # Under default limits, later results may spend leftover space only.
        priority = (i,) if default else (not qualified, not matched, len(ex) > 420, i)
        pending.append((priority, i, nth, passages, matched, qualified))
    for _, i, nth, passages, matched, qualified in sorted(pending):
        row = enriched[i]
        snippet = snippets[i]
        available = free + len(snippet)
        cap = min(excerpt_chars, available)
        if default and not qualified:
            cap = min(cap, limits[min(nth, len(limits) - 1)])
        if additive and snippet and snippet not in "\n".join(passages):
            cap = min(cap, free - 1)
        candidate = _atomic(passages, cap, qualified, objective)
        if additive and snippet and cap > free - 1 and snippet not in "\n".join(candidate):
            candidate = _atomic(passages, free - 1, qualified, objective)
        if not candidate:
            continue
        row.update(excerpts=candidate, excerpt_matched=matched)
        free = available - len(body(row, additive))
        if free < 0:
            raise ValueError("allocated excerpts exceed body budget")


@dataclass(frozen=True)
class Start:
    url: str
    canonical: str
    host: str


class BranchReserve:
    """Receive eligible, already screened URLs. Do not wait on a slow peer.
    Multiple provider callbacks for the same query share its quota. Call
    finish exactly once per branch, including failures and cache hits.
    """

    def __init__(self, branches: int, limit: int = 6):
        if branches < 1 or limit < 0:
            raise ValueError("invalid capacity")
        self.limit = limit
        self.queues = [deque() for _ in range(branches)]
        self.done = set()
        self.started = set()
        self.hosts = Counter()
        self.count = Counter()

    def offer(self, index: int, candidates: list[Start]) -> list[Start]:
        if index in self.done or not 0 <= index < len(self.queues):
            log.warning("Ignoring batch for closed or unknown branch %s", index)
            return []
        self.queues[index].extend(candidates)
        return self._drain()

    def finish(self, index: int) -> list[Start]:
        if index in self.done or not 0 <= index < len(self.queues):
            log.warning("Ignoring completion for closed or unknown branch %s", index)
            return []
        self.done.add(index)
        return self._drain()

    def _drain(self) -> list[Start]:
        out = []
        while len(self.started) < self.limit:
            # Give peers equal starts before releasing unused quotas.
            incomplete = [i for i in range(len(self.queues)) if i not in self.done]
            ordered = sorted(range(len(self.queues)), key=self.count.__getitem__)
            picked = False
            for i in ordered:
                reserve = sum(
                    max(0, self.count[i] + 1 - self.count[j])
                    for j in incomplete
                    if i != j
                )
                if self.count[i] and len(self.started) + reserve >= self.limit:
                    continue
                queue = self.queues[i]
                for _ in range(len(queue)):
                    item = queue.popleft()
                    if (
                        item.canonical in self.started
                        or not item.host
                        or not item.canonical
                        or not item.url
                    ):
                        continue
                    if self.hosts[item.host] >= 2:
                        continue
                    if self.hosts[item.host] and incomplete and len(self.queues) > 1:
                        queue.append(item)
                        continue
                    self.started.add(item.canonical)
                    self.count[i] += 1
                    self.hosts[item.host] += 1
                    out.append(item)
                    picked = True
                    break
                if picked:
                    break
            if not picked:
                break
        return out
