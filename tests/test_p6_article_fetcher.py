# -*- coding: utf-8 -*-
"""P6 tests — article fetcher (Parts 2–6), cache (Part 5), language strike (Part 8),
stage 10b integration (Part 6) and edition-report observability (Part 9).

All HTTP is mocked locally (monkeypatched requests.get + injectable DNS
resolver); no test touches the network.  Existing assertions elsewhere are
never modified by this file.
"""
from __future__ import annotations

import hashlib
import json
import socket
import time
from pathlib import Path

import pytest
import requests

from pipeline import article_fetcher as af


# --------------------------------------------------------------------------- #
# Mock infrastructure
# --------------------------------------------------------------------------- #

PUBLIC_RESOLVER = lambda *a, **k: [  # noqa: E731
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
PRIVATE_RESOLVER = lambda *a, **k: [  # noqa: E731
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 443))]


class FakeResp:
    def __init__(self, status=200, ctype="text/html; charset=utf-8", body=b"",
                 headers=None, url=""):
        self.status_code = status
        h = {}
        if ctype:
            h["Content-Type"] = ctype
        h.update(headers or {})
        self.headers = h
        self._body = body
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, n=8192):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    @property
    def content(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def close(self):
        pass


class FakeHttp:
    """URL-routed requests.get mock with call counting."""

    def __init__(self, routes=None, default=None, robots_body=None, robots_status=404):
        self.routes = routes or {}
        self.default = default or FakeResp(404, body=b"")
        self.robots_body = robots_body
        self.robots_status = robots_status
        self.calls = []

    def __call__(self, url, *a, **k):
        self.calls.append(url)
        if url.rstrip("/").endswith("robots.txt"):
            if self.robots_body is None:
                return FakeResp(self.robots_status, ctype="text/plain", body=b"", url=url)
            return FakeResp(200, ctype="text/plain",
                            body=self.robots_body.encode("utf-8"), url=url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                if isinstance(resp, Exception):
                    raise resp
                if callable(resp):
                    return resp(url)
                return resp
        return self.default

    @property
    def article_calls(self):
        return [u for u in self.calls if not u.rstrip("/").endswith("robots.txt")]


def _para(seed: str, n: int = 8) -> str:
    return " ".join(
        f"Paragraph {i} about {seed}: the ministry confirmed allocation of Rs {1000 + i} "
        f"crore for {seed} programmes across {i + 3} states with effect from next quarter."
        for i in range(n))


def _article_html(seed: str = "wheat procurement", paragraphs: int = 10) -> bytes:
    body = "".join(
        f"<p>Paragraph {i} about {seed}: the ministry confirmed allocation of Rs {1000 + i} "
        f"crore for {seed} programmes across {i + 3} states with effect from next quarter.</p>"
        for i in range(paragraphs))
    return ("""<html><head><title>T</title>
<link rel="canonical" href="https://example.com/canon">
<meta property="article:published_time" content="2026-11-30T06:00:00Z">
<script type="application/ld+json">{"@type":"NewsArticle","headline":"LD Headline",
 "datePublished":"2026-11-30T06:00:00+00:00","author":{"name":"Jane Doe"},
 "publisher":{"name":"Example News"}}</script>
</head><body>
<nav><p>Navigation links that must never leak into the extracted article body text.</p></nav>
<div class="related-articles"><p>Related stories block which must be stripped out fully.</p></div>
<article><h1>Real Headline</h1>""" + body + """</article>
<footer><p>Footer boilerplate which must never appear in the extracted article text.</p></footer>
</body></html>""").encode("utf-8")


def _cfg(**over):
    cfg = af.default_config()
    cfg.update({
        "retries": 0, "domain_interval": 0.0, "concurrency": 2, "timeout": 1.0,
        "story_deadline": 10.0, "global_deadline": 60.0, "network_disabled": False,
        "use_jina": False, "robots_enabled": True, "max_bytes": 200_000,
        "max_stories": 48, "max_per_domain": 8, "reserve_depth": -1,
        "skip_evidence_chars": 1200, "min_evidence": 260,
    })
    cfg.update(over)
    return cfg


def _story(title="Cabinet approves new wheat MSP worth Rs 2400 per quintal",
           url="https://example.com/a1", tier="1", official=True,
           summary="Short RSS stub.", n=1):
    if n > 1 and url == "https://example.com/a1":
        url = f"https://example.com/a{n}"
    return {
        "title": f"{title}" if n == 1 else f"{title} #{n}",
        "link": url,
        "summary": summary,
        "content_hash": hashlib.sha1((f"{title}{n}|{url}").encode()).hexdigest()[:16],
        "source_tier": tier,
        "official": official,
        "source_name": "Example",
    }


@pytest.fixture()
def no_sleep(monkeypatch):
    monkeypatch.setattr(af.time, "sleep", lambda s: None)


@pytest.fixture()
def clean_env(monkeypatch):
    for var in ("ALP_DISABLE_NETWORK", "DRY_RUN", "ALP_FETCH_IN_DRY_RUN",
                "ALP_FETCH_TIERS", "ALP_FETCH_JINA", "ALP_FETCH_ROBOTS",
                "ALP_LANG_STRIKE_THRESHOLD", "ALP_LANG_STRIKE_PARK_SECONDS"):
        monkeypatch.delenv(var, raising=False)


def _acquire(tmp_path, story, http, cfg=None, resolver=None, **kw):
    cfg = cfg or _cfg()
    return af.acquire_story_evidence(
        story, root=tmp_path, cfg=cfg, policy=af.DEFAULT_DOMAIN_POLICY,
        cache=af.ArticleCache(tmp_path, cfg),
        robots=af.RobotsChecker(cfg, af.ArticleCache(tmp_path, cfg), resolver=resolver or PUBLIC_RESOLVER),
        resolver=resolver or PUBLIC_RESOLVER, **kw)


# --------------------------------------------------------------------------- #
# A. Fetching
# --------------------------------------------------------------------------- #

def test_fetch_success_full_article(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html("wheat"),
                                                               url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "FULL_ARTICLE"
    assert rec["evidence_chars"] >= 1200
    assert rec["method"] == "direct"
    assert rec["title"] == "Real Headline"
    assert rec["published"].startswith("2026-11-30")
    assert rec["author"] == "Jane Doe"
    assert rec["publisher"] == "Example News"
    assert rec["canonical_url"] == "https://example.com/canon"
    assert "footer" not in rec["text"].lower() and "related stories" not in rec["text"].lower()


def test_fetch_timeout(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": requests.Timeout("slow")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == "timeout"


def test_fetch_connection_error(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": requests.ConnectionError("refused")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == "connection_error"


@pytest.mark.parametrize("status,reason", [(403, "http_403"), (404, "http_404"),
                                           (429, "http_429"), (500, "http_5xx")])
def test_fetch_http_errors(tmp_path, monkeypatch, clean_env, status, reason):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(status, body=b"nope")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == reason
    assert rec["http_status"] == status


def test_fetch_429_retries_then_fails(tmp_path, monkeypatch, clean_env, no_sleep):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(429, body=b"",
                                                               headers={"Retry-After": "1"})})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http, cfg=_cfg(retries=1))
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == "http_429"
    assert len(http.article_calls) == 2  # bounded: 1 attempt + 1 retry


def test_fetch_oversize(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=b"x" * 500_000)})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http, cfg=_cfg(max_bytes=10_000))
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == "oversize"


def test_fetch_wrong_content_type(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(
        200, ctype="application/octet-stream", body=b"\x00\x01binary")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == "wrong_content_type"


def test_fetch_pdf_is_official_document(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(
        200, ctype="application/pdf", body=b"%PDF-1.4 fake")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "OFFICIAL_DOCUMENT"
    assert rec["text"] == ""  # never parsed/invented


def test_fetch_invalid_url_scheme(tmp_path, monkeypatch, clean_env):
    http = FakeHttp()
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(url="ftp://example.com/a1"), http)
    assert rec["status"] == "FETCH_FAILED" and rec["failure_reason"] == "invalid_url"
    assert http.calls == []  # no request ever made


def test_fetch_redirect_followed(tmp_path, monkeypatch, clean_env):
    def route(url):
        if url.rstrip("/").endswith("/a1"):
            return FakeResp(302, ctype="", body=b"",
                            headers={"Location": "https://example.com/final"},
                            url=url)
        return FakeResp(200, body=_article_html("redirected"), url=url)
    http = FakeHttp(routes={"https://example.com/": route})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "FULL_ARTICLE"
    assert rec["redirects"] == 1
    assert rec["final_url"] == "https://example.com/final"


def test_fetch_redirect_to_private_ip_blocked(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(
        302, ctype="", body=b"", headers={"Location": "http://127.0.0.1/steal"},
        url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "BLOCKED_UNSAFE"
    assert rec["failure_reason"] == "redirect_to_private"


def test_fetch_redirect_to_private_dns_blocked(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(
        302, ctype="", body=b"", headers={"Location": "https://internal.example/secret"},
        url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)

    def resolver(host, *a, **k):
        ip = "10.0.0.9" if "internal" in str(host) else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

    rec = _acquire(tmp_path, _story(), http, resolver=resolver)
    assert rec["status"] == "BLOCKED_UNSAFE"
    assert rec["failure_reason"] == "redirect_to_private"


def test_fetch_ssrf_private_dns_never_requests(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html())})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http, resolver=PRIVATE_RESOLVER)
    assert rec["status"] == "BLOCKED_UNSAFE" and rec["failure_reason"] == "ssrf_blocked"
    assert http.calls == []


@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "http://169.254.169.254/latest/meta-data/",
                                 "http://localhost/x", "https://[::1]/x", "http://0.0.0.0/x",
                                 "http://192.168.1.1/router"])
def test_ssrf_literals_blocked(tmp_path, monkeypatch, clean_env, url):
    http = FakeHttp()
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(url=url), http)
    assert rec["status"] == "BLOCKED_UNSAFE" and rec["failure_reason"] == "ssrf_blocked"
    assert http.calls == []


def test_fetch_malformed_html_extraction_failed(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(
        200, body=b"<html><body><div><span>\x00\xff\xfe not even html")})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "EXTRACTION_FAILED"
    assert rec["failure_reason"] == "extraction_empty"
    assert rec["text"] == ""


def test_fetch_jina_fallback_after_extraction_empty(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=b"<html><body></body></html>")})
    monkeypatch.setattr(af.requests, "get", http)
    from pipeline import discovery_api
    monkeypatch.setattr(discovery_api, "jina_read",
                        lambda url, timeout=30: ("Title: t\nMarkdown Content:\n" + _para("jina body", 6), ""))
    rec = _acquire(tmp_path, _story(tier="2", official=False), http, cfg=_cfg(use_jina=True))
    assert rec["method"] == "jina"
    assert rec["status"] in ("FULL_ARTICLE", "PARTIAL_ARTICLE")
    assert rec["evidence_chars"] >= 400


def test_tier3_denied_without_justification(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://t3.example.com/a": FakeResp(200, body=_article_html())})
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(url="https://t3.example.com/a", tier="3", official=False), http)
    assert rec["status"] == "NOT_ATTEMPTED" and rec["failure_reason"] == "tier_denied"
    assert http.calls == []


def test_tier3_allowed_with_justification(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://t3.example.com/a": FakeResp(200, body=_article_html())})
    monkeypatch.setattr(af.requests, "get", http)
    policy = {"deny": [], "t3_allow": {"t3.example.com": {"reason": "state agri dept bulletins"}},
              "per_domain_max": {}}
    cfg = _cfg()
    rec = af.acquire_story_evidence(
        _story(url="https://t3.example.com/a", tier="3", official=False),
        root=tmp_path, cfg=cfg, policy=policy, resolver=PUBLIC_RESOLVER,
        cache=af.ArticleCache(tmp_path, cfg),
        robots=af.RobotsChecker(cfg, None, resolver=PUBLIC_RESOLVER))
    assert rec["status"] == "FULL_ARTICLE"
    assert rec["tier_justification"] == "state agri dept bulletins"


def test_robots_denied_keeps_rss_evidence(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(robots_body="User-agent: *\nDisallow: /")
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http)
    assert rec["status"] == "ROBOTS_DENIED" and rec["failure_reason"] == "robots_denied"
    assert rec["text"] == ""
    assert http.article_calls == []  # article itself never requested


def test_robots_crawl_delay_capped(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(robots_body="User-agent: *\nCrawl-delay: 999")
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg()
    checker = af.RobotsChecker(cfg, None, resolver=PUBLIC_RESOLVER)
    allowed, reason, delay = checker.allowed("https://example.com/x")
    assert allowed and reason == ""
    assert 0 < delay <= 5.0  # crawl delay honored but capped


def test_network_disabled_records_not_attempted(tmp_path, monkeypatch, clean_env):
    http = FakeHttp()
    monkeypatch.setattr(af.requests, "get", http)
    rec = _acquire(tmp_path, _story(), http, cfg=_cfg(network_disabled=True))
    assert rec["status"] == "NOT_ATTEMPTED" and rec["failure_reason"] == "network_disabled"
    assert http.calls == []


def test_domain_deny_policy(tmp_path, monkeypatch, clean_env):
    http = FakeHttp()
    monkeypatch.setattr(af.requests, "get", http)
    policy = {"deny": ["blocked.example.com"], "t3_allow": {}, "per_domain_max": {}}
    rec = af.acquire_story_evidence(
        _story(url="https://blocked.example.com/a"), root=tmp_path, cfg=_cfg(),
        policy=policy, resolver=PUBLIC_RESOLVER, cache=af.ArticleCache(tmp_path, _cfg()),
        robots=af.RobotsChecker(_cfg(), None, resolver=PUBLIC_RESOLVER))
    assert rec["status"] == "NOT_ATTEMPTED" and rec["failure_reason"] == "domain_denied"


# --------------------------------------------------------------------------- #
# B. Extraction
# --------------------------------------------------------------------------- #

def test_extract_body_and_metadata():
    ex = af.extract_article(_article_html("msp").decode(), "https://example.com/a1")
    assert ex["factual_paragraphs"] == 10
    assert ex["title"] == "Real Headline"
    assert ex["published"].startswith("2026-11-30")
    assert ex["author"] == "Jane Doe" and ex["publisher"] == "Example News"
    assert ex["canonical_url"] == "https://example.com/canon"
    assert ex["quality"] >= 0.35 and len(ex["text"]) >= 1200


def test_extract_og_metadata_supplementary():
    html = """<html><head><meta property="og:title" content="OG Only Title">
    <meta property="og:site_name" content="OG Publisher"></head>
    <body><article><p>%s</p></article></body></html>""" % _para("og", 1)
    ex = af.extract_article(html, "https://example.com/a")
    assert ex["title"] == "OG Only Title"
    assert ex["publisher"] == "OG Publisher"


def test_extract_missing_body_is_empty():
    ex = af.extract_article("<html><head><title>x</title></head><body><div></div></body></html>",
                            "https://example.com/a")
    assert ex["text"] == "" and ex["quality"] == 0.0


def test_extract_nav_heavy_strips_boilerplate():
    html = """<html><body>
    <div class="cookie-banner"><p>We use cookies to ensure you get the best experience on our website today.</p></div>
    <div id="newsletter-subscribe"><p>Subscribe to our newsletter for daily updates delivered to inbox.</p></div>
    <nav><p>Home News Sports Business Opinion nav items that are longer than thirty chars.</p></nav>
    <article><p>%s</p></article>
    <div class="social-share"><p>Share this article on WhatsApp Telegram Facebook Twitter LinkedIn now.</p></div>
    </body></html>""" % _para("clean", 1)
    ex = af.extract_article(html, "https://example.com/a")
    assert "cookie" not in ex["text"].lower()
    assert "subscribe" not in ex["text"].lower()
    assert "whatsapp" not in ex["text"].lower()
    assert "clean" in ex["text"]


def test_extract_dedupes_paragraphs():
    p = _para("dup", 1)
    html = f"<html><body><article><p>{p}</p><p>{p}</p><p>{p}</p></article></body></html>"
    ex = af.extract_article(html, "https://example.com/a")
    assert ex["factual_paragraphs"] == 1
    assert ex["dup_ratio"] > 0.5


def test_extract_empty_input():
    assert af.extract_article("", "https://x")["text"] == ""
    assert af.extract_article("   ", "https://x")["quality"] == 0.0


def test_extract_non_english_devanagari():
    para = ("केंद्र सरकार ने गेहूं के न्यूनतम समर्थन मूल्य में प्रति क्विंटल दो सौ रुपये की वृद्धि "
            "को मंजूरी दे दी है जो अगले खरीद मौसम से लागू होगी।")
    html = f"<html><body><article><p>{para}</p><p>{para.replace('गेहूं', 'धान')}</p></body></html>"
    ex = af.extract_article(html, "https://example.com/hi")
    assert ex["factual_paragraphs"] == 2
    assert "न्यूनतम समर्थन मूल्य" in ex["text"]


def test_extract_bad_date_not_guessed():
    html = ('<html><head><meta property="article:published_time" content="not-a-date"></head>'
            f"<body><article><p>{_para('d', 1)}</p></article></body></html>")
    ex = af.extract_article(html, "https://example.com/a")
    assert ex["published"] == ""


def test_extract_caps_text():
    ex = af.extract_article(_article_html("cap", 30).decode(), "https://example.com/a",
                            text_cap=500)
    assert len(ex["text"]) <= 500


def test_quality_not_char_count_alone():
    long_junk = {"factual_paragraphs": 1, "text": "x " * 2000, "dup_ratio": 0.9,
                 "published": "", "author": ""}
    rich = {"factual_paragraphs": 6, "text": "y " * 600, "dup_ratio": 0.0,
            "published": "2026-01-01", "author": "A"}
    assert af.score_quality(rich) > af.score_quality(long_junk)


# --------------------------------------------------------------------------- #
# C. Caching
# --------------------------------------------------------------------------- #

def test_cache_hit_miss_and_single_fetch_for_dup_urls(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html("cache"),
                                                               url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg(domain_interval=0.0)
    s1 = _story(title="First headline for the same article URL")
    s2 = _story(title="Second different headline, same article URL")
    assert s1["link"] == s2["link"] and s1["content_hash"] != s2["content_hash"]
    out = af.fetch_selected_evidence([s1, s2], [], tmp_path, cfg=cfg,
                                     resolver=PUBLIC_RESOLVER)
    # two stories sharing one URL: the second is served from the cache
    assert len(http.article_calls) == 1
    assert out["metrics"]["cache_hits"] >= 1
    assert set(out["patches"]) == {s1["content_hash"], s2["content_hash"]}


def test_cache_expiry_refetches(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html("e1"),
                                                               url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg(cache_ttl_h=0.0001)  # ~0.36s
    _acquire(tmp_path, _story(), http, cfg=cfg)
    assert len(http.article_calls) == 1
    time.sleep(0.6)
    _acquire(tmp_path, _story(), http, cfg=cfg)
    assert len(http.article_calls) == 2  # expired → refetched


def test_cache_transient_errors_not_cached(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": requests.Timeout("slow")})
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg()
    cache = af.ArticleCache(tmp_path, cfg)
    rec = af.acquire_story_evidence(_story(), root=tmp_path, cfg=cfg,
                                    policy=af.DEFAULT_DOMAIN_POLICY, cache=cache,
                                    robots=af.RobotsChecker(cfg, cache, resolver=PUBLIC_RESOLVER),
                                    resolver=PUBLIC_RESOLVER)
    assert rec["failure_reason"] == "timeout"
    assert cache.get("https://example.com/a1") is None


def test_cache_success_roundtrip_and_repair_cycle_reuse(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html("reuse"),
                                                               url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg()
    out1 = af.fetch_selected_evidence([_story()], [], tmp_path, cfg=cfg, resolver=PUBLIC_RESOLVER)
    assert out1["metrics"]["cache_saves"] >= 1
    # repair cycle re-run: same root, same URL → cache hit, zero new article fetches
    out2 = af.fetch_selected_evidence([_story()], [], tmp_path, cfg=cfg, resolver=PUBLIC_RESOLVER)
    assert len(http.article_calls) == 1
    assert out2["metrics"]["cache_hits"] >= 1
    assert out2["patches"] and out1["patches"]
    p1 = next(iter(out1["patches"].values()))
    p2 = next(iter(out2["patches"].values()))
    assert p1["raw_facts"] == p2["raw_facts"]  # identical evidence across cycles


def test_cache_eviction_bounded(tmp_path, clean_env):
    cfg = _cfg(cache_max_entries=3)
    cache = af.ArticleCache(tmp_path, cfg)
    for i in range(6):
        cache.put(f"https://example.com/{i}",
                  {"status": "FULL_ARTICLE", "failure_reason": "", "text": f"body {i}",
                   "fetched_at": f"2026-12-01T00:00:0{i}+00:00"})
    removed = cache.evict_if_needed()
    assert removed == 3
    assert len(list((tmp_path / "data" / "article_cache").glob("*__v1.json"))) == 3


def test_cache_key_versioned_by_url():
    k1 = af.ArticleCache.key_for("https://example.com/a")
    k2 = af.ArticleCache.key_for("https://example.com/b")
    assert k1 != k2 and k1.endswith(f"__v{af.SCHEMA_VERSION}")
    assert af.ArticleCache.key_for("https://example.com/a") == k1  # deterministic


# --------------------------------------------------------------------------- #
# D. Integration (stage-level flow)
# --------------------------------------------------------------------------- #

def test_full_article_patch_feeds_grounding_chain(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html("ground"),
                                                               url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(summary="Thin stub.")
    out = af.fetch_selected_evidence([story], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    sid = af._story_id(story)
    patch = out["patches"][sid]
    assert len(patch["raw_facts"]) >= 1200
    assert patch["article_evidence"]["status"] == "FULL_ARTICLE"
    # the patched story flows through normalize_item: raw_facts wins over summary
    from pipeline.artifacts import normalize_item
    norm = normalize_item({**story, **patch})
    assert norm["raw_facts"] == patch["raw_facts"]
    # and it is far above every thin-evidence threshold used downstream
    assert len(norm["raw_facts"]) > 260   # stage-12 thin blacklist
    assert len(norm["raw_facts"]) > 450   # stage-16 evidence gate for rich formats


def test_rss_only_stays_thin_and_failed_fetch_invents_nothing(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": requests.ConnectionError("down")})
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(summary="Thin stub.")
    out = af.fetch_selected_evidence([story], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    assert out["patches"] == {}  # nothing fabricated
    rec = out["records"][0]
    assert rec["status"] == "FETCH_FAILED" and rec["text"] == ""
    assert af.current_evidence_chars(story) == len("Thin stub.")  # story untouched


def test_reserve_recovery(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={
        "https://example.com/a1": FakeResp(200, body=_article_html("sel"), url="https://example.com/a1"),
        "https://example.com/r1": FakeResp(200, body=_article_html("res"), url="https://example.com/r1"),
    })
    monkeypatch.setattr(af.requests, "get", http)
    reserve = _story(title="Reserve story about dairy cooperative funding", url="https://example.com/r1",
                     summary="Reserve stub.")
    out = af.fetch_selected_evidence([_story()], [reserve], tmp_path, cfg=_cfg(),
                                     resolver=PUBLIC_RESOLVER)
    assert out["metrics"]["recovered_reserves"] == 1
    assert af._story_id(reserve) in out["patches"]
    roles = {r["story_id"]: r.get("role") for r in out["records"]}
    assert roles[af._story_id(reserve)] == "reserve"


def test_no_duplicate_stories_same_url_single_fetch(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html("dup"),
                                                               url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    s1 = _story(title="Story one about the same event", url="https://example.com/a1")
    s2 = _story(title="Story two about the same event", url="https://example.com/a1")
    assert s1["content_hash"] != s2["content_hash"]
    out = af.fetch_selected_evidence([s1, s2], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    assert len(http.article_calls) == 1
    assert len(out["records"]) == 2
    assert set(out["patches"]) == {s1["content_hash"], s2["content_hash"]}


def test_evidence_sufficient_stories_not_fetched(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html())})
    monkeypatch.setattr(af.requests, "get", http)
    rich = _story(summary="x" * 1300)
    out = af.fetch_selected_evidence([rich], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    assert http.article_calls == []
    assert out["records"][0]["failure_reason"] == "evidence_sufficient"
    assert out["patches"] == {}


def test_per_domain_cap_and_budget(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(default=FakeResp(200, body=_article_html("cap")))
    monkeypatch.setattr(af.requests, "get", http)
    stories = [_story(title=f"Story {i} about domain caps", url=f"https://same.example/s{i}", n=1)
               for i in range(5)]
    for s in stories:  # force identical domain, unique urls
        s["content_hash"] = hashlib.sha1(s["link"].encode()).hexdigest()[:16]
    out = af.fetch_selected_evidence(stories, [], tmp_path,
                                     cfg=_cfg(max_per_domain=2), resolver=PUBLIC_RESOLVER)
    assert len(http.article_calls) == 2
    reasons = [r["failure_reason"] for r in out["records"] if r["status"] == "NOT_ATTEMPTED"]
    assert reasons.count("domain_cap") == 3


def test_dry_run_gate_blocks_fetching(tmp_path, monkeypatch, clean_env):
    """RC1 honesty: under DRY_RUN without opt-in nothing is fetched — but it is
    recorded, not silently pretended."""
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.delenv("ALP_FETCH_IN_DRY_RUN", raising=False)
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(200, body=_article_html())})
    monkeypatch.setattr(af.requests, "get", http)
    cfg = af.default_config()
    cfg["network_disabled"] = True  # stage sets this under the dry-run gate
    out = af.fetch_selected_evidence([_story()], [], tmp_path, cfg=cfg, resolver=PUBLIC_RESOLVER)
    assert http.calls == []
    assert out["records"][0]["status"] == "NOT_ATTEMPTED"
    assert out["records"][0]["failure_reason"] == "network_disabled"


def test_metrics_shape(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={
        "https://example.com/a1": FakeResp(200, body=_article_html("m1"), url="https://example.com/a1"),
        "https://bad.example/a2": requests.Timeout("slow"),
    })
    monkeypatch.setattr(af.requests, "get", http)
    items = [_story(), _story(title="Bad story times out always", url="https://bad.example/a2")]
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    m = out["metrics"]
    for key in ("discovered", "selected_for_fetch", "attempted", "success", "full_article",
                "partial_article", "rss_only", "fetch_failed", "robots_denied",
                "blocked_unsafe", "cache_hits", "cache_misses", "avg_evidence_chars",
                "recovered_reserves", "top_failure_domains", "elapsed_ms"):
        assert key in m, key
    assert m["discovered"] == 2 and m["success"] == 1 and m["fetch_failed"] == 1
    assert m["top_failure_domains"] and m["top_failure_domains"][0]["domain"] == "bad.example"


# --------------------------------------------------------------------------- #
# Stage 10b end-to-end (mocked network)
# --------------------------------------------------------------------------- #

def _run_stage(tmp_path, monkeypatch, http, env=None):
    monkeypatch.setenv("ALP_ROOT", str(tmp_path))
    monkeypatch.setenv("ALP_JOB_ID", "daily_2026-12-01")
    monkeypatch.setenv("ALP_JOB_TYPE", "daily")
    monkeypatch.setenv("ALP_JOB_DATE", "2026-12-01")
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    sel_dir = tmp_path / "data" / "selected"
    sel_dir.mkdir(parents=True, exist_ok=True)
    (sel_dir / "daily_2026-12-01.json").write_text(json.dumps({
        "items": [_story(summary="Thin RSS stub only.")],
        "reserves": [_story(title="Reserve dairy story", url="https://example.com/r1",
                            summary="Reserve stub.")],
    }), encoding="utf-8")
    monkeypatch.setattr(af.requests, "get", http)
    # the stage runs with the default resolver — mock DNS so no test ever
    # resolves a real hostname
    monkeypatch.setattr(af.socket, "getaddrinfo", PUBLIC_RESOLVER)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "alp_10b", str(Path(__file__).resolve().parents[1] / "agents" / "10b_article_fetch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ctx = {}
    agent = mod.Agent(job_id="daily_2026-12-01", job_type="daily", context=ctx)
    code = agent.run()
    return code, ctx, json.loads((sel_dir / "daily_2026-12-01.json").read_text(encoding="utf-8"))


def test_stage_10b_patches_selected_and_writes_evidence(tmp_path, monkeypatch, clean_env):
    http = FakeHttp(routes={
        "https://example.com/a1": FakeResp(200, body=_article_html("stage"), url="https://example.com/a1"),
        "https://example.com/r1": FakeResp(200, body=_article_html("stage-reserve"),
                                           url="https://example.com/r1"),
    })
    code, ctx, sel = _run_stage(tmp_path, monkeypatch, http,
                                env={"DRY_RUN": "1", "ALP_FETCH_IN_DRY_RUN": "1"})
    assert code == 0
    ev = json.loads((tmp_path / "data" / "article_evidence" / "daily_2026-12-01.json")
                    .read_text(encoding="utf-8"))
    assert ev["metrics"]["success"] == 2
    assert ev["fetch_enabled"] is True
    assert len(ev["records"]) == 2
    item = sel["items"][0]
    assert len(item["raw_facts"]) >= 1200
    assert item["article_evidence"]["status"] == "FULL_ARTICLE"
    assert item["summary"] == "Thin RSS stub only."  # RSS provenance untouched
    assert len(sel["reserves"][0]["raw_facts"]) >= 1200
    assert ctx["article_acquisition"]["full_article"] == 2


def test_stage_10b_dry_run_default_skips_fetching(tmp_path, monkeypatch, clean_env):
    http = FakeHttp()
    code, ctx, sel = _run_stage(tmp_path, monkeypatch, http, env={"DRY_RUN": "1"})
    assert code == 0
    assert http.calls == []
    ev = json.loads((tmp_path / "data" / "article_evidence" / "daily_2026-12-01.json")
                    .read_text(encoding="utf-8"))
    assert ev["fetch_enabled"] is False
    assert all(r["status"] == "NOT_ATTEMPTED" for r in ev["records"])
    assert "raw_facts" not in sel["items"][0]  # selected file untouched


def test_stage_10b_missing_input_returns_error(tmp_path, monkeypatch, clean_env):
    monkeypatch.setenv("ALP_ROOT", str(tmp_path))
    monkeypatch.setenv("ALP_JOB_ID", "daily_2026-12-01")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "alp_10b_missing", str(Path(__file__).resolve().parents[1] / "agents" / "10b_article_fetch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    agent = mod.Agent(job_id="daily_2026-12-01", job_type="daily", context={})
    assert agent.run() == 1


# --------------------------------------------------------------------------- #
# Registry parity for the new stage
# --------------------------------------------------------------------------- #

def test_stage_registered_between_selection_and_memory():
    import main
    from pipeline.checkpoints import STAGE_FILES
    from pipeline.state import STAGE_TO_STATE
    import config.workflow as workflow
    names = [n for n, _, _ in main.DAILY_STAGES]
    assert names.index("10_final_news_selection") < names.index("10b_article_fetch") < names.index("11_importance_memory")
    assert "10b_article_fetch" not in [n for n, _, _ in main.WEEKLY_STAGES]
    assert "10b_article_fetch" not in [n for n, _, _ in main.MONTHLY_STAGES]
    assert STAGE_FILES["10b_article_fetch"] == "data/article_evidence/{job}.json"
    assert STAGE_TO_STATE["10b_article_fetch"] == "SELECTED"
    policy = json.loads((Path(__file__).resolve().parents[1] / "config" / "supervisor_policy.json")
                        .read_text(encoding="utf-8"))
    contract = policy["stage_contracts"]["10b_article_fetch"]
    assert contract["required_inputs"] == ["data/selected/{job}.json"]
    assert "data/article_evidence/{job}.json" in contract["required_outputs"]
    assert workflow.DAILY_AGENTS == names  # parity stays exact


# --------------------------------------------------------------------------- #
# Edition report observability (Part 9)
# --------------------------------------------------------------------------- #

def test_edition_report_article_acquisition_section(tmp_path, clean_env):
    from pipeline.edition_report import build_edition_report
    (tmp_path / "data" / "article_evidence").mkdir(parents=True)
    (tmp_path / "data" / "article_evidence" / "daily_2026-12-01.json").write_text(json.dumps({
        "job_id": "daily_2026-12-01",
        "metrics": {"discovered": 44, "attempted": 40, "success": 30, "full_article": 25,
                    "partial_article": 5, "fetch_failed": 6, "cache_hits": 3,
                    "avg_evidence_chars": 1800, "top_failure_domains": [],
                    "recovered_reserves": 4, "robots_denied": 2, "blocked_unsafe": 0},
        "records": [],
    }), encoding="utf-8")
    report = build_edition_report("daily_2026-12-01", "daily", repo_root=tmp_path)
    aa = report["article_acquisition"]
    assert aa and aa["discovered"] == 44 and aa["full_article"] == 25
    assert "grounded_story_count" in aa and "insufficient_evidence_drops" in aa
    md = (tmp_path / "reports" / "daily_2026-12-01_edition_report.md").read_text(encoding="utf-8")
    assert "P6 Article Acquisition" in md


def test_edition_report_without_evidence_artifact(tmp_path, clean_env):
    from pipeline.edition_report import build_edition_report
    report = build_edition_report("daily_2026-12-01", "daily", repo_root=tmp_path)
    assert report["article_acquisition"] is None


# --------------------------------------------------------------------------- #
# E. Part 8 — wrong-language strike (bounded, reuses park machinery)
# --------------------------------------------------------------------------- #

@pytest.fixture()
def translator(monkeypatch, clean_env):
    from pipeline import ai_translator as tr
    monkeypatch.setattr(tr, "_LANG_STRIKE_THRESHOLD", 3)
    monkeypatch.setattr(tr, "_LANG_STRIKE_PARK_SECONDS", 900)
    tr.reset_provider_cache()
    yield tr
    tr.reset_provider_cache()


def test_wrong_language_issue_detection(translator):
    assert translator._wrong_language_issue(["no Devanagari characters"])
    assert not translator._wrong_language_issue(["missing numbers: ['2400']"])
    assert not translator._wrong_language_issue([])


def test_strike_parks_after_threshold_not_before(translator):
    issues = ["no Devanagari characters", "unusual length ratio 1.90"]
    assert translator._note_language_quality("groq", "llama-x", "general", issues) is True
    assert not translator._provider_parked("groq")  # strike 1: no park
    translator._note_language_quality("groq", "llama-x", "general", issues)
    assert not translator._provider_parked("groq")  # strike 2: no park
    translator._note_language_quality("groq", "llama-x", "general", issues)
    assert translator._provider_parked("groq")      # strike 3: bounded park
    assert "groq" in translator._COOLDOWN_UNTIL     # time-limited, NOT permanent
    assert translator._COOLDOWN_UNTIL["groq"] <= time.time() + 901
    assert not translator._LANG_STRIKES             # streak cleared after park


def test_single_bad_response_never_permanently_disables(translator, monkeypatch):
    issues = ["no Devanagari characters"]
    for _ in range(3):
        translator._note_language_quality("groq", "m", "general", issues)
    assert translator._provider_parked("groq")
    # cooldown expiry un-parks (reuse of the rate-limit machinery)
    monkeypatch.setitem(translator._COOLDOWN_UNTIL, "groq", time.time() - 1)
    assert not translator._provider_parked("groq")


def test_good_output_resets_streak(translator):
    issues = ["no Devanagari characters"]
    translator._note_language_quality("groq", "m", "general", issues)
    translator._note_language_quality("groq", "m", "general", issues)
    translator._note_language_quality("groq", "m", "general", [])  # good output
    assert translator._LANG_STRIKES == {}
    translator._note_language_quality("groq", "m", "general", issues)
    translator._note_language_quality("groq", "m", "general", issues)
    assert not translator._provider_parked("groq")  # still only 2 consecutive


def test_other_validation_failures_do_not_strike(translator):
    for _ in range(5):
        translator._note_language_quality("groq", "m", "general",
                                          ["missing numbers: ['2400']", "mixed-script words: []"])
    assert not translator._provider_parked("groq")
    assert translator._LANG_STRIKES == {}


def test_strike_threshold_one_parks_immediately(translator, monkeypatch):
    monkeypatch.setattr(translator, "_LANG_STRIKE_THRESHOLD", 1)
    translator._note_language_quality("groq", "m", "general", ["no Devanagari characters"])
    assert translator._provider_parked("groq")


def test_strikes_are_per_provider(translator):
    issues = ["no Devanagari characters"]
    translator._note_language_quality("groq", "m", "general", issues)
    translator._note_language_quality("groq", "m", "general", issues)
    translator._note_language_quality("cache", "m", "general", issues)
    assert translator._LANG_STRIKES == {"groq": 2, "cache": 1}
    assert not translator._provider_parked("groq") and not translator._provider_parked("cache")


# --------------------------------------------------------------------------- #
# Google News redirect resolution (publisher-URL canonicalization)
# --------------------------------------------------------------------------- #

GNEWS_URL = "https://news.google.com/rss/articles/CBMiKhonZm9vYmFyLWJheC1lbmNvZGVkLWlk"


def test_gnews_resolution_fetches_publisher_url(tmp_path, monkeypatch, clean_env):
    from pipeline import news_images
    calls = []

    def fake_resolve(url, fetch, post, timeout=8.0):
        calls.append(url)
        return "https://publisher.example/story/42"

    monkeypatch.setattr(news_images, "resolve_google_news", fake_resolve)
    http = FakeHttp(routes={"https://publisher.example/story/42": FakeResp(
        200, body=_article_html("publisher"), url="https://publisher.example/story/42")})
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(title="Story behind a google news redirect", url=GNEWS_URL)
    out = af.fetch_selected_evidence([story], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    assert calls == [GNEWS_URL]
    rec = out["records"][0]
    assert rec["url"] == "https://publisher.example/story/42"
    assert rec["original_url"] == GNEWS_URL
    assert rec["status"] == "FULL_ARTICLE"
    assert all("news.google.com" not in u for u in http.calls)  # resolver was mocked


def test_gnews_unsafe_resolution_discarded(tmp_path, monkeypatch, clean_env):
    from pipeline import news_images
    monkeypatch.setattr(news_images, "resolve_google_news",
                        lambda url, fetch, post, timeout=8.0: "http://127.0.0.1/steal")
    http = FakeHttp()  # default 404
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(title="Story with unsafe resolution target", url=GNEWS_URL)
    out = af.fetch_selected_evidence([story], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    rec = out["records"][0]
    assert rec["url"] == GNEWS_URL  # unsafe target discarded; original kept
    assert rec["status"] == "FETCH_FAILED"  # honest outcome via the normal path
    assert all("127.0.0.1" not in u for u in http.calls)


def test_gnews_resolution_failure_keeps_original(tmp_path, monkeypatch, clean_env):
    from pipeline import news_images
    monkeypatch.setattr(news_images, "resolve_google_news", lambda *a, **k: "")
    http = FakeHttp()
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(title="Story with unresolvable redirect", url=GNEWS_URL)
    out = af.fetch_selected_evidence([story], [], tmp_path, cfg=_cfg(), resolver=PUBLIC_RESOLVER)
    rec = out["records"][0]
    assert rec["url"] == GNEWS_URL
    assert rec["status"] == "FETCH_FAILED"  # 404 from the default route — recorded honestly


def test_gnews_resolution_cached_across_runs(tmp_path, monkeypatch, clean_env):
    from pipeline import news_images
    calls = []

    def fake_resolve(url, fetch, post, timeout=8.0):
        calls.append(url)
        return "https://publisher.example/story/42"

    monkeypatch.setattr(news_images, "resolve_google_news", fake_resolve)
    http = FakeHttp(routes={"https://publisher.example/story/42": FakeResp(
        200, body=_article_html("cached-resolve"), url="https://publisher.example/story/42")})
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(title="Story behind a google news redirect", url=GNEWS_URL)
    cfg = _cfg()
    out1 = af.fetch_selected_evidence([story], [], tmp_path, cfg=cfg, resolver=PUBLIC_RESOLVER)
    out2 = af.fetch_selected_evidence([story], [], tmp_path, cfg=cfg, resolver=PUBLIC_RESOLVER)
    assert len(calls) == 1                      # resolution cached (repair-cycle reuse)
    assert len(http.article_calls) == 1         # article cached too
    assert out2["metrics"]["cache_hits"] >= 1
    assert out1["patches"] and out2["patches"]


def test_gnews_resolution_skipped_when_network_disabled(tmp_path, monkeypatch, clean_env):
    from pipeline import news_images
    calls = []
    monkeypatch.setattr(news_images, "resolve_google_news",
                        lambda *a, **k: calls.append(1) or "https://publisher.example/x")
    http = FakeHttp()
    monkeypatch.setattr(af.requests, "get", http)
    story = _story(title="Dry-run gated story", url=GNEWS_URL)
    out = af.fetch_selected_evidence([story], [], tmp_path,
                                     cfg=_cfg(network_disabled=True), resolver=PUBLIC_RESOLVER)
    assert calls == [] and http.calls == []
    assert out["records"][0]["failure_reason"] == "network_disabled"


# --------------------------------------------------------------------------- #
# Domain policy file (config/domain_policy.json)
# --------------------------------------------------------------------------- #

def test_repo_domain_policy_is_valid_and_justified():
    root = Path(__file__).resolve().parents[1]
    policy = af.load_domain_policy(root)
    assert isinstance(policy.get("deny"), list)
    t3 = policy.get("t3_allow") or {}
    assert t3, "expected justified T3 publisher domains in config/domain_policy.json"
    for domain, entry in t3.items():
        assert isinstance(entry, dict), domain
        assert len(str(entry.get("reason") or "")) >= 20, f"{domain}: justification too short"


def test_domain_policy_override_merges(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "domain_policy.json").write_text(json.dumps({
        "deny": ["bad.example.com"],
        "t3_allow": {"ok.example.com": {"reason": "test justification for override merge"}},
    }), encoding="utf-8")
    policy = af.load_domain_policy(tmp_path)
    assert policy["deny"] == ["bad.example.com"]
    assert "ok.example.com" in policy["t3_allow"]
    assert "per_domain_max" in policy  # default preserved
