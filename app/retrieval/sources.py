"""Known sources read through their native representation instead of their HTML page.

Deterministic URL rules, each visible in the route:
- github.com/<owner>/<repo>/blob/<ref>/<path>  ->  raw.githubusercontent.com (the file itself)
- github.com/<owner>/<repo>/(issues|pull)/<n>  ->  the public GitHub REST API (issue/PR + comments)
- arxiv.org/abs/<id>                           ->  arxiv.org/html/<id> when available (falls back cleanly)
- Google Docs / Slides / Sheets / Drive share URLs  ->  their public HTML/download export URLs
- StackOverflow / StackExchange question pages  ->  the public StackExchange API (question plus the
  top answers). The HTML pages sit behind a Cloudflare challenge that no plain HTTP client passes.
"""

import html
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import html_to_markdown

from .net import Fetcher, FetchError

GITHUB_BLOB = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/blob/(.+)$")
GITHUB_ISSUE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/(issues|pull)/(\d+)/?(?:[?#].*)?$")
ARXIV_PAPER = re.compile(r"^https?://(?:www\.)?arxiv\.org/abs/([0-9]{4}\.[0-9]{4,5}(?:v\d+)?)(?:[?#].*)?$", re.I)
GDOC = re.compile(r"^https?://docs\.google\.com/document/d/(?!e/)([-\w]+)")
GSLIDES = re.compile(r"^https?://docs\.google\.com/presentation/d/(?!e/)([-\w]+)")
GSHEETS = re.compile(r"^https?://docs\.google\.com/spreadsheets/d/(?!e/)([-\w]+)")
GDRIVE = re.compile(r"^https?://drive\.google\.com/file/d/([-\w]+)")
GID = re.compile(r"[?&#]gid=(\d+)")
SE_SITES = {
    "stackoverflow.com": "stackoverflow",
    "superuser.com": "superuser",
    "serverfault.com": "serverfault",
    "askubuntu.com": "askubuntu",
    "mathoverflow.net": "mathoverflow.net",
    "stackapps.com": "stackapps",
}
SE_QUESTION = re.compile(r"^/(?:questions|q)/(\d+)")
SE_API = "https://api.stackexchange.com/2.3"


def github_raw(url: str) -> str | None:
    if m := GITHUB_BLOB.match(url.split("?", 1)[0].split("#", 1)[0]):
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return None


def is_raw_file_rewrite(original: str, target: str) -> bool:
    """True only for the exact raw file derived from this public viewer URL."""
    raw = github_raw(original)
    return raw is not None and raw == target


def rewrite_url(url: str) -> tuple[str, str] | None:
    """Deterministic rewrite of a viewer/wrapper URL to its clean export or raw file."""
    if raw := github_raw(url):
        return raw, "GitHub file page -> the raw file"
    if m := GDOC.match(url):
        return f"https://docs.google.com/document/d/{m.group(1)}/export?format=html", "Google Doc -> HTML export"
    if m := GSLIDES.match(url):
        return f"https://docs.google.com/presentation/d/{m.group(1)}/export?format=html", "Google Slides -> HTML export"
    if m := GSHEETS.match(url):
        gid = f"&gid={g.group(1)}" if (g := GID.search(url)) else ""
        return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/gviz/tq?tqx=out:html{gid}", "Google Sheet -> HTML export"
    if m := GDRIVE.match(url):
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}", "Google Drive viewer -> direct download"
    return None


def stackexchange_target(url: str) -> tuple[str, str] | None:
    """(site, question id) for a StackExchange question URL."""
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    site = SE_SITES.get(host) or (host.removesuffix(".stackexchange.com") if host.endswith(".stackexchange.com") and host.count(".") == 2 else None)
    m = SE_QUESTION.match(parts.path)
    return (site, m.group(1)) if site and m else None


def _date(ts) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def _md(html: str) -> str:
    return html_to_markdown.convert(html or "").content.strip()


async def stackexchange(fetcher: Fetcher, site: str, qid: str, answers: int = 8) -> dict:
    """Question and top answers as Markdown. Raises FetchError when the API can't answer."""
    q = await _api(fetcher, f"{SE_API}/questions/{qid}?site={site}&filter=withbody")
    if not q.get("items"):
        raise FetchError("the StackExchange API has no such question", kind="not_found")
    item = q["items"][0]
    a = await _api(fetcher, f"{SE_API}/questions/{qid}/answers?site={site}&filter=withbody&sort=votes&order=desc&pagesize={answers}")
    parts = [
        f"# {_unescape(item.get('title', ''))}",
        f"Asked {_date(item.get('creation_date'))} - score {item.get('score')} - tags: {', '.join(item.get('tags', []))}",
        _md(item.get("body", "")),
    ]
    for ans in a.get("items", []):
        flag = ", accepted" if ans.get("is_accepted") else ""
        parts.append(f"## Answer (score {ans.get('score')}{flag}, {_date(ans.get('creation_date'))})\n\n{_md(ans.get('body', ''))}")
    total = item.get("answer_count", 0)
    if total > len(a.get("items", [])):
        parts.append(f"[{total - len(a.get('items', []))} lower-voted answers not shown]")
    return {
        "title": _unescape(item.get("title")),
        "author": (item.get("owner") or {}).get("display_name"),
        "published_at": _date(item.get("creation_date")),
        "updated_at": _date(item.get("last_activity_date")),
        "content": "\n\n".join(parts),
        "final_url": item.get("link"),
        "quota_remaining": a.get("quota_remaining", q.get("quota_remaining")),
    }


async def _api(fetcher: Fetcher, url: str) -> dict:
    r = await fetcher.get(url, timeout=12)
    try:
        data = json.loads(r.body)
    except ValueError:
        raise FetchError(f"StackExchange API returned HTTP {r.status} without JSON", kind="http_error") from None
    if r.status != 200 or data.get("error_id"):
        kind = "rate_limited" if data.get("error_id") == 502 or r.status == 429 else "http_error"
        raise FetchError(f"StackExchange API: {data.get('error_message') or r.status}", kind=kind)
    return data


def github_issue_target(url: str) -> tuple[str, str, str, str] | None:
    """(owner, repo, kind, number) for a GitHub issue or pull request URL."""
    if m := GITHUB_ISSUE.match(url):
        return m.group(1), m.group(2), m.group(3), m.group(4)
    return None


def arxiv_html_url(url: str) -> str | None:
    """Official arXiv HTML5 rendering URL for modern arXiv abs/pdf links."""
    if m := ARXIV_PAPER.match(url):
        return f"https://arxiv.org/html/{m.group(1)}"
    return None


async def github_issue(fetcher: Fetcher, owner: str, repo: str, kind: str, number: str, comments: int = 30) -> dict:
    """GitHub issue or PR plus top comments as clean Markdown via the public REST API."""
    base = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}"
    item = await _json_api(fetcher, base, "GitHub API")
    if not isinstance(item, dict) or not item.get("title"):
        raise FetchError("GitHub API returned unexpected issue payload", kind="http_error")
    n_comments = int(item.get("comments") or 0)
    clist: list[dict] = []
    if n_comments > 0:
        try:
            raw_c = await _json_api(fetcher, f"{base}/comments?per_page={min(comments, 50)}", "GitHub API")
            if isinstance(raw_c, list):
                clist = raw_c
        except FetchError:
            pass  # still return the issue/PR body cleanly even if comments hit rate limit
    author = (item.get("user") or {}).get("login")
    labels = ", ".join(l.get("name", "") for l in (item.get("labels") or []) if isinstance(l, dict) and l.get("name"))
    state = item.get("state") or "unknown"
    is_pr = bool(item.get("pull_request"))
    if is_pr and (item.get("pull_request") or {}).get("merged_at"):
        state = "merged"
    kind_label = "PR" if is_pr else "Issue"
    meta = [f"{kind_label} #{number} ({state})"]
    if author:
        meta.append(f"by @{author}")
    if item.get("created_at"):
        meta.append(f"opened {item['created_at'][:10]}")
    if labels:
        meta.append(f"labels: {labels}")
    parts = [f"# {item['title']}", " | ".join(meta), (item.get("body") or "").strip()]
    for c in clist:
        ca = (c.get("user") or {}).get("login") or "unknown"
        cd = (c.get("created_at") or "")[:10]
        cb = (c.get("body") or "").strip()
        if cb:
            parts.append(f"## Comment by @{ca} ({cd})\n\n{cb}")
    if n_comments > len(clist):
        parts.append(f"[{n_comments - len(clist)} more comments not shown]")
    return {
        "title": item["title"],
        "author": author,
        "published_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "content": "\n\n".join(p for p in parts if p).strip(),
        "final_url": item.get("html_url") or f"https://github.com/{owner}/{repo}/{kind}/{number}",
    }


async def _json_api(fetcher: Fetcher, url: str, label: str):
    r = await fetcher.get(url, timeout=10, retries=0)
    if r.status != 200:
        kind = "not_found" if r.status == 404 else ("rate_limited" if r.status in (403, 429) else "http_error")
        raise FetchError(f"{label} returned HTTP {r.status}", kind=kind, status=r.status)
    try:
        return json.loads(r.body)
    except ValueError:
        raise FetchError(f"{label} returned non-JSON body", kind="http_error") from None


def _unescape(text: str | None) -> str | None:
    return html.unescape(text) if text else text
