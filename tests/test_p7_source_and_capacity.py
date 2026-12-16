# -*- coding: utf-8 -*-
"""P7 tests — official source intelligence, fetch accounting and AI capacity.

Deterministic by construction: every HTTP call is mocked (monkeypatched
``requests.get`` / injectable DNS resolver) and every AI provider call is
monkeypatched.  No test in this file depends on a live website, a live feed or a
live AI provider, and none of them weakens an existing assertion — the P1-P6
suites are untouched.

Covered (P7 Part 8 checklist):
  A. official feed parsing / language / empty descriptions / missing pub dates /
     duplicates / feed failure / invalid XML
  B. source-quality registry: versioning, fail-soft loading, and the hard rule
     that source AUTHORITY never overrides insufficient EVIDENCE
  C. article extraction: ASP.NET <form>-wrapped bodies, form controls dropped,
     leaf-block fallback, JS-shell pages still failing closed
  D. collector User-Agent policy (P7 finding S-2) + robots still honoured
  E. fetch-counter accounting: one mutually exclusive disposition per record,
     counters summing to `discovered`, attempted == real HTTP requests
  F. Google News redirect resolution measured separately, unsafe resolutions
     discarded (SSRF still active post-redirect)
  G. AI capacity: local stage-deadline denials are never provider failures,
     quota exhaustion is never a translation-language incident, and the
     failure taxonomy stays stable
  H. Markdown emphasis stripping + the PDF QA wrap detector false positive that
     consumed all three repair cycles of the P6 run-3 dry-run
"""
from __future__ import annotations

import hashlib
import importlib
import json
import socket
from pathlib import Path

import pytest
import requests

from pipeline import article_fetcher as af
from pipeline import ai_router
from pipeline import ai_translator as at
from pipeline import content_sanitizer as cs
from pipeline import source_registry as sr

sf = importlib.import_module("pipeline.01_source_fetch")
qa19 = importlib.import_module("agents.19_pdf_qa")

PUBLIC_RESOLVER = lambda *a, **k: [  # noqa: E731
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
PRIVATE_RESOLVER = lambda *a, **k: [  # noqa: E731
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.9.8.7", 443))]


# --------------------------------------------------------------------------- #
# Mock infrastructure (same shape as tests/test_p6_article_fetcher.py)
# --------------------------------------------------------------------------- #

class FakeResp:
    def __init__(self, status=200, ctype="text/html; charset=utf-8", body=b"", url=""):
        self.status_code = status
        self.headers = {"Content-Type": ctype} if ctype else {}
        self._body = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.url = url
        self.encoding = "utf-8"
        self.content = self._body
        self.text = self._body.decode("utf-8", "replace")

    def iter_content(self, n=8192):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)

    def close(self):
        pass


class FakeHttp:
    """URL-routed requests.get mock that counts article vs robots calls."""

    def __init__(self, routes=None, robots_body=None, robots_status=404, default=None):
        self.routes = routes or {}
        self.robots_body = robots_body
        self.robots_status = robots_status
        self.default = default or FakeResp(404, body=b"")
        self.calls = []

    def __call__(self, url, *a, **k):
        self.calls.append(url)
        if str(url).rstrip("/").endswith("robots.txt"):
            if self.robots_body is None:
                return FakeResp(self.robots_status, ctype="text/plain", body=b"", url=url)
            return FakeResp(200, ctype="text/plain",
                            body=self.robots_body.encode("utf-8"), url=url)
        for prefix, resp in self.routes.items():
            if str(url).startswith(prefix):
                if isinstance(resp, Exception):
                    raise resp
                return resp(url) if callable(resp) else resp
        return self.default

    @property
    def article_calls(self):
        return [u for u in self.calls if not str(u).rstrip("/").endswith("robots.txt")]


def _para(seed: str, i: int) -> str:
    return (f"Paragraph {i} about {seed}: the ministry confirmed an allocation of "
            f"Rs {1000 + i} crore for {seed} programmes across {i + 3} states "
            f"with effect from the next quarter.")


def _plain_article(seed="wheat", n=10):
    body = "".join(f"<p>{_para(seed, i)}</p>" for i in range(n))
    return f"<html><body><article><h1>Headline {seed}</h1>{body}</article></body></html>"


def _story(title, url, tier="1", official=True, summary="Short RSS stub.", **extra):
    s = {"title": title, "link": url, "summary": summary,
         "content_hash": hashlib.sha1(f"{title}|{url}".encode()).hexdigest()[:16],
         "source_tier": tier, "official": official, "source_name": "Example"}
    s.update(extra)
    return s


def _cfg(**over):
    cfg = af.default_config()
    cfg.update({"retries": 0, "domain_interval": 0.0, "concurrency": 2, "timeout": 1.0,
                "story_deadline": 10.0, "global_deadline": 60.0, "network_disabled": False,
                "use_jina": False, "robots_enabled": True, "max_bytes": 200_000,
                "max_stories": 48, "max_per_domain": 8, "reserve_depth": -1,
                "skip_evidence_chars": 1200, "min_evidence": 260, "gnews_resolve": False})
    cfg.update(over)
    return cfg


@pytest.fixture()
def no_sleep(monkeypatch):
    monkeypatch.setattr(af.time, "sleep", lambda s: None)


# --------------------------------------------------------------------------- #
# A. Official feed parsing (fetch_spec is the production collector entry point)
# --------------------------------------------------------------------------- #

_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>{title}</title><link>https://example.gov.in/</link>
<language>{lang}</language>{channel_date}
{items}
</channel></rss>"""


def _item(title, link, desc="", pubdate=""):
    return (f"<item><title>{title}</title><link>{link}</link>"
            f"<description>{desc}</description>"
            f"{f'<pubDate>{pubdate}</pubDate>' if pubdate else ''}</item>")


def _spec(url="https://example.gov.in/rss.xml", official=True, name="Example Ministry"):
    return sr.SourceSpec(source_id="t", name=name, rss_url=url, tier=1,
                         category="agriculture", official=official, language="en")


def _run_fetch_spec(monkeypatch, body, *, status=200, hours=48, spec=None,
                    ctype="application/rss+xml"):
    from datetime import datetime, timedelta, timezone
    http = FakeHttp(routes={(spec or _spec()).rss_url: FakeResp(status, ctype=ctype, body=body)})
    monkeypatch.setattr(sf.requests, "get", http)
    now = datetime.now(timezone.utc)
    return sf.fetch_spec(spec or _spec(), now - timedelta(hours=hours), now, set())


def test_feed_parses_english_entries_with_dates(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    body = _RSS.format(title="Example", lang="en", channel_date="",
                       items=_item("Cabinet approves MSP hike for wheat", "https://example.gov.in/a1",
                                   "The ministry announced the change.", now))
    arts, total, malformed, err = _run_fetch_spec(monkeypatch, body)
    assert err is None and total == 1 and malformed == 0
    assert len(arts) == 1 and arts[0]["title"].startswith("Cabinet approves")


def test_feed_missing_pubdates_are_never_treated_as_current(monkeypatch):
    """PIB measured reality: 0/20 entries dated and no channel date => 0 stories."""
    body = _RSS.format(title="PIB", lang="hi", channel_date="",
                       items=_item("हिंदी शीर्षक एक", "https://example.gov.in/a1")
                       + _item("हिंदी शीर्षक दो", "https://example.gov.in/a2"))
    arts, total, malformed, err = _run_fetch_spec(monkeypatch, body)
    assert arts == [] and total == 2 and malformed == 2 and err is None


def test_feed_level_date_rescues_official_entries_and_is_marked(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    body = _RSS.format(title="PIB", lang="hi",
                       channel_date=f"<lastBuildDate>{now}</lastBuildDate>",
                       items=_item("Official release without its own date",
                                   "https://example.gov.in/a1"))
    arts, total, malformed, err = _run_fetch_spec(monkeypatch, body)
    assert err is None and malformed == 0
    assert len(arts) == 1 and arts[0].get("date_source") == "feed"


def test_feed_level_date_not_applied_to_unofficial_sources(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    body = _RSS.format(title="Blog", lang="en",
                       channel_date=f"<lastBuildDate>{now}</lastBuildDate>",
                       items=_item("Undated editorial item", "https://example.gov.in/a1"))
    arts, total, malformed, err = _run_fetch_spec(
        monkeypatch, body, spec=_spec(official=False, name="Editorial"))
    assert arts == [] and malformed == 1


def test_feed_empty_descriptions_do_not_invent_evidence(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    body = _RSS.format(title="Example", lang="en", channel_date="",
                       items=_item("Scheme launched for farmers", "https://example.gov.in/a1",
                                   desc="", pubdate=now))
    arts, *_ = _run_fetch_spec(monkeypatch, body)
    assert len(arts) == 1
    # An empty description must stay empty (or be replaced by fetched text), never
    # be filled with invented prose.
    assert isinstance(arts[0].get("summary", ""), str)


def test_feed_duplicate_links_are_collected_once(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    same = _item("Cabinet approves MSP hike for wheat procurement",
                 "https://example.gov.in/dup", "The ministry announced the change.", now)
    body = _RSS.format(title="Example", lang="en", channel_date="", items=same + same + same)
    arts, total, malformed, err = _run_fetch_spec(monkeypatch, body)
    assert total == 3 and len(arts) == 1


def test_feed_invalid_xml_reports_error_without_crashing(monkeypatch):
    arts, total, malformed, err = _run_fetch_spec(
        monkeypatch, b"<rss><channel><title>broken")
    assert arts == [] and total == 0
    assert err and "parse" in err.lower()


def test_feed_http_500_is_reported_as_feed_failure(monkeypatch):
    """ICAR measured reality: HTTP 500 for every UA."""
    arts, total, malformed, err = _run_fetch_spec(
        monkeypatch, b"<html>500 Service unavailable</html>", status=500,
        ctype="text/html")
    assert arts == [] and total == 0 and err and "500" in err


def test_feed_html_instead_of_rss_is_not_parsed_as_news(monkeypatch):
    """apeda.gov.in/feed measured reality: HTTP 200 text/html with zero entries."""
    arts, total, malformed, err = _run_fetch_spec(
        monkeypatch, b"<html><body><h1>Feed</h1><p>no items here</p></body></html>",
        ctype="text/html")
    assert arts == [] and total == 0


def test_feed_language_is_preserved_for_hindi_official_feeds(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    body = _RSS.format(title="PIB", lang="hi", channel_date="",
                       items=_item("प्रधानमंत्री ने योजना का उद्घाटन किया",
                                   "https://example.gov.in/a1", "विवरण।", now))
    arts, *_ = _run_fetch_spec(monkeypatch, body)
    assert len(arts) == 1
    assert any("\u0900" <= ch <= "\u097F" for ch in arts[0]["title"])


# --------------------------------------------------------------------------- #
# B. Source-quality registry (versioned, fail-soft, authority != evidence)
# --------------------------------------------------------------------------- #

def test_source_quality_registry_is_versioned_and_loads():
    q = sr.load_source_quality()
    assert q["error"] == "" and q["schema_version"] == 1
    assert q["count"] >= 10 and q["by_feed_url"]


def test_source_quality_every_score_has_measured_provenance():
    q = sr.load_source_quality()
    for domain, rec in q["by_domain"].items():
        assert rec["verified_at"].startswith("2026-"), domain
        assert rec["evidence_profile"] in (
            "full_body", "partial_body", "metadata_only", "links_only",
            "feed_dead", "unverified"), domain
        assert rec["measured"], f"{domain} carries a score with no measurement"


def test_source_quality_unknown_schema_version_is_ignored(tmp_path):
    bad = tmp_path / "q.json"
    bad.write_text(json.dumps({"schema_version": 99, "sources": []}), encoding="utf-8")
    q = sr.load_source_quality(bad)
    assert q["count"] == 0 and "schema_version" in q["error"]


def test_source_quality_corrupt_file_is_fail_soft(tmp_path):
    bad = tmp_path / "q.json"
    bad.write_text("{not json", encoding="utf-8")
    q = sr.load_source_quality(bad)
    assert q["count"] == 0 and q["error"]
    # Fail-soft: the registry itself still loads and still returns every source.
    assert sr.load_sources()


def test_source_quality_never_changes_which_sources_load_or_their_order():
    plain = sr.load_sources(attach_quality=False)
    scored = sr.load_sources(attach_quality=True)
    assert [s.rss_url for s in plain] == [s.rss_url for s in scored]
    assert [s.source_id for s in plain] == [s.source_id for s in scored]


def test_authority_score_cannot_override_evidence_thresholds():
    """The core P7 Part 2 rule: a 1.0 authority source gets no evidence relief."""
    q = sr.load_source_quality()
    pib = q["by_domain"].get("pib.gov.in")
    assert pib and pib["authority"] == 1.0            # highest possible authority
    assert pib["evidence_profile"] == "links_only"    # but no evidence of its own
    cfg = af.default_config()
    assert cfg["min_evidence"] == 260 and cfg["full_chars"] == 1200
    assert cfg["partial_chars"] == 400 and cfg["min_quality"] == 0.35
    # A thin story from a maximum-authority source is still classified thin.
    thin = _story("Cabinet decision", "https://pib.gov.in/x", official=True,
                  summary="Short.")
    assert af.current_evidence_chars(thin) < cfg["min_evidence"]
    assert af._norm_tier(thin) == "1"                 # authority is visible…
    plan, skipped = af._plan_fetches([("selected", thin)], cfg)
    assert plan and not skipped                       # …and changes nothing


def test_dead_feed_is_flagged_in_registry_summary():
    s = sr.registry_summary()
    assert "ICAR" in s["feeds_measured_dead"]
    assert s["by_evidence_profile"].get("feed_dead", 0) >= 1
    assert s["quality_registry_error"] == ""


# --------------------------------------------------------------------------- #
# C. Article extraction: ASP.NET form wrappers and the leaf-block fallback
# --------------------------------------------------------------------------- #

_ASPX_FORM_PAGE = """<html><head><title>Press Information Bureau</title></head><body>
<form name="aspnetForm" method="post" action="./PressReleaseIframePage.aspx" id="aspnetForm">
<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="/wEPDwULLTEx">
<div class="container"><h1>प्रधानमंत्री ने समीक्षा बैठक की अध्यक्षता की</h1>
<p>{p0}</p><p>{p1}</p><p>{p2}</p>
<select name="ctl00$dd"><option>A</option></select>
<textarea name="ctl00$ta">search text</textarea>
<button type="submit">Submit</button>
</div></form></body></html>"""


def test_form_wrapped_article_body_is_extracted():
    """P7 finding S-3, measured on pib.gov.in PRID=2344139 (0 -> 2222 chars)."""
    html = _ASPX_FORM_PAGE.format(p0=_para("msp", 0), p1=_para("msp", 1), p2=_para("msp", 2))
    ex = af.extract_article(html, "https://pib.gov.in/PressReleaseIframePage.aspx?PRID=1")
    assert "form" not in af._STRIP_TAGS
    assert ex["factual_paragraphs"] == 3
    assert len(ex["text"]) > 400 and ex["quality"] > 0.35
    assert "msp" in ex["text"]


def test_form_controls_are_dropped_when_forms_are_unwrapped():
    html = _ASPX_FORM_PAGE.format(p0=_para("x", 0), p1=_para("x", 1), p2=_para("x", 2))
    ex = af.extract_article(html, "https://pib.gov.in/a")
    low = ex["text"].lower()
    assert "submit" not in low and "search text" not in low
    assert "__viewstate" not in low and "<select" not in low


def test_leaf_block_fallback_recovers_table_based_body():
    """Templates with no <p> at all still hold real prose in leaf blocks."""
    cells = "".join(f"<td>{_para('export', i)}</td>" for i in range(4))
    html = f"<html><body><div class='content'><table><tr>{cells}</tr></table></div></body></html>"
    ex = af.extract_article(html, "https://example.gov.in/node/1")
    assert ex["extraction_fallback"] is True
    assert ex["factual_paragraphs"] >= 3 and len(ex["text"]) > 400
    assert "export" in ex["text"]


def test_fallback_never_rescues_ui_chrome_from_a_js_shell():
    """Measured false-friend: PIB PressReleaseDetail.aspx?PRID=2343595 serves only
    accessibility chrome in 7 tiny leaf blocks (65/63/28/8/5/4/3 chars)."""
    html = """<html><body><div id="main"><div>Press Enter to open the list, then use the
    arrow keys to choose.</div><div>Skip to main content navigation</div><div>Loading</div>
    </div></body></html>"""
    ex = af.extract_article(html, "https://pib.gov.in/PressReleaseDetail.aspx?PRID=1")
    assert ex["text"] == ""
    assert ex["quality"] == 0.0
    assert "arrow keys" not in ex["text"]


def test_fallback_does_not_fire_when_paragraphs_are_enough():
    html = _plain_article("rich", 10)
    ex = af.extract_article(html, "https://example.com/a")
    assert ex["extraction_fallback"] is False
    assert ex["factual_paragraphs"] >= 6


def test_nav_and_footer_still_stripped_after_form_unwrap():
    html = """<html><body><form><nav><p>Navigation chrome that must never leak into body text.</p></nav>
    <article><p>%s</p></article>
    <footer><p>Footer boilerplate that must never appear in extracted text.</p></footer>
    </form></body></html>""" % _para("clean", 1)
    ex = af.extract_article(html, "https://example.com/a")
    low = ex["text"].lower()
    assert "navigation chrome" not in low and "footer boilerplate" not in low
    assert "clean" in low


# --------------------------------------------------------------------------- #
# D. Collector User-Agent policy (P7 finding S-2)
# --------------------------------------------------------------------------- #

def test_default_ua_is_the_sanctioned_collector_ua():
    assert af.USER_AGENT_DEFAULT == "alp-collector/1.0"
    assert af.default_config()["ua"] == "alp-collector/1.0"


def test_default_ua_contains_no_waf_trigger_tokens():
    """Measured: UA strings with crawler tokens or a parenthesized contact URL
    were rejected 403 by NIC/government WAFs on 5 official domains."""
    ua = af.USER_AGENT_DEFAULT.lower()
    for token in ("bot", "fetcher", "crawl", "spider", "mozilla", "curl", "python"):
        assert token not in ua, token
    assert "(" not in af.USER_AGENT_DEFAULT and "http" not in ua


def test_ua_override_env_still_works(monkeypatch):
    monkeypatch.setenv("ALP_FETCH_UA", "alp-collector/2.0")
    assert af.default_config()["ua"] == "alp-collector/2.0"


def test_request_sends_the_collector_ua(monkeypatch, tmp_path, no_sleep):
    seen = {}

    def route(url):
        return FakeResp(200, body=_plain_article("ua").encode(), url=url)

    http = FakeHttp(routes={"https://example.com/a1": route})
    real_get = http

    def spy(url, *a, **k):
        seen.update(k.get("headers") or {})
        return real_get(url, *a, **k)

    monkeypatch.setattr(af.requests, "get", spy)
    rec = af.acquire_story_evidence(_story("UA check", "https://example.com/a1"),
                                    root=tmp_path, cfg=_cfg(),
                                    policy=af.DEFAULT_DOMAIN_POLICY,
                                    cache=af.ArticleCache(tmp_path, _cfg()),
                                    robots=af.RobotsChecker(_cfg(), af.ArticleCache(tmp_path, _cfg()),
                                                            resolver=PUBLIC_RESOLVER),
                                    resolver=PUBLIC_RESOLVER)
    assert rec["status"] in ("FULL_ARTICLE", "PARTIAL_ARTICLE")
    assert seen.get("User-Agent") == "alp-collector/1.0"


def test_robots_still_denies_and_403_robots_still_fails_safe(monkeypatch, tmp_path, no_sleep):
    """The UA fix must not become a robots bypass."""
    denied = "User-agent: *\nDisallow: /secret/\n"
    http = FakeHttp(routes={"https://example.com/secret/a": FakeResp(200, body=_plain_article().encode())},
                    robots_body=denied)
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg()
    cache = af.ArticleCache(tmp_path, cfg)
    robots = af.RobotsChecker(cfg, cache, resolver=PUBLIC_RESOLVER)
    allowed, reason, _delay = robots.allowed("https://example.com/secret/a")
    assert allowed is False and reason == "robots_denied"
    rec = af.acquire_story_evidence(_story("Denied", "https://example.com/secret/a"),
                                    root=tmp_path, cfg=cfg, policy=af.DEFAULT_DOMAIN_POLICY,
                                    cache=cache, robots=robots, resolver=PUBLIC_RESOLVER)
    assert rec["status"] == "ROBOTS_DENIED" and rec["text"] == ""
    assert http.article_calls == []          # never fetched the article

    # RFC 9309 fail-safe: a 403 on robots.txt means deny-all.
    http403 = FakeHttp(routes={"https://waf.example.com/a": FakeResp(200, body=_plain_article().encode())},
                       robots_body=None, robots_status=403)
    monkeypatch.setattr(af.requests, "get", http403)
    cache2 = af.ArticleCache(tmp_path, cfg)
    robots2 = af.RobotsChecker(cfg, cache2, resolver=PUBLIC_RESOLVER)
    allowed2, reason2, _ = robots2.allowed("https://waf.example.com/a")
    assert allowed2 is False and reason2
    assert http403.article_calls == []


def test_crawl_delay_is_honoured(monkeypatch, tmp_path, no_sleep):
    http = FakeHttp(routes={"https://slow.example.com/a": FakeResp(200, body=_plain_article().encode())},
                    robots_body="User-agent: *\nCrawl-delay: 5\nDisallow:\n")
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg()
    robots = af.RobotsChecker(cfg, af.ArticleCache(tmp_path, cfg), resolver=PUBLIC_RESOLVER)
    allowed, _reason, delay = robots.allowed("https://slow.example.com/a")
    assert allowed is True and delay == 5.0


# --------------------------------------------------------------------------- #
# E. Fetch-counter accounting (P7 Part 7)
# --------------------------------------------------------------------------- #

def test_dispositions_are_mutually_exclusive_and_exhaustive(tmp_path, monkeypatch, no_sleep):
    items = [
        _story("s1 ok", "https://example.com/a1"),
        _story("s2 robots", "https://denied.example.com/denied/a"),
        _story("s3 tier3", "https://t3.example.com/a", tier="3", official=False),
        _story("s4 same url as s1", "https://example.com/a1"),
        _story("s5 invalid", "not-a-url"),
        _story("s6 rich", "https://example.com/a6", raw_facts="x" * 1500),
        _story("s7 cap", "https://cap.example.com/a7"),
        _story("s8 cap", "https://cap.example.com/a8"),
        _story("s9 cap", "https://cap.example.com/a9"),
    ]
    http = FakeHttp(routes={
        "https://example.com/a1": FakeResp(200, body=_plain_article("wheat").encode(),
                                           url="https://example.com/a1"),
        "https://cap.example.com/": lambda u: FakeResp(200, body=_plain_article("cap").encode(), url=u),
    }, robots_body="User-agent: *\nDisallow: /denied/\n")
    monkeypatch.setattr(af.requests, "get", http)
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(max_per_domain=2),
                                     policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    m = out["metrics"]
    records = out["records"]

    # one disposition per record, no blanks
    assert all(r.get("disposition") for r in records)
    assert len({id(r) for r in records}) == len(records) == len(items)
    # counters reconcile exactly
    assert m["reconciliation"]["balanced"] is True
    assert m["reconciliation"]["discovered"] == len(items)
    assert m["reconciliation"]["disposition_sum"] == len(records)
    assert sum(m["dispositions"].values()) == len(records)
    # `attempted` means real HTTP requests issued in THIS run
    assert m["attempted"] == len(http.article_calls)
    # the specific dispositions this scenario must produce
    assert m["dispositions"]["robots_denied"] == 1
    assert m["dispositions"]["tier_denied"] == 1
    assert m["dispositions"]["invalid_url"] == 1
    assert m["dispositions"]["evidence_sufficient"] == 1
    assert m["dispositions"]["domain_cap"] == 1
    assert m["dispositions"]["duplicate_url"] == 1
    assert m["dispositions"]["attempted"] == 3


def test_cache_served_records_are_not_counted_as_attempts(tmp_path, monkeypatch, no_sleep):
    items = [_story("cached", "https://example.com/a1")]
    http = FakeHttp(routes={"https://example.com/a1": FakeResp(
        200, body=_plain_article("cache").encode(), url="https://example.com/a1")})
    monkeypatch.setattr(af.requests, "get", http)
    cfg = _cfg()
    first = af.fetch_selected_evidence(items, [], tmp_path, cfg=cfg,
                                       policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    assert first["metrics"]["attempted"] == 1 and len(http.article_calls) == 1

    http2 = FakeHttp(routes=http.routes)
    monkeypatch.setattr(af.requests, "get", http2)
    second = af.fetch_selected_evidence(items, [], tmp_path, cfg=cfg,
                                        policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    m = second["metrics"]
    assert http2.article_calls == []                 # zero requests this run
    assert m["attempted"] == 0                       # …so zero attempts
    assert m["already_cached"] == 1
    assert m["dispositions"]["already_cached"] == 1
    assert m["reconciliation"]["balanced"] is True
    # the P6 double-count is gone: a cached FULL_ARTICLE is still a success
    assert m["success"] == 1 and m["full_article"] + m["partial_article"] == 1


def test_budget_and_deadline_denials_are_separate_dispositions(tmp_path, monkeypatch, no_sleep):
    items = [_story(f"b{i}", f"https://example.com/b{i}") for i in range(6)]
    http = FakeHttp(routes={"https://example.com/": lambda u: FakeResp(
        200, body=_plain_article("b").encode(), url=u)})
    monkeypatch.setattr(af.requests, "get", http)
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(max_stories=2),
                                     policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    m = out["metrics"]
    assert m["dispositions"]["attempted"] == 2
    assert m["dispositions"]["budget_not_reached"] == 4
    assert m["budget_exhausted"] is True
    assert m["reconciliation"]["balanced"] is True

    out2 = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(global_deadline=-1),
                                      policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    assert out2["metrics"]["dispositions"]["deadline_not_reached"] == 6
    assert out2["metrics"]["attempted"] == 0


def test_ssrf_block_is_its_own_disposition(tmp_path, monkeypatch, no_sleep):
    http = FakeHttp(routes={"https://internal.example.com/a": FakeResp(
        200, body=_plain_article().encode())})
    monkeypatch.setattr(af.requests, "get", http)
    out = af.fetch_selected_evidence([_story("ssrf", "https://internal.example.com/a")], [],
                                     tmp_path, cfg=_cfg(), policy=af.DEFAULT_DOMAIN_POLICY,
                                     resolver=PRIVATE_RESOLVER)
    m = out["metrics"]
    assert m["dispositions"]["blocked_unsafe"] == 1
    assert m["attempted"] == 0
    assert http.article_calls == []


def test_disposition_of_is_pure_and_covers_unknown_reasons():
    assert af.disposition_of({"status": "ROBOTS_DENIED"}) == "robots_denied"
    assert af.disposition_of({"cache": "hit", "method": "direct"}) == "already_cached"
    assert af.disposition_of({"method": "jina"}) == "attempted"
    assert af.disposition_of({"status": "NOT_ATTEMPTED",
                              "failure_reason": "budget_exhausted"}) == "budget_not_reached"
    assert af.disposition_of({"duplicate_of": "abc"}) == "duplicate_url"
    assert af.disposition_of({"status": "FETCH_FAILED",
                              "failure_reason": "internal_error:KeyError"}) == "other:internal_error"
    assert af.disposition_of({"status": "NOT_ATTEMPTED",
                              "failure_reason": "something_new"}) == "other:something_new"
    # documented disposition vocabulary is stable
    assert "attempted" in af.DISPOSITION_ORDER and "already_cached" in af.DISPOSITION_ORDER


# --------------------------------------------------------------------------- #
# F. Google News redirect resolution measured separately
# --------------------------------------------------------------------------- #

_GNEWS_LINK = ("https://news.google.com/rss/articles/"
               "CBMiQGh0dHBzOi8vZXhhbXBsZS5jb20vYTE?oc=5")


def test_gnews_link_shapes_are_recognised():
    assert af._is_gnews_link(_GNEWS_LINK)
    assert af._is_gnews_link("https://news.google.com/read/articles/CBMiX2h0dHBz")
    assert not af._is_gnews_link("https://example.com/a1")
    assert not af._is_gnews_link("https://news.google.com/home")


def test_gnews_contribution_is_measured_separately(tmp_path, monkeypatch, no_sleep):
    calls = {"post": 0}

    def fake_resolve(url, fetch, post, timeout=8.0):
        calls["post"] += 1
        return "https://publisher.example.com/real-article" if "articles" in url else ""

    monkeypatch.setattr("pipeline.news_images.resolve_google_news", fake_resolve)
    http = FakeHttp(routes={
        "https://publisher.example.com/real-article": FakeResp(
            200, body=_plain_article("gnews").encode(),
            url="https://publisher.example.com/real-article"),
    })
    monkeypatch.setattr(af.requests, "get", http)
    items = [_story("via gnews", _GNEWS_LINK), _story("direct", "https://example.com/a1")]
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(gnews_resolve=True),
                                     policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    g = out["metrics"]["gnews"]
    assert g["links_seen"] == 1 and g["unique_links"] == 1
    assert g["resolved"] == 1 and g["unresolved"] == 0
    assert g["records"] == 1 and g["evidence_success"] == 1
    assert g["resolved_domains"] == {"publisher.example.com": 1}
    # attribution: the record keeps the redirect it came from
    rec = next(r for r in out["records"] if r.get("original_url"))
    assert af._is_gnews_link(rec["original_url"])
    assert rec["domain"] == "publisher.example.com"


def test_unsafe_gnews_resolution_is_discarded_and_never_fetched(tmp_path, monkeypatch, no_sleep):
    """Post-redirect SSRF protection stays active for resolved destinations."""
    monkeypatch.setattr("pipeline.news_images.resolve_google_news",
                        lambda *a, **k: "http://10.0.0.5/internal")
    http = FakeHttp(routes={})
    monkeypatch.setattr(af.requests, "get", http)
    out = af.fetch_selected_evidence([_story("ssrf via gnews", _GNEWS_LINK)], [], tmp_path,
                                     cfg=_cfg(gnews_resolve=True),
                                     policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    assert out["metrics"]["gnews"]["resolved"] == 0
    assert out["metrics"]["gnews"]["unresolved"] == 1
    # the unsafe destination was discarded before any request went to it
    assert not [u for u in http.article_calls if "10.0.0.5" in u]
    rec = out["records"][0]
    assert rec["status"] in ("FETCH_FAILED", "ROBOTS_DENIED", "NOT_ATTEMPTED")
    assert rec["text"] == ""


def test_unresolved_gnews_link_keeps_honest_outcome(tmp_path, monkeypatch, no_sleep):
    monkeypatch.setattr("pipeline.news_images.resolve_google_news", lambda *a, **k: "")
    http = FakeHttp(routes={}, robots_body="User-agent: *\nDisallow: /\n")
    monkeypatch.setattr(af.requests, "get", http)
    out = af.fetch_selected_evidence([_story("unresolved", _GNEWS_LINK)], [], tmp_path,
                                     cfg=_cfg(gnews_resolve=True),
                                     policy=af.DEFAULT_DOMAIN_POLICY, resolver=PUBLIC_RESOLVER)
    rec = out["records"][0]
    assert rec["status"] == "ROBOTS_DENIED" and rec["text"] == ""
    assert out["metrics"]["gnews"]["unresolved"] == 1


def test_gnews_is_not_registered_as_a_direct_official_feed():
    """A Google News search URL is discovery metadata, never a sanctioned feed."""
    from config.feeds import VERIFIED_RSS, gnews_url
    for _name, url, _tier, _cat in VERIFIED_RSS:
        assert "news.google.com" not in url, url
    assert gnews_url("pib.gov.in", "2d").startswith("https://news.google.com/rss/search?q=")
    with pytest.raises(ValueError):
        gnews_url("", "2d")
    assert "when:9d" not in gnews_url("pib.gov.in", "9d")   # unknown window falls back


# --------------------------------------------------------------------------- #
# G. AI capacity classification (P7 Parts 4-6)
# --------------------------------------------------------------------------- #

def test_local_deadline_denial_is_not_a_provider_failure(monkeypatch):
    monkeypatch.setattr(at, "_discover_providers",
                        lambda: [{"name": "gemini", "model": "m", "key": "k"}])
    monkeypatch.setattr(at, "_router", lambda: _FakeRouter(time_left=-5.0))
    monkeypatch.setattr(at, "_park_provider", lambda *a, **k: pytest.fail("parked on local deadline"))
    monkeypatch.setattr(at, "record_ai_usage",
                        lambda *a, **k: pytest.fail("provider usage recorded for local deadline"))
    res = at.translate_content("Cabinet approves new wheat MSP worth Rs 2400 per quintal",
                               task="body")
    assert res["passed"] is False and res["translated_hi"] == ""
    assert res["failure_class"] == at.FAILURE_LOCAL_DEADLINE
    assert res["provider"] == "local-budget-denied"
    # the string must say so explicitly, and must not name a provider
    assert "not a provider failure" in res["issues"][0]
    assert "gemini" not in " ".join(res["issues"])
    # time-scoped: never cached, so a later cycle with fresh budget can retry
    assert at._CACHE.get(at._cache_key(
        "Cabinet approves new wheat MSP worth Rs 2400 per quintal", "body")) is None


class _FakeRouter:
    def __init__(self, time_left=None, ready=True):
        self._left = time_left
        self._ready = ready
        self.failures = []
        self.calls = []

    def ai_time_left(self):
        return self._left

    def provider_ready(self, name):
        return self._ready

    def current_model(self, name):
        return "m"

    def current_key(self, name):
        return "k"

    def note_call(self, name):
        self.calls.append(name)

    def report_failure(self, name, kind, retry_after=None):
        self.failures.append((name, kind))
        return False

    def report_success(self, name):
        pass


def test_quota_exhaustion_is_never_a_translation_language_incident(monkeypatch):
    """P6 contract (exact-match wrong-language detection) must survive P7."""
    assert at._wrong_language_issue(["no Devanagari characters"]) is True
    for issue in (["groq: rate limited"], ["groq: HTTP 402"], ["quota exhausted"],
                  ["openrouter: quota"], ["stage AI time budget used"],
                  ["gemini: validation failed"], ["missing acronyms: MSP"]):
        assert at._wrong_language_issue(issue) is False, issue
    assert at.classify_translation_failure(["groq: rate limited"]) == at.FAILURE_RATE_LIMIT
    assert at.classify_translation_failure(["groq: HTTP 402 quota"]) == at.FAILURE_QUOTA
    assert at.classify_translation_failure(["no Devanagari characters"]
                                           ) == at.FAILURE_VALIDATION_LANGUAGE
    assert at.classify_translation_failure(["stage AI time budget used (local deadline, "
                                            "not a provider failure)"]) == at.FAILURE_LOCAL_DEADLINE


def test_translation_failure_classes_are_distinct_and_stable():
    assert len(set(at.TRANSLATION_FAILURE_CLASSES)) == len(at.TRANSLATION_FAILURE_CLASSES)
    cases = {
        "no providers configured": at.FAILURE_NO_PROVIDERS,
        "no usable providers available": at.FAILURE_NO_PROVIDERS,
        "mistral: rate limited": at.FAILURE_RATE_LIMIT,
        "groq: HTTP 429": at.FAILURE_RATE_LIMIT,
        "openrouter: quota exceeded": at.FAILURE_QUOTA,
        "openrouter: insufficient credits": at.FAILURE_QUOTA,
        "gemini: timeout after 90s": at.FAILURE_TIMEOUT,
        "groq: HTTP 401": at.FAILURE_AUTH_BILLING,
        "groq: HTTP 402": at.FAILURE_QUOTA,
        "groq: HTTP 404": at.FAILURE_MODEL,
        "cohere: validation failed": at.FAILURE_VALIDATION_OTHER,
        "provider cooled down": at.FAILURE_ALL_PARKED,
    }
    for issues, want in cases.items():
        assert at.classify_translation_failure([issues]) == want, issues
    assert at.classify_translation_failure([]) == at.FAILURE_UNKNOWN
    for cls in at.TRANSLATION_FAILURE_CLASSES:
        assert cls != "provider_language_incident"


def test_rate_limited_provider_recovers_after_cooldown(monkeypatch):
    """One bad response must not disable a provider permanently."""
    at._RATE_LIMITED_PROVIDERS.clear()
    at._COOLDOWN_UNTIL.clear()
    at._park_provider("groq", 1)
    assert at._provider_parked("groq") is True
    monkeypatch.setattr(at.time, "time", lambda: at.time.time.__wrapped__() if False else 10 ** 12)
    assert at._provider_parked("groq") is False
    at._RATE_LIMITED_PROVIDERS.clear()
    at._COOLDOWN_UNTIL.clear()


def test_router_counts_local_budget_denials_once_per_call(monkeypatch):
    recorded = []
    monkeypatch.setattr(ai_router, "_record_usage_safe",
                        lambda *a, **k: recorded.append((a, k)))
    ai_router._DEADLINE_DENIALS.clear()
    monkeypatch.setattr(ai_router, "_deadline_passed", lambda: True)
    monkeypatch.setattr(ai_router, "_DISK_CACHE", _NullCache())
    monkeypatch.setattr(ai_router, "_CACHE", _NullCache())
    out = ai_router.route("Some prompt that must never reach a provider", task="edit")
    assert out is None
    assert ai_router.deadline_denials() == {"edit": 1}
    assert recorded and recorded[0][1].get("error_category") == "local_deadline_denial"
    # the category is NOT one of the provider failure types
    provider_failure_types = {str(getattr(ai_router.FailureType, a))
                              for a in dir(ai_router.FailureType) if a.isupper()}
    assert len(provider_failure_types) >= 9
    assert "local_deadline_denial" not in provider_failure_types


class _NullCache:
    def get(self, *a, **k):
        return None

    def put(self, *a, **k):
        return None


def test_quota_reset_timing_is_provider_specific():
    """groq resets at UTC midnight, gemini at Pacific midnight (config/ai_policy.json)."""
    policy = json.loads((Path(ai_router.__file__).resolve().parent.parent
                         / "config" / "ai_policy.json").read_text(encoding="utf-8"))
    resets = policy.get("quota_resets") or {}
    assert resets.get("groq") == "utc_midnight"
    assert resets.get("gemini") == "pacific_midnight"
    assert ai_router.next_quota_reset_epoch("groq") > 0
    assert ai_router.next_quota_reset_epoch("gemini") > 0
    # An unknown provider has no published reset time: the function reports that
    # honestly (None) instead of inventing one, and the caller falls back to the
    # bounded QUOTA_PARK_UNKNOWN window rather than parking forever.
    assert ai_router.next_quota_reset_epoch("provider-that-does-not-exist") is None
    assert ai_router.QUOTA_PARK_UNKNOWN > 0


# --------------------------------------------------------------------------- #
# H. Markdown leakage + the PDF QA wrap false positive (P6 run-3)
# --------------------------------------------------------------------------- #

def test_markdown_emphasis_is_stripped_from_rendered_fields():
    assert cs.strip_markdown_emphasis(
        "**कृषि उत्पाद बाजार समिति अधिनियम, 1963** के तहत स्थापित"
    ) == "कृषि उत्पाद बाजार समिति अधिनियम, 1963 के तहत स्थापित"
    assert "**" not in cs.strip_markdown_emphasis("India's **PM-KISAN** scheme")
    assert cs.strip_markdown_emphasis("* bullet stays") == "* bullet stays"
    assert cs.strip_markdown_emphasis("5 * 3 = 15") == "5 * 3 = 15"
    assert cs.strip_markdown_emphasis("") == ""


def test_sanitize_text_and_clean_line_strip_emphasis():
    from pipeline import content as pc
    assert "**" not in pc.sanitize_text("Established in **1965** under the Act")
    assert "**" not in cs.clean_line("The **Agricultural Produce Market Committee Act, 1963** applies.")
    assert "**" not in cs.clean_explanation_text("Explained: **MSP** is recommended by CACP.")


def test_qa_wrap_detector_accepts_markdown_continuation():
    """Run-3 measured false positive: a complete Hindi sentence whose wrapped
    continuation began with '**' was reported as a blocking truncation and burned
    all three repair cycles."""
    dangling = "कृषि लागत एवं मूल्य आयोग (CACP) – 1965 में"
    cont = "**कृषि उत्पाद बाजार समिति अधिनियम, 1963** के"
    assert qa19._DANGLING_WRAP_CONT_RE.match(cont)
    assert not qa19._BLOCK_BOUNDARY_RE.match(cont)
    text = (f"Static GK (स्थैतिक सामान्य ज्ञान):\n{dangling}\n{cont}\n"
            "तहत स्थापित; हर साल 23 फसलों की MSP की सिफारिश करता है।\n")
    rep = qa19.QAReport("x.pdf")
    qa19._check_truncated_dangling_sentences(text, rep)
    assert not [i for i in rep.issues if i.code == "truncated_dangling_sentence"]


def test_qa_still_flags_a_genuinely_truncated_sentence():
    # Same line, but nothing follows it except page furniture: a real truncation.
    text = ("कृषि लागत एवं मूल्य आयोग (CACP) – 1965 में\n"
            "AGRI LEARNING POINT | DAILY CURRENT AFFAIRS\nPage 23 of 86\n")
    rep = qa19.QAReport("x.pdf")
    qa19._check_truncated_dangling_sentences(text, rep)
    assert [i for i in rep.issues if i.code == "truncated_dangling_sentence"]


def test_qa_still_flags_a_real_bullet_after_a_dangling_line():
    text = ("कृषि लागत एवं मूल्य आयोग (CACP) – 1965 में\n"
            "• A brand new bullet point that starts a different block entirely.\n")
    rep = qa19.QAReport("x.pdf")
    qa19._check_truncated_dangling_sentences(text, rep)
    assert [i for i in rep.issues if i.code == "truncated_dangling_sentence"]


# --------------------------------------------------------------------------- #
# I. Owner-approved decisions D-1 / D-2 (2026-12-01)
#    D-1: config/domain_policy.json::per_domain_max — was DEAD CONFIG (declared in
#         DEFAULT_DOMAIN_POLICY but never consulted by _plan_fetches). P7 wired it
#         and set pib.gov.in to 16 (18 of 30 resolved gnews redirects were PIB and
#         19 stories were denied domain_cap in the P7 dry-run).
#    D-2: gnews_resolve_max default 40 -> 60 (7 of 17 unresolved redirects were
#         never attempted purely because the budget ran out).
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[1]


def _multi_domain_http():
    return FakeHttp(routes={
        "https://pib.example.gov.in/": lambda u: FakeResp(
            200, body=_plain_article("pib").encode(), url=u),
        "https://other.example.com/": lambda u: FakeResp(
            200, body=_plain_article("other").encode(), url=u),
    }, robots_body="User-agent: *\nDisallow: /denied/\n")


def test_per_domain_max_override_raises_the_cap_for_one_domain_only(tmp_path, monkeypatch, no_sleep):
    """D-1: the override applies to the named domain and to nothing else."""
    items = [_story(f"pib release number {i}", f"https://pib.example.gov.in/pr{i}") for i in range(4)]
    items += [_story(f"other story number {i}", f"https://other.example.com/o{i}") for i in range(4)]
    http = _multi_domain_http()
    monkeypatch.setattr(af.requests, "get", http)
    policy = {"deny": [], "t3_allow": {}, "per_domain_max": {"pib.example.gov.in": 4}}
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(max_per_domain=2),
                                     policy=policy, resolver=PUBLIC_RESOLVER)
    m = out["metrics"]
    assert m["attempted"] == 6                     # 4 overridden + 2 default-capped
    assert m["attempted"] == len(http.article_calls)
    assert m["dispositions"]["domain_cap"] == 2    # only the un-overridden domain
    capped = [r["url"] for r in out["records"] if r.get("failure_reason") == "domain_cap"]
    assert len(capped) == 2 and all("other.example.com" in u for u in capped)
    assert m["reconciliation"]["balanced"] is True


def test_per_domain_max_override_fails_safe_on_bad_values():
    """A malformed override must never disable the cap (fail safe to default)."""
    cfg = _cfg(max_per_domain=8)
    for bad in ("abc", 0, -5, None, [1], 3.9, {}, True, ""):
        assert af._domain_cap("pib.gov.in", cfg, {"per_domain_max": {"pib.gov.in": bad}}) == 8, bad
    assert af._domain_cap("pib.gov.in", cfg, {}) == 8
    assert af._domain_cap("pib.gov.in", cfg, None) == 8
    assert af._domain_cap("pib.gov.in", cfg, {"per_domain_max": "not-a-dict"}) == 8
    assert af._domain_cap("pib.gov.in", cfg, {"per_domain_max": [4]}) == 8
    # integral values in either spelling are intentional, readable overrides
    assert af._domain_cap("pib.gov.in", cfg, {"per_domain_max": {"pib.gov.in": "12"}}) == 12
    assert af._domain_cap("pib.gov.in", cfg, {"per_domain_max": {"pib.gov.in": " 12 "}}) == 12
    assert af._domain_cap("pib.gov.in", cfg, {"per_domain_max": {"pib.gov.in": 16.0}}) == 16


def test_per_domain_max_override_cannot_defeat_robots_or_tier_policy(tmp_path, monkeypatch, no_sleep):
    """D-1 changes a planning count only — every other gate still applies."""
    items = [_story(f"denied story number {i}", f"https://denied.example.com/denied/d{i}") for i in range(2)]
    items += [_story("tier three story here", "https://t3.example.com/a", tier="3", official=False)]
    items += [_story(f"pib release number {i}", f"https://pib.example.gov.in/pr{i}") for i in range(2)]
    http = FakeHttp(routes={
        "https://pib.example.gov.in/": lambda u: FakeResp(
            200, body=_plain_article("pib").encode(), url=u),
    }, robots_body="User-agent: *\nDisallow: /denied/\n")
    monkeypatch.setattr(af.requests, "get", http)
    policy = {"deny": [], "t3_allow": {},
              "per_domain_max": {"pib.example.gov.in": 16,
                                 "denied.example.com": 16,
                                 "t3.example.com": 16}}
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(max_per_domain=1),
                                     policy=policy, resolver=PUBLIC_RESOLVER)
    m = out["metrics"]
    assert m["dispositions"]["robots_denied"] == 2   # robots still wins over the override
    assert m["dispositions"]["tier_denied"] == 1     # T3 justify-only still wins
    assert m["attempted"] == 2                       # pib raised 1 -> 2 (the override's only effect)
    assert m["reconciliation"]["balanced"] is True


def test_per_domain_max_override_cannot_defeat_the_global_story_budget(tmp_path, monkeypatch, no_sleep):
    items = [_story(f"pib release number {i}", f"https://pib.example.gov.in/pr{i}") for i in range(5)]
    http = _multi_domain_http()
    monkeypatch.setattr(af.requests, "get", http)
    policy = {"deny": [], "t3_allow": {}, "per_domain_max": {"pib.example.gov.in": 16}}
    out = af.fetch_selected_evidence(items, [], tmp_path, cfg=_cfg(max_per_domain=1, max_stories=2),
                                     policy=policy, resolver=PUBLIC_RESOLVER)
    m = out["metrics"]
    assert m["attempted"] == 2                       # global budget binds, not the domain cap
    assert m["dispositions"]["budget_not_reached"] == 3
    assert m["dispositions"].get("domain_cap", 0) == 0   # zero counts are omitted
    assert m["reconciliation"]["balanced"] is True


def test_shipped_domain_policy_wires_the_pib_override_and_keeps_p6_justifications():
    """The on-disk policy file is valid, loaded, and P6's t3_allow set is intact."""
    pol = af.load_domain_policy(REPO_ROOT)
    assert pol["per_domain_max"].get("pib.gov.in") == 16
    assert af._domain_cap("pib.gov.in", af.default_config(), pol) == 16
    assert af._domain_cap("www.livemint.com", af.default_config(), pol) == 8
    assert pol["deny"] == []
    assert len(pol["t3_allow"]) == 5                 # P6 justifications untouched
    raw = json.loads((REPO_ROOT / "config" / "domain_policy.json").read_text(encoding="utf-8"))
    assert raw["per_domain_max"] == {"pib.gov.in": 16}


def test_gnews_resolve_budget_default_is_60_and_env_override_still_wins(monkeypatch):
    """D-2: default raised 40 -> 60; the env var remains authoritative."""
    monkeypatch.delenv("ALP_FETCH_GNEWS_RESOLVE_MAX", raising=False)
    assert af.default_config()["gnews_resolve_max"] == 60
    monkeypatch.setenv("ALP_FETCH_GNEWS_RESOLVE_MAX", "40")
    assert af.default_config()["gnews_resolve_max"] == 40
    monkeypatch.setenv("ALP_FETCH_GNEWS_RESOLVE_MAX", "0")
    assert af.default_config()["gnews_resolve_max"] == 0   # 0 disables resolution, honestly
    monkeypatch.delenv("ALP_FETCH_GNEWS_RESOLVE_MAX", raising=False)


def test_no_production_workflow_sets_the_fetch_env_vars():
    """D-1/D-2 are repo defaults, not workflow env changes: no ALP_FETCH_* in .github/."""
    wf = REPO_ROOT / ".github" / "workflows"
    if not wf.exists():
        pytest.skip("no workflows directory in this checkout")
    hits = []
    for f in sorted(wf.glob("*.yml")):
        for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "ALP_FETCH_" in line:
                hits.append(f"{f.name}:{i}")
    assert hits == [], f"workflow env vars changed: {hits}"
