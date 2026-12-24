"""Known sources read through their native representation instead of their HTML page.

Deterministic URL rules, each visible in the route:
- github.com/<owner>/<repo>/(blob|raw)/<ref>/<path>  ->  raw.githubusercontent.com (the file itself)
- github.com/<owner>/<repo>/(issues|pull)/<n>  ->  the public GitHub REST API (issue/PR + comments)
- arxiv.org/abs/<id>                           ->  arxiv.org/html/<id> when available (falls back cleanly)
- Google Docs / Slides / Sheets / Drive share URLs  ->  their public HTML/download export URLs
- github.com/<owner>/<repo>/tree/<ref>/<dir>, /issues, /pulls  ->  the same API (robots.txt closes
  the /tree/ pages to crawlers and points at the API)
- PubMed Central articles and PubMed records  ->  NCBI E-utilities (the pages answer with a script check)
- YouTube videos  ->  the title, channel, date and description the page itself carries
- papers whose publisher refuses us  ->  a public copy that Unpaywall lists, or else the DOI
  registry's record: authors, journal, abstract
- pages that are gone (opt-in)  ->  the Internet Archive's latest copy
- StackOverflow / StackExchange question pages  ->  the public StackExchange API (question plus the
  top answers). The HTML pages sit behind a Cloudflare challenge that no plain HTTP client passes.
"""

import asyncio
import html
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

import html_to_markdown
import lxml.etree
import lxml.html

from . import public_apis
from .content_page import page_markdown, parse_tree
from .net import Fetcher, FetchError, Response
from .service_common import encodable
from .urls import host_of

GITHUB_BLOB = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/(?:blob|raw)/(.+)$")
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
    if api := public_apis.dblp_url(url):
        return api, "dblp record or search -> dblp's API server"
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
        data = encodable(json.loads(r.body))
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


def arxiv_record(html: bytes | str) -> dict:
    """What only a paper's abstract page says: its authors, dates, versions, comments and journal reference."""
    tree = parse_tree(html)
    if tree is None or not (dates := tree.xpath("//div[@class='dateline']")):
        return {}

    def text(node) -> str:
        return " ".join(node.text_content().split())

    authors = ", ".join(text(a) for a in tree.xpath("//div[@class='authors']/a"))
    lines = [f"Authors: {authors}", text(dates[0]).strip("[]")]
    for row in tree.xpath("//div[@class='metatable']//tr"):
        cells = [text(td) for td in row.iterchildren("td")]
        if len(cells) == 2 and cells[0].startswith(("Comments", "Subjects", "Journal", "Related DOI")):
            lines.append(" ".join(cells))
    for history in tree.xpath("//div[@class='submission-history']"):
        lines += re.findall(r"\[v\d+\] .*?\)", text(history).replace("[view email]", ""))
    day = next(iter(tree.xpath("//meta[@name='citation_date']/@content")), "").replace("/", "-")
    return {"author": authors or None, "published_at": day or None, "lines": "\n".join(f"- {line}" for line in lines)}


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
        return encodable(json.loads(r.body))
    except ValueError:
        raise FetchError(f"{label} returned non-JSON body", kind="http_error") from None


def _unescape(text: str | None) -> str | None:
    return html.unescape(text) if text else text


GITHUB_LIST = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/(tree/([^/?#]+)(?:/([^?#]*))?|issues|pulls)/?(?:#.*)?$")


def github_list_target(url: str) -> tuple | None:
    """(owner, repo, kind, ref, path) for a directory listing or an unfiltered issue or PR list."""
    if m := GITHUB_LIST.match(url):
        kind = m[3] if m[3] in ("issues", "pulls") else "tree"
        return m[1], m[2], kind, unquote(m[4] or ""), unquote(m[5] or "").strip("/")
    return None


async def github_list(fetcher: Fetcher, owner: str, repo: str, kind: str, ref: str, path: str) -> dict:
    base = f"https://api.github.com/repos/{owner}/{repo}"
    web = f"https://github.com/{owner}/{repo}"
    if kind != "tree":
        # GitHub's issue pages hold pull requests too, so a page of nothing else says nothing about issues.
        found, more, page = [], True, 0
        while more and not found and page < 3:
            page += 1
            items = await _json_api(fetcher, f"{base}/{kind}?state=open&per_page=100&page={page}", "GitHub API")
            found, more = [i for i in items if kind == "pulls" or "pull_request" not in i], len(items) == 100
        lines = [
            f"- [#{i['number']} {i['title']}]({i['html_url']}) - @{(i.get('user') or {}).get('login')}, {(i.get('created_at') or '')[:10]}"
            + (f", labels: {', '.join(l['name'] for l in i['labels'])}" if i.get("labels") else "")
            for i in found
        ]
        label = "issues" if kind == "issues" else "pull requests"
        doc = {"title": f"{owner}/{repo}: open {label}"}
        if more and not found:
            text = f"None of the {page * 100} newest open items is an issue; they are all pull requests. There may be older issues."
            doc |= {"incomplete": True, "warning": "only the newest open items were checked, so there may be open issues"}
        else:
            text = "\n".join(lines) or f"No open {label}."
            text += f"\n\nThere may be older open {label} than these." if more else ""
        return {**doc, "content": f"# {owner}/{repo}: open {label}, newest first\n\n{text}"}
    items = await _json_api(fetcher, f"{base}/contents/{quote(path)}?ref={quote(ref, safe='')}", "GitHub API")
    if not isinstance(items, list):  # a file or submodule; let the ordinary route handle it
        raise FetchError("not a directory", kind="not_found")
    items.sort(key=lambda i: (i["type"] != "dir", i["name"].lower()))
    lines = [f"- [{i['name']}{'/' if i['type'] == 'dir' else ''}]({i.get('html_url') or web})"
             + (f" ({i['size']} bytes)" if i.get("size") else "") for i in items]
    title = "/".join(filter(None, (f"{owner}/{repo}", path)))
    parts = [f"# {title} at {ref}", "\n".join(lines)]
    readme = next((i for i in items if i["type"] == "file" and i["name"].lower() in ("readme.md", "readme.rst", "readme")), None)
    if readme and readme.get("download_url"):
        try:
            r = await fetcher.get(readme["download_url"], timeout=10, retries=0)
            if r.status == 200:
                parts.append(f"## {readme['name']}\n\n{r.body.decode('utf-8', 'replace').strip()}")
        except FetchError:
            pass  # the listing is what was asked for
    return {"title": title, "content": "\n\n".join(parts)}


# ---- NCBI -----------------------------------------------------------------------------------------

PMC = re.compile(r"^https?://(?:pmc\.ncbi\.nlm\.nih\.gov|(?:www\.)?ncbi\.nlm\.nih\.gov/pmc)/articles/(?:PMC)?(\d+)/?(?:[?#].*)?$", re.I)
PUBMED = re.compile(r"^https?://(?:pubmed\.ncbi\.nlm\.nih\.gov|(?:www\.)?ncbi\.nlm\.nih\.gov/pubmed)/(\d+)/?(?:[?#].*)?$", re.I)
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?tool=ax0s-web-retrieval&retmode=xml"
JATS_TAGS = {"italic": "em", "bold": "strong", "monospace": "code", "list-item": "li", "disp-quote": "blockquote",
             "graphic": None, "media": None, "object-id": None, "fig": "div", "caption": "div", "table-wrap": "div",
             "table-wrap-foot": "div", "fn": "p", "label": "strong", "xref": "span", "ext-link": "span", "disp-formula": "div"}
JATS_TABLE = {"table", "thead", "tbody", "tfoot", "tr", "th", "td", "sup", "sub", "p", "br"}


def ncbi_target(url: str) -> tuple[str, str] | None:
    if m := PMC.match(url):
        return "pmc", m[1]
    if m := PUBMED.match(url):
        return "pubmed", m[1]
    return None


def _words(node) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _jats_html(node, depth: int = 2) -> lxml.html.HtmlElement:
    """The journal XML (JATS) as the HTML our page converter already handles."""
    out = lxml.html.Element("div")

    def convert(src, dst, level):
        dst.text = src.text
        for e in src:
            tag = e.tag if isinstance(e.tag, str) else ""
            local = tag.rsplit("}", 1)[-1]
            new = None
            if tag.startswith("{") and local == "math":
                new = lxml.html.Element("span")
                new.text = " ".join("".join(e.itertext()).split())
            elif local == "tex-math":
                new = lxml.html.Element("code")
                new.text = re.sub(r"[\s\S]*\\begin\{document\}|\\end\{document\}[\s\S]*", "", e.text or "").strip()
            elif local == "alternatives":  # the same figure or formula several times over; keep one
                new = lxml.html.Element("span")
                pick = next((c for name in ("table", "tex-math") for c in e if isinstance(c.tag, str) and c.tag.endswith(name)), None)
                if pick is None:
                    pick = next((c for c in e if isinstance(c.tag, str) and c.tag.endswith("}math")), None)
                if pick is not None:
                    holder = lxml.etree.Element("x")
                    holder.append(pick)
                    convert(holder, new, level)
            elif tag and not (local in JATS_TAGS and JATS_TAGS[local] is None):
                if local == "title":
                    new = lxml.html.Element(f"h{min(6, level)}")
                elif local == "list":
                    new = lxml.html.Element("ol" if e.get("list-type") == "order" else "ul")
                else:
                    new = lxml.html.Element(JATS_TAGS.get(local) or (local if local in JATS_TABLE else "div" if local in ("sec", "abstract", "body", "app") else "span"))
                for k in ("colspan", "rowspan"):
                    if e.get(k):
                        new.set(k, e.get(k))
                convert(e, new, level + 1 if local == "sec" else level)
            if new is None:  # keep the text around a dropped element
                new = lxml.html.Element("span")
            new.tail = e.tail
            dst.append(new)

    convert(node, out, depth)
    return out


def _parse_xml(body: bytes):
    if re.search(rb"<!ENTITY", body[:4096], re.I) or b"\0" in body[:64]:
        raise FetchError("unexpected XML from the NCBI API", kind="http_error")
    try:
        return lxml.etree.fromstring(body, lxml.etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True, remove_pis=True))
    except lxml.etree.XMLSyntaxError as e:
        raise FetchError(f"unreadable XML from the NCBI API: {str(e)[:80]}", kind="http_error") from None


async def ncbi(fetcher: Fetcher, db: str, uid: str) -> dict:
    r = await fetcher.get(f"{EUTILS}&db={db}&id={uid}", timeout=15)
    if r.status != 200:
        raise FetchError(f"the NCBI API returned HTTP {r.status}", kind="rate_limited" if r.status == 429 else "http_error")
    try:
        return await asyncio.to_thread(_pmc_doc if db == "pmc" else _pubmed_doc, r.body, uid)
    except (AttributeError, ValueError, TypeError, RecursionError) as e:
        raise FetchError(f"unexpected NCBI record ({type(e).__name__})", kind="http_error") from None


def _pmc_doc(body: bytes, uid: str) -> dict:
    article = _parse_xml(body).find("article")
    if article is None or article.find("body") is None:
        raise FetchError("the publisher doesn't share this article's full text through the NCBI API", kind="not_found")
    front = article.find("front")
    meta = front.find("article-meta")
    title = _words(meta.find("title-group/article-title"))
    names = [" ".join(filter(None, (_words(n.find("given-names")), _words(n.find("surname")))))
             for n in meta.iterfind("contrib-group/contrib[@contrib-type='author']/name")]
    dates = [d for d in meta.iterfind("pub-date") if d.findtext("year")]
    best = max(dates, key=lambda d: (d.find("day") is not None, d.find("month") is not None), default=None)
    date = "-".join(v.zfill(2) for f in ("year", "month", "day") if (v := best.findtext(f)) and v.isdigit()) if best is not None else None
    ids = {i.get("pub-id-type"): _words(i) for i in meta.iterfind("article-id")}
    about = " | ".join(filter(None, (", ".join(names[:12]) + (f" and {len(names) - 12} more" if len(names) > 12 else ""),
                                     _words(front.find("journal-meta/journal-title-group/journal-title")), date,
                                     f"doi:{ids['doi']}" if ids.get("doi") else "")))
    parts = [f"# {title}", about]
    for n, abstract in enumerate(meta.iterfind("abstract")):
        text = page_markdown(lxml.html.tostring(_jats_html(abstract, 3), encoding="unicode"), "")
        parts.append(text if text.startswith("#") and n else f"## Abstract\n\n{text}")
    # Figures keep their captions; reference lists become one line per entry.
    parts.append(page_markdown(lxml.html.tostring(_jats_html(article.find("body")), encoding="unicode"), ""))
    refs = [f"{_words(ref.find('label')) or n}. {_words(c)}" for n, ref in enumerate(article.iterfind("back/ref-list//ref"), 1)
            if (c := next((x for x in ref.iter("mixed-citation", "element-citation")), None)) is not None]
    if refs:
        parts.append("## References\n\n" + "\n".join(refs))
    return {"title": title or None, "author": ", ".join(names[:12]) or None, "published_at": date,
            "content": "\n\n".join(filter(None, parts)), "final_url": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{uid}/"}


def _pubmed_doc(body: bytes, uid: str) -> dict:
    root = _parse_xml(body)
    art = root.find(".//MedlineCitation/Article")
    if art is None:
        raise FetchError("PubMed has no such record", kind="not_found")
    title = _words(art.find("ArticleTitle"))
    names = [" ".join(filter(None, (a.findtext("ForeName"), a.findtext("LastName")))) or a.findtext("CollectiveName") or ""
             for a in art.iterfind("AuthorList/Author")]
    when = art.find("Journal/JournalIssue/PubDate")
    date = " ".join(e.text or "" for e in when) if when is not None else ""
    ids = {i.get("IdType"): (i.text or "") for i in root.iterfind(".//PubmedData/ArticleIdList/ArticleId")}
    abstract = [(f"**{p.get('Label').capitalize()}:** " if p.get("Label") else "") + _words(p) for p in art.iterfind("Abstract/AbstractText")]
    links = " | ".join(f"{k}: {v}" for k, v in (("PMID", uid), ("doi", ids.get("doi")), ("PMC", ids.get("pmc"))) if v)
    terms = [_words(m) for m in root.iterfind(".//MeshHeading/DescriptorName")]
    parts = [f"# {title}", " | ".join(filter(None, (", ".join(filter(None, names)), art.findtext("Journal/Title"), date))), links,
             "\n\n".join(abstract) or "[This record has no abstract.]", "MeSH terms: " + ", ".join(terms) if terms else ""]
    return {"title": title or None, "author": ", ".join(filter(None, names[:12])) or None, "published_at": None,
            "content": "\n\n".join(filter(None, parts)), "final_url": f"https://pubmed.ncbi.nlm.nih.gov/{uid}/"}


# ---- YouTube --------------------------------------------------------------------------------------

YT_PLAYER = re.compile(r"ytInitialPlayerResponse\s*=\s*(?=\{)")


def youtube_doc(url: str, page: str) -> dict | None:
    """What a watch page says about its video. Captions sit behind robots-disallowed endpoints, so
    they are never fetched."""
    p = urlsplit(url)
    host = (p.hostname or "").removeprefix("www.").removeprefix("m.").removeprefix("music.")
    if host != "youtu.be" and not (host == "youtube.com" and p.path.startswith(("/watch", "/shorts/", "/live/"))):
        return None
    if not (m := YT_PLAYER.search(page)):
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(page, m.end())
        video, micro = data["videoDetails"], (data.get("microformat") or {}).get("playerMicroformatRenderer") or {}
        title, seconds = video["title"], int(video.get("lengthSeconds") or 0)
        facts = [f"Channel: {video.get('author')}", f"Published: {micro['publishDate'][:10]}" if micro.get("publishDate") else "",
                 f"Length: {seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}" if seconds else "",
                 f"Views: {int(video['viewCount']):,}" if video.get("viewCount") else ""]
    except (ValueError, KeyError, TypeError):
        return None
    return {"title": title, "author": video.get("author"), "published_at": micro.get("publishDate"),
            "content": "\n\n".join(filter(None, (f"# {title}", " | ".join(filter(None, facts)), (video.get("shortDescription") or "").strip()))),
            "warning": "this is the video's description, not its transcript: YouTube's robots.txt disallows the caption endpoints"}


# ---- fallbacks ------------------------------------------------------------------------------------

DOI = re.compile(r"/(10\.\d{4,9}/[^?#\s]+)")
# Only addresses shaped like a paper's go to the registries: "/doi/10...", or a site known to put DOIs in its paths.
DOI_PATH = re.compile(r"/doi/(?:[a-z]+/)?10\.\d{4,9}/", re.I)
PAPER_SITE = re.compile(r"(?:^|\.)(?:doi\.org|springer\.com|iop\.org|aps\.org|oup\.com|frontiersin\.org|biorxiv\.org|medrxiv\.org"
                        r"|degruyter(?:brill)?\.com|karger\.com|aip\.org|aeaweb\.org|copernicus\.org|plos\.org|ssrn\.com|researchsquare\.com"
                        r"|projecteuclid\.org|annualreviews\.org|dagstuhl\.de|jstor\.org|acm\.org|wiley\.com|biomedcentral\.com"
                        r"|reference-global\.com|numdam\.org|mathdoc\.fr|ieeecomputersociety\.org)$", re.I)
# Publishers whose addresses hold the number their DOI is made of.
DOI_FROM = (
    (re.compile(r"^https?://(?:papers\.|www\.)?ssrn\.com/(?:abstract=|[^#]*[?&]abstract_?id=)(\d+)", re.I), "10.2139/ssrn."),
    (re.compile(r"^https?://(?:www\.)?nber\.org/(?:papers|system/files/working_papers)/(w\d+)", re.I), "10.3386/"),
    (re.compile(r"^https?://(?:www\.)?ams\.org/[^?#]*/(S\d{4}-\d{3}[\dX]-\d{2,4}-\d{5,7}-[\dX])(?=[/?#]|$)", re.I), "10.1090/"),
    (re.compile(r"^https?://(?:www\.)?jstor\.org/stable/(?:pdf/)?(\d+)", re.I), "10.2307/"),
)
# Until about 2002 Elsevier's DOI was its article number, which is still in the address. Newer ones can't
# be worked out, and Crossref's search by article number takes 4 to 20 seconds.
PII = re.compile(r"/(?:pii|article|fulltext|pdf)/(S?\d{4})-?(\d{3}[\dX])\(?(\d\d)\)?(\d{5})-?([\dX])(?=[/.?#]|$)", re.I)
AANDA = re.compile(r"^https?://(?:www\.)?aanda\.org/articles/aa/[^?#]*/aa(\d{5})-(\d\d)(?=[/.]|$)", re.I)
CROSSREF = "https://api.crossref.org/works"


def paper_doi(url: str) -> str | None:
    """The DOI in, or worked out from, a doi.org link or a publisher's article URL."""
    if (PAPER_SITE.search(host_of(url)) or DOI_PATH.search(unquote(urlsplit(url).path))) and (doi := doi_of(url)):
        return doi
    if m := AANDA.match(url):
        return f"10.1051/0004-6361/20{m[2]}{m[1]}"
    if (m := PII.search(unquote(urlsplit(url).path))) and (m[1][0] not in "Ss" or m[3] >= "90" or m[3] <= "01"):
        return f"10.1016/{m[1]}-{m[2]}({m[3]}){m[4]}-{m[5]}".upper()
    return next((prefix + m[1] for pattern, prefix in DOI_FROM if (m := pattern.match(url))), None)


def doi_of(url: str) -> str | None:
    """The DOI in a doi.org link or in a publisher's article URL."""
    if not (m := DOI.search(unquote(urlsplit(url).path))):
        return None
    doi = re.sub(r"(?:/(?:full|pdf|epdf|abstract|html|fulltext|meta)|\.pdf|\.full)?/*$", "", m[1])
    return re.sub(r"/\d+$", "", doi) if host_of(url).endswith("oup.com") else doi  # OUP adds its own number


async def open_copies(fetcher: Fetcher, doi: str, refused: set[str]) -> tuple[str, list[tuple[str, str]]]:
    """The paper's title and the copies authors and libraries have made public, as (url, version), from Unpaywall."""
    d = await _json_api(fetcher, f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}?email={public_apis.CONTACT}", "Unpaywall")
    out = {}
    try:
        for loc in d.get("oa_locations") or []:
            pdf, page = loc.get("url_for_pdf"), loc.get("url_for_landing_page")
            url = page if page and ncbi_target(page) else pdf or page
            if url and host_of(url).removeprefix("www.") not in refused:
                out.setdefault(url, {"publishedVersion": "published version", "acceptedVersion": "accepted manuscript",
                                     "submittedVersion": "preprint"}.get(loc.get("version"), "version not stated"))
        return d.get("title") or "", list(out.items())
    except (AttributeError, TypeError, ValueError):
        return "", []


async def doi_record(fetcher: Fetcher, doi: str) -> dict | None:
    """The registered metadata of a DOI: from Crossref, or for other agencies through doi.org."""
    try:
        d = (await _json_api(fetcher, f"{CROSSREF}/{quote(doi, safe='/')}?mailto={public_apis.CONTACT}", "Crossref"))["message"]
    except (FetchError, KeyError, TypeError):
        r = await fetcher.get(f"https://doi.org/{quote(doi, safe='/')}", timeout=12,
                              headers={"Accept": "application/vnd.citationstyles.csl+json"})
        d = json.loads(r.body) if r.status == 200 else None
    try:
        title = d["title"][0] if isinstance(d["title"], list) else d["title"]
        names = [" ".join(filter(None, (a.get("given"), a.get("family")))) or a.get("literal") or a.get("name") or "" for a in d.get("author") or []]
        date = "-".join(f"{int(n):02}" for n in ((d.get("issued") or {}).get("date-parts") or [[]])[0] if n)
        journal = d.get("container-title")
        journal = journal[0] if isinstance(journal, list) and journal else journal
        abstract = _md(re.sub(r"<(/?)jats:title>", r"<\1strong>", re.sub(r"<(/?)jats:(?!title)", r"<\1", d.get("abstract") or "")))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return None
    where = ", ".join(str(v) for v in (journal or d.get("publisher"), f"vol. {d['volume']}" if d.get("volume") else "",
                                       f"no. {d['issue']}" if d.get("issue") else "", f"pp. {d['page']}" if d.get("page") else "") if v)
    parts = [f"# {_unescape(title)}", " | ".join(filter(None, (", ".join(filter(None, names)), where, date))), f"doi: https://doi.org/{doi}",
             f"## Abstract\n\n{abstract}" if abstract else "[The registry has no abstract for this work.]"]
    return {"title": _unescape(title), "author": ", ".join(filter(None, names[:12])) or None, "published_at": date or None,
            "content": "\n\n".join(filter(None, parts))}


async def archived(fetcher: Fetcher, url: str) -> tuple[Response, str, str] | None:
    """(original page bytes, capture date, capture URL) of the Internet Archive's latest good copy."""
    r = await fetcher.get(f"https://archive.org/wayback/available?url={quote(url, safe='')}", timeout=8, retries=0)
    try:
        shot = json.loads(r.body)["archived_snapshots"]["closest"]
        stamp, status = shot["timestamp"], shot["status"]
    except (ValueError, KeyError, TypeError):
        return None
    if status != "200" or not re.fullmatch(r"\d{14}", stamp):
        return None
    # `id_` asks for the page as captured, without the archive's toolbar and rewritten links.
    copy = await fetcher.get(f"https://web.archive.org/web/{stamp}id_/{url}", timeout=15, retries=0)
    if copy.status != 200:
        return None
    return copy, f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}", f"https://web.archive.org/web/{stamp}/{url}"
