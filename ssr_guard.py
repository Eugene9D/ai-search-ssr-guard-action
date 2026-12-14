#!/usr/bin/env python3
"""
AI Search Crawler & Non-JS SSR Guard.

Zero dependencies (Python 3.8+ standard library), zero API keys, zero LLM calls. For every URL it:

  1. Fetches /robots.txt once per origin and evaluates it per RFC 9309 (most specific user-agent group, longest
     matching rule, Allow wins ties, * and $ wildcards) for AI search / citation bots and, separately, for AI
     training bots. It warns when a site meant to block training (GPTBot) but also blocked search citations.
  2. Fetches the page itself with a plain non-JS HTTP GET using an OAI-SearchBot-compatible User-Agent and checks
     what a crawler that never runs JavaScript actually receives: visible text, <title>, canonical, meta robots,
     X-Robots-Tag, JSON-LD blocks, and empty client-side-rendered shells such as <div id="__next"></div>.
  3. Scores each URL 0-100, writes a Markdown table to $GITHUB_STEP_SUMMARY, and sets verdict / score /
     report-json outputs.

Usage:
  python3 ssr_guard.py --urls "https://example.com/ https://example.com/pricing" [--require-jsonld true]
                       [--fail-on-regression true] [--timeout-seconds 15]
Inputs can also come from SSR_GUARD_URLS, SSR_GUARD_REQUIRE_JSONLD, SSR_GUARD_FAIL_ON_REGRESSION and
SSR_GUARD_TIMEOUT_SECONDS (how the composite action passes them, so no input is ever interpolated into a shell).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple

VERSION = "1.0.0"

# AI answer engines that fetch pages to show and cite them. Google-Extended is a robots.txt control token (Gemini
# grounding and training), not a crawler UA, and it never affects Google Search ranking.
SEARCH_BOTS = ("OAI-SearchBot", "ChatGPT-User", "PerplexityBot", "Claude-SearchBot", "Google-Extended")
# Crawlers that collect model training data. Blocking these alone does not remove a site from AI search answers.
TRAINING_BOTS = ("GPTBot", "CCBot", "ClaudeBot")

FETCH_UA = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.3; +https://openai.com/searchbot"
MIN_VISIBLE_CHARS = 200
MAX_BODY_BYTES = 3 * 1024 * 1024
MAX_URLS = 50
SHELL_ROOT_IDS = ("__next", "root", "app", "__nuxt", "___gatsby", "svelte", "q-app", "react-root", "main-app")
FOOTER_URL = "https://agentcartfix.com/agency#b2a-check"

POINTS = {"crawler_access": 30, "visible_content": 25, "indexable": 15, "title": 10, "canonical": 10, "jsonld": 10}


# ---------------------------------------------------------------------------------------------------- fetching
@dataclass
class Response:
    status: int
    headers: Dict[str, str]
    body: bytes
    url: str
    error: str = ""


Fetcher = Callable[[str, str, float], Response]


def merge_headers(items: Any) -> Dict[str, str]:
    """Lower-cased header dict; repeated headers (two X-Robots-Tag lines) are joined with ', ' instead of dropped."""
    out: Dict[str, str] = {}
    for key, value in items:
        k = key.lower()
        out[k] = f"{out[k]}, {value}" if k in out else value
    return out


def http_fetch(url: str, user_agent: str, timeout: float) -> Response:
    """Plain GET, redirects followed, body capped. Network errors become status 0 with an error string."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.5",
                                               "Accept-Language": "en"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - http(s) only, validated upstream
            body = resp.read(MAX_BODY_BYTES + 1)[:MAX_BODY_BYTES]
            return Response(resp.status, merge_headers(resp.headers.items()), body, resp.geturl())
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(MAX_BODY_BYTES)
        except Exception:  # noqa: BLE001
            body = b""
        return Response(exc.code, merge_headers((exc.headers or {}).items()), body, url)
    except Exception as exc:  # noqa: BLE001 - DNS, TLS, timeout, refused
        return Response(0, {}, b"", url, error=f"{type(exc).__name__}: {exc}"[:200])


# ---------------------------------------------------------------------------------------------------- robots.txt
@dataclass
class RobotsGroup:
    agents: List[str]
    rules: List[Tuple[bool, str]] = field(default_factory=list)  # (allow, pattern)


@dataclass
class Robots:
    status: int
    groups: List[RobotsGroup]
    note: str = ""

    @property
    def disallow_all(self) -> bool:
        """RFC 9309 2.3.1.4: an unreachable robots.txt (5xx or network error) means assume complete disallow."""
        return self.status == 0 or self.status >= 500

    @property
    def allow_all(self) -> bool:
        """RFC 9309 2.3.1.3: an unavailable robots.txt (4xx) means no crawl restrictions."""
        return 400 <= self.status < 500


def parse_robots(text: str) -> List[RobotsGroup]:
    groups: List[RobotsGroup] = []
    current: Optional[RobotsGroup] = None
    last_was_agent = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if current is None or not last_was_agent:
                current = RobotsGroup(agents=[])
                groups.append(current)
            current.agents.append(value.lower())
            last_was_agent = True
        elif key in ("allow", "disallow"):
            last_was_agent = False
            if current is None:
                continue  # rules before any user-agent line are ignored
            if key == "disallow" and value == "":
                continue  # empty Disallow allows everything
            current.rules.append((key == "allow", value))
        # any other key (sitemap, crawl-delay, host) is ignored and does not split a group
    return groups


def _rules_for(groups: List[RobotsGroup], bot: str) -> Tuple[List[Tuple[bool, str]], str]:
    token = bot.lower()
    exact = [g for g in groups if token in g.agents]
    if exact:
        return [r for g in exact for r in g.rules], bot
    star = [g for g in groups if "*" in g.agents]
    if star:
        return [r for g in star for r in g.rules], "*"
    return [], "(none)"


def _pattern_regex(pattern: str) -> "re.Pattern[str]":
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.compile(regex + ("$" if anchored else ""))


def _normalize_path(path: str) -> str:
    return urllib.parse.quote(urllib.parse.unquote(path), safe="/?=&;:@!$'()*+,%~-._")


def robots_allows(robots: Robots, bot: str, path: str) -> Tuple[bool, str]:
    """(allowed, matched_group) for one bot and one URL path (path includes the query string)."""
    if robots.disallow_all:
        return False, "robots.txt unreachable"
    if robots.allow_all:
        return True, f"robots.txt HTTP {robots.status}"
    rules, group = _rules_for(robots.groups, bot)
    target = _normalize_path(path or "/")
    best_len, allowed = -1, True
    for allow, pattern in rules:
        if not pattern:
            continue
        if _pattern_regex(_normalize_path(pattern)).match(target):
            length = len(pattern)
            if length > best_len or (length == best_len and allow):
                best_len, allowed = length, allow
    return allowed, group


def fetch_robots(origin: str, fetch: Fetcher, timeout: float) -> Robots:
    resp = fetch(origin + "/robots.txt", FETCH_UA, timeout)
    if resp.status == 0:
        return Robots(0, [], note=f"robots.txt fetch failed ({resp.error}); RFC 9309 says assume full disallow")
    if resp.status >= 500:
        return Robots(resp.status, [], note=f"robots.txt returned HTTP {resp.status}; RFC 9309 says assume full disallow")
    if resp.status >= 400:
        return Robots(resp.status, [], note=f"robots.txt returned HTTP {resp.status}; no restrictions apply")
    return Robots(resp.status, parse_robots(resp.body[:500_000].decode("utf-8", "replace")))


# ---------------------------------------------------------------------------------------------------- HTML
class PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head", "title", "iframe", "object"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: Optional[str] = None
        self.canonical: Optional[str] = None
        self.meta_robots: List[str] = []
        self.jsonld_raw: List[str] = []
        self.script_count = 0
        self.root_ids: List[str] = []
        self._text: List[str] = []
        self._skip_depth = 0
        self._in_title = False
        self._in_jsonld = False
        self._buf: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta" and a.get("name", "").lower() in ("robots", "oai-searchbot"):
            self.meta_robots.append(a.get("content", "").strip())
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split() and a.get("href", "").strip():
            self.canonical = a["href"].strip()
        elif tag in ("div", "main", "section", "body") and a.get("id", "") in SHELL_ROOT_IDS:
            self.root_ids.append(a["id"])
        if tag == "script":
            self.script_count += 1
            if a.get("type", "").lower().split(";")[0].strip() == "application/ld+json":
                self._in_jsonld, self._buf = True, []
        if tag == "title" and self.title is None:
            self._in_title, self._buf = True, []
        if tag in self.SKIP and tag not in self.VOID:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_jsonld:
            self.jsonld_raw.append("".join(self._buf))
            self._in_jsonld = False
        if tag == "title" and self._in_title:
            self.title = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            self._in_title = False
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_jsonld or self._in_title:
            self._buf.append(data)
        elif not self._skip_depth:
            self._text.append(data)

    @property
    def visible_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._text)).strip()


def jsonld_types(blocks: List[str]) -> Tuple[List[str], int]:
    """Distinct @type values across JSON-LD blocks (top level, arrays and @graph), plus the count of invalid blocks."""
    found: List[str] = []
    invalid = 0

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, dict):
            t = node.get("@type")
            for name in (t if isinstance(t, list) else [t]):
                if isinstance(name, str) and name not in found:
                    found.append(name)
            if "@graph" in node:
                walk(node["@graph"], depth + 1)

    for raw in blocks:
        try:
            walk(json.loads(raw))
        except ValueError:
            invalid += 1
    return found, invalid


def _decode(resp: Response) -> str:
    ctype = resp.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ctype, re.I) or re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', resp.body[:4096], re.I)
    charset = m.group(1) if m else "utf-8"
    charset = charset.decode("ascii", "ignore") if isinstance(charset, bytes) else charset
    try:
        return resp.body.decode(charset, "replace")
    except LookupError:
        return resp.body.decode("utf-8", "replace")


_VALUED_DIRECTIVES = ("unavailable_after", "max-snippet", "max-image-preview", "max-video-preview")
_OWN_SCOPES = {b.lower() for b in SEARCH_BOTS}


def x_robots_noindex(header_value: str) -> bool:
    """
    True for 'X-Robots-Tag: noindex' (or none) that applies to AI search bots. A 'googlebot: noindex, nofollow'
    scope applies only to that bot: every directive after a 'name:' prefix belongs to that name until the next one.
    """
    scope: Optional[str] = None
    for token in (t.strip().lower() for t in (header_value or "").split(",")):
        m = re.match(r"^([a-z0-9_-]+)\s*:\s*(.*)$", token)
        if m and m.group(1) not in _VALUED_DIRECTIVES:
            scope, token = m.group(1), m.group(2).strip()
        if token in ("noindex", "none") and (scope is None or scope in _OWN_SCOPES):
            return True
    return False


# ---------------------------------------------------------------------------------------------------- analysis
PREVIEW_HOST_SUFFIXES = (".vercel.app", ".pages.dev", ".netlify.app", ".myshopify.dev")
_SECRET_PARAM_RE = re.compile(r"bypass|token|secret|key|auth|sig", re.I)


def is_preview_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host.endswith(PREVIEW_HOST_SUFFIXES)


def display_url(url: str) -> str:
    """URL for logs and summaries with secret-looking query values redacted (Vercel protection bypass, tokens)."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = "&".join(f"{k}=REDACTED" if _SECRET_PARAM_RE.search(k) else f"{k}={v}" for k, v in pairs)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _origin(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def _path(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return (p.path or "/") + (f"?{p.query}" if p.query else "")


def bot_matrix(robots: Robots, path: str) -> Dict[str, Dict[str, Any]]:
    out = {}
    for bot in SEARCH_BOTS + TRAINING_BOTS:
        allowed, group = robots_allows(robots, bot, path)
        out[bot] = {"allowed": allowed, "group": group, "kind": "search" if bot in SEARCH_BOTS else "training"}
    return out


def analyze_url(url: str, robots: Robots, fetch: Fetcher, timeout: float, require_jsonld: bool) -> Dict[str, Any]:
    matrix = bot_matrix(robots, _path(url))
    blocked_search = [b for b in SEARCH_BOTS if not matrix[b]["allowed"]]
    blocked_training = [b for b in TRAINING_BOTS if not matrix[b]["allowed"]]
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    points = dict.fromkeys(POINTS, 0)

    if blocked_search:
        msg = f"robots.txt blocks AI search / citation bots: {', '.join(blocked_search)}."
        if robots.disallow_all:
            msg += f" {robots.note}."
        if blocked_training:
            msg += (f" It also blocks training bots ({', '.join(blocked_training)}): if the goal was only to opt out of "
                    "model training, this rule also hides the page from ChatGPT search, Perplexity and Claude answers.")
        errors.append({"code": "SEARCH_BOT_BLOCKED", "message": msg,
                       "fix": "Add explicit groups, for example 'User-agent: OAI-SearchBot' + 'Allow: /' and the same for "
                              "PerplexityBot and Claude-SearchBot, and keep 'User-agent: GPTBot' + 'Disallow: /' for training."})
    elif blocked_training:
        warnings.append({"code": "TRAINING_OPT_OUT_OK", "message":
                         f"Training bots blocked ({', '.join(blocked_training)}) while AI search bots stay allowed. "
                         "This is the usual intended setup.", "fix": ""})
    points["crawler_access"] = round(POINTS["crawler_access"] * (len(SEARCH_BOTS) - len(blocked_search)) / len(SEARCH_BOTS))

    resp = fetch(url, FETCH_UA, timeout)
    page: Dict[str, Any] = {"status": resp.status, "final_url": display_url(resp.url), "visible_chars": 0, "visible_words": 0,
                            "title": None, "canonical": None, "meta_robots": [], "x_robots_tag": resp.headers.get("x-robots-tag", ""),
                            "jsonld_types": [], "jsonld_invalid_blocks": 0, "shell_root_ids": [], "script_tags": 0}
    ctype = resp.headers.get("content-type", "").lower()
    if resp.status == 0 or not 200 <= resp.status < 300:
        detail = resp.error or f"HTTP {resp.status}"
        if resp.status == 401 and is_preview_host(url):
            hint = (" The preview deployment is behind deployment protection; append the platform bypass parameter "
                    "(for Vercel: ?x-vercel-protection-bypass=<secret>) or check the production URL.")
        elif resp.status in (401, 403, 429):
            hint = " A 401/403/429 for an OAI-SearchBot User-Agent often means a WAF or CDN bot rule blocks AI crawlers."
        else:
            hint = ""
        errors.append({"code": "HTTP_ERROR", "message": f"Non-JS GET failed: {detail}.{hint}",
                       "fix": "Serve the page with HTTP 200 to crawlers that do not run JavaScript."})
    elif ctype and "html" not in ctype and "xml" not in ctype:
        errors.append({"code": "NOT_HTML", "message": f"Content-Type is {ctype}, not HTML.",
                       "fix": "Return text/html for pages you want cited."})
    else:
        parser = PageParser()
        try:
            parser.feed(_decode(resp))
            parser.close()
        except Exception:  # noqa: BLE001 - malformed markup still yields partial results
            pass
        text = parser.visible_text
        types, invalid = jsonld_types(parser.jsonld_raw)
        page.update({"visible_chars": len(text), "visible_words": len(text.split()), "title": parser.title,
                     "canonical": parser.canonical, "meta_robots": parser.meta_robots, "jsonld_types": types,
                     "jsonld_invalid_blocks": invalid, "shell_root_ids": parser.root_ids, "script_tags": parser.script_count})
        ssr_fix = ("Server-render or statically generate this route (Next.js SSR/SSG, Remix loaders, Astro, Hydrogen SSR) "
                   "so the main content is in the initial HTML.")
        if len(text) >= MIN_VISIBLE_CHARS:
            points["visible_content"] = POINTS["visible_content"]
        elif parser.root_ids or parser.script_count:
            mount = f" (mount point #{parser.root_ids[0]})" if parser.root_ids else ""
            errors.append({"code": "CSR_SHELL", "message": f"Empty client-side-rendered shell: only {len(text)} visible "
                           f"characters without JavaScript{mount}.", "fix": ssr_fix})
        else:  # short static page: not a JS shell, but there is little for an answer engine to quote
            points["visible_content"] = round(POINTS["visible_content"] * len(text) / MIN_VISIBLE_CHARS)
            warnings.append({"code": "THIN_CONTENT", "message": f"Only {len(text)} visible characters in the raw HTML.",
                             "fix": "Add the descriptive copy you want quoted to the server-rendered HTML."})
        if parser.title:
            points["title"] = POINTS["title"]
        else:
            warnings.append({"code": "MISSING_TITLE", "message": "No <title> in the raw HTML.",
                             "fix": "Render <title> on the server (Next.js metadata API, react-helmet-async with SSR)."})
        if parser.canonical:
            points["canonical"] = POINTS["canonical"]
        else:
            warnings.append({"code": "MISSING_CANONICAL", "message": "No <link rel=\"canonical\"> in the raw HTML.",
                             "fix": "Add a server-rendered canonical URL so preview and production URLs do not compete."})
        meta_noindex = any(re.search(r"\b(noindex|none)\b", m.lower()) for m in parser.meta_robots)
        header_noindex = x_robots_noindex(page["x_robots_tag"])
        if header_noindex and not meta_noindex and is_preview_host(resp.url or url):
            # Vercel, Cloudflare Pages, Netlify and Oxygen add this header to preview deployments only; it does not ship.
            points["indexable"] = POINTS["indexable"]
            warnings.append({"code": "PREVIEW_NOINDEX", "message": "X-Robots-Tag noindex on a preview deployment host "
                             "(added by the hosting platform for previews).",
                             "fix": "Expected on previews. Make sure the production domain does not send it."})
        elif meta_noindex or header_noindex:
            where = " and ".join(w for w, on in (("<meta name=\"robots\">", meta_noindex), ("X-Robots-Tag", header_noindex)) if on)
            errors.append({"code": "NOINDEX", "message": f"noindex set via {where}.",
                           "fix": "Remove noindex for production pages (preview deployments may keep it on purpose)."})
        else:
            points["indexable"] = POINTS["indexable"]
        if types:
            points["jsonld"] = POINTS["jsonld"]
        elif require_jsonld:
            errors.append({"code": "JSONLD_MISSING", "message": "require-jsonld is true but no valid application/ld+json block was found.",
                           "fix": "Server-render JSON-LD (Organization, Product, Article, FAQPage) in the initial HTML."})
        else:
            warnings.append({"code": "NO_JSONLD", "message": "No JSON-LD structured data in the raw HTML.",
                             "fix": "Optional: add schema.org JSON-LD so answer engines can read entities and offers."})
        if invalid:
            warnings.append({"code": "JSONLD_INVALID", "message": f"{invalid} application/ld+json block(s) are not valid JSON.",
                             "fix": "Validate the JSON-LD; one bad block can hide the whole entity."})
    score = sum(points.values())
    return {"url": display_url(url), "verdict": "FAIL" if errors else "PASS", "score": score, "points": points,
            "crawler_access": matrix, "blocked_search_bots": blocked_search, "blocked_training_bots": blocked_training,
            "page": page, "errors": errors, "warnings": warnings}


def parse_urls(raw: str) -> List[str]:
    urls: List[str] = []
    for token in re.split(r"[\s,]+", raw or ""):
        token = token.strip()
        if not token:
            continue
        parts = urllib.parse.urlsplit(token)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"not an http(s) URL: {token!r}")
        if token not in urls:
            urls.append(token)
    if not urls:
        raise ValueError("no URLs given: set the 'urls' input to one or more http(s) URLs")
    if len(urls) > MAX_URLS:
        raise ValueError(f"too many URLs ({len(urls)}); the limit is {MAX_URLS} per run")
    return urls


def run(urls: List[str], *, require_jsonld: bool = False, timeout: float = 15.0, fetch: Fetcher = http_fetch) -> Dict[str, Any]:
    robots_cache: Dict[str, Robots] = {}
    results = []
    for url in urls:
        origin = _origin(url)
        if origin not in robots_cache:
            robots_cache[origin] = fetch_robots(origin, fetch, timeout)
        results.append(analyze_url(url, robots_cache[origin], fetch, timeout, require_jsonld))
    score = round(sum(r["score"] for r in results) / len(results)) if results else 0
    return {"tool": "ai-search-ssr-guard", "version": VERSION, "verdict": "FAIL" if any(r["verdict"] == "FAIL" for r in results) else "PASS",
            "score": score, "require_jsonld": require_jsonld, "search_bots": list(SEARCH_BOTS), "training_bots": list(TRAINING_BOTS),
            "robots": {o: {"status": r.status, "groups": len(r.groups), "note": r.note} for o, r in robots_cache.items()},
            "results": results}


# ---------------------------------------------------------------------------------------------------- output
def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def markdown_summary(report: Dict[str, Any]) -> str:
    lines = [f"## AI Search Crawler & Non-JS SSR Guard: `{report['verdict']}` ({report['score']}/100)", "",
             "| URL | Crawler Access | Visible Non-JS Words | JSON-LD Types Found | Meta Robots | Score |",
             "|---|---|---|---|---|---|"]
    for r in report["results"]:
        page = r["page"]
        if r["blocked_search_bots"]:
            access = "BLOCKED: " + ", ".join(r["blocked_search_bots"])
        else:
            access = "search bots allowed" + (f" (training blocked: {', '.join(r['blocked_training_bots'])})"
                                              if r["blocked_training_bots"] else "")
        robots_meta = ", ".join(m for m in page["meta_robots"] if m) or "none"
        if page["x_robots_tag"]:
            robots_meta += f"; X-Robots-Tag: {page['x_robots_tag']}"
        words = page["visible_words"] if page["status"] and 200 <= page["status"] < 300 else f"HTTP {page['status'] or 'error'}"
        lines.append(f"| {_cell(r['url'])} | {_cell(access)} | {_cell(words)} | {_cell(', '.join(page['jsonld_types']) or 'none')} "
                     f"| {_cell(robots_meta)} | **{r['score']}/100** {'PASS' if r['verdict'] == 'PASS' else 'FAIL'} |")
    tips = []
    for r in report["results"]:
        for item in r["errors"] + [w for w in r["warnings"] if w["fix"]]:
            level = "Fix" if item in r["errors"] else "Tip"
            tips.append(f"- **{level}** `{item['code']}` on {r['url']}: {item['message']} {item['fix']}".rstrip())
    if tips:
        lines += ["", "### Remediation", *tips[:40]]
    notes = [f"- {o}: {info['note']}" for o, info in report["robots"].items() if info["note"]]
    if notes:
        lines += ["", "### robots.txt", *notes]
    lines += ["", "<sub>Search bots checked: " + ", ".join(SEARCH_BOTS) + ". Training bots checked: " + ", ".join(TRAINING_BOTS)
              + f". Need scheduled multi-domain monitoring plus Shopify and UCP agent checkout checks? "
              f"[AgentCartFix B2A check]({FOOTER_URL}).</sub>", ""]
    return "\n".join(lines)


def write_outputs(report: Dict[str, Any], output_path: Optional[str]) -> None:
    if not output_path:
        return
    compact = json.dumps(report, separators=(",", ":"), sort_keys=True)
    delimiter = "SSR_GUARD_EOF_" + os.urandom(8).hex()
    with open(output_path, "a", encoding="utf-8") as fh:
        fh.write(f"verdict={report['verdict']}\n")
        fh.write(f"score={report['score']}\n")
        fh.write(f"report-json<<{delimiter}\n{compact}\n{delimiter}\n")


def _bool(value: Optional[str], default: bool) -> bool:
    if value is None or str(value).strip() == "":
        return default
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"expected true or false, got {value!r}")


def main(argv: Optional[List[str]] = None, fetch: Fetcher = http_fetch) -> int:
    env = os.environ
    ap = argparse.ArgumentParser(description="AI search crawler access and non-JS SSR guard")
    ap.add_argument("--urls", default=env.get("SSR_GUARD_URLS", ""))
    ap.add_argument("--require-jsonld", default=env.get("SSR_GUARD_REQUIRE_JSONLD", "false"))
    ap.add_argument("--fail-on-regression", default=env.get("SSR_GUARD_FAIL_ON_REGRESSION", "true"))
    ap.add_argument("--timeout-seconds", default=env.get("SSR_GUARD_TIMEOUT_SECONDS", "15"))
    ap.add_argument("--report-file", default=env.get("SSR_GUARD_REPORT_FILE", ""))
    args = ap.parse_args(argv)
    try:
        urls = parse_urls(args.urls)
        require_jsonld = _bool(args.require_jsonld, False)
        fail_on_regression = _bool(args.fail_on_regression, True)
        timeout = float(args.timeout_seconds)
        if not 1 <= timeout <= 120:
            raise ValueError("timeout-seconds must be between 1 and 120")
    except ValueError as exc:
        print(f"::error::ai-search-ssr-guard: {exc}")
        return 2
    report = run(urls, require_jsonld=require_jsonld, timeout=timeout, fetch=fetch)
    for r in report["results"]:
        for e in r["errors"]:
            print(f"::error title={e['code']}::{r['url']}: {e['message']}")
        for w in r["warnings"]:
            if w["code"] != "TRAINING_OPT_OUT_OK":
                print(f"::warning title={w['code']}::{r['url']}: {w['message']}")
        print(f"{r['verdict']} {r['score']}/100 {r['url']}")
    print(f"ai-search-ssr-guard verdict={report['verdict']} score={report['score']}/100 urls={len(urls)}")
    summary = markdown_summary(report)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(summary)
    write_outputs(report, env.get("GITHUB_OUTPUT"))
    if args.report_file:
        with open(args.report_file, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
    return 1 if (report["verdict"] == "FAIL" and fail_on_regression) else 0


if __name__ == "__main__":
    sys.exit(main())
