"""Deterministic tests for ssr_guard.py: no network, every HTTP response comes from an in-memory fake web."""

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ssr_guard as g  # noqa: E402

DASHES = (chr(0x2014), chr(0x2013))
TEXT = ("This product page explains exactly what the item is, who it is for, what it costs and how it ships. "
        "It has enough server-rendered copy for an answer engine to quote and cite without running JavaScript.")
GOOD = (f'<html><head><title>Trail Runner 2</title><link rel="canonical" href="https://shop.example/p">'
        f'<script type="application/ld+json">{{"@type":"Product","name":"Trail Runner 2"}}</script></head>'
        f'<body><main><h1>Trail Runner 2</h1><p>{TEXT}</p></main></body></html>')
HTML = {"content-type": "text/html; charset=utf-8"}


class FakeWeb:
    def __init__(self, pages=None, robots="User-agent: *\nAllow: /\n", robots_status=200):
        self.pages = pages or {}
        self.robots, self.robots_status = robots, robots_status
        self.calls = []

    def __call__(self, url, ua, timeout):
        self.calls.append((url, ua))
        if url.endswith("/robots.txt"):
            if self.robots_status == 0:
                return g.Response(0, {}, b"", url, error="URLError: refused")
            return g.Response(self.robots_status, {"content-type": "text/plain"}, self.robots.encode(), url)
        status, headers, body = self.pages.get(url, (404, HTML, "<html><body>not found</body></html>"))
        return g.Response(status, headers, body.encode(), url)


def _one(url="https://shop.example/p", body=GOOD, headers=HTML, status=200, robots="User-agent: *\nAllow: /\n",
         robots_status=200, require_jsonld=False):
    web = FakeWeb({url: (status, headers, body)}, robots, robots_status)
    report = g.run([url], require_jsonld=require_jsonld, fetch=web)
    return report, report["results"][0], web


def _codes(result, kind="errors"):
    return [e["code"] for e in result[kind]]


# ---------------------------------------------------------------- robots.txt (RFC 9309)
def test_longest_match_wins_and_allow_wins_ties():
    robots = g.Robots(200, g.parse_robots("User-agent: *\nDisallow: /shop/\nAllow: /shop/public/\nDisallow: /x\nAllow: /x\n"))
    assert g.robots_allows(robots, "OAI-SearchBot", "/shop/cart")[0] is False
    assert g.robots_allows(robots, "OAI-SearchBot", "/shop/public/p1")[0] is True
    assert g.robots_allows(robots, "OAI-SearchBot", "/x")[0] is True
    assert g.robots_allows(robots, "OAI-SearchBot", "/about")[0] is True


def test_wildcards_and_end_anchor():
    robots = g.Robots(200, g.parse_robots("User-agent: *\nDisallow: /*.pdf$\nDisallow: /*?sort=\n"))
    assert g.robots_allows(robots, "PerplexityBot", "/guide.pdf")[0] is False
    assert g.robots_allows(robots, "PerplexityBot", "/guide.pdf?x=1")[0] is True
    assert g.robots_allows(robots, "PerplexityBot", "/c/shoes?sort=price")[0] is False


def test_specific_group_overrides_star_and_grouped_agents_share_rules():
    text = "User-agent: *\nDisallow: /\n\nUser-agent: OAI-SearchBot\nUser-agent: PerplexityBot\nAllow: /\n"
    robots = g.Robots(200, g.parse_robots(text))
    assert g.robots_allows(robots, "OAI-SearchBot", "/p") == (True, "OAI-SearchBot")
    assert g.robots_allows(robots, "PerplexityBot", "/p")[0] is True
    assert g.robots_allows(robots, "Claude-SearchBot", "/p") == (False, "*")


def test_robots_comments_case_and_empty_disallow():
    robots = g.Robots(200, g.parse_robots("# hi\nUSER-AGENT: gptbot  # training\nDisallow:\nSitemap: https://x/s.xml\n"))
    assert g.robots_allows(robots, "GPTBot", "/anything")[0] is True


def test_training_only_block_keeps_search_allowed():
    _, r, _ = _one(robots="User-agent: GPTBot\nDisallow: /\n\nUser-agent: CCBot\nDisallow: /\n")
    assert r["verdict"] == "PASS" and r["blocked_search_bots"] == [] and r["blocked_training_bots"] == ["GPTBot", "CCBot"]
    assert "TRAINING_OPT_OUT_OK" in _codes(r, "warnings") and r["points"]["crawler_access"] == 30


def test_accidental_citation_block_via_wildcard_is_called_out():
    _, r, _ = _one(robots="User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow: /\n")
    assert r["verdict"] == "FAIL" and "SEARCH_BOT_BLOCKED" in _codes(r)
    msg = r["errors"][0]["message"]
    assert "OAI-SearchBot" in msg and "PerplexityBot" in msg and "GPTBot" in msg and "training" in msg
    assert r["points"]["crawler_access"] == 0


def test_explicit_search_bot_block_alongside_gptbot():
    _, r, _ = _one(robots="User-agent: GPTBot\nUser-agent: OAI-SearchBot\nUser-agent: PerplexityBot\nDisallow: /\n")
    assert r["blocked_search_bots"] == ["OAI-SearchBot", "PerplexityBot"] and r["blocked_training_bots"] == ["GPTBot"]
    assert r["points"]["crawler_access"] == 18 and r["verdict"] == "FAIL"


def test_robots_404_allows_everything_and_5xx_or_network_means_disallow():
    _, ok, _ = _one(robots_status=404)
    assert ok["verdict"] == "PASS" and ok["blocked_search_bots"] == []
    report, bad, _ = _one(robots_status=503)
    assert bad["verdict"] == "FAIL" and len(bad["blocked_search_bots"]) == len(g.SEARCH_BOTS)
    assert "assume full disallow" in report["robots"]["https://shop.example"]["note"]
    _, down, _ = _one(robots_status=0)
    assert down["blocked_search_bots"] and "assume full disallow" in down["errors"][0]["message"]


def test_robots_fetched_once_per_origin():
    web = FakeWeb({u: (200, HTML, GOOD) for u in ("https://a.example/1", "https://a.example/2", "https://b.example/")})
    g.run(["https://a.example/1", "https://a.example/2", "https://b.example/"], fetch=web)
    assert [u for u, _ in web.calls if u.endswith("robots.txt")] == ["https://a.example/robots.txt", "https://b.example/robots.txt"]
    assert all("OAI-SearchBot" in ua for _, ua in web.calls)


# ---------------------------------------------------------------- non-JS HTML
def test_good_ssr_page_scores_100():
    report, r, _ = _one()
    assert report["verdict"] == "PASS" and r["score"] == 100 and report["score"] == 100
    assert r["page"]["title"] == "Trail Runner 2" and r["page"]["jsonld_types"] == ["Product"] and r["page"]["visible_words"] > 30


def test_empty_next_shell_fails():
    shell = ('<html><head><title>Shop</title><link rel="canonical" href="/"></head><body><div id="__next"></div>'
             '<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{}}}</script>'
             '<script src="/_next/static/chunks/main.js"></script></body></html>')
    _, r, _ = _one(body=shell)
    assert r["verdict"] == "FAIL" and "CSR_SHELL" in _codes(r) and "#__next" in r["errors"][0]["message"]
    assert r["points"]["visible_content"] == 0 and r["page"]["shell_root_ids"] == ["__next"]


def test_cra_root_shell_with_noscript_fallback_fails():
    shell = ('<html><head></head><body><noscript>You need to enable JavaScript to run this app.</noscript>'
             '<div id="root"></div><script src="/static/js/main.js"></script></body></html>')
    _, r, _ = _one(body=shell)
    assert "CSR_SHELL" in _codes(r) and r["page"]["visible_chars"] == 0
    assert {"MISSING_TITLE", "MISSING_CANONICAL"} <= set(_codes(r, "warnings"))
    assert r["score"] == 30 + 15  # crawler access + indexable only


def test_visible_text_ignores_scripts_styles_and_templates():
    body = (f"<html><head><title>T</title><style>{'p{color:red}' * 50}</style></head><body>"
            f"<script>var x = '{'a' * 500}';</script><template>{'hidden ' * 60}</template><p>Hello there</p></body></html>")
    _, r, _ = _one(body=body)
    assert r["page"]["visible_chars"] == len("Hello there") and "CSR_SHELL" in _codes(r)


def test_short_static_page_is_thin_warning_not_shell():
    _, r, _ = _one(body='<html><head><title>Hi</title><link rel="canonical" href="/"></head><body><p>Short page.</p></body></html>')
    assert "THIN_CONTENT" in _codes(r, "warnings") and "CSR_SHELL" not in _codes(r)
    assert 0 < r["points"]["visible_content"] < 25


def test_meta_robots_noindex_fails():
    _, r, _ = _one(body=GOOD.replace("<head>", '<head><meta name="robots" content="noindex, nofollow">'))
    assert r["verdict"] == "FAIL" and "NOINDEX" in _codes(r) and r["page"]["meta_robots"] == ["noindex, nofollow"]


def test_x_robots_tag_header_and_bot_scoping():
    _, r, _ = _one(headers={**HTML, "x-robots-tag": "noindex"})
    assert "NOINDEX" in _codes(r) and "X-Robots-Tag" in r["errors"][0]["message"]
    assert g.x_robots_noindex("googlebot: noindex, nofollow") is False
    assert g.x_robots_noindex("otherbot: noindex, oai-searchbot: noindex") is True
    assert g.x_robots_noindex("unavailable_after: 25 Jun 2030 15:00:00 PST") is False
    assert g.x_robots_noindex("none") is True and g.x_robots_noindex("") is False


def test_preview_platform_noindex_header_is_a_warning_but_meta_noindex_still_fails():
    url = "https://shop-git-feature-x-acme.vercel.app/p"
    _, r, _ = _one(url=url, headers={**HTML, "x-robots-tag": "noindex"})
    assert r["verdict"] == "PASS" and "PREVIEW_NOINDEX" in _codes(r, "warnings") and r["score"] == 100
    _, meta, _ = _one(url="https://abc123.shop.pages.dev/p", body=GOOD.replace("<head>", '<head><meta name="robots" content="noindex">'),
                      headers={**HTML, "x-robots-tag": "noindex"})
    assert meta["verdict"] == "FAIL" and "NOINDEX" in _codes(meta)
    _, prod, _ = _one(url="https://shop.example/p", headers={**HTML, "x-robots-tag": "noindex"})
    assert "NOINDEX" in _codes(prod)


def test_protected_preview_401_hint_and_secret_redaction():
    url = "https://shop-git-pr-7-acme.vercel.app/p?x-vercel-protection-bypass=s3cr3tvalue&ref=pr"
    report, r, _ = _one(url=url, status=401)
    assert "deployment protection" in r["errors"][0]["message"]
    dumped = json.dumps(report) + g.markdown_summary(report)
    assert "s3cr3tvalue" not in dumped and "x-vercel-protection-bypass=REDACTED&ref=pr" in r["url"]
    assert g.display_url("https://a.example/p") == "https://a.example/p"


def test_repeated_x_robots_tag_headers_are_merged():
    merged = g.merge_headers([("X-Robots-Tag", "googlebot: nofollow"), ("X-Robots-Tag", "OAI-SearchBot: noindex")])
    assert merged["x-robots-tag"] == "googlebot: nofollow, OAI-SearchBot: noindex" and g.x_robots_noindex(merged["x-robots-tag"])


def test_require_jsonld_fails_only_when_enabled():
    no_ld = re.sub(r'<script type="application/ld\+json">.*?</script>', "", GOOD)
    _, soft, _ = _one(body=no_ld)
    assert soft["verdict"] == "PASS" and "NO_JSONLD" in _codes(soft, "warnings") and soft["score"] == 90
    _, hard, _ = _one(body=no_ld, require_jsonld=True)
    assert hard["verdict"] == "FAIL" and "JSONLD_MISSING" in _codes(hard)


def test_jsonld_types_from_graph_arrays_and_invalid_blocks():
    types, invalid = g.jsonld_types(['{"@graph":[{"@type":"Organization"},{"@type":["Product","Thing"]}]}',
                                     '[{"@type":"FAQPage"}]', '{"@type": "Product",}'])
    assert types == ["Organization", "Product", "Thing", "FAQPage"] and invalid == 1


@pytest.mark.parametrize("status,waf_hint", [(403, True), (429, True), (500, False)])
def test_http_errors_fail_and_flag_waf_blocks(status, waf_hint):
    _, r, _ = _one(status=status)
    assert r["verdict"] == "FAIL" and "HTTP_ERROR" in _codes(r) and r["score"] == 30
    assert ("WAF" in r["errors"][0]["message"]) is waf_hint


def test_network_error_fails():
    web = FakeWeb()

    def down(url, ua, timeout):
        return web(url, ua, timeout) if url.endswith("robots.txt") else g.Response(0, {}, b"", url, error="TimeoutError")
    r = g.run(["https://shop.example/p"], fetch=down)["results"][0]
    assert r["verdict"] == "FAIL" and "TimeoutError" in r["errors"][0]["message"]


def test_non_html_content_type_fails():
    _, r, _ = _one(headers={"content-type": "application/json"}, body='{"ok":true}')
    assert "NOT_HTML" in _codes(r)


# ---------------------------------------------------------------- inputs, outputs, summary
def test_parse_urls_splits_dedupes_and_validates():
    assert g.parse_urls("https://a.example/\nhttps://b.example/x  https://a.example/") == ["https://a.example/", "https://b.example/x"]
    for bad in ("", "ftp://a.example/", "a.example", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            g.parse_urls(bad)
    with pytest.raises(ValueError):
        g.parse_urls(" ".join(f"https://a.example/{i}" for i in range(g.MAX_URLS + 1)))


def test_markdown_summary_table_footer_and_no_dashes():
    web = FakeWeb({"https://shop.example/p": (200, HTML, GOOD),
                   "https://shop.example/app": (200, HTML, '<html><body><div id="root"></div><script src="/a.js"></script></body></html>')},
                  robots="User-agent: GPTBot\nDisallow: /\n")
    md = g.markdown_summary(g.run(["https://shop.example/p", "https://shop.example/app"], fetch=web))
    assert "| URL | Crawler Access | Visible Non-JS Words | JSON-LD Types Found | Meta Robots | Score |" in md
    assert "**100/100** PASS" in md and "FAIL" in md and "CSR_SHELL" in md and "training blocked: GPTBot" in md
    assert md.count(g.FOOTER_URL) == 1 and "### Remediation" in md
    assert not any(d in md for d in DASHES)


def test_main_writes_outputs_summary_and_exit_codes(tmp_path, monkeypatch):
    out, summary, report_file = tmp_path / "out", tmp_path / "summary.md", tmp_path / "report.json"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    shell = '<html><body><div id="root"></div><script src="/a.js"></script></body></html>'
    web = FakeWeb({"https://shop.example/p": (200, HTML, GOOD), "https://shop.example/app": (200, HTML, shell)})
    args = ["--urls", "https://shop.example/p https://shop.example/app", "--report-file", str(report_file)]
    assert g.main(args, fetch=web) == 1
    assert g.main(args + ["--fail-on-regression", "false"], fetch=web) == 0
    assert g.main(["--urls", "https://shop.example/p"], fetch=web) == 0
    text = out.read_text()
    assert "verdict=FAIL" in text and "verdict=PASS" in text and "score=" in text
    m = re.search(r"report-json<<(SSR_GUARD_EOF_[0-9a-f]+)\n(.*?)\n\1\n", text, re.S)
    assert m and json.loads(m.group(2))["tool"] == "ai-search-ssr-guard"
    assert json.loads(report_file.read_text())["verdict"] == "FAIL"
    assert summary.read_text().count("## AI Search Crawler & Non-JS SSR Guard") == 3


def test_main_rejects_bad_inputs(capsys):
    assert g.main(["--urls", "not-a-url"], fetch=FakeWeb()) == 2
    assert g.main(["--urls", "https://a.example/", "--require-jsonld", "maybe"], fetch=FakeWeb()) == 2
    assert g.main(["--urls", "https://a.example/", "--timeout-seconds", "0"], fetch=FakeWeb()) == 2
    assert "::error::" in capsys.readouterr().out


# ---------------------------------------------------------------- packaging
def test_action_metadata_is_marketplace_ready():
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    meta = dict(re.findall(r"^(name|description|author): (.+)$", text, re.M))
    assert meta["name"] == "AI Search Crawler & Non-JS SSR Guard" and meta["author"] == "Play Rockets LLC"
    assert len(meta["description"]) < 120 and "OAI-SearchBot" in meta["description"]
    assert re.search(r"branding:\n  icon: search\n  color: blue", text)
    for key in ("urls:", "require-jsonld:", "fail-on-regression:", "timeout-seconds:", "verdict:", "score:", "report-json:"):
        assert f"\n  {key}" in text, key
    assert "using: composite" in text and "${{ inputs.urls }}" not in text.split("run: |", 1)[1]


def test_repository_has_no_em_or_en_dashes():
    for path in ROOT.rglob("*"):
        if path.is_file() and ".git" not in path.parts and "__pycache__" not in path.parts and path.suffix != ".pyc":
            text = path.read_text(encoding="utf-8", errors="replace")
            assert not any(d in text for d in DASHES), path
