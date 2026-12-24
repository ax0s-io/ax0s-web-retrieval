"""Detection of challenge pages, JavaScript shells and immediate meta refreshes."""

import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin

from .content_chunks import WORD
from .content_formats import decode
from .content_page import HTML_SPACE, _strip_chrome, parse_tree

# Bot-detection scripts under challenge-platform/scripts also run on complete pages.
CHALLENGE = re.compile(
    r"cf-chl-|_cf_chl_opt|challenge-platform/h/[^/\s\"'<>]+/orchestrate|captcha-delivery|px-captcha|sec-if-cpt-container|errors/validatecaptcha",
    re.I,
)
CHALLENGE_TEXT = re.compile(
    r"enable javascript(?: and cookies)?|requires? (?:javascript|js(?: enabled)?)|checking your browser|verify you are human|click the button below to continue shopping", re.I,
)
CHALLENGE_HEADING = re.compile(
    rf"(?:please\s+)?(?:{CHALLENGE_TEXT.pattern})(?:\s+to (?:continue|proceed))?[.!]*",
    re.I,
)
CHALLENGE_TITLE = re.compile(
    r"^(?:(?:just a moment|access denied|client challenge|attention required!(?:\s*\|\s*cloudflare)?)"
    # These say nothing but "wait", so the site's name may follow. Anubis, for one, sends them with status 200.
    r"|(?:making sure you['’]re not a bot|verifying (?:your browser|you(?:['’]re| are) (?:a )?human)(?:, hang on)?)[.…!\s]*(?:\|[^|]{1,60})?)[.…!\s]*$",
    re.I,
)
# Fast C-speed pre-filter tokens for looks_blocked (all ASCII lowercase):
# strong tokens trigger immediately; pair tokens must appear within 64 chars of each other.
CHALLENGE_STRONG_S = ("cf-chl-", "_cf_chl_opt", "challenge-platform/h/", "captcha-delivery", "px-captcha", "sec-if-cpt-container", "errors/validatecaptcha")
CHALLENGE_STRONG_B = tuple(hint.encode("ascii") for hint in CHALLENGE_STRONG_S)
CHALLENGE_PAIRS_S = (
    ("enable", "javascript"), ("require", "javascript"), ("require", "js"),
    ("checking", "browser"), ("verify", "human"),
    ("just", "moment"), ("client", "challenge"), ("access", "denied"), ("attention", "required"),
    ("continue", "shopping"), ("making sure", "not a bot"), ("verifying", "browser"), ("verifying", "human"),
)
CHALLENGE_PAIRS_B = tuple((a.encode("ascii"), b.encode("ascii")) for a, b in CHALLENGE_PAIRS_S)


CHALLENGE_HIDDEN = frozenset(("script", "style", "template", "noscript"))
# Real interstitials are tens of KB; headings past 1 MiB aren't credible, so cap event-loop work.
CHALLENGE_SCAN_BYTES = 1 << 20


def _feed_challenge_prefix(parser: HTMLParser, raw: str) -> None:
    """Parse a one-shot prefix, including text buffered for an unfinished charref."""
    parser.feed(raw)
    # close() would expose unfinished tags/comments as text. Only flush plain
    # text, keeping CDATA buffered for the existing unclosed-script fallback.
    if parser.rawdata and not parser.rawdata.startswith("<") and not parser.cdata_elem:
        parser.handle_data(unescape(parser.rawdata))


class _ChallengeSample(HTMLParser):
    """Weak phrases may occur in noscript, but never inside attributes/comments."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []

    def handle_data(self, data):
        self.text.append(data)


class _ChallengeFound(Exception):
    """Stop parsing as soon as a closed challenge heading settles the result."""


class _ChallengePage(HTMLParser):
    def __init__(self, thin):
        super().__init__(convert_charrefs=True)
        self.thin = thin
        self.hidden = []
        self.heading_tag = None
        self.heading = ""
        self.length = 0
        self.space = False

    def handle_starttag(self, tag, attrs):
        if tag in CHALLENGE_HIDDEN:
            self.hidden.append(tag)
        elif not self.hidden and tag in ("title", "h1"):
            self.heading_tag, self.heading = tag, ""

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == self.heading_tag:
            text = self.heading.strip()
            if CHALLENGE_HEADING.fullmatch(text) or (
                tag == "title" and CHALLENGE_TITLE.fullmatch(text)
            ):
                raise _ChallengeFound
            self.heading_tag = None

    def count_text(self, data):
        if self.length >= self.thin:
            return
        for token in re.finditer(r"\s+|\S+", data):
            if token[0].isspace():
                self.space = self.length > 0
            else:
                self.length += token.end() - token.start() + self.space
                self.space = False
                if self.length >= self.thin:
                    return

    def handle_data(self, data):
        if self.hidden:
            return
        self.count_text(data)
        if self.heading_tag and len(self.heading) <= 256:
            self.heading += HTML_SPACE.sub(" ", data)[:257]
            self.heading = HTML_SPACE.sub(" ", self.heading)


def _has_challenge_hint(low: bytes | str, strong: tuple, pairs: tuple) -> bool:
    for tok in strong:
        if tok in low:
            return True
    for a, b in pairs:
        if b not in low:
            continue
        pos = low.find(a)
        while pos != -1:
            if b in low[pos : pos + 64]:
                return True
            pos = low.find(a, pos + 1)
    return False


def looks_blocked(html: bytes | str, thin: int = 200) -> bool:
    """Strong interstitial markers always count; incidental prose/noscript does not.

    A challenge heading still counts on a long boilerplate interstitial. Weak phrases
    elsewhere only count when the visible page is thin, not in a complete article.
    """
    prefix = html[:CHALLENGE_SCAN_BYTES]
    if isinstance(prefix, bytes):
        if not _has_challenge_hint(prefix.lower(), CHALLENGE_STRONG_B, CHALLENGE_PAIRS_B):
            return False
        sample = decode(prefix[:60_000])
    else:
        if not _has_challenge_hint(prefix.lower(), CHALLENGE_STRONG_S, CHALLENGE_PAIRS_S):
            return False
        sample = prefix[:60_000]
    if CHALLENGE.search(sample):
        return True
    sample_parser = _ChallengeSample()
    _feed_challenge_prefix(sample_parser, sample)
    weak = bool(CHALLENGE_TEXT.search("".join(sample_parser.text)))
    truncated = len(html) > CHALLENGE_SCAN_BYTES
    raw = prefix.decode("utf-8", errors="replace") if isinstance(prefix, bytes) else prefix
    parser = _ChallengePage(thin if weak and not truncated else 0)
    try:
        _feed_challenge_prefix(parser, raw)
    except _ChallengeFound:
        return True
    # Preserve the conservative fallback for an unclosed script. Its raw text
    # remains buffered by HTMLParser until a matching closing tag arrives.
    if parser.cdata_elem == "script":
        parser.count_text(parser.rawdata)
    return not truncated and weak and parser.length < thin


JS_PLEA = re.compile(r"(?:enable javascript|requires? (?:javascript|js))(?!(?: enabled)? and cookies)", re.I)
BOT_CHECK = re.compile(r"captcha|not a robot|security check|unusual traffic|incapsula|\bbots?\b", re.I)
BOT_SCRIPT = re.compile(r"_incapsula_|awswaf", re.I)


def is_challenge(html: bytes | str, thin: int = 200) -> bool:
    """looks_blocked, minus app pages that only say they need JavaScript: those are not refusals."""
    if not looks_blocked(html, thin):
        return False
    text = decode(html) if isinstance(html, bytes) else html
    if BOT_SCRIPT.search(text) or looks_blocked(JS_PLEA.sub(" ", text), thin) or (tree := parse_tree(text)) is None:
        return True
    return bool(BOT_CHECK.search(" ".join(tree.xpath("//text()[not(parent::script or parent::style)]"))))


META_REFRESH = re.compile(r"<meta\b[^<>]*\bhttp-equiv\s*=\s*['\"]?refresh", re.I)
# Where markup or a script is only shown, or kept for later: a browser would not act on it.
INERT = "ancestor::template or ancestor::textarea or ancestor::title or ancestor::xmp or ancestor::iframe or ancestor::noembed or ancestor::noframes"


def meta_refresh_target(html: str, base_url: str) -> str | None:
    """Target URL of an instant `<meta http-equiv="refresh" content="0..5; url=...">` redirect."""
    if len(html) > 100_000 or not META_REFRESH.search(html) or (tree := parse_tree(html)) is None:
        return None
    # One in <noscript> counts: it is written for clients like this one.
    metas = tree.xpath(f"//meta[translate(normalize-space(@http-equiv),'REFSH','refsh')='refresh' and not({INERT})]")
    val = (metas[0].get("content") or "").strip() if metas else ""
    head, sep, rest = re.split(r"([;,])", val, maxsplit=1) if (";" in val or "," in val) else (val, "", "")
    try:
        delay = float(head.strip())
    except ValueError:
        return None
    if delay > 5.0 or not rest:
        return None
    um = re.search(r"\burl\s*=\s*['\"]?([^'\"\s>]+)", rest, re.I)
    if not um:
        return None
    target = urljoin(base_url, um.group(1).strip())
    return None if target == base_url else target


# Jekyll's redirect page, as sites that serve Markdown to agents convert it.
MARKDOWN_STUB = re.compile(r"\s*# Redirecting(?:…|\.{3})\s*\[Click here if you are not redirected\.?\]\((https?://[^()\s]+)\)\s*")


JS_COMMENT = re.compile(r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')|//[^\n]*|/\*[\s\S]*?\*/|<!--[^\n]*|-->[^\n]*""")
JS_GO = re.compile(
    r"""(?<![\w.$])(?:(?:window|document|self|top)\s*\.\s*)?location(?:\s*\.\s*href)?\s*"""
    r"""(?:=\s*(["'])([^"'\\\s<>]{1,2000})\1|\.\s*(?:replace|assign)\s*\(\s*(["'])([^"'\\\s<>]{1,2000})\3\s*\))""")
JS_IGNORED = re.compile(r"""[\s;]+|(["'])use strict\1|\bwindow\s*\.\s*opener\s*=\s*null""")
# What is left of a script that only redirects, with each redirect as @: at once, on load or from a timer.
JS_STUB = re.compile(
    r"""@+|(?:window\.)?onload=FN|(?:window\.)?setTimeout\(FN(?:,\d+)?\)|\(FN\)\(\)|\(FN\(\)\)"""
    r"""|(?:document|window)\.addEventListener\((["'])(?:DOMContentLoaded|load)\1,FN\)""".replace(
        "FN", r"(?:function\w*\(\)\{@+\}|\(\)=>(?:@|\{@+\}))"))


def js_redirect_target(html: str, base_url: str) -> str | None:
    """Target of a stub page whose only job is one literal `location = "..."`.

    Scripts that also set a cookie or compute the address are gates or apps, not redirects, and code
    shown in the page or left in a comment never runs."""
    if len(html) > 4096 or "location" not in html or "cookie" in html.lower() or (tree := parse_tree(html)) is None:
        return None
    if len("".join("".join(tree.xpath("//text()[not(ancestor::script or ancestor::style)]")).split())) > 100:
        return None
    scripts = [s.text or "" for s in tree.xpath(f"//script[not(@src) and not(ancestor::noscript or {INERT})]")
               if (s.get("type") or "text/javascript").strip().lower() in ("text/javascript", "application/javascript", "module")]
    targets = set()
    for script in scripts:
        code = JS_COMMENT.sub(lambda m: m[1] or " ", script)
        if JS_STUB.fullmatch(JS_IGNORED.sub("", JS_GO.sub("@", code))):
            targets.update(m[2] or m[4] for m in JS_GO.finditer(code))
    if len(targets) != 1:
        return None
    target = urljoin(base_url, targets.pop())
    return target if target != base_url and target.startswith(("http://", "https://")) else None


# Stop at the next tag opener even if '>' is missing. Check attributes independently
# so repeated attributes never multiply the cost of scanning the rest of the tag.
MOUNT = re.compile(
    rb"""<(div|main|section)\b(?=[^<>]{0,1024}\bid\s*+=\s*+["']?(root|app|__next|__nuxt|svelte|main-app)\b)"""
    rb"""[^<>]{0,2048}+>\s*+</\1>|<app-root\b""", re.I,
)
PASS_INPUT = re.compile(rb"""<input\b[^>]{0,1024}\btype\s*=\s*["']?password\b""", re.I)
ACCESS_WALL_NO_PASS = re.compile(
    rb""""isAccessibleForFree"\s*:\s*"?false\b"""
    rb"|\b(?:log(?:ged)?\s*in|sign(?:ed)?\s*in|subscribe)\b[^<>.]{0,48}?\s+to\s+(?:continue|read|view|access|see)\b"
    rb"|<(?:h1|title)\b[^>]{0,1024}>\s*(?:log\s*in|sign\s*in)\s*</",
    re.I,
)
ACCESS_WALL = re.compile(PASS_INPUT.pattern + b"|" + ACCESS_WALL_NO_PASS.pattern, re.I)
EMBEDDED_WALL = re.compile(
    # Only try the alternatives at a tag opener or the start of a word/key.
    rb"(?=<|\b\w)(?:" + ACCESS_WALL.pattern
    + rb"""|isAccessibleForFree["']?\s*:\s*["']?false\b"""
    + rb"""|(?:isPremium|paywall|requiresSubscription)["']?\s*:\s*true\b"""
    + rb"""|contentTier["']?\s*:\s*["']locked["']"""
    + rb"""|<meta\b(?=[^<>]{0,2048}\bitemprop\s*+=\s*+["']?isAccessibleForFree\b)"""
    + rb"""[^<>]{0,2048}\bcontent\s*+=\s*+["']?false\b"""
    + rb"""|(?:subscribers?|members?)[ -]only\b)""",
    re.I,
)


def _access_wall(raw: bytes) -> bool:
    # Every alternative starts with one of these ASCII literals (bytes re.I
    # folds ASCII only). Match on the original buffer to preserve word boundaries.
    low = raw.lower()
    for prefix in (b'"isaccessibleforfree"', b"log", b"sign", b"subscribe", b"<h1", b"<title"):
        pos = low.find(prefix)
        while pos != -1:
            if ACCESS_WALL_NO_PASS.match(raw, pos):
                return True
            pos = low.find(prefix, pos + 1)
    return False


def _has_body_access_wall(tree, raw: bytes) -> bool:
    """True when a login/paywall sits in page content, ignoring header/nav login bars."""
    if _access_wall(raw):
        return True
    if not PASS_INPUT.search(raw):
        return False
    if tree is None:
        return True
    return bool(tree.xpath("//input[translate(@type,'PASSWORD','password')='password' and not(ancestor::header or ancestor::nav or ancestor::footer or ancestor::aside)]"))
LOADING = re.compile(
    rb">\s*(?:loading\b|please wait\b|redirecting\b|(?:please )?enable javascript\b"
    rb"|you(?:'re| are| will be) (?:being )?redirected\b)", re.I,
)
NOSCRIPT_JS = re.compile(rb"<noscript[\s\S]{0,400}?javascript", re.I)
INLINE_SCRIPT = re.compile(rb"<script\b[^>]*>([\s\S]*?)</script>", re.I)


NEEDS_JS = re.compile(
    r"javascript is (?:disabled|not available|required|turned off)|(?:enable|turn on) javascript"
    r"|(?:site|page|app|application|browser) requires? javascript|requires? javascript (?:to|in order)\b",
    re.I,
)


def only_asks_for_js(text: str, thin: int = 200) -> bool:
    """A little text that opens by asking for JavaScript: a notice too long for looks_js_shell to doubt, not a page."""
    return len(text) < 2 * thin and bool(NEEDS_JS.search(text[:200]))


def looks_js_shell(html: bytes | str, text_chars: int, thin: int = 200) -> bool:
    """Almost no readable text and the marks of a page that builds itself in the browser: an empty
    app mount point, a noscript plea, or more script than page. A short page with an analytics
    tag (example.com) is just short, and complete."""
    if text_chars >= thin:
        return False
    raw = html.encode() if isinstance(html, str) else html
    if MOUNT.search(raw) or NOSCRIPT_JS.search(raw) or LOADING.search(raw) or _access_wall(raw):
        return True
    if PASS_INPUT.search(raw):
        if _has_body_access_wall(parse_tree(decode(raw[:2_000_000])), raw):
            return True
    script_count = raw.lower().count(b"<script")
    if script_count < 4 and sum(len(m) for m in INLINE_SCRIPT.findall(raw[:2_000_000])) < 2000:
        return not text_chars and script_count > 0
    # Analytics and inline data are common even on complete, short pages.
    # Require substantial evidence in the body itself, not a 45-char error/redirect stub.
    if text_chars < 40 or looks_blocked(html, thin):
        return True
    tree = parse_tree(decode(raw[:2_000_000]))
    if tree is None:
        return True
    _strip_chrome(tree)
    for node in tree.xpath("//head|//header|//form|//button|//*[@role='dialog' or @role='alert']"):
        if node.getparent() is not None:
            node.drop_tree()
    mains = tree.xpath("//main|//*[@role='main']")
    root = mains[0] if len(mains) == 1 else tree
    labels = set()
    for link in root.xpath(".//a"):
        href = link.get("href", "").strip()
        label = " ".join(link.text_content().split())
        if label and href and not href.lower().startswith(("#", "javascript:")):
            labels.add(label)
        link.drop_tree()
    copy_text = " ".join(" ".join(root.itertext()).split())
    words = len(WORD.findall(copy_text))
    if len(labels) >= 3:
        # A directory has descriptive entries; a contact card may have just
        # a name and job title followed by several short profile links.
        if (len(mains) == 1 and sum(map(len, labels)) >= 40) or (len(copy_text) >= 16 and words >= 3):
            return False
    structured = len(mains) == 1 or root.xpath(".//article|.//p|.//dd")
    return not structured or len(copy_text) < 60 or words < 6
